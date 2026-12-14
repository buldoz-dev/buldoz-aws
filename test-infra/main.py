"""Test infrastructure of buldoz-aws (docs/plan/m4-real-aws.md): the nightly
real-AWS run, in the standalone test account, as a Buldoz program.

    EventBridge Scheduler ──StartBuild──▶ CodeBuild project (buildspec.yml)
                                            │ role: buldoz-nightly-runner
                                            ├─ Secrets Manager: GitHub App key
                                            ├─ conformance/aws on real AWS, then sweep.py
                                            └─ report.py ──▶ GitHub (status + issue)

Plus the S3 bucket holding this stack's own state, and a monthly cost budget.

Config (buldoz.toml, or BULDOZ_CONFIG_* for what is not committed):
``aws:account`` (required, never committed), ``aws:region``, ``budget_email``
(required), ``budget_usd`` (default 20, proposal), ``schedule``,
``schedule_timezone``, ``state_bucket``.

Needs the M4 types (aws.iam.ManagedPolicy, aws.logs.LogGroup,
aws.codebuild.Project, aws.scheduler.Schedule, aws.secretsmanager.Secret,
aws.budgets.Budget).
"""

import json
from pathlib import Path

import policies

from buldoz import Config, ResourceOptions, export
from buldoz.providers import aws

aws_config = Config("aws")
account = aws_config.require("account")
region = aws_config.get("region") or "eu-west-1"
aws.Provider("default", region=region, account=account)

config = Config()
name = policies.INFRA
secret_name = f"{name}/github-app"
log_group_name = f"/buldoz/{name}"
project_name = f"{name}-aws"
project_arn = f"arn:aws:codebuild:{region}:{account}:project/{project_name}"

# ---- this stack's own state (the S3 store, create-only generations): never deleted by a destroy
state = aws.s3.Bucket(
    "state",
    bucket_name=config.get("state_bucket") or f"buldoz-test-infra-{account}",
    versioning_configuration={"status": "Enabled"},
    bucket_encryption={"server_side_encryption_configuration": [
        {"server_side_encryption_by_default": {"sse_algorithm": "AES256"}}]},
    public_access_block_configuration={"block_public_acls": True, "block_public_policy": True,
                                       "ignore_public_acls": True, "restrict_public_buckets": True},
    opts=ResourceOptions(protect=True, retain_on_delete=True),
)

# ---- GitHub App key: the container only; the value is put out of band (README)
aws.secretsmanager.Secret("github-app", name=secret_name,
                          description="GitHub App of buldoz-dev: {app_id, installation_id, private_key}")

logs = aws.logs.LogGroup("logs", log_group_name=log_group_name, retention_in_days=30)

# ---- the runner: what the tests may do (policies.py)
runner = aws.iam.Role("runner", role_name=f"{name}-runner",
                      assume_role_policy_document=policies.trust("codebuild.amazonaws.com", account),
                      description="nightly real-AWS run of buldoz-aws (CodeBuild)")
aws.iam.ManagedPolicy("runner-policy", managed_policy_name=f"{name}-runner",
                      description="what the nightly tests may do; see test-infra/policies.py",
                      policy_document=policies.runner_policy(account=account, region=region,
                                                             secret_name=secret_name, log_group=log_group_name),
                      roles=[runner.role_name])

project = aws.codebuild.Project(
    "nightly",
    name=project_name,
    description="buldoz-aws conformance on real AWS, reported on GitHub",
    service_role=runner.arn,
    timeout_in_minutes=60,
    artifacts={"type": "NO_ARTIFACTS"},
    source={"type": "NO_SOURCE",
            "build_spec": (Path(__file__).parent / "nightly" / "buildspec.yml").read_text("utf-8")},
    environment={"type": "ARM_CONTAINER", "compute_type": "BUILD_GENERAL1_SMALL",
                 "image": "aws/codebuild/amazonlinux-aarch64-standard:3.0",
                 "environment_variables": [{"name": "BULDOZ_TEST_AWS_ACCOUNT", "value": account},
                                           {"name": "BULDOZ_TEST_AWS_REGION", "value": region},
                                           {"name": "GITHUB_APP_SECRET", "value": secret_name}]},
    logs_config={"cloud_watch_logs": {"status": "ENABLED", "group_name": logs.log_group_name}},
)

# ---- the nightly trigger
scheduler = aws.iam.Role("scheduler", role_name=f"{name}-scheduler",
                         assume_role_policy_document=policies.trust("scheduler.amazonaws.com", account),
                         description="starts the nightly CodeBuild run")
aws.iam.ManagedPolicy("scheduler-policy", managed_policy_name=f"{name}-scheduler",
                      policy_document=policies.scheduler_policy(project_arn=project_arn),
                      roles=[scheduler.role_name])
aws.scheduler.Schedule(
    "trigger",
    name=project_name,
    description="nightly real-AWS run of buldoz-aws",
    schedule_expression=config.get("schedule") or "cron(30 2 * * ? *)",
    schedule_expression_timezone=config.get("schedule_timezone") or "Europe/Paris",
    flexible_time_window={"mode": "FLEXIBLE", "maximum_window_in_minutes": 30},
    target={"arn": "arn:aws:scheduler:::aws-sdk:codebuild:startBuild", "role_arn": scheduler.arn,
            "input": json.dumps({"ProjectName": project_name})},
    opts=ResourceOptions(depends_on=[project]),
)

# ---- cost guard: mail at 80 % of the month's actual spend and at 100 % forecast
email = config.require("budget_email")
aws.budgets.Budget(
    "cost",
    budget={"budget_name": "buldoz-test-account", "budget_type": "COST", "time_unit": "MONTHLY",
            "budget_limit": {"amount": float(config.get("budget_usd") or 20), "unit": "USD"}},
    notifications_with_subscribers=[
        {"notification": {"notification_type": kind, "comparison_operator": "GREATER_THAN",
                          "threshold": threshold, "threshold_type": "PERCENTAGE"},
         "subscribers": [{"subscription_type": "EMAIL", "address": email}]}
        for kind, threshold in (("ACTUAL", 80), ("FORECASTED", 100))],
)

export("state_bucket", state.bucket_name)
export("project", project_name)
