"""CodeBuild project members removed from a program leave the cloud (mapping-format
O-20): `case` = base (privileged mode, two environment variables) | update (both
dropped but one variable) | vars (two variables, nothing else nested to change) |
no-vars (every variable dropped, nothing else) | s3 (an S3 source) | s3-no-location
(only its location dropped) | empty. Names carry the `run` config key; the role the
`role_path` and `role_boundary` of the target."""
from buldoz import Config
from buldoz.providers import aws

config = Config()
case = config.get("case") or "base"
run = config.require("run")
aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))

if case != "empty":
    boundary = config.get("role_boundary")  # the ceiling on real AWS (conformance/aws/conftest.py)
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                      "Principal": {"Service": "codebuild.amazonaws.com"}}]}
    role = aws.iam.Role("cb-role", role_name=f"cb-{run}", path=config.get("role_path") or "/",
                        assume_role_policy_document=trust, **({"permissions_boundary": boundary} if boundary else {}))
    variables = [{"name": "STAGE", "value": "test"}]
    extra = {}
    if case in ("base", "vars"):
        variables.append({"name": "LEVEL", "value": "debug"})
    if case == "base":
        extra = {"privileged_mode": True}
    if case != "no-vars":
        extra["environment_variables"] = variables
    source = {"type": "NO_SOURCE", "build_spec": "version: 0.2\nphases:\n  build:\n    commands: [echo ok]\n"}
    if case.startswith("s3"):
        source["type"] = "S3"
        if case != "s3-no-location":
            source["location"] = f"bdzt-src-{run}/src.zip"
    aws.codebuild.Project(
        "build", name=f"cb-{run}", service_role=role.arn, artifacts={"type": "NO_ARTIFACTS"}, source=source,
        environment={"type": "LINUX_CONTAINER", "image": "aws/codebuild/amazonlinux-x86_64-standard:5.0",
                     "compute_type": "BUILD_GENERAL1_SMALL", **extra})
