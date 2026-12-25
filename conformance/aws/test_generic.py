"""The generic Cloud Control tier (docs/plan/m2-cloudcontrol-generic.md): the
real engine drives the provider with ``api: {"*": "cloudcontrol"}``, so SQS
queues and VPCs (types with native drivers) are created, read, observed and
deleted through Cloud Control only.

On Floci the fault proxy is used as a recorder (every AWS call is logged, none
is altered), which proves no native call is made; those tests are Floci-only
(conftest.FLOCI_ONLY). ``test_queue_through_cloud_control`` needs no proxy and
runs on both targets, with the update on real AWS only.

Floci 2.6.0 limits what can run here:

- Cloud Control creates and deletes SQS Queue, EC2 VPC and IAM Role only,
  and has no ``UpdateResource``;
- ``ListResources`` is unsupported for SQS (no bulk observe of queues), and
  IAM Role's ``GetResource`` returns neither its tags nor its policy document.
"""

from __future__ import annotations

import os

import pytest

import adapter

from .conftest import TARGET, FaultEngine, botocore_client, finished
from .test_faults import _converged, _destroy, _queue_id, _queues, _vpcs_of

CC = {"api": "cloudcontrol"}
NATIVE_SQS = {"CreateQueue", "GetQueueAttributes", "ListQueueTags", "TagQueue", "DeleteQueue", "GetQueueUrl"}
NATIVE_EC2 = {"CreateVpc", "DescribeVpcs", "CreateTags", "DeleteVpc", "ModifyVpcAttribute"}


def _actions(fe: FaultEngine, since: int = 0) -> list[str]:
    return [e["action"] for e in fe.proxy.log(since)]


def _last_seq(fe: FaultEngine) -> int:
    log = fe.proxy.log()
    return log[-1]["seq"] if log else 0


def test_queue_lifecycle_through_cloud_control(fault_engine):
    """Create → empty plan → destroy, every call a Cloud Control one; the
    queue carries the ownership markers written in ``DesiredState``."""
    fe = fault_engine
    created = fe.run(what="queue", **CC)
    assert created["status"] == "finished", created["message"]
    calls = _actions(fe)
    assert {"CreateResource", "GetResource"} <= set(calls) and not NATIVE_SQS & set(calls), calls
    (url,) = _queues(f"jobs-{fe.run_id}")
    tags = botocore_client("sqs").list_queue_tags(QueueUrl=url).get("Tags") or {}
    assert tags.get("buldoz:address") == "jobs" and tags.get("buldoz:managed-by"), tags
    assert _queue_id(fe.state()["jobs"]["observed"]["QueueUrl"]) == _queue_id(url)

    since = _last_seq(fe)
    _converged(fe, what="queue", **CC)  # refresh through GetResource
    assert "GetResource" in _actions(fe, since) and not NATIVE_SQS & set(_actions(fe, since))

    since = _last_seq(fe)
    _destroy(fe, **CC)
    assert "DeleteResource" in _actions(fe, since) and not NATIVE_SQS & set(_actions(fe, since))
    assert _queues(f"jobs-{fe.run_id}") == []


def test_queue_through_cloud_control(aws_engine):
    """Create → empty plan → (real AWS: update → empty plan) → destroy through
    Cloud Control, without the proxy; the queue carries the ownership markers."""
    sqs = botocore_client("sqs")
    run = lambda **kw: aws_engine.run(program="faults.py", **CC, **kw)  # noqa: E731
    try:
        finished(run(what="queue"))
        url = aws_engine.state()["jobs"]["observed"]["QueueUrl"]  # ListQueues lags on real AWS
        tags = sqs.list_queue_tags(QueueUrl=url).get("Tags") or {}
        assert tags.get("buldoz:address") == "jobs" and tags.get("buldoz:stack") == aws_engine.stack, tags
        assert run(what="queue", plan_only=True)["actions"] == []
        if TARGET == "aws":  # Floci 2.6.0: no UpdateResource
            updated = finished(run(what="queue", visibility=60))
            assert [a["kind"] for a in updated["actions"]] == ["update"], updated["actions"]
            attrs = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["VisibilityTimeout"])["Attributes"]
            assert attrs["VisibilityTimeout"] == "60"
            assert run(what="queue", visibility=60, plan_only=True)["actions"] == []
        finished(run(what="none"))
        assert aws_engine.state() == {}
        if TARGET != "aws":  # real AWS lists a deleted queue for up to 60 s
            assert _queues(f"jobs-{aws_engine.run_id}") == []
    finally:
        finished(run(what="none"))


@pytest.mark.quota("vpc")
def test_vpc_lifecycle_and_rebuild_through_list_resources(fault_engine, tmp_path):
    """A VPC through Cloud Control, then `state rebuild` into a new store: the
    owned VPC is found by its tags through ``ListResources`` (paged) and read
    back with ``GetResource`` (lists are not trusted without ``list_complete``)."""
    fe = fault_engine
    created = fe.run(what="vpc", **CC)
    assert created["status"] == "finished", created["message"]
    assert not NATIVE_EC2 & set(_actions(fe)), _actions(fe)
    (vpc,) = _vpcs_of(fe)
    assert fe.state()["vpc"]["observed"]["VpcId"] == vpc["VpcId"]
    _converged(fe, what="vpc", **CC)

    store_id = adapter.store_meta(fe.store_path)["store_id"]
    before = {a: r["pid"] for a, r in fe.state().items()}
    since = _last_seq(fe)
    os.rename(fe.store_path, tmp_path / "lost.db")
    report = adapter.rebuild(str(fe.program_dir / fe.program), stack=fe.stack, store_path=fe.store_path,
                             providers=fe.providers, registries={"aws": str(fe.bundle)}, project="m2",
                             config=fe.config(what="vpc", **CC), store_id=store_id)
    assert report["status"] == "rebuilt", report
    assert {r["address"] for r in report["rows"]} == {"vpc"}, report
    assert {a: r["pid"] for a, r in fe.state().items()} == before
    calls = _actions(fe, since)
    assert {"ListResources", "GetResource"} <= set(calls) and not NATIVE_EC2 & set(calls), calls
    _converged(fe, what="vpc", **CC)
    _destroy(fe, **CC)
    assert not _vpc_exists(vpc["VpcId"])


def _vpc_exists(vpc_id: str) -> bool:
    from botocore.exceptions import ClientError

    try:
        return bool(botocore_client("ec2").describe_vpcs(VpcIds=[vpc_id])["Vpcs"])
    except ClientError:
        return False


@pytest.mark.skip(reason="Floci 2.6.0 has no Cloud Control UpdateResource (UnsupportedOperation for every "
                         "type); the update path is covered by Stubber unit tests and, on real AWS, by "
                         "test_queue_through_cloud_control")
def test_update_through_cloud_control(fault_engine):
    raise AssertionError("not reachable")


@pytest.mark.skip(reason="Floci 2.6.0's GetResource for AWS::IAM::Role returns Arn/RoleName/Path only (no tags, "
                         "no AssumeRolePolicyDocument): the create would be refused as not ours and every plan would "
                         "show drift (no real-AWS test either: the role would need the ceiling as boundary, which "
                         "this fixture does not set)")
def test_role_lifecycle_through_cloud_control(fault_engine):
    raise AssertionError("not reachable")


def test_replica_keys_are_listed_from_the_multi_region_keys_only():
    """generic.NARROWED (docs/plan/m2-cloudcontrol-generic.md § Open issues 8):
    AWS::KMS::ReplicaKey's listing describes the ``mrk-`` keys only and keeps
    the handler's REPLICA keys, here against Floci's KMS: a plain key and a
    primary of this region are left out, a replica made from another region's
    primary is kept. (Floci's Cloud Control cannot read a replica: no by_owner.)"""
    from buldoz_aws import generic
    from buldoz_aws.cloud import _Guarded
    from buldoz_aws.types.base import Ctx

    from .conftest import REGION

    other = "eu-west-3" if REGION != "eu-west-3" else "eu-west-1"
    here, there = botocore_client("kms"), botocore_client("kms", other)
    plain = here.create_key(Description="bdzt-plain")["KeyMetadata"]["KeyId"]
    primary_here = here.create_key(Description="bdzt-primary", MultiRegion=True)["KeyMetadata"]["KeyId"]
    primary_there = there.create_key(Description="bdzt-primary", MultiRegion=True)["KeyMetadata"]["KeyId"]
    replica = there.replicate_key(KeyId=primary_there, ReplicaRegion=REGION)["ReplicaKeyMetadata"]["KeyId"]
    try:
        clients = type("Clients", (), {"get": staticmethod(lambda service: _Guarded(botocore_client(service)))})()
        listed = {i["KeyId"] for i in generic.kms_replica_keys(Ctx(clients, {"region": REGION}, None))}
        assert replica in listed and not {plain, primary_here} & listed, listed
    finally:
        for client, key in ((here, replica), (here, plain), (here, primary_here), (there, primary_there)):
            try:
                client.schedule_key_deletion(KeyId=key, PendingWindowInDays=7)
            except Exception:  # noqa: BLE001 - best effort (a primary waits for its replica)
                pass
