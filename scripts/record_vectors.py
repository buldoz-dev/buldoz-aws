"""Record the mapping test vectors (docs/specs/mapping-format.md § Conformance).

The scenarios are data: ``conformance/mapping-vectors/scenarios/<Service>/<Type>.yaml``
(format: ``scenarios.schema.json``), one file per type, each scenario naming an
operation, its inputs and the AWS answers in the order the calls must come
(service and operation checked). This script runs each against the stub client of
``conformance/mapping-vectors/vectorkit.py``, which records the parameters of each
call, and the outcome (result or error, sleeps) becomes the expectation. No
network, no AWS profile. Recorded vectors are reviewed by hand: once committed
they are the reference another implementation must match.

Also written: ``values.json`` (value and expression evaluation, the JMESPath
functions, the codecs) and ``classification.json`` (AWS error code → class).

    uv run python scripts/record_vectors.py            # (re)write every file
    uv run python scripts/record_vectors.py --check    # report files that would change
    uv run python scripts/record_vectors.py --only SQS/Queue
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
VECTORS = ROOT / "conformance" / "mapping-vectors"
SCENARIOS_DIR = VECTORS / "scenarios"
SCENARIOS_SCHEMA = VECTORS / "scenarios.schema.json"
sys.path.insert(0, str(VECTORS))

import vectorkit as vk  # noqa: E402
import yaml  # noqa: E402
from botocore.exceptions import ClientError, ParamValidationError  # noqa: E402
from jsonschema import Draft202012Validator  # noqa: E402

from buldoz_aws.errors import EXACT, from_botocore  # noqa: E402
from buldoz_aws.native.expr import CODECS, Packer, decode, encode, evaluate  # noqa: E402

INSTANCE = {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}
ACCOUNT = INSTANCE["account"]
QUEUE = f"https://sqs.eu-west-3.amazonaws.com/{ACCOUNT}/jobs"
FN_ARN = f"arn:aws:lambda:eu-west-3:{ACCOUNT}:function:jobs"


# =========================================================================== scenarios


class ScenarioError(ValueError):
    pass


def _call(call: dict[str, Any]) -> dict[str, Any]:
    """A scenario's answer → the vector's call (parameters recorded by the run)."""
    if "error" in call:
        response: dict[str, Any] = {"error": call["error"]}
    elif "sdk_error" in call:
        response = {"sdk_error": call["sdk_error"]}
    else:
        response = {"output": call.get("output") or {}}
    return {"service": call["service"], "op": call["op"], "params": None, "response": response}


def load_scenarios(directory: Path = SCENARIOS_DIR) -> list[dict[str, Any]]:
    """Every scenario of ``directory/<Service>/<Type>.yaml``, checked against the schema
    and its path; ``path`` is ``<Service>/<Type>``."""
    validator = Draft202012Validator(json.loads(SCENARIOS_SCHEMA.read_text("utf-8")))
    out: list[dict[str, Any]] = []
    for file in sorted(directory.glob("*/*.yaml")):
        where = file.relative_to(ROOT).as_posix()
        doc = yaml.safe_load(file.read_text("utf-8"))
        errors = sorted(validator.iter_errors(doc), key=lambda e: list(e.absolute_path))
        if errors:
            raise ScenarioError(f"{where}: " + "; ".join(
                f"/{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in errors))
        path = file.relative_to(directory).with_suffix("").as_posix()
        if doc["type"] != "aws:AWS::" + path.replace("/", "::"):
            raise ScenarioError(f"{where}: type {doc['type']} does not match the path")
        names: set[str] = set()
        for item in doc["scenarios"]:
            if item["name"] in names:
                raise ScenarioError(f"{where}: duplicate scenario {item['name']}")
            names.add(item["name"])
            out.append({"path": path, "name": item["name"], "operation": item["operation"],
                        "description": item["description"], "calls": [_call(c) for c in item.get("calls") or []],
                        "covers": list(item.get("covers") or []), "instance": item.get("instance") or INSTANCE,
                        "exact_message": bool(item.get("exact_message")), "input": item["input"]})
    return out

# =========================================================================== values.json

_TS = {"$timestamp": "2026-01-02T03:04:05Z"}
CONTEXT = {
    "props": {"name": "jobs", "n": 5, "flag": False, "empty": "", "zero": 0, "list": ["b", "a"],
              "nested": {"a": None, "b": 1}, "tags": {"b": "2", "a": "1"}},
    "instance": {"partition": "aws", "account": ACCOUNT, "region": "eu-west-3"},
    "id": {"QueueUrl": QUEUE},
    "out": {"CreatedAt": _TS, "Ms": 1767323045123, "Numeric": "1767323045", "Amount": "20.0", "Half": "20.5",
            "Policy": json.dumps({"Statement": [{"Sid": "a"}]}),
            "TagList": [{"Key": "b", "Value": "2"}, {"Key": "a"}],
            "KmsTags": [{"TagKey": "k", "TagValue": "v"}], "Arn": "arn:aws:logs:eu-west-3:1:log-group:/a:*",
            "Condition": {"AWS:SourceAccount": "1", "AWS:SourceArn": "arn:aws:s3:::b", "K": "upper", "k": "exact"}},
}

VALUE_CASES: list[tuple[str, Any, str]] = [
    # (description, value, note)
    ("a plain string is itself", "abc", ""),
    ("a string without a leading $ stays literal, even with $ inside", "a$b", ""),
    ("$$ escapes a leading $", "$$literal", ""),
    ("$$ also disables templates", "$${props.name}", ""),
    ("$ starts a JMESPath expression", "$props.name", ""),
    ("a missing path is null", "$props.missing", ""),
    ("JMESPath literals need backticks", "$`true`", ""),
    ("!a.b parses as (!a).b", "$!props.nested.b", ""),
    ("!(a.b) negates the path", "$!(props.nested.b)", ""),
    ("|| falls back on a false value (empty string)", "$props.empty || 'none'", ""),
    ("|| keeps 0 (JMESPath truthiness: 0 is true)", "$props.zero || `7`", ""),
    ("a template concatenates pieces", "arn:${instance.partition}:sqs:${instance.region}:${instance.account}:"
                                       "${props.name}", ""),
    ("a template piece that is null makes the whole value null", "x-${props.missing}-y", ""),
    ("a template piece that is a number is written in decimal", "n=${props.n}", ""),
    ("an empty string piece is kept", "[${props.empty}]", ""),
    ("an object drops null members", {"a": "$props.missing", "b": "$props.n", "c": "lit"}, ""),
    ("an object all of whose members are null is null", {"a": "$props.missing", "b": "$props.other"}, ""),
    ("an empty object literal stays an empty object", {}, ""),
    ("nested objects collapse bottom-up", {"outer": {"inner": "$props.missing"}, "keep": 1}, ""),
    ("a list drops null items", ["$props.missing", "a", "$props.n"], ""),
    ("an empty list stays an empty list", [], ""),
    ("a list whose items are all null is an empty list, not null", ["$props.missing"], ""),
    ("an object member that is an empty list is kept", {"a": []}, ""),
    ("non-string literals are themselves", {"i": 5, "f": 1.5, "t": True, "f2": False}, ""),
    ("false and 0 are values, never dropped", {"a": "$props.flag", "b": "$props.zero"}, ""),
]

FUNCTION_CASES: list[tuple[str, str]] = [
    ("tag_list from a map: sorted [{Key, Value}]", "$tag_list(props.tags)"),
    ("tag_list from a list: a missing Value is \"\"", "$tag_list(out.TagList)"),
    ("tag_list of null is []", "$tag_list(props.missing)"),
    ("tag_map from a list", "$tag_map(out.TagList)"),
    ("tag_map of null is {}", "$tag_map(props.missing)"),
    ("kv_list with other member names", "$kv_list(props.tags, 'TagKey', 'TagValue')"),
    ("kv_map with other member names", "$kv_map(out.KmsTags, 'TagKey', 'TagValue')"),
    ("json_encode: insertion order, ', ' and ': ' separators", "$json_encode(`{\"b\": 1, \"a\": [1, 2]}`)"),
    ("json_encode escapes non-ASCII", "$json_encode('é')"),
    ("json_encode of null is null", "$json_encode(props.missing)"),
    ("json_decode parses a string", "$json_decode(out.Policy)"),
    ("json_decode of \"\" is null", "$json_decode(props.empty)"),
    ("json_decode leaves a non-string as is", "$json_decode(props.tags)"),
    ("epoch of a timestamp: seconds (float)", "$epoch(out.CreatedAt)"),
    ("epoch of a numeric string", "$epoch(out.Numeric)"),
    ("epoch of a number", "$epoch(out.Ms)"),
    ("epoch of \"\" is null", "$epoch(props.empty)"),
    ("epoch_ms divides by 1000", "$epoch_ms(out.Ms)"),
    ("epoch_ms of null is null", "$epoch_ms(props.missing)"),
    ("when: the value when the condition is truthy", "$when(props.name, 'yes')"),
    ("when: 0 is truthy", "$when(props.zero, 'yes')"),
    ("when: \"\" is not", "$when(props.empty, 'yes')"),
    ("when: false is not", "$when(props.flag, 'yes')"),
    ("when: [] is not", "$when(`[]`, 'yes')"),
    ("nonempty: \"\" is null", "$nonempty(props.empty)"),
    ("nonempty: [] is null", "$nonempty(`[]`)"),
    ("nonempty: {} is null", "$nonempty(`{}`)"),
    ("nonempty keeps 0", "$nonempty(props.zero)"),
    ("nonempty keeps false", "$nonempty(props.flag)"),
    ("to_bool of a non-empty string is true, even 'false'", "$to_bool('false')"),
    ("to_bool of 0 is false", "$to_bool(props.zero)"),
    ("to_bool of null is false", "$to_bool(props.missing)"),
    ("to_bool of \"\" is false", "$to_bool(props.empty)"),
    ("last_segment", "$last_segment(id.QueueUrl, '/')"),
    ("last_segment ignores a trailing separator", "$last_segment('a/b/c/', '/')"),
    ("last_segment without separator is the whole string", "$last_segment('abc', '/')"),
    ("last_segment of null is null", "$last_segment(props.missing, '/')"),
    ("remove_suffix", "$remove_suffix(out.Arn, ':*')"),
    ("remove_suffix without the suffix", "$remove_suffix('abc', ':*')"),
    ("remove_suffix of null is null", "$remove_suffix(props.missing, ':*')"),
    ("split", "$split('a,b,c', ',')"),
    ("split without the separator is one piece", "$split('abc', ',')"),
    ("split of an empty string is one empty piece", "$split('', ',')"),
    ("split of null is null", "$split(props.missing, ',')"),
    ("number: a whole value is an integer", "$number(out.Amount)"),
    ("number: a fraction stays a float", "$number(out.Half)"),
    ("number of a number", "$number(`3`)"),
    ("number of \"\" is null", "$number(props.empty)"),
    ("number of an exponent string", "$number('1e3')"),
    ("truncate", "$truncate('abcdef', `3`)"),
    ("truncate counts characters (code points), not bytes", "$truncate('héllo', `2`)"),
    ("truncate of null is null", "$truncate(props.missing, `3`)"),
    ("compact drops null members recursively, keeps null list items",
     "$compact(`{\"a\": null, \"b\": {\"c\": null, \"d\": 1}, \"e\": [null, {\"f\": null}]}`)"),
    ("inline_zip: a Python runtime packages index.py", "$inline_zip('python3.12', 'print(1)\\n')"),
    ("inline_zip: any other runtime packages index.js", "$inline_zip('nodejs20.x', 'x')"),
    ("inline_zip: no runtime is index.js", "$inline_zip(props.missing, 'x')"),
    ("inline_zip without source is null", "$inline_zip('python3.12', props.missing)"),
    ("sha256_base64 of a string (UTF-8)", "$sha256_base64('abc')"),
    ("sha256_base64 of bytes", "$sha256_base64(inline_zip('python3.12', 'print(1)\\n'))"),
    ("sha256_base64 of null is null", "$sha256_base64(props.missing)"),
    ("iam_json of URL-encoded JSON text", "$iam_json('%7B%22Version%22%3A%20%222012-10-17%22%7D')"),
    ("iam_json of an object (decoded by the SDK) passes", "$iam_json(`{\"Version\": \"2012-10-17\"}`)"),
    ("iam_json of null is null", "$iam_json(props.missing)"),
    ("get_ci: an exact match", "$get_ci(out.Condition, 'AWS:SourceAccount')"),
    ("get_ci: the name compared ignoring case", "$get_ci(out.Condition, 'aws:sourcearn')"),
    ("get_ci: an exact match wins over an earlier member differing by case", "$get_ci(out.Condition, 'k')"),
    ("get_ci: without an exact match, the first member in order", "$get_ci(`{\"AB\": 1, \"ab\": 2}`, 'Ab')"),
    ("get_ci: ASCII case only", "$get_ci(`{\"é\": 1}`, 'É')"),
    ("get_ci: no such member is null", "$get_ci(out.Condition, 'aws:PrincipalOrgID')"),
    ("get_ci of null is null", "$get_ci(props.missing, 'k')"),
    ("built-in to_string of a string is itself", "$to_string('x')"),
    ("built-in to_string of an integer", "$to_string(props.n)"),
    ("built-in to_string of a float", "$to_string(`20.5`)"),
    ("built-in merge: later wins", "$merge(`{\"a\": 1, \"b\": 1}`, `{\"b\": 2}`)"),
    ("built-in contains on a list", "$contains(['Enabled', 'Enabling'], 'Enabling')"),
    ("built-in starts_with", "$starts_with('/aws-service-role/x', '/aws-service-role/')"),
    ("built-in sort", "$sort(props.list)"),
    ("a projection with a multiselect hash", "$out.TagList[].{k: Key, v: Value}"),
    ("a filter", "$out.TagList[?Value == '2'].Key"),
    ("a timestamp passes through unchanged", "$out.CreatedAt"),
    ("a timestamp is truthy", "$when(out.CreatedAt, 'yes')"),
]

RAISING_CASES: list[tuple[str, str]] = [
    ("epoch of a non-numeric string fails", "$epoch('soon')"),
    ("epoch_ms of a string fails", "$epoch_ms('1000')"),
    ("number of a non-numeric string fails", "$number('abc')"),
    ("last_segment of a number fails (type)", "$last_segment(`5`, '/')"),
    ("get_ci of a string fails (type)", "$get_ci('text', 'k')"),
    ("split with an empty separator fails", "$split('abc', '')"),
    ("an unknown function fails", "$no_such_function('x')"),
]

PACK_CASES: list[tuple[str, Any, dict[str, Any] | None]] = [
    ("$pack: the listed properties' wire values that are set", {"$pack": ["A", "B", "C"]},
     {"A": "30", "B": None, "D": "x"}),
    ("$pack with nothing set is {} (not null)", {"$pack": ["A"]}, {}),
    ("$pack outside create/update (no wire values) is {}", {"$pack": ["A"]}, None),
    ("$pack inside an object: an empty pack is kept", {"Name": "q", "Attributes": {"$pack": ["A"]}}, {}),
]

CODEC_CASES: list[tuple[str, str, Any]] = [
    ("int_string", "encode", 30), ("int_string", "decode", "45"), ("int_string", "decode", ""),
    ("int_string", "decode", 7),
    ("bool_string", "encode", True), ("bool_string", "encode", False), ("bool_string", "decode", "true"),
    ("bool_string", "decode", "TRUE"), ("bool_string", "decode", "false"), ("bool_string", "decode", ""),
    ("bool_string", "decode", True),
    ("json_string", "encode", {"b": 2, "a": {"d": 1, "c": [1, "é"]}}), ("json_string", "decode", '{"a":1}'),
    ("json_string", "decode", ""), ("json_string", "decode", {"a": 1}),
    ("json", "encode", {"b": 2, "a": 1.5}), ("json", "decode", '{"b": 2, "a": 1}'), ("json", "decode", ""),
    ("iam_json", "encode", {"Version": "2012-10-17", "Statement": []}),
    ("iam_json", "decode", quote(json.dumps({"Version": "2012-10-17"}))),
    ("iam_json", "decode", {"Version": "2012-10-17"}), ("iam_json", "decode", ""),
    ("int_string", "encode", None), ("json", "decode", None),
]


def values_file() -> dict[str, Any]:
    context = vk.from_json(CONTEXT)
    cases: list[dict[str, Any]] = []
    for description, value, _ in VALUE_CASES:
        cases.append({"description": description, "value": value, "result": vk.to_json(evaluate(value, context))})
    for description, expression in FUNCTION_CASES:
        cases.append({"description": description, "value": expression,
                      "result": vk.to_json(evaluate(expression, context))})
    for description, expression in RAISING_CASES:
        try:
            evaluate(expression, context)
        except Exception:  # noqa: BLE001 - any evaluation failure
            cases.append({"description": description, "value": expression, "raises": True})
        else:
            raise SystemExit(f"values: {expression!r} was expected to fail")
    for description, value, wire in PACK_CASES:
        scope = dict(context)
        if wire is not None:
            scope["__packer__"] = Packer(wire)
        case: dict[str, Any] = {"description": description, "value": value, "result": vk.to_json(evaluate(value, scope))}
        if wire is not None:
            case["wire"] = wire
        cases.append(case)
    codecs = []
    for name, direction, value in CODEC_CASES:
        result = (encode if direction == "encode" else decode)({"P": name}, "P", value)
        codecs.append({"codec": name, "direction": direction, "value": value, "result": result})
    assert {c["codec"] for c in codecs} == set(CODECS)
    return {"format": 1, "description": "Mapping values (§ Values), expressions and the JMESPath functions "
                                        "(§ Functions) evaluated against `context`; codecs (§ Codecs) both ways. "
                                        "`wire`: the wire values $pack draws from (absent: none in scope).",
            "context": CONTEXT, "cases": cases, "codecs": codecs}


# =========================================================================== classification.json

PATTERN_CASES = [("InvalidVpcID.NotFound", 400), ("NoSuchTagSet", 404), ("NotFoundException", 400),
                 ("ServerSideEncryptionConfigurationNotFoundError", 404), ("SomethingNotFound", 400),
                 ("InvalidGroup.Duplicate", 400), ("TopicAlreadyExists", 400), ("RulesPerSecurityGroupLimitExceeded", 400),
                 ("InvalidSubnetID.Malformed", 400), ("InvalidKmsKey", 400), ("KMSInvalidStateException", 400)]
STATUS_CASES = [("UnknownCode", 429), ("UnknownCode", 503), ("UnknownCode", 404), ("UnknownCode", 403),
                ("UnknownCode", 400), ("", 404), ("", 500)]
MESSAGE_CASES = [("InvalidParameter", "Invalid parameter: Tags Reason: Topic already exists with different tags"),
                 ("InvalidParameter", "Invalid parameter: Name"),
                 ("InvalidRequestException", "You can't create this secret because a secret with this name is "
                                             "already scheduled for deletion."),
                 ("ResourceConflictException", "Function already exist: jobs"),
                 ("ResourceConflictException", "The statement id (allow-s3) provided already exists."),
                 ("ResourceConflictException", "An update is in progress for resource: " + FN_ARN)]
SDK_CASES = ["ParamValidationError", "KeyError", "EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError"]


def _classified(code: str, status: int, message: str = "") -> dict[str, Any]:
    exc = from_botocore(ClientError({"Error": {"Code": code, "Message": message},
                                     "ResponseMetadata": {"HTTPStatusCode": status}}, "Op"))
    case = {"code": code, "http_status": status, "message": message, "class": exc.error_class, "as_code": exc.code}
    if exc.retry_after:
        case["retry_after"] = exc.retry_after
    return case


def classification_file() -> dict[str, Any]:
    cases = [_classified(code, 400) for code in sorted(EXACT)]
    cases += [_classified(code, status) for code, status in PATTERN_CASES + STATUS_CASES]
    cases += [_classified(code, 400, message) for code, message in MESSAGE_CASES]
    sdk_cases = []
    for name in SDK_CASES:
        exc = ParamValidationError(report="vector") if name == "ParamValidationError" else vk._SDK_ERRORS[name]()
        cloud = from_botocore(exc)
        sdk_cases.append({"sdk_error": name, "class": cloud.error_class, "as_code": cloud.code})
    return {"format": 1,
            "description": "AWS error (code, HTTP status, message) → 05 class, as the provider's table classifies "
                           "it before any mapping `errors` (§ Errors). `as_code`: the code the error carries (the "
                           "status when the answer has none). `sdk`: failures of the SDK itself.",
            "cases": cases, "sdk": sdk_cases}


# =========================================================================== recording


def record(scenario: dict[str, Any]) -> dict[str, Any]:
    path, type_name = f"AWS/{scenario['path']}.yaml", "aws:AWS::" + scenario["path"].replace("/", "::")
    vector: dict[str, Any] = {
        "format": vk.FORMAT,
        "description": scenario["description"],
        "covers": scenario["covers"],
        "mapping": {"path": path, "type": type_name, "sha256": vk.mapping_digest(path)},
        "registry": vk.to_json(vk.registry_facts(vk.registry().get(type_name))),
        "instance": scenario["instance"],
        "operation": scenario["operation"],
        "input": scenario["input"],
        "calls": [dict(c) for c in scenario["calls"]],
        "expect": {},
    }
    if not vector["covers"]:
        del vector["covers"]
    outcome = vk.run(vector, record=True)
    name = f"{scenario['path']}/{scenario['name']}"
    if outcome["problems"]:
        raise SystemExit(f"{name}: " + "\n  ".join(outcome["problems"]) + f"\n  outcome: {outcome.get('error')}")
    if "error" in outcome:
        error = {"class": outcome["error"]["class"], "code": outcome["error"]["code"]}
        if scenario["exact_message"]:
            error["message"] = outcome["error"]["message"]
        vector["expect"]["error"] = error
    else:
        vector["expect"]["result"] = outcome["result"]
    vector["expect"]["sleeps"] = outcome["sleeps"]
    return vector


def dump(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="write nothing; list the files that would change")
    parser.add_argument("--only", help="<Service>/<Type>: record that type's vectors only")
    args = parser.parse_args()
    files: dict[Path, str] = {}
    try:
        scenarios = load_scenarios()
    except ScenarioError as error:
        raise SystemExit(str(error)) from None
    for scenario in scenarios:
        if args.only and scenario["path"] != args.only:
            continue
        files[VECTORS / scenario["path"] / f"{scenario['name']}.json"] = dump(record(scenario))
    if not args.only:
        files[VECTORS / "values.json"] = dump(values_file())
        files[VECTORS / "classification.json"] = dump(classification_file())
    existing = {p for p in VECTORS.glob("*/*/*.json")
                if not args.only or p.parent.relative_to(VECTORS).as_posix() == args.only}
    changed = sorted(p for p, text in files.items() if not p.is_file() or p.read_text("utf-8") != text)
    stale = sorted(existing - set(files))
    if args.check:
        for p in changed:
            print(f"would write {p.relative_to(ROOT)}")
        for p in stale:
            print(f"would delete {p.relative_to(ROOT)}")
        return 1 if changed or stale else 0
    for p in changed:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(files[p], "utf-8")
    for p in stale:
        p.unlink()
    print(f"{len(files)} files, {len(changed)} written, {len(stale)} deleted")
    return 0


if __name__ == "__main__":
    sys.exit(main())
