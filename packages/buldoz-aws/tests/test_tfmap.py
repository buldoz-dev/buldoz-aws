"""The Terraform map (engine 11 § Terraform map, tf-convert build step C5):
the per-type files under registry/aws/terraform, their generated parts as
the generator draws them, the compiled tfmap.json in the bundle (outside the
root), and the entries bdz convert and bdz import terraform rely on."""

from __future__ import annotations

import csv
import json

import pytest

from buldoz_aws.provider import BUNDLE
from buldoz_aws.registry import REPORT, tfmap
from buldoz_core.registry import Bundle

# The acceptance stack's types (an organization member account and its access roles).
IAM_STACK = ["aws_iam_account_alias", "aws_iam_group", "aws_iam_group_policy_attachment", "aws_iam_policy",
             "aws_iam_role", "aws_iam_role_policy", "aws_iam_role_policy_attachment", "aws_organizations_account"]


@pytest.fixture(scope="module")
def compiled() -> dict:
    bundle = Bundle.open(BUNDLE)
    doc = bundle.tfmap()
    assert doc is not None, "the aws bundle carries no tfmap.json"
    return {"types": doc.types, "data_sources": doc.data_sources, "unusable": doc.unusable,
            "provider": doc.provider, "bundle": bundle}


def test_generated_parts_are_current():
    """Every file's generated part is what the generator gives (rerun
    `python -m buldoz_aws.registry.tfmap` after an input or generator change)."""
    assert tfmap.check() == []


def test_every_file_is_in_the_bundle(compiled):
    files = {p.stem for p in tfmap.files()}
    data = {p.stem for p in (tfmap.TERRAFORM / "data").glob("*.yaml")}
    assert compiled["provider"] == "hashicorp/aws"
    assert set(compiled["types"]) == files
    assert set(compiled["data_sources"]) == data
    assert compiled["unusable"] == {}
    assert set(IAM_STACK) <= files


def test_the_report_records_the_map(compiled):
    report = json.loads(REPORT.read_text("utf-8"))["tfmap"]
    manifest = compiled["bundle"].manifest
    assert report["hash"] == manifest["files"]["tfmap.json"]
    assert report["skipped"] == []


def test_targets_follow_the_ranking(compiled):
    """A `same` row targets its CloudFormation type, a `property` row folds
    into a parent whose entry targets it, a `none` row stays plain (or a
    mechanism)."""
    with tfmap.RANKING.open(newline="", encoding="utf-8") as fh:
        rows = {r["tf_type"]: r for r in csv.DictReader(fh)}
    for tf_type, entry in compiled["types"].items():
        row, target = rows[tf_type], entry["target"]
        if row["relation"] == "same":
            assert target == {"type": f"aws:{row['cfn_type']}"} or target.get("type") == f"aws:{row['cfn_type']}"
        elif row["relation"] == "property":
            parent = compiled["types"][target["parent"]]["target"]["type"]
            assert parent == f"aws:{row['cfn_type']}", tf_type
            assert target["property"] == [row["note"]], tf_type
        else:
            assert "plain" in target or "mechanism" in target, tf_type


def test_import_rules(compiled):
    """The import-ID formats bdz import terraform parses (tf-convert § The
    tfmap artifact, import), and the identifiers they give."""
    types = compiled["types"]
    assert types["aws_iam_role"]["import"] == {"id": "$name", "identifier": {"RoleName": "$name"}}
    assert types["aws_iam_policy"]["import"] == {"id": "$arn", "identifier": {"PolicyArn": "$arn"}}
    assert types["aws_iam_group"]["import"] == {"id": "$name", "identifier": {"GroupName": "$name"}}
    assert types["aws_iam_role_policy"]["import"] == {
        "id": "$role:$name", "identifier": {"PolicyName": "$name", "RoleName": "$role"}}
    assert types["aws_organizations_account"]["import"] == {"id": "$id", "identifier": {"AccountId": "$id"}}
    # folded: the parent's identifier, from the attachment's own attributes
    assert types["aws_iam_role_policy_attachment"]["import"] == {
        "id": "$role/$policy_arn", "identifier": {"RoleName": "$role"}}
    assert types["aws_iam_group_policy_attachment"]["import"] == {
        "id": "$group/$policy_arn", "identifier": {"GroupName": "$group"}}
    assert "import" not in types["aws_iam_account_alias"]  # plain: the plain path's own identity


def test_folds_are_exclusive_lists(compiled):
    for tf_type, parent in (("aws_iam_role_policy_attachment", "aws_iam_role"),
                            ("aws_iam_group_policy_attachment", "aws_iam_group")):
        target = compiled["types"][tf_type]["target"]
        assert target["parent"] == parent
        assert target["property"] == ["ManagedPolicyArns"]
        assert target["item"] == "$policy_arn"
        assert target["exclusive"] is True
        assert target["method"] == "add_managed_policy_arn"


def test_policy_strings_are_objects(compiled):
    types = compiled["types"]
    assert types["aws_iam_role"]["attrs"]["assume_role_policy"] == {
        "codec": "json_string", "path": ["AssumeRolePolicyDocument"]}
    assert types["aws_iam_role"]["attrs"]["inline_policy.policy"]["codec"] == "json_string"
    assert types["aws_iam_policy"]["attrs"]["policy"]["codec"] == "json_string"
    assert types["aws_iam_role_policy"]["attrs"]["policy"]["codec"] == "json_string"


def test_names_and_tags(compiled):
    types = compiled["types"]
    for tf_type in ("aws_iam_role", "aws_iam_policy"):
        assert types[tf_type]["attrs"]["name_prefix"] == {"autoname_prefix": True}
        assert types[tf_type]["attrs"]["tags"] == {"tags": True}
        assert "tags_all" in types[tf_type]["ignore"]
    assert "name_prefix" not in types["aws_iam_role_policy"]["attrs"]  # PolicyName is not autonamed


def test_data_sources(compiled):
    data = compiled["data_sources"]
    assert data["aws_iam_policy_document"]["target"] == {"mechanism": "policy_document"}
    assert data["aws_caller_identity"]["target"] == {"backend": {"account_id": "account", "id": "account"}}


def test_renames_generate_classic_aliases(compiled):
    """Rule 10: a top-level rename is an alias of the property (the one map
    edit that moves the root)."""
    entry = compiled["bundle"].entry("aws:AWS::IAM::RolePolicy")
    assert entry["properties"]["/PolicyName"]["classic_aliases"] == ["name"]
    assert entry["properties"]["/RoleName"]["classic_aliases"] == ["role"]


# --------------------------------------------------------------------------- the generator


def _entry(**props) -> dict:
    return {
        "type": "aws:X::Y::Z",
        "schema": {"type": "object", "properties": props,
                   "definitions": {}},
        "names": {f"/{k}": tfmap_snake(k) for k in props},
        "properties": {"/ThingName": {"autoname": {"max_len": 10}}},
        "ownership": {"tag_property": ["Tags"]},
    }


def tfmap_snake(name: str) -> str:
    from buldoz_registry.paths import snake_case

    return snake_case(name)


def test_draft_matches_names_codecs_units_and_blocks():
    entry = _entry(
        ThingName={"type": "string"}, Policy={"type": "object"}, TimeoutMinutes={"type": "integer"},
        Port={"type": "string"}, Tags={"type": "array"}, Arn={"type": "string"},
        Rules={"type": "array", "items": {"type": "object", "properties": {"RuleName": {"type": "string"}}}})
    entry["names"]["/Rules/*/RuleName"] = "rule_name"
    block = {
        "attributes": [
            {"name": "thing_name", "type": "string", "optional": True, "computed": True},
            {"name": "thing_name_prefix", "type": "string", "optional": True},
            {"name": "policy", "type": "string", "required": True},
            {"name": "timeout_seconds", "type": "number", "optional": True},
            {"name": "port", "type": "number", "optional": True},
            {"name": "tags", "type": ["map", "string"], "optional": True},
            {"name": "tags_all", "type": ["map", "string"], "computed": True},
            {"name": "arn", "type": "string", "computed": True},
            {"name": "id", "type": "string", "optional": True, "computed": True},
            {"name": "region", "type": "string", "optional": True, "computed": True},
            {"name": "mystery", "type": "string", "optional": True},
        ],
        "block_types": [{"type_name": "rules", "nesting": 3,
                         "block": {"attributes": [{"name": "rule_name", "type": "string", "optional": True}]}}],
    }
    out: dict = {"attrs": {}, "ignore": [], "drop": {}, "refs": {}}
    tfmap._attributes(block, tfmap._Native(entry, ()), "", (), out, top=True)
    assert out["attrs"] == {
        "thing_name": {"path": ["ThingName"]},
        "thing_name_prefix": {"autoname_prefix": True},
        "policy": {"path": ["Policy"], "codec": "json_string"},
        "timeout_seconds": {"path": ["TimeoutMinutes"], "unit": {"tf": "s", "native": "min"}},
        "port": {"path": ["Port"], "codec": "number_string"},
        "tags": {"tags": True},
        "rules.rule_name": {"path": ["Rules", "*", "RuleName"]},
    }
    assert sorted(out["ignore"]) == ["arn", "id", "tags_all"]
    assert out["drop"] == {"region": tfmap._REGION_REASON}
    assert out["refs"] == {"arn": ["Arn"], "thing_name": ["ThingName"]}  # mystery: left unmapped, never guessed
