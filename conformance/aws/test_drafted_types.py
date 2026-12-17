"""Types drafted as native mappings from the CloudFormation handlers
(docs/plan/m2-native-mapping.md), on Floci and real AWS: the contract kit with them in the
kit's roles (KMS key: provider-assigned identity; SNS topic: derived identity),
then the engine through conformance/fixtures/aws/drafted.py — create → empty
plan → update → empty plan → destroy, drift reverted, rebuild after losing the
store."""

from __future__ import annotations

import os

import pytest

import adapter
from buldoz_provider.contract_kit import CHECKS, PLAIN_CHECKS, Kit, PlainKit, Sample

from .conftest import (
    ACCOUNT,
    NAME_PREFIX,
    REGION,
    AwsDriver,
    botocore_client,
    eventually,
    finished,
    tfplugin_group,
)
from .test_contract_kit import NO_TYPE_IN_SLICE, _name

PROGRAM = "drafted.py"
ADDRESSES = {"key", "events"}


class DraftedDriver(AwsDriver):
    """The kit's roles played by the drafted types (composite: still the S3 bucket)."""

    def samples(self) -> dict[str, Sample]:
        run = f"{NAME_PREFIX}kit-{self.suffix}"
        return {
            "tagged": Sample("aws:AWS::KMS::Key", lambda s: {"Description": f"{run}-{s}"},
                             update={"Description": f"{run}-updated"},
                             replace={"KeySpec": "HMAC_256", "KeyUsage": "GENERATE_VERIFY_MAC"}),
            "derived": Sample("aws:AWS::SNS::Topic", lambda s: {"TopicName": f"{run}-{s}"}),
            "composite": super().samples()["composite"],
        }


@pytest.mark.parametrize("check", CHECKS, ids=[_name(c) for c in CHECKS])
def test_cf02_extension_mode(check, provider):
    if _name(check) in NO_TYPE_IN_SLICE:
        pytest.skip(NO_TYPE_IN_SLICE[_name(check)])
    check(Kit(provider.channel, DraftedDriver()))


@tfplugin_group("msgpack")
@pytest.mark.parametrize("check", PLAIN_CHECKS, ids=[_name(c) for c in PLAIN_CHECKS])
def test_cf02_plain_mode(check, plain_provider):
    if _name(check) in NO_TYPE_IN_SLICE:
        pytest.skip(NO_TYPE_IN_SLICE[_name(check)])
    check(PlainKit(plain_provider("msgpack").channel, DraftedDriver(), encoding="msgpack"))


def kinds(result) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def run(engine, **kwargs):
    return engine.run(program=PROGRAM, **kwargs)


def _topic_arn(run_id: str) -> str:
    return f"arn:aws:sns:{REGION}:{ACCOUNT}:events-{run_id}"


def test_lifecycle_create_noop_update_destroy(aws_engine):
    r = aws_engine.run_id
    created = run(aws_engine)
    finished(created)
    assert kinds(created) == dict.fromkeys(ADDRESSES, "create")
    assert run(aws_engine)["actions"] == []

    updated = run(aws_engine, case="update")
    finished(updated)
    assert kinds(updated) == dict.fromkeys(ADDRESSES, "update")
    assert run(aws_engine, case="update")["actions"] == []

    key_id = aws_engine.state()["key"]["observed"]["KeyId"]
    kms = botocore_client("kms")
    assert kms.describe_key(KeyId=key_id)["KeyMetadata"]["Description"] == f"drafted {r} v2"
    assert kms.get_key_rotation_status(KeyId=key_id)["KeyRotationEnabled"] is True
    attrs = botocore_client("sns").get_topic_attributes(TopicArn=_topic_arn(r))["Attributes"]
    assert (attrs["DisplayName"], attrs["TracingConfig"]) == ("Events v2", "Active")
    assert attrs["KmsMasterKeyId"] == key_id

    destroyed = run(aws_engine, case="empty")
    finished(destroyed)
    assert set(kinds(destroyed).values()) == {"delete"} and set(kinds(destroyed)) == ADDRESSES
    assert run(aws_engine, case="empty")["actions"] == []
    assert aws_engine.state() == {}
    assert kms.describe_key(KeyId=key_id)["KeyMetadata"]["KeyState"] == "PendingDeletion"


def test_drift_reverted(aws_engine):
    r = aws_engine.run_id
    try:
        finished(run(aws_engine))
        key_id = aws_engine.state()["key"]["observed"]["KeyId"]
        sns, kms = botocore_client("sns"), botocore_client("kms")
        sns.set_topic_attributes(TopicArn=_topic_arn(r), AttributeName="DisplayName", AttributeValue="drifted")
        sns.untag_resource(ResourceArn=_topic_arn(r), TagKeys=["buldoz:address"])  # ownership marker removed
        kms.disable_key(KeyId=key_id)
        kms.tag_resource(KeyId=key_id, Tags=[{"TagKey": "cost-center", "TagValue": "42"}])  # foreign tag

        def enabled() -> bool:
            return kms.describe_key(KeyId=key_id)["KeyMetadata"]["Enabled"]

        assert eventually(enabled, False) is False  # the drift is visible before the engine looks

        strict = run(aws_engine, strict=True)
        assert strict["status"] == "strict", strict
        reverted = run(aws_engine)
        assert kinds(reverted) == dict.fromkeys(ADDRESSES, "revert"), reverted["actions"]
        assert all(o["status"] == "done" for o in reverted["outcomes"].values()), reverted["outcomes"]
        attrs = sns.get_topic_attributes(TopicArn=_topic_arn(r))["Attributes"]
        assert attrs["DisplayName"] == "Events"
        tags = {t["Key"]: t["Value"] for t in sns.list_tags_for_resource(ResourceArn=_topic_arn(r))["Tags"]}
        assert tags["buldoz:address"] == "events"
        # KMS is eventually consistent (12-16 night: the engine's read-back after EnableKey saw the
        # key enabled, no perpetual-diff suspect; the test's DescribeKey right after did not)
        assert eventually(enabled, True) is True
        key_tags = {t["TagKey"]: t["TagValue"] for t in kms.list_resource_tags(KeyId=key_id)["Tags"]}
        assert key_tags["cost-center"] == "42" and key_tags["team"] == "drafted"
        assert run(aws_engine)["actions"] == []
    finally:
        finished(run(aws_engine, case="empty"))


def test_rebuild_after_losing_the_store(aws_engine):
    """RB-01/02: the topic and the key come back through their ownership markers."""
    try:
        finished(run(aws_engine))
        before = {a: row["pid"] for a, row in aws_engine.state().items()}
        store_id = adapter.store_meta(aws_engine.store_path)["store_id"]
        os.remove(aws_engine.store_path)
        report = aws_engine.rebuild(program=PROGRAM, store_id=store_id)
        assert report["status"] == "rebuilt", report
        assert {row["address"] for row in report["rows"]} == ADDRESSES, report
        assert not report["conflicts"] and not report["vanished"], report
        assert {a: row["pid"] for a, row in aws_engine.state().items()} == before
        finished(run(aws_engine, strict=True))
        assert run(aws_engine)["actions"] == []
    finally:
        finished(run(aws_engine, case="empty"))
