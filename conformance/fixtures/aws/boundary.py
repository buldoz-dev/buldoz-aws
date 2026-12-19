"""M4 (buldoz-testinfra aws/bootstrap.cfn.yaml): an IAM role carrying a permissions
boundary, as the nightly runner carries the bootstrap's ceiling. `case` =
base (boundary `b1`) | update (`b2`) | none (no boundary) | empty."""
from buldoz import Config
from buldoz.providers import aws

config = Config()
case = config.get("case") or "base"
run = config.require("run")
aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))

if case != "empty":
    path = config.get("role_path") or "/"
    ceilings = {
        key: aws.iam.ManagedPolicy(key, managed_policy_name=f"ceiling-{key}-{run}", path=path, policy_document={
            "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": actions, "Resource": "*"}]})
        for key, actions in (("b1", "sqs:*"), ("b2", ["sqs:*", "s3:*"]))}
    boundary = {"base": ceilings["b1"].policy_arn, "update": ceilings["b2"].policy_arn}.get(case)
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                      "Principal": {"Service": "codebuild.amazonaws.com"}}]}
    aws.iam.Role("runner", role_name=f"runner-{run}", path=path, assume_role_policy_document=trust,
                 **({"permissions_boundary": boundary} if boundary is not None else {}))
