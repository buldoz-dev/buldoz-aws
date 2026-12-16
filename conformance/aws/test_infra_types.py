"""M4 infrastructure types on Floci and real AWS (docs/plan/m4-infra-types.md): the engine
drives IAM managed policies, log groups, CodeBuild projects, schedules,
secret containers and budgets through conformance/fixtures/aws/infra.py."""

from __future__ import annotations

import os

import adapter

from .conftest import ACCOUNT, ROLE_PATH, botocore_client, finished

PROGRAM = "infra.py"
ADDRESSES = {"runner", "runner-policy", "build-logs", "nightly", "trigger", "app-key", "budget"}


def kinds(result) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def run(engine, **kwargs):
    return engine.run(program=PROGRAM, **kwargs)


def budget(run_id: str) -> dict:
    return botocore_client("budgets", "us-east-1").describe_budget(AccountId=ACCOUNT, BudgetName=f"nightly-{run_id}")[
        "Budget"]


def test_lifecycle_create_noop_update_destroy(aws_engine):
    r = aws_engine.run_id
    try:
        created = run(aws_engine)
        finished(created)
        assert kinds(created) == dict.fromkeys(ADDRESSES, "create")
        assert all(o["status"] == "done" for o in created["outcomes"].values()), created["outcomes"]
        assert run(aws_engine)["actions"] == []  # nothing changed: empty plan

        updated = run(aws_engine, case="update")
        finished(updated)
        assert kinds(updated) == dict.fromkeys(
            ["runner-policy", "build-logs", "nightly", "trigger", "app-key", "budget"], "update")
        assert run(aws_engine, case="update")["actions"] == []

        state = aws_engine.state()
        iam = botocore_client("iam")
        arn = state["runner-policy"]["observed"]["PolicyArn"]
        assert arn == f"arn:aws:iam::{ACCOUNT}:policy{ROLE_PATH}runner-{r}"
        policy = iam.get_policy(PolicyArn=arn)["Policy"]
        doc = iam.get_policy_version(PolicyArn=arn, VersionId=policy["DefaultVersionId"])["PolicyVersion"]["Document"]
        assert "codebuild:StartBuild" in doc["Statement"][0]["Action"]
        attached = iam.list_entities_for_policy(PolicyArn=arn, EntityFilter="Role")["PolicyRoles"]
        assert [a["RoleName"] for a in attached] == [f"runner-{r}"]
        groups = botocore_client("logs").describe_log_groups(logGroupNamePrefix=f"/buldoz/nightly-{r}")["logGroups"]
        assert groups[0]["retentionInDays"] == 30
        project = botocore_client("codebuild").batch_get_projects(names=[f"nightly-{r}"])["projects"][0]
        assert project["timeoutInMinutes"] == 45
        assert project["logsConfig"]["cloudWatchLogs"]["groupName"] == f"/buldoz/nightly-{r}"
        assert botocore_client("scheduler").get_schedule(Name=f"nightly-{r}")["State"] == "DISABLED"
        secret = botocore_client("secretsmanager").describe_secret(SecretId=state["app-key"]["observed"]["Id"])
        assert secret["Description"].endswith(" v2")
        assert "VersionIdsToStages" not in secret or not secret["VersionIdsToStages"]  # no value managed
        assert float(budget(r)["BudgetLimit"]["Amount"]) == 30

        destroyed = run(aws_engine, case="empty")
        finished(destroyed)
        assert set(kinds(destroyed).values()) == {"delete"} and set(kinds(destroyed)) == ADDRESSES
        assert run(aws_engine, case="empty")["actions"] == []
        assert aws_engine.state() == {}
    finally:  # a no-op once destroyed; else nothing is left for the sweep (the schedule has no tags)
        finished(run(aws_engine, case="empty"))


def test_drift_reverted(aws_engine):
    r = aws_engine.run_id
    try:
        finished(run(aws_engine))
        state = aws_engine.state()
        botocore_client("logs").put_retention_policy(logGroupName=f"/buldoz/nightly-{r}", retentionInDays=1)
        botocore_client("codebuild").update_project(name=f"nightly-{r}", timeoutInMinutes=99)
        schedule = botocore_client("scheduler").get_schedule(Name=f"nightly-{r}")
        botocore_client("scheduler").update_schedule(
            Name=schedule["Name"], ScheduleExpression=schedule["ScheduleExpression"],
            FlexibleTimeWindow=schedule["FlexibleTimeWindow"], Target=schedule["Target"], State="DISABLED")
        limit = dict(budget(r), BudgetLimit={"Amount": "500", "Unit": "USD"})
        botocore_client("budgets", "us-east-1").update_budget(
            AccountId=ACCOUNT, NewBudget={k: limit[k] for k in ("BudgetName", "BudgetType", "TimeUnit", "BudgetLimit")})
        botocore_client("secretsmanager").untag_resource(  # ownership marker removed
            SecretId=state["app-key"]["observed"]["Id"], TagKeys=["buldoz:address"])

        # refresh=full: the schedule has no owner list (no tags), so under `auto` a
        # fresh cached row is served instead of a read (09 § Freshness).
        strict = run(aws_engine, strict=True, refresh="full")
        assert strict["status"] == "strict", strict
        reverted = run(aws_engine, refresh="full")
        assert kinds(reverted) == dict.fromkeys(["build-logs", "nightly", "trigger", "budget", "app-key"], "revert")
        assert all(o["status"] == "done" for o in reverted["outcomes"].values()), reverted["outcomes"]
        assert botocore_client("logs").describe_log_groups(logGroupNamePrefix=f"/buldoz/nightly-{r}")[
            "logGroups"][0]["retentionInDays"] == 14
        assert botocore_client("scheduler").get_schedule(Name=f"nightly-{r}")["State"] == "ENABLED"
        assert float(budget(r)["BudgetLimit"]["Amount"]) == 20
        tags = botocore_client("secretsmanager").describe_secret(SecretId=state["app-key"]["observed"]["Id"])["Tags"]
        assert {"Key": "buldoz:address", "Value": "app-key"} in tags
        assert run(aws_engine)["actions"] == []
    finally:
        finished(run(aws_engine, case="empty"))


def test_rebuild_after_losing_the_store(aws_engine):
    """RB-01/02: the tagged types come back through their ownership markers, the
    schedule (no tags, ownership `natural_key`) through its name in the program."""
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


def test_ownership_markers(aws_engine):
    """Every tagged type of the slice carries managed-by/stack/address; the
    schedule carries none (tagless API)."""
    r = aws_engine.run_id
    try:
        finished(run(aws_engine))
        state = aws_engine.state()
        found = {
            "runner-policy": botocore_client("iam").list_policy_tags(
                PolicyArn=state["runner-policy"]["observed"]["PolicyArn"])["Tags"],
            "build-logs": [{"Key": k, "Value": v} for k, v in botocore_client("logs").list_tags_log_group(
                logGroupName=f"/buldoz/nightly-{r}")["tags"].items()],
            "nightly": [{"Key": t["key"], "Value": t["value"]} for t in botocore_client("codebuild").batch_get_projects(
                names=[f"nightly-{r}"])["projects"][0]["tags"]],
            "app-key": botocore_client("secretsmanager").describe_secret(
                SecretId=state["app-key"]["observed"]["Id"])["Tags"],
            "budget": botocore_client("budgets", "us-east-1").list_tags_for_resource(
                ResourceARN=f"arn:aws:budgets::{ACCOUNT}:budget/nightly-{r}")["ResourceTags"],
        }
        for address, tag_list in found.items():
            tags = {t["Key"]: t["Value"] for t in tag_list}
            assert tags.get("buldoz:stack") == aws_engine.stack and tags.get("buldoz:address") == address, (
                address, tags)
            assert tags.get("buldoz:managed-by"), (address, tags)
        assert {"Key": "purpose", "Value": "nightly"} in [
            {"Key": t["Key"], "Value": t["Value"]} for t in found["nightly"]]
    finally:
        finished(run(aws_engine, case="empty"))
