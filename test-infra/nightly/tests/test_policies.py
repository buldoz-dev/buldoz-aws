"""The runner's IAM document (test-infra/policies.py): shape and limits.
IAM itself is not emulated by Floci; the first real nights check the rest."""

import json

import policies

ACCOUNT, REGION = "123456789012", "eu-west-1"
CEILING = f"arn:aws:iam::{ACCOUNT}:policy/buldoz-bootstrap-ceiling"
SECRET = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:buldoz-bootstrap/github-app-AbC123"


def doc():
    return policies.runner_policy(account=ACCOUNT, region=REGION, secret_arn=SECRET, log_group="/buldoz/buldoz-nightly",
                                  ceiling_arn=CEILING)


def statements(effect):
    return [s for s in doc()["Statement"] if s["Effect"] == effect]


def actions(statement):
    a = statement.get("Action", [])  # a NotAction statement names no action
    return [a] if isinstance(a, str) else a


def test_document_is_valid_json_under_the_size_limit():
    text = json.dumps(doc(), separators=(",", ":"))
    assert len(text) < 6144  # managed policy limit (characters, whitespace excluded)
    assert len({s["Sid"] for s in doc()["Statement"]}) == len(doc()["Statement"])


def test_no_allow_grants_escalation_or_wildcard_iam():
    allowed = {a for s in statements("Allow") for a in actions(s)}
    assert not allowed & set(policies.ESCALATION)
    assert not any(a in ("*", "iam:*") or a.startswith(("iam:Attach", "iam:Put", "iam:Create")) and a != "iam:CreateRole"
                   for a in allowed)
    denied = {a for s in statements("Deny") for a in actions(s)}
    assert set(policies.ESCALATION) <= denied


def test_roles_only_under_the_test_path_and_names_under_the_prefix():
    by_sid = {s["Sid"]: s for s in doc()["Statement"]}
    assert by_sid["RolesUnderTest"]["Resource"] == f"arn:aws:iam::{ACCOUNT}:role/buldoz-test/*"
    assert by_sid["QueuesUnderTest"]["Resource"] == f"arn:aws:sqs:{REGION}:{ACCOUNT}:*bdzt*"
    assert all("bdzt" in r for r in by_sid["BucketsUnderTest"]["Resource"])
    for sid in ("Ec2UnderTest", "CloudControl"):
        assert by_sid[sid]["Condition"] == {"StringEquals": {"aws:RequestedRegion": REGION}}


def test_every_wildcard_resource_allow_is_read_only_or_region_bound():
    for s in statements("Allow"):
        if s["Resource"] == "*" and "Condition" not in s:
            assert all(a.split(":")[1].startswith(("Get", "List", "Describe")) for a in actions(s)), s["Sid"]


def test_trust_is_bound_to_the_account():
    t = policies.trust("codebuild.amazonaws.com", ACCOUNT)["Statement"][0]
    assert t["Principal"] == {"Service": "codebuild.amazonaws.com"}
    assert t["Condition"] == {"StringEquals": {"aws:SourceAccount": ACCOUNT}}


def test_the_runner_cannot_touch_its_own_role_and_policy():
    """The runner lives under /buldoz-test/ like the roles the tests create: the
    deny names it there."""
    by_sid = {s["Sid"]: s for s in doc()["Statement"]}
    hands_off = by_sid["HandsOffTheInfrastructure"]
    # everything but reads: listing roles (rebuild, the sweep) reads the runner's too
    assert "Action" not in hands_off and hands_off["NotAction"] == ["iam:Get*", "iam:List*"]
    assert hands_off["Resource"] == [f"arn:aws:iam::{ACCOUNT}:role/buldoz-test/buldoz-nightly-*",
                                     f"arn:aws:iam::{ACCOUNT}:policy/buldoz-test/buldoz-nightly-*"]
    assert by_sid["GitHubApp"]["Resource"] == SECRET


def test_listed_types_are_readable_whole():
    """A list reads every object of its type (by_owner): roles anywhere, every
    bucket's configuration, topics and keys of the region, reads only."""
    by_sid = {s["Sid"]: s for s in doc()["Statement"]}
    assert {"iam:ListRoles", "iam:GetRole", "iam:ListRoleTags", "kms:ListKeys", "sns:ListTopics"} <= set(
        by_sid["Read"]["Action"])
    assert by_sid["ListedBucketsRead"]["Resource"] == "arn:aws:s3:::*"
    assert all(a.startswith(("s3:Get", "s3:List")) for a in by_sid["ListedBucketsRead"]["Action"])
    assert all(a.split(":")[1].startswith(("Get", "List")) for a in by_sid["ListedTopicsRead"]["Action"])


def test_keys_and_topics_under_test_cannot_be_shared():
    """KMS keys are bounded by region (no name), topics by the prefix; neither
    resource policy can be opened to other accounts."""
    by_sid = {s["Sid"]: s for s in doc()["Statement"]}
    assert by_sid["KeysUnderTest"]["Condition"] == {"StringEquals": {"aws:RequestedRegion": REGION}}
    assert by_sid["TopicsUnderTest"]["Resource"] == f"arn:aws:sns:{REGION}:{ACCOUNT}:*bdzt*"
    allowed = {a for s in statements("Allow") for a in actions(s)}
    assert not allowed & {"kms:PutKeyPolicy", "kms:CreateGrant", "kms:Decrypt", "kms:Encrypt", "sns:AddPermission",
                          "kms:*", "sns:*"}


def test_trust_can_name_one_source():
    t = policies.trust("codebuild.amazonaws.com", ACCOUNT, source_arn="arn:aws:codebuild:eu-west-1:1:project/p")
    assert t["Statement"][0]["Condition"] == {"StringEquals": {
        "aws:SourceAccount": ACCOUNT, "aws:SourceArn": "arn:aws:codebuild:eu-west-1:1:project/p"}}


def test_roles_the_tests_create_carry_the_ceiling():
    bounded = {s["Sid"]: s for s in doc()["Statement"]}["TestRolesBounded"]
    assert bounded["Effect"] == "Deny" and bounded["Action"] == "iam:CreateRole"
    assert bounded["Condition"] == {"StringNotEquals": {"iam:PermissionsBoundary": CEILING}}


def test_the_scheduler_only_starts_the_deploy():
    document = policies.scheduler_policy(account="123456789012", region="eu-north-1")
    (statement,) = document["Statement"]
    assert statement["Effect"] == "Allow" and statement["Action"] == "codebuild:StartBuild"
    assert statement["Resource"] == "arn:aws:codebuild:eu-north-1:123456789012:project/buldoz-bootstrap-deploy"
    assert policies.SCHEDULER_ROLE.startswith(policies.INFRA + "-")  # under the runner's hands-off deny
