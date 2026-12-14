"""The runner's IAM document (test-infra/policies.py): shape and limits.
IAM itself is not emulated by Floci; the first real nights check the rest."""

import json

import policies

ACCOUNT, REGION = "123456789012", "eu-west-1"


def doc():
    return policies.runner_policy(account=ACCOUNT, region=REGION, secret_name="buldoz-nightly/github-app",
                                  log_group="/buldoz/buldoz-nightly")


def statements(effect):
    return [s for s in doc()["Statement"] if s["Effect"] == effect]


def actions(statement):
    a = statement["Action"]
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
