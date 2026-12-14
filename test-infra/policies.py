"""IAM documents of the test infrastructure (docs/plan/m4-real-aws.md
§ Security), as plain functions so they are unit-tested without a synth.

The nightly runner (the CodeBuild project's role) may:

- create, change and delete the types under test, in the test region only;
- for name-scoped services, only names carrying the test prefix (``bdzt``);
- create roles only under ``/buldoz-test/``, and never give a role any
  permission: no policy attach/put, no boundary change, no policy creation,
  no ``iam:PassRole``, no ``sts:AssumeRole``. A role the tests create is
  powerless, so creating one is no escalation;
- read the GitHub App secret and write its own logs.

Explicit denies repeat the escalation limits and protect the infrastructure's
own roles and policies (``buldoz-nightly-*``), whatever a later allow says.
"""

from __future__ import annotations

from typing import Any

PREFIX = "bdzt"
ROLE_PATH = "/buldoz-test/"
INFRA = "buldoz-nightly"  # names of the infrastructure's own roles, policies, project, schedule

EC2_TYPES_UNDER_TEST = [
    "ec2:CreateVpc", "ec2:DeleteVpc", "ec2:ModifyVpcAttribute",
    "ec2:CreateSubnet", "ec2:DeleteSubnet", "ec2:ModifySubnetAttribute",
    "ec2:CreateSecurityGroup", "ec2:DeleteSecurityGroup",
    "ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress",
    "ec2:AuthorizeSecurityGroupEgress", "ec2:RevokeSecurityGroupEgress",
    "ec2:ModifySecurityGroupRules", "ec2:UpdateSecurityGroupRuleDescriptionsIngress",
    "ec2:CreateTags", "ec2:DeleteTags",
]
CLOUD_CONTROL = [
    "cloudformation:CreateResource", "cloudformation:GetResource", "cloudformation:UpdateResource",
    "cloudformation:DeleteResource", "cloudformation:ListResources",
    "cloudformation:GetResourceRequestStatus", "cloudformation:ListResourceRequests",
    "cloudformation:CancelResourceRequest",
]
TEST_ROLE_ACTIONS = [
    "iam:CreateRole", "iam:DeleteRole", "iam:GetRole", "iam:UpdateRole", "iam:UpdateRoleDescription",
    "iam:UpdateAssumeRolePolicy", "iam:TagRole", "iam:UntagRole", "iam:ListRoleTags",
    "iam:ListAttachedRolePolicies", "iam:ListRolePolicies", "iam:ListInstanceProfilesForRole",
]
ESCALATION = [
    "iam:AttachRolePolicy", "iam:PutRolePolicy", "iam:PutRolePermissionsBoundary",
    "iam:DeleteRolePermissionsBoundary", "iam:CreatePolicy", "iam:CreatePolicyVersion",
    "iam:SetDefaultPolicyVersion", "iam:CreateUser", "iam:CreateAccessKey", "iam:CreateLoginProfile",
    "iam:UpdateLoginProfile", "iam:AttachUserPolicy", "iam:PutUserPolicy", "iam:AttachGroupPolicy",
    "iam:PutGroupPolicy", "iam:AddUserToGroup", "iam:PassRole", "sts:AssumeRole",
]


def _in_region(region: str) -> dict[str, Any]:
    return {"StringEquals": {"aws:RequestedRegion": region}}


def runner_policy(*, account: str, region: str, secret_name: str, log_group: str) -> dict[str, Any]:
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "Read", "Effect": "Allow", "Resource": "*",
             "Action": ["sts:GetCallerIdentity", "tag:GetResources", "ec2:Describe*", "iam:ListRoles",
                        "sqs:ListQueues", "s3:ListAllMyBuckets"]},
            {"Sid": "Ec2UnderTest", "Effect": "Allow", "Resource": "*", "Action": EC2_TYPES_UNDER_TEST,
             "Condition": _in_region(region)},
            {"Sid": "CloudControl", "Effect": "Allow", "Resource": "*", "Action": CLOUD_CONTROL,
             "Condition": _in_region(region)},
            {"Sid": "QueuesUnderTest", "Effect": "Allow", "Action": "sqs:*",
             "Resource": f"arn:aws:sqs:{region}:{account}:*{PREFIX}*"},
            {"Sid": "BucketsUnderTest", "Effect": "Allow", "Action": "s3:*",
             "Resource": [f"arn:aws:s3:::*{PREFIX}*", f"arn:aws:s3:::*{PREFIX}*/*"]},
            {"Sid": "RolesUnderTest", "Effect": "Allow", "Action": TEST_ROLE_ACTIONS,
             "Resource": f"arn:aws:iam::{account}:role{ROLE_PATH}*"},
            {"Sid": "GitHubApp", "Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
             # Secrets Manager appends a random 6-character suffix to the ARN.
             "Resource": f"arn:aws:secretsmanager:{region}:{account}:secret:{secret_name}-??????"},
            {"Sid": "OwnLogs", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
             "Resource": f"arn:aws:logs:{region}:{account}:log-group:{log_group}:*"},
            {"Sid": "NoEscalation", "Effect": "Deny", "Resource": "*", "Action": ESCALATION},
            {"Sid": "NoBucketExposure", "Effect": "Deny", "Resource": "*",
             "Action": ["s3:PutBucketPolicy", "s3:PutBucketAcl", "s3:PutObjectAcl", "s3:PutAccountPublicAccessBlock",
                        "s3:DeletePublicAccessBlock"]},
            {"Sid": "HandsOffTheInfrastructure", "Effect": "Deny", "Action": "iam:*",
             "Resource": [f"arn:aws:iam::{account}:role/{INFRA}-*", f"arn:aws:iam::{account}:policy/{INFRA}-*"]},
        ],
    }


def scheduler_policy(*, project_arn: str) -> dict[str, Any]:
    return {"Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Action": "codebuild:StartBuild", "Resource": project_arn}]}


def trust(service: str, account: str) -> dict[str, Any]:
    """Trust policy for an AWS service, limited to calls on behalf of this
    account (confused-deputy guard)."""
    return {"Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole", "Principal": {"Service": service},
                           "Condition": {"StringEquals": {"aws:SourceAccount": account}}}]}
