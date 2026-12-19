"""scripts/input_diff.py (docs/plan/aws-coverage.md § Tracking AWS), offline.

The fixtures (``fixtures/input_diff``) are recorded: the ``old`` side from the
inputs vendored on 2026-12-14 (archive ``238c1379…``, botocore 1.44.23), the
``new`` side from upstream on 2026-12-19 (archive ``f7fb3de5…``, botocore
1.45.5), trimmed to a few types and to the botocore shapes the listed calls
reach. Real changes they hold: ``AWS::IAM::Role`` gained
``MaxSigninSessionDuration``, ``AWS::CloudWatch::AnomalyDetector`` became
provisionable, ``AWS::IAM::WorkloadIdentityProvider`` appeared, EC2's
``CreateSecurityGroup`` gained ``MaxRules``, CodeBuild's ``ComputeType`` new
values, ``AWS::Cognito::Terms`` moved in text only. Synthetic, made here: the
removal of ``AWS::RoboMaker::Fleet`` (only in ``old``), the service reference
edits (``_edit_reference``), hashicorp/aws 6.76.0 and the eu-north-1 type list.

Regenerate the expected report after a deliberate change of the format:
``BULDOZ_UPDATE_GOLDEN=1 uv run pytest packages/buldoz-aws/tests/test_input_diff.py``.
"""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import os
import shutil
import sys
import zipfile
from pathlib import Path

import pytest

from buldoz_aws.registry import REPO, inputs

FIXTURES = Path(__file__).parent / "fixtures" / "input_diff"
EXPECTED = FIXTURES / "expected.md"


def _script():
    name = "input_diff"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / "input_diff.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve their module by name
    spec.loader.exec_module(module)
    return module


def _zip(schemas: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, data in sorted(schemas.items()):
            z.writestr(zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0)), data)
    return buffer.getvalue()


def _edit_reference(doc: dict) -> dict:
    """Synthetic service reference changes: a new action, a new condition key on
    a used action, one more action authorized by an operation the provider calls."""
    doc = json.loads(json.dumps(doc))
    doc["Actions"].append({"Name": "ExampleNewAction", "Resources": [{"Name": "queue"}]})
    for action in doc["Actions"]:
        if action["Name"] == "CreateQueue":
            action["ActionConditionKeys"] = [*action["ActionConditionKeys"], "sqs:QueueType"]
    for op in doc["Operations"]:
        if op["Name"] == "GetQueueAttributes":
            op["AuthorizedActions"].append({"Name": "Decrypt", "Service": "kms"})
    return doc


def make_stage(side: str, dest: Path) -> Path:
    """A stage (input_diff.load_stage's layout) from the recorded side ``side``."""
    src = FIXTURES / side
    versions = json.loads((src / "versions.json").read_text())
    (dest / "cfn").mkdir(parents=True)
    archive = _zip({p.name: p.read_bytes() for p in sorted((src / "cfn" / "eu-west-1").glob("*.json"))})
    (dest / "cfn" / "eu-west-1.zip").write_bytes(archive)
    cfn = {"eu-west-1": {"url": "https://schema.cloudformation.eu-west-1.amazonaws.com/CloudformationSchema.zip",
                         "sha256": hashlib.sha256(archive).hexdigest(), "size": len(archive),
                         "last_modified": versions["cfn_last_modified"], "etag": None,
                         "schemas": len(list((src / "cfn" / "eu-west-1").glob("*.json")))}}
    north = src / "eu-north-1.json"
    if north.is_file():
        names = json.loads(north.read_text())
        data = _zip({f"{n}.json": json.dumps({"typeName": n}).encode() for n in names})
        (dest / "cfn" / "eu-north-1.zip").write_bytes(data)
        cfn["eu-north-1"] = {"url": "https://schema.cloudformation.eu-north-1.amazonaws.com/CloudformationSchema.zip",
                             "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "schemas": len(names)}
    files = {}
    (dest / "service-reference").mkdir()
    for path in sorted((src / "service-reference").glob("*.json")):
        doc = json.loads(path.read_text())
        if side == "new":
            doc = _edit_reference(doc)
        data = json.dumps(doc, sort_keys=True).encode()
        (dest / "service-reference" / path.name).write_bytes(data)
        files[path.stem] = {"url": f"https://servicereference.us-east-1.amazonaws.com/v1/{path.stem}/{path.name}",
                            "modified": 1, "sha256": hashlib.sha256(data).hexdigest()}
    shutil.copytree(src / "botocore", dest / "botocore")
    manifest = {"retrieved": "2026-12-19", "cfn": cfn,
                "service_reference": {"index": "https://servicereference.us-east-1.amazonaws.com/", "files": files},
                "botocore": {"version": versions["botocore"],
                             "services": sorted(p.name for p in (src / "botocore").iterdir())},
                "tfaws": {"version": versions["tfaws"]}}
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True))
    return dest


def context():
    data = json.loads((FIXTURES / "context.json").read_text())
    return _script().Context.from_json(data, pinned=data["pinned"])


@pytest.fixture(scope="module")
def sides(tmp_path_factory):
    d = _script()
    root = tmp_path_factory.mktemp("stages")
    return d.load_stage(make_stage("old", root / "old")), d.load_stage(make_stage("new", root / "new"))


@pytest.fixture(scope="module")
def result(sides):
    old, new = sides
    return _script().diff(old, new, context())


# --------------------------------------------------------------------------- the report


def test_report_is_the_recorded_one(result):
    text = _script().render(result)
    if os.environ.get("BULDOZ_UPDATE_GOLDEN"):
        EXPECTED.write_text(text, "utf-8")
    assert text == EXPECTED.read_text("utf-8")


def test_deterministic_and_nothing_moves_against_itself(sides, result):
    d = _script()
    old, new = sides
    assert json.dumps(d.diff(old, new, context()), sort_keys=True) == json.dumps(result, sort_keys=True)
    assert d.changed(result)
    same = d.diff(new, new, context())
    assert not d.changed(same)
    # a landed api_ahead marker is reported until removed, whatever moved
    assert same["native"] == {"AWS::IAM::Role": {"api_ahead_landed": ["MaxSigninSessionDuration"]}}
    assert same["generic"]["changed"] == {} and same["botocore"] == {}
    assert same["service_reference"] == {}


def test_inputs_summary(result):
    inputs_ = result["inputs"]
    assert inputs_["cloudformation"]["moved"] and inputs_["cloudformation"]["schemas"] == [6, 6]
    assert inputs_["botocore"] == {"vendored": "1.44.23", "upstream": "1.45.5", "moved": True}
    assert inputs_["tfaws"]["moved"] and inputs_["service_reference"]["moved"] == ["sqs"]


# --------------------------------------------------------------------------- native types


def test_native_schema_moved_this_week_and_api_ahead_landed(result):
    role = result["native"]["AWS::IAM::Role"]
    assert role["week"]["properties"] == {"+": ["MaxSigninSessionDuration"]}
    # the pinned per-file schema is the archive's of last week: a re-pin brings the same
    assert role["repin"] == role["week"]
    assert role["api_ahead_landed"] == ["MaxSigninSessionDuration"]


def test_api_members_by_shape_and_candidates(result):
    api = result["native"]["AWS::EC2::SecurityGroup"]["api"]
    added = api["added"]
    # sent and absent from the CloudFormation schema: an "API before CloudFormation" candidate
    assert added["CreateSecurityGroupRequest.MaxRules"] == {
        "type": "integer", "calls": ["ec2:CreateSecurityGroup"], "sent": True, "ahead": True}
    assert added["SecurityGroup.MaxRules"]["sent"] is False and added["SecurityGroup.MaxRules"]["ahead"] is False
    # a new structure is one change, its members are not listed
    assert "SecurityGroup.MaxRulesUpdate" in added
    assert not any(k.startswith("SecurityGroupMaxRulesUpdate") or k.startswith("MaxRulesUpdate.") for k in added)
    enums = result["native"]["AWS::CodeBuild::Project"]["api"]["enums"]
    assert "BUILD_MICROVM_BASE_1GB" in enums["ComputeType"]["+"]
    assert enums["ComputeType"]["calls"] == ["codebuild:CreateProject"]


def test_standing_difference_is_not_news(sides):
    # a pinned per-file schema that differed from the archive before this refresh is
    # listed apart, never as a change of the week
    d = _script()
    old, new = sides
    ctx = context()
    pinned = json.loads(json.dumps(ctx.pinned["AWS::EC2::SecurityGroup"]))
    pinned["properties"]["Legacy"] = {"type": "string"}
    ctx.pinned["AWS::EC2::SecurityGroup"] = pinned
    result = d.diff(old, new, ctx)
    assert result["native_standing"] == {"AWS::EC2::SecurityGroup": {"properties": {"-": ["Legacy"]}}}
    assert "week" not in result["native"]["AWS::EC2::SecurityGroup"]
    assert "older differences, not new this week" in d.render(result)


def test_operation_gone_from_botocore(sides):
    d = _script()
    old, new = sides
    new = d.Snapshot(**{**new.__dict__, "botocore": json.loads(json.dumps(new.botocore))})
    del new.botocore["ec2"]["service-2"]["operations"]["CreateSecurityGroup"]
    api = d.diff(old, new, context())["native"]["AWS::EC2::SecurityGroup"]["api"]
    assert api["operations_gone"] == ["ec2:CreateSecurityGroup"]
    assert "**`ec2:CreateSecurityGroup` gone from botocore**" in d.render(d.diff(old, new, context()))


# --------------------------------------------------------------------------- generic types, regions, IAM


def test_generic_types(result):
    generic = result["generic"]
    assert generic["added"] == [["AWS::IAM::WorkloadIdentityProvider", True]]
    assert generic["removed"] == ["AWS::RoboMaker::Fleet"]
    assert generic["text_only"] == 1  # AWS::Cognito::Terms
    detector = generic["changed"]["AWS::CloudWatch::AnomalyDetector"]
    assert detector["provisionable"] == [False, True]
    assert detector["handlers"] == {"+": ["create", "delete", "list", "read", "update"]}
    assert detector["lists"]["primary identifier"] == {"+": ["AnomalyDetectorId"], "-": ["Id"]}


def test_test_region(result):
    north = result["regions"]["eu-north-1"]
    assert north["missing"] == ["AWS::IAM::WorkloadIdentityProvider"]
    assert north["native_missing"] == [] and north["extra"] == []


def test_service_reference(result):
    sqs = result["service_reference"]["sqs"]
    assert sqs["actions"] == {"+": ["ExampleNewAction"]}
    assert sqs["authorized"] == {"sqs:GetQueueAttributes": {"+": ["kms:Decrypt"]}}
    assert sqs["used_actions"] == {"CreateQueue": {"condition_keys": {"+": ["sqs:QueueType"]}}}


# --------------------------------------------------------------------------- pieces


def test_flatten_follows_refs_once_and_collapses_new_subtrees():
    d = _script()
    schema = {"properties": {"Node": {"$ref": "#/definitions/Node"}, "Tags": {"type": "array", "items": {
        "type": "object", "properties": {"Key": {"type": "string"}}}}},
              "definitions": {"Node": {"type": "object", "properties": {
                  "Child": {"$ref": "#/definitions/Node"}, "Mode": {"type": "string", "enum": ["B", "A"]}}}}}
    flat = d.flatten_schema(schema)
    assert flat["Node.Mode"] == {"type": "string", "enum": ["A", "B"]}
    assert "Node.Child" in flat and "Node.Child.Mode" not in flat  # a recursive $ref is followed once
    assert flat["Tags[].Key"] == {"type": "string"}
    assert d._topmost(["A", "A.B", "A[].C", "AB", "C.D"]) == ["A", "AB", "C.D"]  # noqa: SLF001


def test_render_within_a_size(result):
    d = _script()
    full = d.render(result)
    cut = d.render_within(result, len(full) - 200, artifact="input-refresh-report")
    assert len(cut) <= len(full) - 200
    assert "input-refresh-report" in cut
    assert d.render_within(result, None) == full


def test_repo_context_reads_the_mappings():
    ctx = _script().repo_context()
    assert "sqs:CreateQueue" in ctx.native["AWS::SQS::Queue"]
    assert "cloudcontrol:GetResource" in ctx.shell
    assert {"sqs", "ec2", "iam", "cloudcontrol"} <= set(ctx.services)
    assert "sqs:CreateQueue" in ctx.used_actions


# --------------------------------------------------------------------------- fetching


def _wheel(service: str, model: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        z.writestr(f"botocore/data/{service}/2016-11-15/service-2.json.gz", gzip.compress(json.dumps(model).encode()))
        z.writestr(f"botocore/data/{service}/2016-11-15/paginators-1.json", json.dumps({"pagination": {}}))
        z.writestr(f"botocore/data/{service}/2010-01-01/service-2.json.gz", gzip.compress(b"{}"))  # older API
    return buffer.getvalue()


def test_fetch_writes_a_stage_load_stage_reads(tmp_path):
    d = _script()
    archive = _zip({"aws-x-y.json": json.dumps({"typeName": "AWS::X::Y", "properties": {}}).encode()})
    model = {"operations": {"Op": {"name": "Op"}}, "shapes": {}}
    wheel = _wheel("ec2", model)
    reference = json.dumps({"Name": "ec2", "Actions": [], "Operations": []}).encode()
    answers = {
        d.ARCHIVE_URL.format(region="eu-west-1"): (archive, {"Last-Modified": "Sat", "ETag": '"e"'}),
        d.ARCHIVE_URL.format(region="eu-north-1"): (archive, {}),
        d.SERVICE_REFERENCE_INDEX: (json.dumps([{"service": "ec2", "url": "https://sr/ec2.json", "modified": 7}]).encode(),
                                    {}),
        "https://sr/ec2.json": (reference, {}),
        d.PYPI: (json.dumps({"info": {"version": "9.9.9"}, "urls": [
            {"packagetype": "sdist", "url": "https://p/sdist", "digests": {"sha256": "x"}, "filename": "s"},
            {"packagetype": "bdist_wheel", "url": "https://p/wheel", "filename": "botocore-9.9.9-py3-none-any.whl",
             "digests": {"sha256": hashlib.sha256(wheel).hexdigest()}}]}).encode(), {}),
        "https://p/wheel": (wheel, {}),
        d.TOFU: (json.dumps({"versions": [{"version": "6.9.0"}, {"version": "6.10.0"}, {"version": "7.0.0-beta1"}]})
                 .encode(), {}),
    }
    d.fetch(tmp_path, ["ec2", "nosuchservice"], ["ec2", "gone"], get=lambda url: answers[url])
    snap = d.load_stage(tmp_path)
    assert list(snap.cfn) == ["AWS::X::Y"] and snap.cfn_meta["etag"] == '"e"'
    assert snap.regions["eu-north-1"]["types"] == ["AWS::X::Y"]
    assert snap.botocore_version == "9.9.9" and snap.botocore["ec2"]["service-2"] == model  # latest API version
    assert snap.botocore["ec2"]["paginators-1"] == {"pagination": {}}
    assert list(snap.service_reference) == ["ec2"]  # "gone" is not in the index: reported as gone
    assert snap.tfaws_version == "6.10.0"  # numeric order, no pre-release

    answers["https://p/wheel"] = (wheel + b"tampered", {})
    with pytest.raises(SystemExit, match="SHA-256"):
        d.fetch(tmp_path / "again", ["ec2"], ["ec2"], get=lambda url: answers[url])


# --------------------------------------------------------------------------- pinning the staged archive


def test_apply_pins_the_staged_archive(tmp_path, monkeypatch):
    d = _script()
    stage = make_stage("new", tmp_path / "stage")
    sources = tmp_path / "SOURCES.json"
    sources.write_text(json.dumps({"files": {"CloudformationSchema.zip": {"url": "u", "sha256": "0" * 64}}}))
    monkeypatch.setattr(inputs, "SOURCES", sources)
    monkeypatch.setattr(inputs, "ARCHIVE", tmp_path / "CloudformationSchema.zip")
    assert d.apply_archive(stage) is True
    entry = json.loads(inputs.SOURCES.read_text())["files"]["CloudformationSchema.zip"]
    staged = (stage / "cfn" / "eu-west-1.zip").read_bytes()
    assert entry["sha256"] == hashlib.sha256(staged).hexdigest() and entry["schemas"] == 6
    assert entry["mirror"] == inputs.mirror_url("eu-west-1", entry["sha256"])
    assert inputs.ARCHIVE.read_bytes() == staged
    assert d.apply_archive(stage) is False  # already pinned
