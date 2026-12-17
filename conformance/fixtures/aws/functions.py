"""Lambda (docs/plan/m2-lambda.md): a function with its role and managed policy,
a queue feeding it (event source mapping) and a permission letting a service
invoke it. `case` = base | update | role (the role and its policy only) |
empty; `reserved` (Floci) adds reserved concurrency in the update. Names carry
the `run` config key; roles the `role_path` and `role_boundary` of the target."""
from buldoz import Config
from buldoz.providers import aws

config = Config()
case = config.get("case") or "base"
run = config.require("run")
aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))

SOURCE = {
    "base": "def handler(event, context):\n    return {'ok': True}\n",
    "update": "def handler(event, context):\n    return {'ok': True, 'version': 2}\n",
}

if case != "empty":
    update = case == "update"
    boundary = config.get("role_boundary")  # the ceiling on real AWS (conformance/aws/conftest.py)
    path = config.get("role_path") or "/"
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                      "Principal": {"Service": "lambda.amazonaws.com"}}]}
    role = aws.iam.Role("fn-role", role_name=f"fn-{run}", path=path, assume_role_policy_document=trust,
                        **({"permissions_boundary": boundary} if boundary else {}))
    queue = aws.sqs.Queue("jobs", queue_name=f"jobs-{run}", visibility_timeout=60)
    aws.iam.ManagedPolicy("fn-policy", managed_policy_name=f"fn-{run}", path=path, roles=[role.role_name],
                          policy_document={"Version": "2012-10-17", "Statement": [
                              {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream",
                                                             "logs:PutLogEvents"], "Resource": "*"},
                              {"Effect": "Allow", "Action": ["sqs:ReceiveMessage", "sqs:DeleteMessage",
                                                             "sqs:GetQueueAttributes"], "Resource": queue.arn}]})

if case in ("base", "update"):
    extra = {"reserved_concurrent_executions": 2} if update and config.get("reserved") else {}
    fn = aws.lambda_.Function(
        "fn", function_name=f"fn-{run}", role=role.arn, runtime="python3.12", handler="index.handler",
        code={"zip_file": SOURCE[case]}, memory_size=256 if update else 128, description="worker",
        environment={"variables": {"STAGE": "test", "LEVEL": "debug" if update else "info"}},
        tags={"team": "lambda"}, **extra)
    aws.lambda_.Permission("fn-invoke", function_name=fn.function_name, action="lambda:InvokeFunction",
                           principal="events.amazonaws.com", source_account=aws_config.require("account"))
    aws.lambda_.EventSourceMapping("fn-jobs", function_name=fn.arn, event_source_arn=queue.arn,
                                   batch_size=7 if update else 5)
