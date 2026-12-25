"""Build-time derivation of the provider's permission data (engine 18 § AWS
realization, Derivation from mappings; docs/plan/m7-aws-permissions.md).

    uv run python -m buldoz_aws.permissions.derive --write   # derived.json + the cross-check report
    uv run python -m buldoz_aws.permissions.derive --check   # are both current? (the test suite asks)

Inputs: the native mappings (every API call they make, by part), the hooks'
declared calls (``native/hooks.py`` ``CALLS``), the provider's own calls
(``SHELL``: Cloud Control, the Tagging API, secrets, the permission check),
each mapping's ``x-permissions`` overlay, and the Service Authorization
Reference snapshot (``reference.py``). Each call resolves to its operation's
``AuthorizedActions``; the operation's own action (or its only one) is always
needed, every other one must be classified by the overlay (``always``,
``never``, ``{when: …}``), else the derivation fails (engine 18 open question
7: fail, never guess).

Output: ``derived.json`` (checked in, shipped in the wheel; the provider reads
it at run time and never the snapshot), everything a ``Permissions`` answer
needs precomputed: per type the API calls of each part of its mapping, the
action entries of each call with their resource bindings (ARN format and
variables, chosen here), the facts of every action (labels, tag condition
support), the CloudFormation handler permissions (the Cloud Control tier of a
native type), and the labels of every action of the vendored services (the
Cloud Control tier's handler permissions). Plus the cross-check report against
the CloudFormation handlers (``registry/aws/permissions-crosscheck.json``).

The overlay (a mapping's top-level ``x-permissions``)::

    x-permissions:
      arn:        # the object's resource types → ARN variables (expressions over props, id, instance)
        sqs:queue: {QueueName: "$props.QueueName || last_segment(id.QueueUrl, '/')"}
      related:    # other resources some actions are authorized on (a passed role, the VPC of a create)
        - {type: iam:role, resource: $props.Role, actions: [iam:PassRole]}
      calls:      # per API operation: its dependent actions classified
        CreateFunction: {iam:PassRole: always, lambda:GetLayerVersion: {when: $props.Layers}}
      extra:      # service-side calls the reference does not list (engine 18 § Derivation 5)
        - {op: CreateFunction, action: kms:CreateGrant, when: $props.Environment, resource: any, note: …}
      dismissed:  # CloudFormation handler permissions the derivation does not produce, and why
        s3:GetObject: inline code only (the provider zips it), never an S3 object read by Lambda for us
      beyond_cfn: # actions the derivation produces the CloudFormation handlers do not list, and why
        tag:GetResources: …
      resource_tag_off:  # object resource types whose aws:ResourceTag the cloud does not evaluate here
        s3:bucket: ABAC is off on the buckets the provider makes

``arn`` values are ``{variable: expression}`` (unbound variables are ``*``) or
one expression giving the whole ARN; a ``related`` entry gives ``arn`` or
``resource`` the same way, and ``actions`` to limit it to those (else every
action on that resource type). An expression whose value is unknown at plan
(a ref, an autoname in stack mode) becomes ``*`` there: a pattern.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from ..native import hooks
from ..native.expr import compile_expr, expressions_in
from ..registry import REPO
from .reference import SOURCES, Reference, ReferenceError
from .reference import load as load_reference

HERE = Path(__file__).resolve().parent
DERIVED = HERE / "derived.json"
CROSSCHECK = REPO / "registry" / "aws" / "permissions-crosscheck.json"
VERSION = 1

# Services whose requests carry no meaningful aws:RequestedRegion (global
# endpoints): their requirements get no region condition (engine 18 § Resources).
GLOBAL_SERVICES = frozenset({"iam", "budgets", "aws-portal", "organizations", "cloudfront", "route53", "account",
                             "ce", "cur", "globalaccelerator", "health", "support", "waf", "shield",
                             "trustedadvisor", "billing", "pricing", "networkmanager"})

# The provider's own calls, outside the mappings (cloud.py, generic.py, check.py):
# part name → [(boto3 client, operation, {dependent action: classification})].
# Cloud Control: no RoleArn is ever passed (handlers run with the caller's rights).
_NO_ROLE = {"iam:PassRole": "never"}  # only with RoleArn, which the provider never passes
SHELL: dict[str, list[tuple[str, str, dict[str, Any]]]] = {
    "cloudcontrol:create": [("cloudcontrol", "CreateResource", _NO_ROLE)],
    "cloudcontrol:read": [("cloudcontrol", "GetResource", _NO_ROLE)],
    "cloudcontrol:update": [("cloudcontrol", "UpdateResource", _NO_ROLE)],
    "cloudcontrol:delete": [("cloudcontrol", "DeleteResource", _NO_ROLE)],
    "cloudcontrol:list": [("cloudcontrol", "ListResources", _NO_ROLE)],
    "cloudcontrol:poll": [("cloudcontrol", "GetResourceRequestStatus", {})],
    "tag_index": [("resourcegroupstaggingapi", "GetResources", {})],  # owned_types, by_owner from the index
    "get_secret:ssm": [("ssm", "GetParameter", {})],
    "get_secret:secretsmanager": [("secretsmanager", "GetSecretValue", {})],
    # PutParameter without Tags (it cannot carry them with Overwrite), then AddTagsToResource
    "put_secret:ssm": [("ssm", "PutParameter", {"ssm:AddTagsToResource": "never"}), ("ssm", "AddTagsToResource", {})],
    "secret_meta:ssm": [("ssm", "GetParameter", {}), ("ssm", "ListTagsForResource", {})],
    # check.py: the simulator, and GetRole to map an assumed-role session to its role (path)
    "check_permissions": [("iam", "SimulatePrincipalPolicy", {}), ("iam", "GetRole", {})],
}
# Parts run under a read-only phase (observe, resolve): no write label allowed.
READ_PARTS = ("read", "list", "lookup")

OVERLAY_KEYS = frozenset({"arn", "related", "calls", "extra", "dismissed", "beyond_cfn", "resource_tag_off"})
CLASS_KEYS = frozenset({"when", "resource", "conditions", "note", "certainty", "contingent"})


class DeriveError(ValueError):
    pass


# --------------------------------------------------------------------------- mappings


def _mappings() -> dict[str, Any]:
    from .. import types as drivers

    return {name: drv for name, drv in sorted(drivers.MAPPED.items())}


def _flat(spec: Any) -> list[Mapping[str, Any]]:
    return list(spec) if isinstance(spec, list) else [spec] if spec else []


def _api_calls(doc: Mapping[str, Any], spec: Any) -> list[dict[str, Any]]:
    """The API calls of a call list, in order: a ``for_each`` source before its
    call, a ``wait`` poll after it, a hook's declared calls. Each ``{call:
    "<client>:<Op>"}``, with ``gated`` when the mapping runs it only under a
    ``when`` (the answer is then ``conditional``)."""
    out: list[dict[str, Any]] = []
    for call in _flat(spec):
        gate = {"gated": True} if "when" in call else {}
        if "hook" in call:
            out += [{"call": f"{client}:{op}", **gate} for client, op in hooks.CALLS[call["hook"]]]
            continue
        if "for_each" in call and "op" in call["for_each"]:  # `values`: no source call
            source = call["for_each"]
            out.append({"call": f"{source.get('service') or doc['service']}:{source['op']}", **gate})
        out.append({"call": f"{call.get('service') or doc['service']}:{call['op']}", **gate})
        if "wait" in call:
            poll = call["wait"]["call"]
            out.append({"call": f"{poll.get('service') or doc['service']}:{poll['op']}", **gate})
    return out


def parts_of(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Where each API call of a mapping runs (the runtime picks parts per SDK
    call: runtime.py ``_native_calls``)."""
    create = doc["create"]
    read_calls = _flat(doc["read"]["calls"])
    by_name = {c["as"]: _api_calls(doc, c) for c in read_calls if "as" in c}
    parts: dict[str, Any] = {"create": _api_calls(doc, create["call"]), "read": _api_calls(doc, read_calls)}
    existing = create.get("returns_existing")
    if existing:
        parts["create_existing"] = [c for name in existing.get("read") or [] for c in by_name.get(name, [])]
    parts["rollback"] = any("fail_if" in (c.get("wait") or {}) for c in _flat(create["call"]))
    parts["update"] = []
    for entry in doc.get("update") or []:
        item: dict[str, Any] = {"covers": list(entry["covers"])}
        for key in ("call", "unset", "add", "remove"):
            if entry.get(key):
                item[key] = _api_calls(doc, entry[key])
        if entry.get("after_create"):
            item["after_create"] = True
        parts["update"].append(item)
    parts["delete"] = _api_calls(doc, doc["delete"])
    parts["delete_steps"] = {name: _api_calls(doc, calls) for name, calls in (doc.get("delete_steps") or {}).items()}
    parts["tags"] = {key: _api_calls(doc, calls) for key, calls in (doc.get("tags") or {}).items()}
    listing = doc.get("list")
    if listing:
        parts["list"] = {"call": _api_calls(doc, listing["call"]),
                         "params": sorted(listing.get("params") or {}),
                         "tag_reads": [c for n in listing.get("tag_reads") or [] for c in by_name.get(n, [])]}
        owned = listing.get("owned")
        if owned:
            parts["list"]["owned"] = _api_calls(doc, owned.get("call"))
    if doc.get("lookup"):
        parts["lookup"] = _api_calls(doc, doc["lookup"]["call"])
    return parts


def _each_call(node: Any) -> Iterable[str]:
    if isinstance(node, dict):
        if isinstance(node.get("call"), str):
            yield node["call"]
        for key, value in node.items():
            if not (key == "call" and isinstance(value, str)):
                yield from _each_call(value)
    elif isinstance(node, list):
        for item in node:
            yield from _each_call(item)


def provider_calls() -> set[tuple[str, str]]:
    """Every ``(boto3 client, operation)`` the provider makes: the mappings',
    the hooks' and its own (``SHELL``). The sync script's starting set."""
    out = {tuple(c.split(":", 1)) for drv in _mappings().values() for c in _each_call(parts_of(drv.doc))}
    out |= {(client, op) for calls in SHELL.values() for client, op, _ in calls}
    return out  # type: ignore[return-value]


def overlay(doc: Mapping[str, Any]) -> dict[str, Any]:
    return dict(doc.get("x-permissions") or {})


def extra_actions() -> set[str]:
    return {e["action"] for drv in _mappings().values() for e in overlay(drv.doc).get("extra") or []}


# --------------------------------------------------------------------------- classification


def _compile(where: str, value: Any) -> None:
    for expression in expressions_in(value):
        try:
            compile_expr(expression)
        except Exception as exc:
            raise DeriveError(f"{where}: bad expression {expression!r}: {exc}") from None


def _classified(action: str, rule: Any, where: str) -> dict[str, Any] | None:
    """An overlay classification → an action entry (None: ``never``)."""
    if rule == "never":
        return None
    if rule == "always":
        return {"action": action}
    if not isinstance(rule, Mapping) or not set(rule) <= CLASS_KEYS:
        raise DeriveError(f"{where}: {action}: a classification is always, never or "
                          f"{{{', '.join(sorted(CLASS_KEYS))}}}, not {rule!r}")
    if rule.get("certainty") not in (None, "always", "conditional", "possible"):
        raise DeriveError(f"{where}: {action}: certainty {rule['certainty']!r}")
    _compile(f"{where} {action}", {k: rule[k] for k in ("when", "resource") if k in rule})
    return {"action": action, **{k: rule[k] for k in sorted(rule)}}


def call_actions(ref: Reference, client: str, op: str, classes: Mapping[str, Any], where: str
                 ) -> list[dict[str, Any]]:
    """The action entries of one API call: its own action, then each dependent
    one as classified (``never`` dropped)."""
    authorized = ref.authorized(client, op)
    names = [a["action"] for a in authorized]
    own = [n for n in names if n.split(":", 1)[1] == op] or (names if len(names) == 1 else [])
    out = []
    for item in authorized:
        action = item["action"]
        if action in classes:
            entry = _classified(action, classes[action], f"{where} {op}")
        elif action in own:
            entry = {"action": action}
        else:
            raise DeriveError(f"{where}: {op} also authorizes {action}: classify it in x-permissions.calls.{op} "
                              "(always, never, or {when: <expression over props>}) — engine 18 § Derivation 4")
        if entry is None:
            continue
        if action not in own:
            entry["dependent"] = True
        if item.get("context"):
            entry["context"] = item["context"]
        out.append(entry)
    stale = set(classes) - set(names)
    if stale:
        raise DeriveError(f"{where}: x-permissions.calls.{op} classifies {sorted(stale)}, which {op} does not "
                          f"authorize (it authorizes {names})")
    return out


def _variables(fmt: str) -> list[str]:
    return re.findall(r"\$\{([^}]+)\}", fmt)


def _binding(ref: Reference, where: str, rtype: str, *, variables: Any = None, resource: str | None = None,
             actions: list[str] | None = None, obj: bool, tags_off: bool = False) -> dict[str, Any]:
    """One resource binding: ``rtype``'s ARN format binding the most of the
    overlay's variables (the others are ``*``), or a ``resource`` expression
    giving the whole ARN (the format is then the fallback when it is unknown)."""
    prefix, _, name = rtype.partition(":")
    try:
        formats = list(ref.resource(prefix, name).get("ARNFormats") or [])
    except ReferenceError as exc:
        raise DeriveError(f"{where}: x-permissions binds {rtype}: {exc}") from None
    if not formats:
        raise DeriveError(f"{where}: {rtype} has no ARN format in the reference")
    out: dict[str, Any] = {"type": rtype, "object": obj}
    if isinstance(variables, str):  # the object's whole ARN as one expression
        resource, variables = variables, None
    if resource is not None:
        _compile(f"{where} {rtype}", resource)
        out.update(format=formats[0], resource=resource)
    else:
        variables = dict(variables or {})
        fmt = max(formats, key=lambda f: (len(set(_variables(f)) & set(variables)), -len(_variables(f)), f))
        unused = set(variables) - set(_variables(fmt))
        if unused:
            raise DeriveError(f"{where}: x-permissions binds {sorted(unused)} for {rtype}, whose ARN formats "
                              f"{formats} do not name them")
        _compile(f"{where} {rtype}", variables)
        out.update(format=fmt, vars={k: variables[k] for k in sorted(variables)})
    if actions is not None:
        out["actions"] = sorted(actions)
    if tags_off:
        out["tags_off"] = True
    return out


def _bindings(ref: Reference, where: str, xp: Mapping[str, Any]) -> list[dict[str, Any]]:
    off = dict(xp.get("resource_tag_off") or {})
    stale = set(off) - set(xp.get("arn") or {})
    if stale or not all(isinstance(v, str) and v for v in off.values()):
        raise DeriveError(f"{where}: x-permissions.resource_tag_off maps resource types of `arn` to a reason "
                          f"({sorted(stale)} are not in `arn`)")
    out = [_binding(ref, where, rtype, variables=variables, obj=True, tags_off=rtype in off)
           for rtype, variables in sorted((xp.get("arn") or {}).items())]
    for rel in xp.get("related") or []:
        if not isinstance(rel, Mapping) or "type" not in rel or ("arn" in rel and "resource" in rel) or \
                not set(rel) <= {"type", "arn", "resource", "actions"}:
            raise DeriveError(f"{where}: x-permissions.related entries are {{type, arn | resource, actions?}}, "
                              f"not {rel!r}")
        out.append(_binding(ref, where, rel["type"], variables=rel.get("arn"), resource=rel.get("resource"),
                            actions=rel.get("actions"), obj=False))
    return out


def _bind(ref: Reference, where: str, entry: dict[str, Any], bindings: list[dict[str, Any]], call_id: str) -> None:
    """``entry["bind"]``: ``[[binding index, resource_tag evaluated], …]`` for
    the action's resource types the overlay binds; nothing for an action on
    no resource type (``any``) or with its own ``resource``."""
    facts = ref.facts(entry["action"])
    if "resource" in entry or not facts["resources"]:
        return
    bound = []
    for i, b in enumerate(bindings):
        if b["type"] in facts["resources"] and ("actions" not in b or entry["action"] in b["actions"]):
            tag = bool(facts["resources"][b["type"]]["resource_tag"]) and b["object"] and not b.get("tags_off")
            bound.append([i, tag])
    if not bound:
        raise DeriveError(
            f"{where}: {call_id}: {entry['action']} is authorized on {sorted(facts['resources'])}, none bound: add "
            "one to x-permissions.arn (the object) or .related, or give the entry a `resource` (an expression "
            "giving the ARN, or `any`)")
    entry["bind"] = bound


def derive_type(ref: Reference, drv: Any) -> dict[str, Any]:
    """One native type's data (see the module docstring)."""
    doc, where = drv.doc, drv.source
    xp = overlay(doc)
    unknown = set(xp) - OVERLAY_KEYS
    if unknown:
        raise DeriveError(f"{where}: unknown x-permissions keys {sorted(unknown)}")
    parts = parts_of(doc)
    classes = xp.get("calls") or {}
    bindings = _bindings(ref, where, xp)
    calls: dict[str, list[dict[str, Any]]] = {}
    for call_id in sorted(set(_each_call(parts))):
        client, op = call_id.split(":", 1)
        try:
            calls[call_id] = call_actions(ref, client, op, classes.get(op) or {}, where)
        except ReferenceError as exc:
            raise DeriveError(f"{where}: {exc}") from None
    ops = {c.split(":", 1)[1] for c in calls}
    stale = set(classes) - ops
    if stale:
        raise DeriveError(f"{where}: x-permissions.calls names {sorted(stale)}, which the mapping never calls")
    for extra in xp.get("extra") or []:
        on = [c for c in calls if c.split(":", 1)[1] == extra.get("op")]
        if not on or "action" not in extra or not set(extra) <= CLASS_KEYS | {"op", "action"}:
            raise DeriveError(f"{where}: x-permissions.extra {extra!r}: {{op: <an operation of the mapping>, "
                              f"action, {', '.join(sorted(CLASS_KEYS))}}}")
        if not ref.has_action(extra["action"]):
            raise DeriveError(f"{where}: x-permissions.extra names {extra['action']}, not in the snapshot")
        entry = _classified(extra["action"], {k: v for k, v in extra.items() if k in CLASS_KEYS}, where)
        if entry is not None:
            for call_id in on:
                calls[call_id].append({**entry, "extra": True})
    for call_id, entries in calls.items():
        for entry in entries:
            _bind(ref, where, entry, bindings, call_id)
    produced = {e["action"] for entries in calls.values() for e in entries}
    for b in bindings:
        missing = set(b.get("actions") or []) - produced
        if missing:
            raise DeriveError(f"{where}: x-permissions.related {b['type']} names {sorted(missing)}, which no call "
                              "of the mapping needs")
    for part in READ_PARTS:
        for call_id in set(_each_call(parts.get(part) or [])):
            for entry in calls[call_id]:
                bad = set(ref.labels(entry["action"])) & {"write", "tagging", "permission_management"}
                if bad:
                    raise DeriveError(f"{where}: {call_id} ({part}, a read-only phase's) needs {entry['action']}, "
                                      f"labelled {sorted(bad)} (engine 18 § Operations and phases)")
    return {"service": doc["service"], "parts": parts, "calls": calls, "bindings": bindings,
            "dismissed": dict(xp.get("dismissed") or {}), "beyond_cfn": dict(xp.get("beyond_cfn") or {})}


def derive_shell(ref: Reference) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for part, items in SHELL.items():
        entries: list[dict[str, Any]] = []
        for client, op, classes in items:
            entries += [{**e, "call": f"{client}:{op}"} for e in call_actions(ref, client, op, classes,
                                                                             f"SHELL[{part}]")]
        out[part] = entries
    return out


def _actions_in(node: Any) -> Iterable[str]:
    if isinstance(node, dict):
        if isinstance(node.get("action"), str):
            yield node["action"]
        for value in node.values():
            yield from _actions_in(value)
    elif isinstance(node, list):
        for item in node:
            yield from _actions_in(item)


def _facts(ref: Reference, action: str) -> dict[str, Any]:
    facts = ref.facts(action)
    out: dict[str, Any] = {"labels": facts["labels"]}
    if facts["request_tag"]:
        out["request_tag"] = True
    if facts["tag_keys"]:
        out["tag_keys"] = True
    if action.split(":", 1)[0] in GLOBAL_SERVICES:
        out["global"] = True
    return out


def cfn_handlers(schema: Mapping[str, Any]) -> dict[str, list[str]]:
    return {name: list(dict.fromkeys(h.get("permissions") or []))
            for name, h in sorted((schema.get("handlers") or {}).items()) if h.get("permissions")}


def derive(ref: Reference | None = None) -> dict[str, Any]:
    """The whole ``derived.json`` document."""
    from ..registry.build import upstream_schemas

    ref = ref or load_reference()
    schemas = upstream_schemas()
    types = {name: derive_type(ref, drv) for name, drv in _mappings().items()}
    for name, data in types.items():
        data["cfn"] = cfn_handlers(schemas.get(name) or {})
    shell = derive_shell(ref)
    actions = sorted(set(_actions_in({k: {kk: vv for kk, vv in v.items() if kk != "cfn"} for k, v in types.items()}))
                     | set(_actions_in(shell)))
    labels = {a: ",".join(ref.labels(a)) for p in sorted(ref.docs) for a in sorted(ref.actions_of(p))}
    sources = json.loads(SOURCES.read_text("utf-8"))["files"]
    return {
        "version": VERSION,
        "service_reference": {p: m["sha256"] for p, m in sorted(sources.items())},
        "mappings": {name: hashlib.sha256(json.dumps(drv.doc, sort_keys=True, separators=(",", ":"),
                                                     ensure_ascii=False, default=str).encode()).hexdigest()
                     for name, drv in _mappings().items()},
        "actions": {a: _facts(ref, a) for a in actions},
        "labels": labels,
        "shell": shell,
        "types": types,
    }


# --------------------------------------------------------------------------- CloudFormation cross-check


def used_actions(data: Mapping[str, Any]) -> set[str]:
    return {e["action"] for entries in data["calls"].values() for e in entries}


def crosscheck(derived: Mapping[str, Any]) -> dict[str, Any]:
    """Per native type: the actions the CloudFormation handlers list that the
    derivation does not produce (``cfn_only``) and the reverse
    (``derived_only``), each with the overlay's reason (``dismissed`` /
    ``beyond_cfn``) or ``null`` when unexplained (engine 18 § Derivation 7);
    ``stale``: reasons for what is no longer a difference."""
    out: dict[str, Any] = {}
    for name, data in derived["types"].items():
        cfn = {p for perms in data["cfn"].values() for p in perms}
        ours = used_actions(data)
        out[name] = {
            "cfn_only": {a: data["dismissed"].get(a) for a in sorted(cfn - ours)},
            "derived_only": {a: data["beyond_cfn"].get(a) for a in sorted(ours - cfn)},
            "stale": sorted((set(data["dismissed"]) - (cfn - ours)) | (set(data["beyond_cfn"]) - (ours - cfn))),
        }
    return out


def unexplained(report: Mapping[str, Any]) -> list[str]:
    problems = []
    for name, item in report.items():
        problems += [f"{name}: CloudFormation lists {a}, the derivation does not produce it and "
                     "x-permissions.dismissed does not say why" for a, why in item["cfn_only"].items() if not why]
        problems += [f"{name}: the derivation produces {a}, absent from the CloudFormation handlers, and "
                     "x-permissions.beyond_cfn does not say why" for a, why in item["derived_only"].items() if not why]
        problems += [f"{name}: x-permissions explains {a}, which is no longer a difference" for a in item["stale"]]
    return problems


# --------------------------------------------------------------------------- files


def _dump(value: Any) -> str:
    return json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def write() -> tuple[dict[str, Any], dict[str, Any]]:
    data = derive()
    report = crosscheck(data)
    DERIVED.write_text(_dump(data), "utf-8")
    CROSSCHECK.write_text(_dump(report), "utf-8")
    return data, report


def check() -> list[str]:
    """Why the checked-in files are not what a derivation gives now (empty: current)."""
    data = derive()
    problems = []
    if not DERIVED.is_file() or json.loads(DERIVED.read_text("utf-8")) != data:
        problems.append(f"{DERIVED.relative_to(REPO)} is not current: run "
                        "`uv run python -m buldoz_aws.permissions.derive --write` and review the diff")
    report = crosscheck(data)
    if not CROSSCHECK.is_file() or json.loads(CROSSCHECK.read_text("utf-8")) != report:
        problems.append(f"{CROSSCHECK.relative_to(REPO)} is not current (same command)")
    return problems + unexplained(report)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m buldoz_aws.permissions.derive",
                                     description=__doc__.split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="write derived.json and the cross-check report")
    mode.add_argument("--check", action="store_true", help="exit 1 when they are not current")
    args = parser.parse_args(argv)
    try:
        if args.write:
            data, report = write()
            for problem in unexplained(report):
                print(problem, file=sys.stderr)
            print(f"{len(data['types'])} types, {len(data['actions'])} actions")
            return 0
        problems = check()
    except DeriveError as exc:
        print(exc, file=sys.stderr)
        return 1
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
