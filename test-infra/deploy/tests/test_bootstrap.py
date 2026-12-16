"""bootstrap.cfn.yaml: the IAM limits the trust chain rests on, read from the
template itself (a YAML loader that knows CloudFormation's short tags).
cfn-lint checks the template's syntax and types (README § Checks)."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

INFRA = Path(__file__).resolve().parents[2]
TEMPLATE = INFRA / "bootstrap.cfn.yaml"
CEILING_NAME = "buldoz-bootstrap-ceiling"


class CfnLoader(yaml.SafeLoader):
    """``!Ref x`` → ``{"Ref": x}``, ``!GetAtt a.b`` → ``{"Fn::GetAtt": [a, b]}``,
    ``!Sub``/``!Equals``/… → ``{"Fn::Sub": …}``."""


def _tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.ScalarNode):
        value: Any = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    if suffix == "Ref":
        return {"Ref": value}
    if suffix == "GetAtt" and isinstance(value, str):
        value = value.split(".", 1)
    return {f"Fn::{suffix}": value}


CfnLoader.add_multi_constructor("!", _tag)


@pytest.fixture(scope="module")
def template() -> dict[str, Any]:
    return yaml.load(TEMPLATE.read_text("utf-8"), Loader=CfnLoader)  # noqa: S506 - SafeLoader subclass


def statements(policy: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["Sid"]: s for s in policy["Statement"] if "Sid" in s}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def sub(value: Any) -> str:
    """The text of a ``!Sub`` (or a plain string)."""
    return value["Fn::Sub"] if isinstance(value, dict) and "Fn::Sub" in value else value


@pytest.fixture(scope="module")
def ceiling(template) -> dict[str, dict[str, Any]]:
    return statements(template["Resources"]["Ceiling"]["Properties"]["PolicyDocument"])


@pytest.fixture(scope="module")
def deploy(template) -> dict[str, dict[str, Any]]:
    role = template["Resources"]["DeployRole"]["Properties"]
    (policy,) = role["Policies"]
    return statements(policy["PolicyDocument"])


def test_no_account_id_nor_address_inside():
    text = TEMPLATE.read_text("utf-8")
    assert not re.search(r"(?<![\d.])\d{12}(?!\d)", text)
    assert not re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}", text)


def test_the_region_is_the_accounts(template):
    """No region written anywhere: an AWS project account has one assigned region
    (eu-north-1 for Europe), and the ceiling pins whatever region the stack is in."""
    assert "Rules" not in template
    assert not re.search(r"\b(?:eu|us|ap|sa|ca|me|af|il|mx)-[a-z]+-\d\b", TEMPLATE.read_text("utf-8"))


def test_build_machines_follow_build_arch(template):
    env = template["Resources"]["DeployProject"]["Properties"]["Environment"]
    assert env["Type"] == {"Fn::FindInMap": ["Build", {"Ref": "BuildArch"}, "Type"]}
    assert env["Image"] == {"Fn::FindInMap": ["Build", {"Ref": "BuildArch"}, "Image"]}
    assert template["Parameters"]["BuildArch"]["Default"] == "x86"
    names = {v["Name"]: v["Value"] for v in env["EnvironmentVariables"]}
    assert names["BULDOZ_CONFIG_BUILD_ARCH"] == {"Ref": "BuildArch"}


def test_the_ceiling_keeps_the_account_public_access_block(template):
    statements = template["Resources"]["Ceiling"]["Properties"]["PolicyDocument"]["Statement"]
    (account,) = [s for s in statements if s.get("Sid") == "NotTheAccount"]
    assert account["Effect"] == "Deny" and "s3:PutAccountPublicAccessBlock" in account["Action"]


def test_the_deploy_buildspec_is_the_file_verbatim(template):
    embedded = template["Resources"]["DeployProject"]["Properties"]["Source"]["BuildSpec"]
    assert embedded == (INFRA / "deploy" / "buildspec.yml").read_text("utf-8"), (
        "bootstrap.cfn.yaml embeds test-infra/deploy/buildspec.yml: copy the file into the BuildSpec block "
        "(indented 10 spaces), then update the stack")


def test_state_bucket(template):
    bucket = template["Resources"]["StateBucket"]
    assert bucket["DeletionPolicy"] == bucket["UpdateReplacePolicy"] == "Retain"
    props = bucket["Properties"]
    assert props["VersioningConfiguration"] == {"Status": "Enabled"}
    (rule,) = props["BucketEncryption"]["ServerSideEncryptionConfiguration"]
    assert rule["ServerSideEncryptionByDefault"] == {"SSEAlgorithm": "AES256"}  # the Buldoz S3 store requires it
    assert all(props["PublicAccessBlockConfiguration"].values()) and len(props["PublicAccessBlockConfiguration"]) == 4


def test_every_bootstrap_name_carries_the_prefix(template):
    names = {
        "StateBucket": "BucketName", "Ceiling": "ManagedPolicyName", "DeployRole": "RoleName",
        "DeployLogs": "LogGroupName", "DeployProject": "Name", "GitHubAppSecret": "Name"}
    for logical, key in names.items():
        name = sub(template["Resources"][logical]["Properties"][key])
        assert name.lstrip("/").removeprefix("buldoz/").startswith("buldoz-bootstrap"), (logical, name)
    # No AWS::Budgets::Budget: not a CloudFormation type in every region (refused in
    # eu-north-1, 12-15); the budget is made by hand (README § 2b), under the same prefix.
    assert not any(r["Type"].startswith("AWS::Budgets::") for r in template["Resources"].values())


def test_the_secret_value_is_never_managed(template):
    props = template["Resources"]["GitHubAppSecret"]["Properties"]
    assert not {"SecretString", "GenerateSecretString"} & set(props)


def test_ceiling_allows_broadly_and_denies_the_limits(ceiling):
    assert ceiling["Everything"] == {"Sid": "Everything", "Effect": "Allow", "Action": "*", "Resource": "*"}
    assert all(s["Effect"] == "Deny" for sid, s in ceiling.items() if sid != "Everything")

    region = ceiling["ThisRegionOnly"]
    assert region["Condition"] == {"StringNotEquals": {"aws:RequestedRegion": {"Ref": "AWS::Region"}}}
    assert {"iam:*", "sts:*"} <= set(region["NotAction"])  # global services only

    account = set(ceiling["NotTheAccount"]["Action"])
    assert {"organizations:*", "account:*", "billing:*", "aws-portal:*", "support:*", "sso:*",
            "identitystore:*"} <= account

    iam = ceiling["IamWritesUnderTestPathOnly"]
    assert {"iam:Create*", "iam:Put*", "iam:Attach*", "iam:Update*", "iam:PassRole"} <= set(iam["Action"])
    assert [sub(r).rsplit(":", 1)[-1] for r in iam["NotResource"]] == [
        "role/buldoz-test/*", "policy/buldoz-test/*", "instance-profile/buldoz-test/*"]

    assert {"iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile"} <= set(
        ceiling["NoUsersNorKeys"]["Action"])
    assert "iam:DeleteRolePermissionsBoundary" in ceiling["BoundariesStay"]["Action"]
    only = ceiling["OnlyThisBoundary"]
    assert "iam:PutRolePermissionsBoundary" in only["Action"]
    assert sub(only["Condition"]["StringNotEquals"]["iam:PermissionsBoundary"]).endswith(f":policy/{CEILING_NAME}")


def _bootstrap_resources(statement: dict[str, Any]) -> set[str]:
    """The services of the statement's resources (``arn:${AWS::Partition}:<service>:…``)."""
    return {sub(r).removeprefix("arn:${AWS::Partition}:").split(":", 1)[0] for r in statement["Resource"]}


def test_ceiling_propagates_to_every_role_a_bounded_role_creates(ceiling):
    """Roles the runner (or the tests) create carry the ceiling too: whatever
    policies they get later, trusting and assuming them escapes nothing."""
    bounded = ceiling["EveryNewRoleBounded"]
    assert bounded["Effect"] == "Deny" and bounded["Action"] == "iam:CreateRole" and bounded["Resource"] == "*"
    (operator, condition), = bounded["Condition"].items()
    assert operator == "StringNotEquals"  # an absent boundary matches too: denied
    assert sub(condition["iam:PermissionsBoundary"]) == \
        f"arn:${{AWS::Partition}}:iam::${{AWS::AccountId}}:policy/{CEILING_NAME}"


def test_the_ceiling_cannot_be_changed_by_what_it_bounds(template, ceiling):
    """The ceiling's own ARN falls under HandsOffTheBootstrap: no new or default
    version, no deletion, by any bounded role (nor by the deploy role)."""
    name = template["Resources"]["Ceiling"]["Properties"]["ManagedPolicyName"]
    arn = f"arn:${{AWS::Partition}}:iam::${{AWS::AccountId}}:policy/{name}"
    patterns = [sub(r) for r in ceiling["HandsOffTheBootstrap"]["Resource"]]
    assert any(fnmatch.fnmatchcase(arn, p) for p in patterns), patterns
    assert not {"iam:CreatePolicyVersion", "iam:SetDefaultPolicyVersion", "iam:DeletePolicy"} & set(
        ceiling["HandsOffTheBootstrap"]["NotAction"])


def test_ceiling_keeps_the_bootstrap_out_of_reach(ceiling):
    hands_off = ceiling["HandsOffTheBootstrap"]
    allowed = hands_off["NotAction"]
    assert allowed[:3] == ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret", "codebuild:StartBuild"]
    # then only the reads listing a type makes on each object (bucket configuration,
    # never its objects): no write, no object read, no secret value but the App key's
    reads = allowed[3:]
    assert all(a.split(":")[1].startswith(("Get", "List", "View", "BatchGet")) for a in reads), reads
    assert not {"s3:GetObject", "s3:GetObjectVersion", "s3:GetBucketPolicy", "s3:GetBucketAcl"} & set(reads)
    assert {"s3:ListBucket", "s3:GetBucketTagging", "iam:GetRole", "iam:ListRoleTags",
            "codebuild:BatchGetProjects", "budgets:ViewBudget"} <= set(reads)
    assert _bootstrap_resources(hands_off) == {
        "cloudformation", "s3", "iam", "codebuild", "logs", "scheduler", "secretsmanager", "budgets"}
    assert all("buldoz-bootstrap" in sub(r) or "${AWS::StackName}" in sub(r) for r in hands_off["Resource"])


def test_only_test_infras_scheduler_role_starts_the_deploy(template, ceiling):
    deny = ceiling["OnlyTheScheduleStartsTheDeploy"]
    assert deny["Effect"] == "Deny" and deny["Action"] == "codebuild:StartBuild"
    assert sub(deny["Resource"]).endswith(":project/buldoz-bootstrap-*")
    (principal,) = deny["Condition"]["ArnNotEquals"]["aws:PrincipalArn"].values()
    assert principal.endswith(":role/buldoz-test/buldoz-nightly-scheduler")
    assert not any(r["Type"] == "AWS::Scheduler::Schedule" for r in template["Resources"].values())
    assert not {"ScheduleExpression", "ScheduleTimezone"} & set(template["Parameters"])


def test_deploy_creates_roles_only_with_the_ceiling(deploy):
    bounded = deploy["BoundedRoles"]
    assert set(bounded["Action"]) == {"iam:CreateRole", "iam:PutRolePermissionsBoundary"}
    assert bounded["Condition"] == {"StringEquals": {"iam:PermissionsBoundary": {"Ref": "Ceiling"}}}
    deny = deploy["NoRoleWithoutTheCeiling"]
    assert deny["Effect"] == "Deny" and deny["Resource"] == "*"
    assert deny["Condition"] == {"StringNotEquals": {"iam:PermissionsBoundary": {"Ref": "Ceiling"}}}
    assert {"iam:DeleteRolePermissionsBoundary", "iam:CreateUser", "iam:CreateAccessKey"} <= set(
        deploy["NoBoundaryRemovalNorUsers"]["Action"])


def test_deploy_writes_only_the_stacks_names(deploy):
    for sid, statement in deploy.items():
        if statement["Effect"] != "Allow" or sid == "Read":
            continue
        actions = as_list(statement["Action"])
        for resource in as_list(statement["Resource"]):
            text = sub(resource) if not isinstance(resource, dict) or "Fn::Sub" in resource else str(resource)
            if any(a.startswith("iam:") for a in actions):
                assert ":role/buldoz-test/buldoz-nightly-" in text or ":policy/buldoz-test/buldoz-nightly-" in text, sid
            elif any(a.startswith(("codebuild:", "scheduler:")) for a in actions):
                assert "/buldoz-nightly-" in text, sid
            elif sid == "NightlyLogGroups":
                assert text.endswith("log-group:/buldoz/buldoz-nightly*"), sid
    assert deploy["AttachOwnPoliciesOnly"]["Condition"]["ArnLike"]["iam:PolicyARN"]["Fn::Sub"].endswith(
        ":policy/buldoz-test/buldoz-nightly-*")
    assert deploy["PassRunnerRoles"]["Condition"] == {"StringEquals": {"iam:PassedToService": [
        "codebuild.amazonaws.com", "scheduler.amazonaws.com"]}}
    assert all(a.split(":")[1].startswith(("Get", "List", "Describe", "BatchGet")) for a in deploy["Read"]["Action"])


def test_deploy_cannot_change_the_bootstrap(deploy, ceiling):
    hands_off = deploy["HandsOffTheBootstrap"]
    assert hands_off["Effect"] == "Deny"
    assert hands_off["Resource"] == ceiling["HandsOffTheBootstrap"]["Resource"]
    allowed = set(hands_off["NotAction"])
    writes = {a for a in allowed if not a.split(":")[1].startswith(("Get", "List", "Describe", "BatchGet"))}
    # the store's objects and the build's own log lines: nothing else is written
    assert writes == {"s3:PutObject", "s3:DeleteObject", "logs:CreateLogStream", "logs:PutLogEvents"}


def test_deploy_role_trusts_only_its_project(template):
    (trust,) = template["Resources"]["DeployRole"]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "codebuild.amazonaws.com"}
    condition = trust["Condition"]["StringEquals"]
    assert condition["aws:SourceAccount"] == {"Ref": "AWS::AccountId"}
    assert sub(condition["aws:SourceArn"]).endswith(":project/buldoz-bootstrap-deploy")


def test_deploy_project_feeds_the_program(template):
    env = {v["Name"]: v["Value"] for v in
           template["Resources"]["DeployProject"]["Properties"]["Environment"]["EnvironmentVariables"]}
    assert env["BULDOZ_CONFIG_CEILING_ARN"] == {"Ref": "Ceiling"}
    assert env["BULDOZ_CONFIG_GITHUB_APP_SECRET_ARN"] == env["GITHUB_APP_SECRET"] == {"Ref": "GitHubAppSecret"}
    assert sub(env["BULDOZ_STORE"]) == "s3://${StateBucket}/test-infra?region=${AWS::Region}"
    program = (INFRA / "main.py").read_text("utf-8")
    for key in ("ceiling_arn", "github_app_secret_arn"):
        assert f'config.require("{key}")' in program and f"BULDOZ_CONFIG_{key.upper()}" in env


def test_outputs(template):
    assert {"StateBucket", "StoreUrl", "CeilingArn", "DeployProject", "GitHubAppSecretArn"} <= set(
        template["Outputs"])


def test_the_reader_role_only_reads(template):
    resources = template["Resources"]
    assert not any(r["Type"] in {"AWS::IAM::User", "AWS::IAM::AccessKey", "AWS::IAM::LoginProfile"}
                   for r in resources.values())
    role = resources["ReaderRole"]["Properties"]
    assert role["RoleName"] == "buldoz-bootstrap-reader"  # under both hands-off denies
    (trust,) = role["AssumeRolePolicyDocument"]["Statement"]
    assert sub(trust["Principal"]["AWS"]).endswith(":root") and trust["Action"] == "sts:AssumeRole"
    assert [sub(arn).rsplit("/", 1)[1] for arn in role["ManagedPolicyArns"]] == ["ReadOnlyAccess"]
    (policy,) = role["Policies"]
    (deny,) = policy["PolicyDocument"]["Statement"]
    assert deny["Effect"] == "Deny" and "secretsmanager:GetSecretValue" in deny["Action"]
