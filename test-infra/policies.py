"""IAM documents of the Buldoz stack test-infra (docs/plan/m4-real-aws.md
§ Security), as plain functions so they are unit-tested without a synth. The
bootstrap's documents (ceiling, deploy role) are in bootstrap.cfn.yaml.

The nightly runner (the CodeBuild project's role, bounded by the bootstrap's
ceiling) may:

- create, change and delete the types under test, in the test region only;
- for name-scoped services, only names carrying the test prefix (``bdzt``);
- create roles only under ``/buldoz-test/`` and only with the ceiling as
  permissions boundary (the ceiling itself denies any other ``CreateRole``:
  bounded roles create bounded roles), and today never give a role any
  permission: no policy attach/put, no boundary change, no policy creation,
  no ``iam:PassRole``, no ``sts:AssumeRole``. When tests need some of these,
  the roles they create stay capped by the ceiling;
- read every object of the types it lists (roles, buckets' configuration,
  topics, keys): finding the owned ones reads them all, and one unreadable
  object makes the list incomplete (``--strict`` refuses, rebuild and the
  sweep miss the type);
- read the GitHub App secret and write its own logs.

Explicit denies repeat the escalation limits and protect the infrastructure's
own roles and policies (``/buldoz-test/buldoz-nightly-*``, under the path the
tests' roles share: anything but reading them), whatever a later allow says.
"""

from __future__ import annotations

from typing import Any

PREFIX = "bdzt"
ROLE_PATH = "/buldoz-test/"
INFRA = "buldoz-nightly"  # names of test-infra's own roles, policies, project, log group
NIGHTLY_PROJECT = f"{INFRA}-aws"
SCHEDULER_ROLE = f"{INFRA}-scheduler"  # the bootstrap's ceiling lets only this role start the deploy
DEPLOY_PROJECT = "buldoz-bootstrap-deploy"  # bootstrap.cfn.yaml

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
# AWS::KMS::Key (mappings/AWS/KMS/Key.yaml): keys have no name to scope by, so the
# region bounds them like EC2. No PutKeyPolicy (a key policy can open a key to other
# accounts, like a bucket policy) and no use of the keys (Encrypt, Decrypt, grants).
KEYS_UNDER_TEST = [
    "kms:CreateKey", "kms:DescribeKey", "kms:GetKeyPolicy", "kms:GetKeyRotationStatus", "kms:ListResourceTags",
    "kms:EnableKey", "kms:DisableKey", "kms:EnableKeyRotation", "kms:DisableKeyRotation",
    "kms:UpdateKeyDescription", "kms:TagResource", "kms:UntagResource", "kms:ScheduleKeyDeletion",
]
# AWS::SNS::Topic (mappings/AWS/SNS/Topic.yaml), on names carrying the prefix. No
# AddPermission (a topic policy shared with other accounts).
TOPICS_UNDER_TEST = [
    "sns:CreateTopic", "sns:DeleteTopic", "sns:GetTopicAttributes", "sns:SetTopicAttributes",
    "sns:TagResource", "sns:UntagResource", "sns:ListTagsForResource",
]
# Reads a list makes on every object of a type to find the owned ones (by_owner:
# observe, `state rebuild`, the sweep). A read it may not make leaves the list
# incomplete, so the engine's `--strict` refuses and a rebuild misses the type:
# every role, bucket and topic of the account (region) must be readable.
BUCKET_READS = [  # mappings/AWS/S3/Bucket.yaml `read` (HeadBucket needs s3:ListBucket)
    "s3:ListBucket", "s3:GetBucketTagging", "s3:GetBucketPublicAccessBlock", "s3:GetEncryptionConfiguration",
    "s3:GetBucketVersioning", "s3:GetBucketOwnershipControls", "s3:GetBucketObjectLockConfiguration",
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


def runner_policy(*, account: str, region: str, secret_arn: str, log_group: str,
                  ceiling_arn: str) -> dict[str, Any]:
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "Read", "Effect": "Allow", "Resource": "*",
             "Action": ["sts:GetCallerIdentity", "tag:GetResources", "ec2:Describe*", "iam:ListRoles", "iam:GetRole",
                        "iam:ListRoleTags", "sqs:ListQueues", "s3:ListAllMyBuckets", "kms:ListKeys", "sns:ListTopics"]},
            {"Sid": "ListedBucketsRead", "Effect": "Allow", "Action": BUCKET_READS, "Resource": "arn:aws:s3:::*"},
            {"Sid": "ListedTopicsRead", "Effect": "Allow", "Resource": f"arn:aws:sns:{region}:{account}:*",
             "Action": ["sns:GetTopicAttributes", "sns:ListTagsForResource"]},
            {"Sid": "Ec2UnderTest", "Effect": "Allow", "Resource": "*", "Action": EC2_TYPES_UNDER_TEST,
             "Condition": _in_region(region)},
            {"Sid": "CloudControl", "Effect": "Allow", "Resource": "*", "Action": CLOUD_CONTROL,
             "Condition": _in_region(region)},
            {"Sid": "KeysUnderTest", "Effect": "Allow", "Resource": "*", "Action": KEYS_UNDER_TEST,
             "Condition": _in_region(region)},
            {"Sid": "TopicsUnderTest", "Effect": "Allow", "Action": TOPICS_UNDER_TEST,
             "Resource": f"arn:aws:sns:{region}:{account}:*{PREFIX}*"},
            {"Sid": "QueuesUnderTest", "Effect": "Allow", "Action": "sqs:*",
             "Resource": f"arn:aws:sqs:{region}:{account}:*{PREFIX}*"},
            {"Sid": "BucketsUnderTest", "Effect": "Allow", "Action": "s3:*",
             "Resource": [f"arn:aws:s3:::*{PREFIX}*", f"arn:aws:s3:::*{PREFIX}*/*"]},
            {"Sid": "RolesUnderTest", "Effect": "Allow", "Action": TEST_ROLE_ACTIONS,
             "Resource": f"arn:aws:iam::{account}:role{ROLE_PATH}*"},
            {"Sid": "GitHubApp", "Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
             "Resource": secret_arn},  # the bootstrap's output, random suffix included
            {"Sid": "OwnLogs", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
             "Resource": f"arn:aws:logs:{region}:{account}:log-group:{log_group}:*"},
            {"Sid": "NoEscalation", "Effect": "Deny", "Resource": "*", "Action": ESCALATION},
            # repeats the ceiling's EveryNewRoleBounded (conformance: BULDOZ_TEST_ROLE_BOUNDARY)
            {"Sid": "TestRolesBounded", "Effect": "Deny", "Resource": "*", "Action": "iam:CreateRole",
             "Condition": {"StringNotEquals": {"iam:PermissionsBoundary": ceiling_arn}}},
            {"Sid": "NoBucketExposure", "Effect": "Deny", "Resource": "*",
             "Action": ["s3:PutBucketPolicy", "s3:PutBucketAcl", "s3:PutObjectAcl", "s3:PutAccountPublicAccessBlock",
                        "s3:DeletePublicAccessBlock"]},
            # reads stay open: listing roles (observe, rebuild, the sweep) reads every one
            {"Sid": "HandsOffTheInfrastructure", "Effect": "Deny", "NotAction": ["iam:Get*", "iam:List*"],
             "Resource": [f"arn:aws:iam::{account}:role{ROLE_PATH}{INFRA}-*",
                          f"arn:aws:iam::{account}:policy{ROLE_PATH}{INFRA}-*"]},
        ],
    }


def scheduler_policy(*, account: str, region: str) -> dict[str, Any]:
    """The nightly schedule's role: start the bootstrap's deploy job, nothing else."""
    return {"Version": "2012-10-17",
            "Statement": [{"Sid": "StartTheDeploy", "Effect": "Allow", "Action": "codebuild:StartBuild",
                           "Resource": f"arn:aws:codebuild:{region}:{account}:project/{DEPLOY_PROJECT}"}]}


def trust(service: str, account: str, source_arn: str | None = None) -> dict[str, Any]:
    """Trust policy for an AWS service, limited to calls on behalf of this
    account, and of one resource when ``source_arn`` is given (confused-deputy
    guard)."""
    condition = {"aws:SourceAccount": account, **({"aws:SourceArn": source_arn} if source_arn else {})}
    return {"Version": "2012-10-17",
            "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole", "Principal": {"Service": service},
                           "Condition": {"StringEquals": condition}}]}
