"""M4 (docs/plan/m4-infra-types.md): the six infrastructure types of the nightly
test run, the way test-infra/ uses them — a CodeBuild project started by a
schedule, its role, managed policy and log group, a secret container and a
budget. `case` = base | update | empty; names carry the `run` config key."""
from buldoz import Config
from buldoz.providers import aws

config = Config()
case = config.get("case") or "base"
run = config.require("run")
aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))

if case != "empty":
    update = case == "update"
    trust = {"Version": "2012-10-17", "Statement": [{
        "Effect": "Allow", "Action": "sts:AssumeRole",
        "Principal": {"Service": ["codebuild.amazonaws.com", "scheduler.amazonaws.com"]}}]}
    boundary = config.get("role_boundary")  # the ceiling on real AWS (conformance/aws/conftest.py)
    path = config.get("role_path") or "/"  # real AWS: the runner writes IAM under /buldoz-test/ only
    role = aws.iam.Role("runner", role_name=f"runner-{run}", path=path,
                        assume_role_policy_document=trust,
                        **({"permissions_boundary": boundary} if boundary else {}))
    actions = ["logs:CreateLogStream", "logs:PutLogEvents"] + (["codebuild:StartBuild"] if update else [])
    aws.iam.ManagedPolicy("runner-policy", managed_policy_name=f"runner-{run}", path=path, roles=[role.role_name],
                          policy_document={"Version": "2012-10-17", "Statement": [
                              {"Effect": "Allow", "Action": actions, "Resource": "*"}]})
    logs = aws.logs.LogGroup("build-logs", log_group_name=f"/buldoz/nightly-{run}",
                             retention_in_days=30 if update else 14)
    project = aws.codebuild.Project(
        "nightly", name=f"nightly-{run}", service_role=role.arn, timeout_in_minutes=45 if update else 30,
        source={"type": "NO_SOURCE", "build_spec": "version: 0.2\nphases:\n  build:\n    commands: [echo nightly]\n"},
        artifacts={"type": "NO_ARTIFACTS"},
        environment={"type": "ARM_CONTAINER", "image": "aws/codebuild/amazonlinux-aarch64-standard:3.0",
                     "compute_type": "BUILD_GENERAL1_SMALL",
                     "environment_variables": [{"name": "STAGE", "value": "nightly"}]},
        logs_config={"cloud_watch_logs": {"status": "ENABLED", "group_name": logs.log_group_name}},
        tags={"purpose": "nightly"})
    aws.scheduler.Schedule("trigger", name=f"nightly-{run}", schedule_expression="cron(0 3 * * ? *)",
                           state="DISABLED" if update else "ENABLED", flexible_time_window={"mode": "OFF"},
                           target={"arn": project.arn, "role_arn": role.arn, "input": "{}"})
    aws.secretsmanager.Secret("app-key", name=f"ci/app-key-{run}",
                              description="GitHub App key (value set out of band)" + (" v2" if update else ""))
    aws.budgets.Budget("budget", budget={
        "budget_name": f"nightly-{run}", "budget_type": "COST", "time_unit": "MONTHLY",
        "budget_limit": {"amount": 30 if update else 20, "unit": "USD"}},
        notifications_with_subscribers=[{
            "notification": {"notification_type": "ACTUAL", "comparison_operator": "GREATER_THAN",
                             "threshold": 80, "threshold_type": "PERCENTAGE"},
            "subscribers": [{"subscription_type": "EMAIL", "address": "nightly@example.com"}]}])
