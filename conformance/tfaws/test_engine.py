"""The engine — synth, observe, planner (with the provider's own plan, tf-aws
step 5), executor — driving hashicorp/aws 6.75.0 on Floci through the
plain-provider layer, with the M2 program in tfaws types
(conformance/tfaws/fixtures/network.py): lifecycle, drift, rebuild. The
native provider runs the same program in conformance/aws/test_engine.py and
test_rebuild_credentials.py (timings side by side: docs/plan/tfaws.md)."""

from __future__ import annotations

import os
import shutil

import pytest

import adapter

from .conftest import PROGRAMS, botocore_client, finished, kinds

ADDRESSES = {"vpc", "subnet", "web", "https", "worker", "data"}


def test_lifecycle_create_noop_update_destroy(tfaws_engine):
    """The seven types, the queue included (its provider waits: ≈ 25 s create,
    25 s update, 42 s delete, inside one ApplyResourceChange each)."""
    try:
        created = finished(tfaws_engine.run())
        assert kinds(created) == dict.fromkeys([*ADDRESSES, "jobs"], "create")
        assert tfaws_engine.run()["actions"] == []  # nothing changed: empty plan, no provider call either

        updated = finished(tfaws_engine.run(case="update"))
        assert kinds(updated) == {"vpc": "update", "ssh": "create", "jobs": "update", "worker": "update",
                                  "data": "update"}
        assert not updated["suspects"], updated["suspects"]
        assert tfaws_engine.run(case="update")["actions"] == []
        # the provider's values: the queue's 60 s, the role's description, the bucket's tags with the markers
        state = tfaws_engine.state()
        assert state["jobs"]["observed"]["visibility_timeout_seconds"] == 60
        assert state["worker"]["observed"]["description"] == "worker v2"
        assert state["data"]["observed"]["tags"]["tier"] == "gold"
        assert state["data"]["observed"]["tags"]["buldoz:address"] == "data"
        assert state["worker"]["pid"].startswith("tfaws/000000000000/-/tfaws:aws_iam_role/")  # global, natural
    finally:
        destroyed = finished(tfaws_engine.run(case="empty"))
    assert set(kinds(destroyed).values()) <= {"delete"}
    assert tfaws_engine.run(case="empty")["actions"] == []
    assert tfaws_engine.state() == {}


def test_drift_detected_reported_and_reverted(tfaws_engine):
    """Out-of-band changes (a VPC tag, a role description, a bucket tag, an
    ingress rule deleted): the plan reverts them (re-creates the rule),
    ``--strict`` reports them, the run restores them, the next plan is empty."""
    try:
        finished(tfaws_engine.run(queue="no"))
        state = tfaws_engine.state()
        ec2, iam, s3 = botocore_client("ec2"), botocore_client("iam"), botocore_client("s3")
        ec2.create_tags(Resources=[state["vpc"]["identifier"]["id"]], Tags=[{"Key": "team", "Value": "ops"}])
        iam.update_role_description(RoleName=state["worker"]["identifier"]["name"], Description="changed")
        tags = {**state["data"]["observed"]["tags"], "tier": "bronze"}
        s3.put_bucket_tagging(Bucket=state["data"]["identifier"]["bucket"],
                              Tagging={"TagSet": [{"Key": k, "Value": v} for k, v in tags.items()]})
        ec2.revoke_security_group_ingress(GroupId=state["web"]["identifier"]["id"],
                                          SecurityGroupRuleIds=[state["https"]["identifier"]["id"]])
        want = {"vpc": "revert", "worker": "revert", "data": "revert", "https": "create"}

        assert kinds(tfaws_engine.run(queue="no", plan_only=True)) == want
        strict = tfaws_engine.run(queue="no", strict=True)
        assert strict["status"] == "strict", strict
        assert {f["address"] for f in strict["summary"]["strict_findings"]} == set(want)

        reverted = finished(tfaws_engine.run(queue="no"))
        assert kinds(reverted) == want
        assert ec2.describe_tags(Filters=[{"Name": "resource-id", "Values": [state["vpc"]["identifier"]["id"]]},
                                          {"Name": "key", "Values": ["team"]}])["Tags"][0]["Value"] == "net"
        assert iam.get_role(RoleName=state["worker"]["identifier"]["name"])["Role"]["Description"] == "worker"
        assert tfaws_engine.run(queue="no", refresh="full")["actions"] == []  # every object read: no perpetual diff
    finally:
        finished(tfaws_engine.run(queue="no", case="empty"))


def _rebuilt(tfaws_engine) -> dict:
    finished(tfaws_engine.run(queue="no"))
    before = {a: r["pid"] for a, r in tfaws_engine.state().items()}
    store_id = adapter.store_meta(tfaws_engine.store_path)["store_id"]
    os.remove(tfaws_engine.store_path)
    report = tfaws_engine.rebuild(config={"queue": "no"}, store_id=store_id)
    assert report["status"] == "rebuilt", report
    assert {r["address"] for r in report["rows"]} == ADDRESSES, report
    assert not report["conflicts"] and not report["vanished"], report
    assert {a: r["pid"] for a, r in tfaws_engine.state().items()} == before
    return report


def test_rebuild_from_tags_after_losing_the_store(tfaws_engine):
    """RB-01/02 through the plain path: every object found again by its markers
    (``ListResource`` of each type, every object of the type in the region,
    filtered client-side; IAM roles read one by one), same pids. The first
    plan writes nothing: the role's trust policy, which IAM answers in its own
    spelling, is a provider-planned no-change (``record``)."""
    try:
        _rebuilt(tfaws_engine)
        after = finished(tfaws_engine.run(queue="no", strict=True))  # unverified differences are not drift
        assert set(kinds(after).values()) <= {"record"}, after["actions"]
    finally:
        finished(tfaws_engine.run(queue="no", case="empty"))


@pytest.mark.xfail(strict=True, reason="engine: Executor._do_record keeps the row's applied_unknown (set by a "
                   "rebuild), so every later plan diffs desired against observed again and records again "
                   "(docs/plan/tfaws.md § Engine changes 1)")
def test_record_after_rebuild_settles(tfaws_engine):
    try:
        _rebuilt(tfaws_engine)
        finished(tfaws_engine.run(queue="no"))
        assert tfaws_engine.run(queue="no")["actions"] == []
    finally:
        finished(tfaws_engine.run(queue="no", case="empty"))


@pytest.mark.xfail(strict=True, reason="engine: ReadResource is sent a state holding the identity alone, so "
                   "SDKv2 attributes that only live in state (force_destroy) read back null and every plan "
                   "reverts them (docs/plan/tfaws.md § Engine changes 2)")
def test_config_only_attribute_settles(tfaws_engine):
    shutil.copy(PROGRAMS / "bucket.py", tfaws_engine.program_dir / "bucket.py")
    try:
        finished(tfaws_engine.run("bucket.py"))
        assert tfaws_engine.run("bucket.py", refresh="full")["actions"] == []
    finally:
        finished(tfaws_engine.run("bucket.py", case="empty"))
