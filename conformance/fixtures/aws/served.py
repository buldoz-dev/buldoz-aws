"""DX audit A4: properties a first program needs that the native mappings now
serve — Lambda `vpc_config`, IAM Role `managed_policy_arns` and `policies`.
`case` = base | update (other subnet and groups, a policy document changed, one
policy and the attachment removed) | empty. Names carry the `run` config key."""
from buldoz import Config
from buldoz.providers import aws

config = Config()
case = config.get("case") or "base"
run = config.require("run")
aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))

if case != "empty":
    update = case == "update"
    vpc = aws.ec2.VPC("vpc", cidr_block="10.43.0.0/16")
    a = aws.ec2.Subnet("a", vpc_id=vpc.vpc_id, cidr_block="10.43.1.0/24")
    b = aws.ec2.Subnet("b", vpc_id=vpc.vpc_id, cidr_block="10.43.2.0/24")
    web = aws.ec2.SecurityGroup("web", group_name=f"web-{run}", group_description="web", vpc_id=vpc.vpc_id)
    db = aws.ec2.SecurityGroup("db", group_name=f"db-{run}", group_description="db", vpc_id=vpc.vpc_id)
    logs = aws.iam.ManagedPolicy("logs", managed_policy_name=f"logs-{run}", policy_document={
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Action": ["logs:PutLogEvents"], "Resource": "*"}]})
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                      "Principal": {"Service": "lambda.amazonaws.com"}}]}
    queue_action = "sqs:SendMessage" if update else "sqs:ReceiveMessage"
    policies = [{"policy_name": "queue", "policy_document": {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": queue_action, "Resource": "*"}]}}]
    if not update:
        policies.append({"policy_name": "s3", "policy_document": {"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "*"}]}})
    role = aws.iam.Role("fn-role", role_name=f"served-{run}", assume_role_policy_document=trust,
                        managed_policy_arns=[] if update else [logs.policy_arn], policies=policies)
    aws.lambda_.Function(
        "fn", function_name=f"served-{run}", role=role.arn, runtime="python3.12", handler="index.handler",
        code={"zip_file": "def handler(event, context):\n    return 1\n"},
        vpc_config={"subnet_ids": [b.subnet_id] if update else [a.subnet_id, b.subnet_id],
                    "security_group_ids": [web.group_id, db.group_id] if update else [web.group_id]})
