"""M2 engine scenarios on Floci (docs/plan/m2-aws.md): the real engine — synth,
observe, planner, executor — drives the native AWS provider through the seven
types of conformance/fixtures/aws/network.py together: dependency order, a
composite step, a child added to an exclusive collection, a foreign child
removed. Each type's own lifecycle, drift and markers: the per-type matrix
(test_matrix.py)."""

from __future__ import annotations

import pytest

from .conftest import botocore_client, finished

pytestmark = pytest.mark.quota("vpc")  # network.py: a VPC (conftest.py § parallel runs)


def kinds(result) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def test_lifecycle_create_noop_update_destroy(aws_engine):
    created = aws_engine.run()
    finished(created)
    assert kinds(created) == dict.fromkeys(["vpc", "subnet", "web", "https", "jobs", "worker", "data"], "create")
    assert all(o["status"] == "done" for o in created["outcomes"].values())

    assert aws_engine.run()["actions"] == []  # nothing changed: empty plan

    updated = aws_engine.run(case="update")
    assert kinds(updated) == {"vpc": "update", "ssh": "create", "jobs": "update", "worker": "update",
                              "data": "update"}
    assert [a.get("steps") for a in updated["actions"] if a["address"] == "data"] == [["versioning"]]
    assert aws_engine.run(case="update")["actions"] == []

    destroyed = aws_engine.run(case="empty")
    assert set(kinds(destroyed).values()) == {"delete"} and len(destroyed["actions"]) == 8
    assert aws_engine.run(case="empty")["actions"] == []
    assert aws_engine.state() == {}


def test_foreign_rule_removed_from_exclusive_collection(aws_engine):
    """An ingress rule added out of band to a group whose rules the program owns
    (ownership parent_exclusive): strict reports it, the next run deletes it and
    nothing else."""
    try:
        finished(aws_engine.run())  # inside: a partial create is cleaned up too
        group_id = aws_engine.state()["web"]["observed"]["GroupId"]
        ec2 = botocore_client("ec2")
        ec2.authorize_security_group_ingress(GroupId=group_id, IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": 8080, "ToPort": 8080, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}])

        strict = aws_engine.run(strict=True)
        assert strict["status"] == "strict", strict
        assert strict["summary"]["strict_findings"]

        reverted = aws_engine.run()
        assert [a["kind"] for a in reverted["actions"]] == ["delete"], reverted["actions"]  # that rule, nothing else
        assert all(o["status"] == "done" for o in reverted["outcomes"].values()), reverted["outcomes"]
        rules = ec2.describe_security_group_rules(Filters=[{"Name": "group-id", "Values": [group_id]}])
        assert sorted(r.get("FromPort") for r in rules["SecurityGroupRules"] if not r["IsEgress"]) == [443]
        assert aws_engine.run()["actions"] == []
    finally:
        finished(aws_engine.run(case="empty"))
