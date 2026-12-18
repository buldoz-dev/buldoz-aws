"""DX audit A4: the properties a first program reached for and the native
mappings did not serve — Lambda ``VpcConfig``, IAM Role ``ManagedPolicyArns``
and ``Policies`` — through the engine, on Floci (conformance/fixtures/aws/served.py)."""

from __future__ import annotations

import json

from .conftest import botocore_client, finished

PROGRAM = "served.py"


def _function(run: str) -> dict:
    return botocore_client("lambda").get_function(FunctionName=f"served-{run}")["Configuration"]


def _role(run: str) -> tuple[list[str], dict[str, dict]]:
    iam = botocore_client("iam")
    name = f"served-{run}"
    attached = sorted(p["PolicyName"] for p in iam.list_attached_role_policies(RoleName=name)["AttachedPolicies"])
    inline = {n: iam.get_role_policy(RoleName=name, PolicyName=n)["PolicyDocument"]
              for n in iam.list_role_policies(RoleName=name)["PolicyNames"]}
    return attached, inline


def test_vpc_config_managed_policies_and_inline_policies(aws_engine):
    run = aws_engine.run_id
    state = aws_engine.state
    try:
        finished(aws_engine.run(PROGRAM))
        rows = state()
        subnets = {rows[a]["identifier"]["SubnetId"] for a in ("a", "b")}
        web, db = (rows[a]["observed"]["GroupId"] for a in ("web", "db"))
        vpc = _function(run)["VpcConfig"]
        assert set(vpc["SubnetIds"]) == subnets and vpc["SecurityGroupIds"] == [web]
        attached, inline = _role(run)
        assert attached == [f"logs-{run}"] and sorted(inline) == ["queue", "s3"]
        assert aws_engine.run(PROGRAM)["actions"] == []  # read back as sent: no drift

        finished(aws_engine.run(PROGRAM, case="update"))
        vpc = _function(run)["VpcConfig"]
        assert vpc["SubnetIds"] == [rows["b"]["identifier"]["SubnetId"]]
        assert sorted(vpc["SecurityGroupIds"]) == sorted([web, db])
        attached, inline = _role(run)
        assert attached == [] and list(inline) == ["queue"]
        assert inline["queue"]["Statement"][0]["Action"] == "sqs:SendMessage"
        again = aws_engine.run(PROGRAM, case="update")["actions"]
        assert again == [], json.dumps(again, default=str)[:3000]
    finally:
        # the role goes with its policies: IAM refuses a role that still has some
        finished(aws_engine.run(PROGRAM, case="empty"))
    assert not any(r.get("status") == "live" for r in state().values())
