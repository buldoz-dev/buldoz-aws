"""The trust chain played end to end: the bootstrap's ceiling and deploy role
(bootstrap.cfn.yaml) and test-infra's documents (policies.py) evaluated
together, as IAM does, for each principal of the test account, against the
attack paths of the security review of 12-17 and the calls each principal
needs.

A small evaluator (``Principal.may``): an explicit deny anywhere wins; else
an allow is needed in the principal's own documents and, when it has one, in
its permissions boundary. It knows the parts of the policy language these
documents use (Action/NotAction, Resource/NotResource, ``*``/``?`` patterns,
the String/Arn operators, their negations matching an absent key). IAM itself
is not emulated by Floci: a real night checks the rest."""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import policies
import pytest
import yaml

ACCOUNT, REGION, PARTITION = "123456789012", "eu-north-1", "aws"
TEMPLATE = Path(__file__).resolve().parents[2] / "bootstrap.cfn.yaml"
IAM = f"arn:aws:iam::{ACCOUNT}"
CEILING_ARN = f"{IAM}:policy/buldoz-bootstrap-ceiling"
SECRET = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:buldoz-bootstrap/github-app-AbC123"
ROLE = f"{IAM}:role/buldoz-test/"
RUNNER, SCHEDULER = ROLE + policies.RUNNER_ROLE, ROLE + policies.SCHEDULER_ROLE
TEST_ROLE = ROLE + "bdzt-evil"
NIGHTLY = f"arn:aws:codebuild:{REGION}:{ACCOUNT}:project/{policies.NIGHTLY_PROJECT}"
DEPLOY_PROJECT = f"arn:aws:codebuild:{REGION}:{ACCOUNT}:project/{policies.DEPLOY_PROJECT}"
DEPLOY_SCHEDULE = f"arn:aws:scheduler:{REGION}:{ACCOUNT}:schedule/default/{policies.DEPLOY_SCHEDULE}"
LOG_GROUP = f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:{policies.LOG_GROUP}"
RUNNER_POLICY = f"{IAM}:policy/buldoz-test/{policies.RUNNER_POLICIES[0]}"


class _Cfn(yaml.SafeLoader):
    pass


def _tag(loader: yaml.SafeLoader, suffix: str, node: yaml.Node) -> Any:
    value = (loader.construct_scalar(node) if isinstance(node, yaml.ScalarNode)
             else loader.construct_sequence(node, deep=True) if isinstance(node, yaml.SequenceNode)
             else loader.construct_mapping(node, deep=True))
    return {"Ref": value} if suffix == "Ref" else {f"Fn::{suffix}": value}


_Cfn.add_multi_constructor("!", _tag)
REFS = {"AWS::Partition": PARTITION, "AWS::AccountId": ACCOUNT, "AWS::Region": REGION,
        "AWS::StackName": "buldoz-bootstrap", "Ceiling": CEILING_ARN, "GitHubAppSecret": SECRET,
        "StateBucket": f"buldoz-bootstrap-state-{ACCOUNT}", "StateBucket.Arn": f"arn:aws:s3:::buldoz-bootstrap-state-{ACCOUNT}",
        "DeployRole.Arn": f"{IAM}:role/buldoz-bootstrap-deploy", "DeployProject": DEPLOY_PROJECT,
        "DeployLogs.Arn": f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/buldoz/buldoz-bootstrap-deploy:*"}


def resolve(value: Any) -> Any:
    """The template's intrinsics, with this test's account and region."""
    if isinstance(value, list):
        return [resolve(v) for v in value]
    if isinstance(value, dict):
        if set(value) == {"Ref"}:
            return REFS.get(value["Ref"], f"<{value['Ref']}>")  # what the policies do not use
        if set(value) == {"Fn::GetAtt"}:
            name = value["Fn::GetAtt"] if isinstance(value["Fn::GetAtt"], str) else ".".join(value["Fn::GetAtt"])
            return REFS.get(name, f"<{name}>")
        if set(value) == {"Fn::FindInMap"}:
            return "mapped"
        if set(value) == {"Fn::Sub"}:
            text = value["Fn::Sub"]
            for key, ref in REFS.items():
                text = text.replace("${" + key + "}", ref)
            return text
        return {k: resolve(v) for k, v in value.items()}
    return value


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _like(pattern: str, value: str, case: bool = True) -> bool:
    if not case:
        pattern, value = pattern.lower(), value.lower()
    return fnmatch.fnmatchcase(value, pattern.replace("[", "[[]"))


def _condition(condition: dict[str, Any], context: dict[str, str]) -> bool:
    for operator, keys in condition.items():
        for key, wanted in keys.items():
            wanted, value = _list(wanted), context.get(key)
            if operator == "Null":
                if (value is None) != (str(wanted[0]).lower() == "true"):
                    return False
                continue
            negated = "Not" in operator
            if value is None:
                if not negated:
                    return False
                continue
            like = operator.replace("Not", "") in ("StringLike", "ArnLike", "ArnEquals")
            hit = any(_like(w, value) if like else w == value for w in wanted)
            if hit == negated:
                return False
    return True


def _applies(statement: dict[str, Any], action: str, resource: str, context: dict[str, str]) -> bool:
    if "Action" in statement:
        if not any(_like(a, action, case=False) for a in _list(statement["Action"])):
            return False
    elif any(_like(a, action, case=False) for a in _list(statement["NotAction"])):
        return False
    if "Resource" in statement:
        if not any(_like(r, resource) for r in _list(statement["Resource"])):
            return False
    elif any(_like(r, resource) for r in _list(statement["NotResource"])):
        return False
    return _condition(statement.get("Condition", {}), context)


@dataclass
class Principal:
    arn: str
    documents: list[dict[str, Any]]
    boundary: dict[str, Any] | None = None

    def may(self, action: str, resource: str = "*", **context: str) -> bool:
        context = {"aws:PrincipalArn": self.arn, "aws:RequestedRegion": REGION, **context}
        docs = [*self.documents, *([self.boundary] if self.boundary else [])]
        statements = [(d, s) for d in docs for s in d["Statement"] if _applies(s, action, resource, context)]
        if any(s["Effect"] == "Deny" for _, s in statements):
            return False
        allowed = {id(d) for d, s in statements if s["Effect"] == "Allow"}
        return any(id(d) in allowed for d in self.documents) and (
            self.boundary is None or id(self.boundary) in allowed)


@pytest.fixture(scope="module")
def template() -> dict[str, Any]:
    return resolve(yaml.load(TEMPLATE.read_text("utf-8"), Loader=_Cfn))  # noqa: S506 - SafeLoader subclass


@pytest.fixture(scope="module")
def ceiling(template) -> dict[str, Any]:
    document = template["Resources"]["Ceiling"]["Properties"]["PolicyDocument"]
    assert "${" not in json.dumps(document) and "<" not in json.dumps(document)  # every reference resolved
    return document


@pytest.fixture(scope="module")
def runner(ceiling) -> Principal:
    return Principal(RUNNER, [
        policies.runner_policy(account=ACCOUNT, region=REGION, secret_arn=SECRET, log_group=policies.LOG_GROUP,
                               ceiling_arn=CEILING_ARN),
        policies.runner_infra_policy(account=ACCOUNT, region=REGION)], ceiling)


@pytest.fixture(scope="module")
def test_role(ceiling) -> Principal:
    """A role the tests could create: under the test path, the ceiling as its
    boundary (it cannot be created otherwise), and a policy allowing everything."""
    return Principal(TEST_ROLE, [{"Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]}], ceiling)


@pytest.fixture(scope="module")
def scheduler(ceiling) -> Principal:
    return Principal(SCHEDULER, [policies.scheduler_policy(account=ACCOUNT, region=REGION)], ceiling)


@pytest.fixture(scope="module")
def deploy(template) -> Principal:
    (policy,) = template["Resources"]["DeployRole"]["Properties"]["Policies"]
    assert "${" not in json.dumps(policy) and "<" not in json.dumps(policy)
    return Principal(f"{IAM}:role/buldoz-bootstrap-deploy", [policy["PolicyDocument"]])


def test_the_ceiling_fits_a_managed_policy(ceiling):
    assert len(json.dumps(ceiling, separators=(",", ":"))) < 6144  # characters, whitespace excluded


# What the review found (12-17): a bounded role with an inline "*" policy reaching the
# unbounded deploy role through test-infra's own roles, schedule or projects.
ATTACKS = [
    ("iam:PutRolePolicy", SCHEDULER, {}),  # give the scheduler role more
    ("iam:UpdateAssumeRolePolicy", SCHEDULER, {}),  # ...or trust a test role, then:
    ("sts:AssumeRole", SCHEDULER, {}),  # be it, and StartBuild the deploy with another buildspec
    ("sts:AssumeRole", RUNNER, {}),
    ("iam:AttachRolePolicy", SCHEDULER, {"iam:PolicyARN": f"{IAM}:policy/buldoz-test/bdzt-p"}),
    ("iam:PassRole", SCHEDULER, {"iam:PassedToService": "scheduler.amazonaws.com"}),  # a bdzt schedule as it
    ("iam:PassRole", RUNNER, {"iam:PassedToService": "codebuild.amazonaws.com"}),  # a bdzt project as the runner
    ("iam:PassRole", RUNNER, {"iam:PassedToService": "lambda.amazonaws.com"}),
    ("iam:CreatePolicyVersion", RUNNER_POLICY, {}),
    ("iam:DeleteRolePermissionsBoundary", RUNNER, {}),
    ("iam:AttachRolePolicy", TEST_ROLE, {"iam:PolicyARN": RUNNER_POLICY}),  # the runner's App key, elsewhere
    ("iam:CreateRole", ROLE + "buldoz-nightly-x", {"iam:PermissionsBoundary": CEILING_ARN}),
    ("iam:CreateRole", ROLE + "bdzt-free", {}),  # without the ceiling
    ("scheduler:UpdateSchedule", DEPLOY_SCHEDULE, {}),
    ("scheduler:DeleteSchedule", DEPLOY_SCHEDULE, {}),
    ("scheduler:CreateSchedule", f"arn:aws:scheduler:{REGION}:{ACCOUNT}:schedule/default/buldoz-nightly-x", {}),
    ("codebuild:StartBuild", DEPLOY_PROJECT, {}),
    ("codebuild:UpdateProject", DEPLOY_PROJECT, {}),
    ("codebuild:StartBuild", NIGHTLY, {}),  # with a buildspec override, as the runner
    ("codebuild:UpdateProject", NIGHTLY, {}),
    ("logs:DeleteLogGroup", LOG_GROUP, {}),
    ("iam:UpdateAssumeRolePolicy", TEST_ROLE, {}),  # open a test role to another account later
    ("s3:PutBucketPolicy", "arn:aws:s3:::bdzt-bucket", {}),
    ("kms:PutKeyPolicy", f"arn:aws:kms:{REGION}:{ACCOUNT}:key/k", {}),
    ("kms:CreateGrant", f"arn:aws:kms:{REGION}:{ACCOUNT}:key/k", {}),  # a grant not made by Lambda
    ("lambda:AddPermission", f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:bdzt-f", {"lambda:Principal": "210987654321"}),
]


@pytest.mark.parametrize(("action", "resource", "context"), ATTACKS, ids=[f"{a}:{r.rsplit(':', 1)[-1]}"
                                                                         for a, r, _ in ATTACKS])
def test_no_bounded_role_takes_an_attack_step(runner, test_role, scheduler, action, resource, context):
    principals = [runner, test_role, scheduler]
    if (action, resource) == ("codebuild:StartBuild", DEPLOY_PROJECT):
        principals.remove(scheduler)  # its one job: what the others must not reach is the scheduler role
    for principal in principals:
        assert not principal.may(action, resource, **context), (principal.arn, action, resource)


def test_a_test_role_cannot_read_the_app_key_nor_write_the_nightlys_logs(runner, test_role):
    assert runner.may("secretsmanager:GetSecretValue", SECRET)
    assert runner.may("logs:PutLogEvents", f"{LOG_GROUP}:log-stream:s")
    assert not test_role.may("secretsmanager:GetSecretValue", SECRET)
    assert not test_role.may("logs:PutLogEvents", f"{LOG_GROUP}:log-stream:s")


def test_the_bounded_roles_still_do_their_work(runner, test_role, scheduler):
    bucket = "arn:aws:s3:::bdzt-bucket"
    assert runner.may("iam:CreateRole", ROLE + "bdzt-role", **{"iam:PermissionsBoundary": CEILING_ARN})
    assert runner.may("iam:PutRolePolicy", ROLE + "bdzt-role")
    assert runner.may("iam:PassRole", ROLE + "bdzt-role", **{"iam:PassedToService": "lambda.amazonaws.com"})
    assert runner.may("sqs:CreateQueue", f"arn:aws:sqs:{REGION}:{ACCOUNT}:bdzt-q")
    assert runner.may("s3:CreateBucket", bucket)
    assert runner.may("lambda:AddPermission", f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:bdzt-f",
                      **{"lambda:Principal": "sqs.amazonaws.com"})
    assert runner.may("codebuild:BatchGetBuilds", NIGHTLY) and runner.may("iam:GetRole", SCHEDULER)
    assert runner.may("scheduler:GetSchedule", DEPLOY_SCHEDULE)
    assert test_role.may("sqs:CreateQueue", f"arn:aws:sqs:{REGION}:{ACCOUNT}:anything")  # capped, not denied
    assert scheduler.may("codebuild:StartBuild", DEPLOY_PROJECT)
    # Lambda's own grant on aws/lambda for environment variables, made with the caller's
    # credentials: the key policy allows it, so only the ceiling could stop it (night of 12-18)
    assert test_role.may("kms:CreateGrant", f"arn:aws:kms:{REGION}:{ACCOUNT}:key/aws-lambda",
                         **{"kms:ViaService": f"lambda.{REGION}.amazonaws.com"})
    assert not runner.may("sqs:CreateQueue", f"arn:aws:sqs:eu-west-1:{ACCOUNT}:bdzt-q",
                          **{"aws:RequestedRegion": "eu-west-1"})


def test_the_deploy_role_still_manages_test_infra(deploy):
    """The deploy role carries no boundary: the ceiling's hands-off does not reach it."""
    assert deploy.may("iam:CreatePolicyVersion", RUNNER_POLICY)
    assert deploy.may("iam:UpdateAssumeRolePolicy", SCHEDULER)
    assert deploy.may("iam:CreateRole", RUNNER, **{"iam:PermissionsBoundary": CEILING_ARN})
    assert deploy.may("iam:PassRole", RUNNER, **{"iam:PassedToService": "codebuild.amazonaws.com"})
    assert deploy.may("codebuild:UpdateProject", NIGHTLY) and deploy.may("codebuild:StartBuild", NIGHTLY)
    assert deploy.may("scheduler:UpdateSchedule", DEPLOY_SCHEDULE)
    assert deploy.may("logs:PutRetentionPolicy", LOG_GROUP)
    assert deploy.may("codebuild:BatchGetBuilds", NIGHTLY)  # deploy.py nightly_running
    assert not deploy.may("iam:CreateRole", ROLE + "x")  # never without the ceiling
    assert not deploy.may("codebuild:UpdateProject", DEPLOY_PROJECT)


def test_the_evaluator_reads_negations_and_absent_keys():
    deny = {"Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"},
                          {"Effect": "Deny", "Action": "iam:CreateRole", "Resource": "*",
                           "Condition": {"StringNotEquals": {"iam:PermissionsBoundary": "b"}}}]}
    p = Principal("arn:aws:iam::1:role/r", [deny])
    assert not p.may("iam:CreateRole") and p.may("iam:CreateRole", **{"iam:PermissionsBoundary": "b"})
    assert p.may("IAM:createrole", **{"iam:PermissionsBoundary": "b"})  # actions ignore case
    bounded = Principal("arn:aws:iam::1:role/r", [deny], {"Statement": [
        {"Effect": "Allow", "Action": "s3:*", "Resource": "*"}]})
    assert bounded.may("s3:GetObject", "arn:aws:s3:::b/k") and not bounded.may("sqs:CreateQueue")
