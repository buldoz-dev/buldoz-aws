"""Front-end methods of compound properties (engine 12 § A9) on the AWS bundle:
the entries carry ``methods`` with the curated names (registry/aws/curated, the
naming overlay; docs/plan/m2-aws.md § Method names), and a program configuring
an S3 bucket through them synthesizes the IR of the constructor form. Offline:
``buldoz.testing.synth``, no engine, no AWS."""

from __future__ import annotations

import textwrap
from typing import Any

import pytest

from buldoz_aws.provider import BUNDLE
from buldoz_aws.types import DRIVERS
from buldoz_core.registry import Bundle
from buldoz_registry.methods import method_kind

CONFIG = {"aws:region": "eu-west-3", "aws:account": "123456789012"}
BUCKET = "aws:AWS::S3::Bucket"


def _methods(type_name: str) -> dict[str, str]:
    """Method name → pointer of a type's entry."""
    entry = Bundle.open(BUNDLE).entry(type_name)
    return {f"{method_kind(entry, k)}_{stem}": k for k, stem in (entry.get("methods") or {}).items()}


def test_s3_bucket_methods_carry_the_curated_names():
    assert _methods(BUCKET) == {
        "set_versioning": "/VersioningConfiguration",
        "set_encryption": "/BucketEncryption",
        "add_encryption_rule": "/BucketEncryption/ServerSideEncryptionConfiguration",
        "set_public_access_block": "/PublicAccessBlockConfiguration",
        "set_ownership_controls": "/OwnershipControls",
        "add_ownership_rule": "/OwnershipControls/Rules",
        "set_lifecycle": "/LifecycleConfiguration",
        "add_lifecycle_rule": "/LifecycleConfiguration/Rules",
        "set_cors": "/CorsConfiguration",
        "add_cors_rule": "/CorsConfiguration/CorsRules",
    }


def test_native_and_generic_names():
    """A sample of the naming overlay beyond S3; a tag list gets no method,
    the ownership tag property (spec) or any other `Tags` of `{Key, Value}`
    (build.py: a type whose tagging is not confirmed, a sub-resource's tags)."""
    assert _methods("aws:AWS::Lambda::Function")["add_vpc_subnet_id"] == "/VpcConfig/SubnetIds"
    assert _methods("aws:AWS::CodeBuild::Project")["add_environment_variable"] == "/Environment/EnvironmentVariables"
    assert _methods("aws:AWS::Budgets::Budget")["add_notification"] == "/NotificationsWithSubscribers"
    cloudfront = _methods("aws:AWS::CloudFront::Distribution")
    assert {"add_alias", "add_origin", "add_cache_behavior"} <= set(cloudfront)
    assert _methods("aws:AWS::Route53::HostedZone")["add_vpc"] == "/VPCs"
    bundle = Bundle.open(BUNDLE)
    for type_name in bundle.types():
        assert "/Tags" not in (bundle.entry(type_name).get("methods") or {}), type_name
    assert "/StreamSpecification/Tags" not in bundle.entry("aws:AWS::DynamoDB::Table")["methods"]
    assert all(m.startswith(("set_", "add_")) for t in DRIVERS for m in _methods(t))


def _synth(tmp_path, name: str, body: str) -> dict[str, Any]:
    from buldoz.testing import synth

    path = tmp_path / name / "main.py"
    path.parent.mkdir()
    path.write_text("from buldoz.providers import aws\n" + textwrap.dedent(body))
    return synth(path, config=CONFIG, registries={"aws": str(BUNDLE)})


def _without_origins(value: Any, top: bool = True) -> Any:
    """The IR without its source positions and its `program` block (the two
    programs differ in lines and source hash)."""
    if isinstance(value, dict) and top:
        value = {k: v for k, v in value.items() if k != "program"}
    if isinstance(value, dict):
        return {k: _without_origins(v, False) for k, v in value.items() if k not in ("origin", "origins")}
    if isinstance(value, list):
        return [_without_origins(v, False) for v in value]
    return value


def test_methods_give_the_ir_of_the_constructor_form(tmp_path):
    constructor = _synth(tmp_path, "constructor", """
        aws.s3.Bucket(
            "data", bucket_name="data-1",
            versioning_configuration={"status": "Enabled"},
            lifecycle_configuration={"rules": [
                {"id": "logs", "status": "Enabled", "prefix": "logs/", "expiration_in_days": 30,
                 "transitions": [{"storage_class": "STANDARD_IA", "transition_in_days": 30}]},
                {"id": "uploads", "status": "Enabled",
                 "abort_incomplete_multipart_upload": {"days_after_initiation": 2}},
            ]},
            cors_configuration={"cors_rules": [{"allowed_methods": ["GET"], "allowed_origins": ["*"]}]},
        )
    """)
    methods = _synth(tmp_path, "methods", """
        def expire_logs(bucket, days):  # anywhere in the program, e.g. a helper given the bucket
            return bucket.add_lifecycle_rule(id="logs", status="Enabled", prefix="logs/", expiration_in_days=days,
                                             transitions=[{"storage_class": "STANDARD_IA",
                                                           "transition_in_days": 30}])

        b = aws.s3.Bucket("data", bucket_name="data-1")
        b.set_versioning(status="Enabled")
        rule = expire_logs(b, 30)
        b.add_lifecycle_rule({"id": "uploads", "status": "Enabled",
                              "abort_incomplete_multipart_upload": {"days_after_initiation": 2}})
        b.add_cors_rule(allowed_methods=["GET"], allowed_origins=["*"])
    """)
    want, got = _without_origins(constructor), _without_origins(methods)
    assert got == want
    node = next(r for r in got["resources"] if r["address"] == "data")
    assert node["properties"]["VersioningConfiguration"] == {"Status": "Enabled"}
    assert [r["Id"] for r in node["properties"]["LifecycleConfiguration"]["Rules"]] == ["logs", "uploads"]


def test_a_method_value_is_checked_like_the_constructors(tmp_path):
    from buldoz import BuldozError

    with pytest.raises(BuldozError) as err:  # Id is required in the native subset (S3 would name it at random)
        _synth(tmp_path, "missing", """
            b = aws.s3.Bucket("data", bucket_name="data-1")
            b.add_lifecycle_rule(status="Enabled", expiration_in_days=30)
        """)
    assert err.value.code == "fe.missing_required"
    with pytest.raises(BuldozError) as err:  # set_ is callable once, and not beside the constructor argument
        _synth(tmp_path, "twice", """
            b = aws.s3.Bucket("data", bucket_name="data-1", versioning_configuration={"status": "Enabled"})
            b.set_versioning(status="Suspended")
        """)
    assert err.value.code == "fe.already_set"

