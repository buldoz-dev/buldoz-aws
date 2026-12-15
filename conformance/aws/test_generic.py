"""The generic Cloud Control tier on Floci (docs/plan/m2-cloudcontrol-generic.md):
the real engine drives the provider with ``api: {"*": "cloudcontrol"}``, so
SQS queues and VPCs (types with native drivers) are created, read, observed
and deleted through Cloud Control only. The fault proxy is used as a
recorder: every AWS call is logged, none is altered.

Floci 2.6.0 limits what can run here (real AWS: nightly suite):

- Cloud Control creates and deletes SQS Queue, EC2 VPC and IAM Role only,
  and has no ``UpdateResource``;
- ``ListResources`` is unsupported for SQS (no bulk observe of queues), and
  IAM Role's ``GetResource`` returns neither its tags nor its policy document.
"""

from __future__ import annotations

import os

import pytest

import adapter

from .conftest import FaultEngine, botocore_client
from .test_faults import _converged, _destroy, _queues, _vpcs_of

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
    assert fe.state()["jobs"]["observed"]["QueueUrl"] == url

    since = _last_seq(fe)
    _converged(fe, what="queue", **CC)  # refresh through GetResource
    assert "GetResource" in _actions(fe, since) and not NATIVE_SQS & set(_actions(fe, since))

    since = _last_seq(fe)
    _destroy(fe, **CC)
    assert "DeleteResource" in _actions(fe, since) and not NATIVE_SQS & set(_actions(fe, since))
    assert _queues(f"jobs-{fe.run_id}") == []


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
                         "type); the update path is covered by Stubber unit tests and the real-AWS nightly suite")
def test_update_through_cloud_control(fault_engine):
    raise AssertionError("not reachable")


@pytest.mark.skip(reason="Floci 2.6.0's GetResource for AWS::IAM::Role returns Arn/RoleName/Path only (no tags, "
                         "no AssumeRolePolicyDocument): the create would be refused as not ours and every plan would "
                         "show drift; real-AWS nightly suite")
def test_role_lifecycle_through_cloud_control(fault_engine):
    raise AssertionError("not reachable")

