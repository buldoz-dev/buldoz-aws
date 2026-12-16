"""The Buldoz stack test-infra (docs/plan/m4-real-aws.md): what changes with
each new family of AWS types under test, applied every night by the bootstrap's
deploy project (bootstrap.cfn.yaml, deploy/) before the run itself.

    bootstrap (CloudFormation, by hand)        test-infra (this program, by the deploy job)
                                               schedule + its role (02:30) ─┐
    deploy project ◀──────── StartBuild ────────────────────────────────────┘
        │ bdz apply ─────────────────────────▶ runner role (/buldoz-test/, bounded by the ceiling)
        │                                      runner policy (policies.py)
        └─ StartBuild ───────────────────────▶ nightly project (nightly/buildspec.yml) + log group

The first deploy is started by hand (README § 5): it creates the schedule,
which starts every later one.

Config, all text (BULDOZ_CONFIG_*, set by the deploy project from the bootstrap):
``aws:account``, ``aws:region`` (the account's region), ``build_arch``
(``x86`` | ``arm``, default x86), ``ceiling_arn`` (the
permissions boundary), ``github_app_secret_arn``; optional ``schedule``
(default ``cron(30 2 * * ? *)``) and ``schedule_timezone`` (default
``Europe/Paris``), set in buldoz.toml. Store: ``BULDOZ_STORE`` =
the bootstrap's StoreUrl output.
"""

import json
from pathlib import Path

import policies

from buldoz import Config, ResourceOptions, export
from buldoz.providers import aws

aws_config = Config("aws")
account = aws_config.require("account")
region = aws_config.require("region")
aws.Provider("default", region=region, account=account)

config = Config()
# Same machines as the deploy job (bootstrap.cfn.yaml, Mappings.Build).
BUILD = {"x86": {"type": "LINUX_CONTAINER", "image": "aws/codebuild/amazonlinux-x86_64-standard:5.0"},
         "arm": {"type": "ARM_CONTAINER", "image": "aws/codebuild/amazonlinux-aarch64-standard:3.0"}}
ceiling = config.require("ceiling_arn")
secret_arn = config.require("github_app_secret_arn")
name = policies.INFRA
log_group_name = f"/buldoz/{name}"
project_name = policies.NIGHTLY_PROJECT
project_arn = f"arn:aws:codebuild:{region}:{account}:project/{project_name}"

logs = aws.logs.LogGroup("logs", log_group_name=log_group_name, retention_in_days=30)

# ---- the runner: what the tests may do (policies.py), capped by the ceiling.
# protect: a delete or replace of the runner fails the plan, hence the deploy (proposal).
runner = aws.iam.Role("runner", role_name=f"{name}-runner", path=policies.ROLE_PATH,
                      permissions_boundary=ceiling,
                      assume_role_policy_document=policies.trust("codebuild.amazonaws.com", account,
                                                                 source_arn=project_arn),
                      description="nightly real-AWS run of buldoz-aws (CodeBuild)",
                      opts=ResourceOptions(protect=True))
aws.iam.ManagedPolicy("runner-policy", managed_policy_name=f"{name}-runner", path=policies.ROLE_PATH,
                      description="what the nightly tests may do; see test-infra/policies.py",
                      policy_document=policies.runner_policy(account=account, region=region,
                                                             secret_arn=secret_arn, log_group=log_group_name,
                                                             ceiling_arn=ceiling),
                      roles=[runner.role_name])
aws.iam.ManagedPolicy("runner-infra-policy", managed_policy_name=f"{name}-runner-infra", path=policies.ROLE_PATH,
                      description="what the nightly tests may do (M4 types, test IAM); see test-infra/policies.py",
                      policy_document=policies.runner_infra_policy(account=account, region=region),
                      roles=[runner.role_name])

# The tests take ~25 min, the sweep ~3 min per stack a failed night leaves (one
# rebuild each): 45 min was not enough on 12-16, the build timed out before
# report.py. sweep.py spends what is left but a reserve for the report
# (BULDOZ_NIGHTLY_TIMEOUT_MINUTES, below).
NIGHTLY_TIMEOUT_MINUTES = 90
project = aws.codebuild.Project(
    "nightly",
    name=project_name,
    description="buldoz-aws conformance on real AWS, reported on GitHub (started by the deploy job)",
    service_role=runner.arn,
    timeout_in_minutes=NIGHTLY_TIMEOUT_MINUTES,
    artifacts={"type": "NO_ARTIFACTS"},
    source={"type": "NO_SOURCE",
            "build_spec": (Path(__file__).parent / "nightly" / "buildspec.yml").read_text("utf-8")},
    environment={**BUILD[config.get("build_arch") or "x86"], "compute_type": "BUILD_GENERAL1_SMALL",
                 "environment_variables": [{"name": "BULDOZ_TEST_AWS_ACCOUNT", "value": account},
                                           {"name": "BULDOZ_TEST_AWS_REGION", "value": region},
                                           {"name": "GITHUB_APP_SECRET", "value": secret_arn},
                                           # every role the tests create carries the ceiling
                                           {"name": "BULDOZ_TEST_ROLE_BOUNDARY", "value": ceiling},
                                           # the sweep's time budget ends before the build's (sweep.py)
                                           {"name": "BULDOZ_NIGHTLY_TIMEOUT_MINUTES",
                                            "value": str(NIGHTLY_TIMEOUT_MINUTES)}]},
    logs_config={"cloud_watch_logs": {"status": "ENABLED", "group_name": logs.log_group_name}},
)

# ---- the nightly trigger: starts the bootstrap's deploy job, which applies this
# stack and then starts the nightly run. The ceiling lets only this role start the
# deploy (bootstrap.cfn.yaml, OnlyTheScheduleStartsTheDeploy).
schedule_name = f"{name}-deploy"
scheduler = aws.iam.Role(
    "scheduler", role_name=policies.SCHEDULER_ROLE, path=policies.ROLE_PATH, permissions_boundary=ceiling,
    assume_role_policy_document=policies.trust(
        "scheduler.amazonaws.com", account,
        # Scheduler sets the schedule GROUP as source (its docs: never a schedule's ARN)
        source_arn=f"arn:aws:scheduler:{region}:{account}:schedule-group/default"),
    description="starts the nightly deploy of test-infra (EventBridge Scheduler)")
aws.iam.ManagedPolicy("scheduler-policy", managed_policy_name=policies.SCHEDULER_ROLE, path=policies.ROLE_PATH,
                      description="start the bootstrap's deploy job; see test-infra/policies.py",
                      policy_document=policies.scheduler_policy(account=account, region=region),
                      roles=[scheduler.role_name])
aws.scheduler.Schedule(
    "deploy", name=schedule_name,
    description="nightly deploy of test-infra, then the real-AWS run of buldoz-aws",
    schedule_expression=config.get("schedule") or "cron(30 2 * * ? *)",
    schedule_expression_timezone=config.get("schedule_timezone") or "Europe/Paris",
    flexible_time_window={"mode": "FLEXIBLE", "maximum_window_in_minutes": 30},
    target={"arn": "arn:aws:scheduler:::aws-sdk:codebuild:startBuild", "role_arn": scheduler.arn,
            "input": json.dumps({"ProjectName": policies.DEPLOY_PROJECT})})

export("project", project_name)
export("runner_role", runner.arn)
