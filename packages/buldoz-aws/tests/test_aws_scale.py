"""The generated registry at scale (docs/plan/m2-cloudcontrol-generic.md):
every provisionable CloudFormation type has an entry, a Python class, a
stub, and a provider that starts and describes them all without reading
every entry."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from buldoz_aws.provider import BUNDLE
from buldoz_aws.registry import build as aws_build
from buldoz_aws.types import DRIVERS
from buldoz_core.naming import binding
from buldoz_core.registry import Bundle

CONFIG = {"aws:region": "eu-west-1", "aws:account": "123456789012"}


def _report() -> dict:
    return json.loads(aws_build.REPORT.read_text("utf-8"))


def test_build_reproduces_the_report():
    """A clean build over every type passes the registry checks and gives the
    root, counts and skipped reasons checked in (reproducible builds). The
    session's own build when it made one (a fresh checkout, CI: conftest.py),
    else a build in a temporary directory."""
    session_report = os.environ.get("BULDOZ_AWS_SESSION_BUILD_REPORT")
    if session_report:
        assert json.loads(Path(session_report).read_text("utf-8")) == _report()
    else:
        assert aws_build.main(["--check"]) == 0


def test_counts_and_skipped_reasons():
    report = _report()
    counts = report["counts"]
    index = Bundle.open(BUNDLE).index
    assert counts["types"] == len(index) > 1500
    assert counts["native"] == len(DRIVERS) and set(DRIVERS) <= set(index)
    assert counts["cloudcontrol"] == len(index) - len(DRIVERS)
    assert counts["types"] + counts["skipped"] >= report["archive"]["schemas"] - 1  # Budgets: pinned schema
    assert set(counts["skipped_by_reason"]) <= {"no create handler", "no read handler", "nested primaryIdentifier"} | {
        k for k in counts["skipped_by_reason"] if k.startswith("registry.")}
    skipped = report["skipped"]
    assert skipped["aws:AWS::RDS::DBSecurityGroup"] == ["no create handler (non-provisionable)"]
    assert skipped["aws:AWS::AmazonMQ::ConfigurationAssociation"] == ["no read handler"]
    assert not set(skipped) & set(index)


def test_generated_entries_ownership_and_observe():
    bundle = Bundle.open(BUNDLE)
    machine = bundle.entry("aws:AWS::StepFunctions::StateMachine")  # no curated overlay
    assert machine["ownership"]["strategy"] == "tags" and machine["ownership"]["tag_format"] == "list_kv"
    assert machine["observe"]["bulk"] and "by_owner" in machine["observe"]["selectors"]
    assert "list_complete" not in machine["observe"]  # never claimed by the generated layer
    fn = bundle.entry("aws:AWS::Lambda::Function")
    assert fn["ownership"]["tag_property"] == ["Tags"]
    # a list handler that needs a parent: by_ids only
    resource = bundle.entry("aws:AWS::ApiGateway::Resource")
    assert not resource["observe"]["bulk"] and resource["observe"]["selectors"] == ["by_ids"]


def test_every_type_has_a_python_binding_without_collisions():
    seen: dict[tuple[str | None, str], str] = {}
    for type_name in Bundle.open(BUNDLE).index:
        key = binding(type_name)
        assert key not in seen, (type_name, seen.get(key))
        seen[key] = type_name


def _resolve(schema: dict, node: dict) -> dict:
    for _ in range(8):
        ref = node.get("$ref", "")
        if not ref.startswith("#/"):
            break
        target: object = schema
        for part in ref[2:].split("/"):
            target = target.get(part, {}) if isinstance(target, dict) else {}
        node = target if isinstance(target, dict) else {}
    return node


def _dummy(schema: dict, node: dict, depth: int = 0) -> str:
    """Python source of a value for a required property: a literal of the
    node's type when one is obviously valid (enum, unconstrained scalar,
    object of its required members), else an Output (``src.topic_arn``), which
    synth does not check against the schema."""
    node = _resolve(schema, node)
    kind = node.get("type")
    kind = kind[0] if isinstance(kind, list) else kind
    if "enum" in node:
        return repr(node["enum"][0])
    if kind == "string" and not ({"pattern", "minLength", "maxLength", "format"} & set(node)):
        return "'x'"
    if kind in ("integer", "number") and not ({"minimum", "maximum"} & set(node)):
        return "1"
    if kind == "boolean":
        return "True"
    if kind == "object" and depth < 4 and "properties" in node:
        members = node["properties"]
        return "{" + ", ".join(f"{r!r}: {_dummy(schema, members.get(r, {}), depth + 1)}"
                               for r in node.get("required", [])) + "}"
    if kind == "array" and not node.get("minItems"):
        return "[]"
    return "src.topic_arn"


def test_sample_of_generated_types_synthesizes(tmp_path):
    """Every class builds (each entry read once), and a deterministic sample of
    generated types, plus the naming edge cases, synthesizes into IR nodes."""
    from buldoz.testing import synth

    index = sorted(Bundle.open(BUNDLE).index)
    generated = [t for t in index if t not in DRIVERS]
    sample = generated[::60] + ["aws:AWS::Lambda::Function", "aws:AWS::SNS::Topic", "aws:AWS::EC2::EIP"]
    lines = ["from buldoz.providers import aws", "classes = 0", "src = aws.sns.Topic('src')"]
    lines += [f"classes += aws.{s}.{c}.__name__ == {c!r}" for s, c in (binding(t) for t in index)]
    lines.append(f"assert classes == {len(index)}, classes")
    bundle = Bundle.open(BUNDLE)
    for i, type_name in enumerate(sample):
        service, cls = binding(type_name)
        entry = bundle.entry(type_name)
        props = entry["schema"].get("properties", {})
        given = list(entry["schema"].get("required", []))
        # an identifier derived from a property the registry gives no autoname for must
        # be set (buldoz-python's DX pass refuses it at synth otherwise)
        read_only = {str(p[0]) for p in entry.get("read_only") or []}
        autonamed = {str(n) for n, m in (entry.get("properties") or {}).items() if m.get("autoname")}
        for path in (entry.get("identity") or {}).get("primary") or []:
            name = str(path[0])
            if name in props and name not in read_only and name not in given and "/" + name not in autonamed:
                given.append(name)
        args = ", ".join(f"{entry['names'].get('/' + r, r)}={_dummy(entry['schema'], props.get(r, {}))}"
                         for r in given)
        lines.append(f"aws.{service}.{cls}('r{i}', {args})")
    lines.append("aws.lambda_.Function('fn', function_name='f-1', role='arn:aws:iam::123456789012:role/r', "
                 "code={'ZipFile': 'pass'}, tags=[{'Key': 'team', 'Value': 'a'}])")
    lines.append("aws.ec2.EIP('ip', address_='192.0.2.1', domain='vpc')")
    program = tmp_path / "main.py"
    program.write_text("\n".join(lines) + "\n")
    ir = synth(program, config=CONFIG, registries={"aws": BUNDLE})
    nodes = {n["address"]: n for n in ir["resources"]}
    assert [nodes[f"r{i}"]["type"] for i in range(len(sample))] == sample
    assert nodes["fn"]["properties"]["FunctionName"] == "f-1"
    assert nodes["ip"]["properties"] == {"Address": "192.0.2.1", "Domain": "vpc"}


def test_stubs_for_every_type(tmp_path):
    from buldoz.stubs import write_stubs

    written = write_stubs({"aws": str(BUNDLE)}, tmp_path / "typings")
    services = {binding(t)[0] for t in Bundle.open(BUNDLE).index}
    assert {p.stem for p in written} == services | {"__init__"}
    for file in written:
        ast.parse(file.read_text("utf-8"), filename=str(file))
    lam = next(p for p in written if p.stem == "lambda_").read_text("utf-8")
    assert "class Function(" in lam


@pytest.mark.timing
def test_import_budget_with_the_full_bundle():
    """`import buldoz` + the aws provider module + one class: < 60 ms (12 § A1
    budget) with ~1,700 types: only the index is read, one entry per class used."""
    root = json.loads((BUNDLE / "manifest.json").read_text("utf-8"))["root"]
    code = textwrap.dedent(f"""
        import time, sys
        t = time.perf_counter()
        import buldoz, buldoz.output, buldoz.resource, buldoz.options, buldoz.config, buldoz.api
        import buldoz.providers, buldoz.synth.runtime as rt
        rt._state["hello"] = {{"registries": {{"aws": {{"root": {root!r}, "path": {str(BUNDLE)!r}}}}}}}
        from buldoz.providers import aws
        aws.sqs.Queue._resolve()
        print((time.perf_counter() - t) * 1000, "jsonschema" in sys.modules)
    """)
    runs = [subprocess.run([sys.executable, "-P", "-s", "-c", code], capture_output=True, text=True, check=True)
            .stdout.split() for _ in range(5)]
    best = min(float(r[0]) for r in runs)
    assert runs[0][1] == "False"
    assert best < 60, f"import took {best:.1f} ms"


def test_provider_starts_without_reading_every_entry():
    """The provider's registry and Describe read the index only."""
    from buldoz_provider.registry import Registry

    registry = Registry(BUNDLE)
    assert len(registry.types) == len(Bundle.open(BUNDLE).index)
    assert registry.types._specs == {}  # noqa: SLF001
    registry.get("aws:AWS::SNS::Topic")
    assert list(registry.types._specs) == ["aws:AWS::SNS::Topic"]  # noqa: SLF001


def test_provider_start_defers_botocore_and_the_mappings():
    """DX audit A6: importing the provider module no longer imports botocore
    (~0.1-0.3 s) nor parses the native mappings; ``warm_up`` (a background thread
    from ``main``, while the engine connects) or the first call that needs them
    does. The mappings parse with libyaml when present, to the same documents."""
    code = textwrap.dedent("""
        import sys
        import buldoz_aws.provider
        from buldoz_aws import types
        from buldoz_aws.provider import BUNDLE, AwsCloud
        from buldoz_provider.registry import Registry
        cloud = AwsCloud(Registry(BUNDLE))
        print("botocore.session" in sys.modules, "botocore.config" in sys.modules, bool(types._loaded))
        cloud.warm_up()
        print("botocore.session" in sys.modules, bool(types._loaded), cloud.session() is cloud.session())
    """)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.split()
    assert out == ["False", "False", "False", "True", "True", "True"]

    import yaml

    from buldoz_aws import native

    for path in sorted(native.MAPPINGS.rglob("*.yaml")):
        text = path.read_text("utf-8")
        assert yaml.load(text, Loader=native.LOADER) == yaml.safe_load(text), path
