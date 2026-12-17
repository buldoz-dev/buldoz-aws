"""IAM documents of the Buldoz stack test-infra (docs/plan/m4-real-aws.md
§ Security), as plain functions so they are unit-tested without a synth. The
bootstrap's documents (ceiling, deploy role) are in bootstrap.cfn.yaml.

The nightly runner (the CodeBuild project's role, bounded by the bootstrap's
ceiling) may:

- create, change and delete the types under test, in the test region only;
- for name-scoped services, only names carrying the test prefix (``bdzt``);
- create roles and managed policies only under ``/buldoz-test/`` (roles only
  with the ceiling as permissions boundary: the ceiling itself denies any other
  ``CreateRole``, so bounded roles create bounded roles), attach only those
  policies, pass those roles only to CodeBuild, Scheduler and Lambda; no boundary
  change, no users or keys, no ``sts:AssumeRole``. Whatever permissions a test
  role gets, the ceiling caps it;
- read every object of the types it lists (roles, buckets' configuration,
  topics, keys): finding the owned ones reads them all, and one unreadable
  object makes the list incomplete (``--strict`` refuses, rebuild and the
  sweep miss the type);
- read the GitHub App secret and write its own logs.

The nightly janitor (nightly/janitor.py, aws-nuke) runs as the runner too: it
lists with the reads above (a few added for it) and deletes with the types'
own permissions, so it reaches no further than the tests.

Explicit denies repeat the escalation limits and protect the infrastructure's
own roles and policies (``/buldoz-test/buldoz-nightly-*``, under the path the
tests' roles share: anything but reading them), whatever a later allow says.

The runner's documents are not the limit: a role the tests create may get any
policy (``iam:PutRolePolicy`` of ``*``), so what no bounded role may do is in
the ceiling (bootstrap.cfn.yaml): test-infra itself (``HandsOffTestInfra``:
its roles, policies, project, log group and schedule, not changed, passed nor
assumed), the GitHub App key and the nightly's log lines (``OnlyTheRunner``),
sharing with another account (``NoSharing``). deploy/tests/test_escalation.py
evaluates the documents together and plays the known attack paths.
"""

from __future__ import annotations

from typing import Any

PREFIX = "bdzt"
ROLE_PATH = "/buldoz-test/"
INFRA = "buldoz-nightly"  # names of test-infra's own roles, policies, project, log group
NIGHTLY_PROJECT = f"{INFRA}-aws"
# The tests take ~25 min, the sweep ~3 min per stack a failed night leaves (one
# rebuild each): 45 min was not enough on 12-16, the build timed out before
# report.py. sweep.py spends what is left but a reserve for the report
# (BULDOZ_NIGHTLY_TIMEOUT_MINUTES, main.py). Also the deploy's StartBuild
# override (deploy.py start_nightly): every build so far ran with 45 although
# the project said 60, then 90 (docs/plan/m4-real-aws.md § third night).
NIGHTLY_TIMEOUT_MINUTES = 90
SCHEDULER_ROLE = f"{INFRA}-scheduler"  # the bootstrap's ceiling lets only this role start the deploy
RUNNER_ROLE = f"{INFRA}-runner"  # the nightly project's role; its two managed policies:
RUNNER_POLICIES = [RUNNER_ROLE, f"{INFRA}-runner-infra"]
LOG_GROUP = f"/buldoz/{INFRA}"
DEPLOY_SCHEDULE = f"{INFRA}-deploy"
# every name test-infra gives (main.py), exactly: the janitor keeps these and nothing
# else of the tests' namespace (a test object merely containing "buldoz-nightly" goes)
INFRA_NAMES = frozenset({RUNNER_ROLE, *RUNNER_POLICIES, SCHEDULER_ROLE, NIGHTLY_PROJECT, LOG_GROUP, DEPLOY_SCHEDULE})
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
# every object of the listed types must be readable (READS, BUCKET_READS).
BUCKET_READS = [  # mappings/AWS/S3/Bucket.yaml `read` (HeadBucket needs s3:ListBucket)
    "s3:ListBucket", "s3:GetBucketTagging", "s3:GetBucketPublicAccessBlock", "s3:GetEncryptionConfiguration",
    "s3:GetBucketVersioning", "s3:GetBucketOwnershipControls", "s3:GetBucketObjectLockConfiguration",
]
# Every read a list makes on the objects of the types it lists, account- or
# region-wide (Get/List/Describe/View only); INFRA_READS: the M4 types'.
READS = [
    "sts:GetCallerIdentity", "tag:GetResources", "ec2:Describe*", "sqs:ListQueues", "s3:ListAllMyBuckets",
    "kms:ListKeys", "sns:ListTopics", "sns:GetTopicAttributes", "sns:ListTagsForResource",
    "iam:ListRoles", "iam:GetRole", "iam:ListRoleTags", *[
        # the janitor (nightly/janitor.py, aws-nuke) lists the same types with these too; its
        # deletes are the ones the tests' types already have (on *bdzt* names, the test path)
        "iam:ListAccountAliases", "iam:ListAttachedRolePolicies", "iam:ListRolePolicies", "kms:ListAliases",
        "kms:ListGrants", "sqs:ListQueueTags"],
]
INFRA_READS = [
    "iam:ListPolicies", "iam:GetPolicy", "iam:GetPolicyVersion", "iam:ListPolicyTags", "iam:ListEntitiesForPolicy",
    "logs:DescribeLogGroups", "logs:ListTagsForResource", "secretsmanager:ListSecrets", "codebuild:ListProjects",
    "codebuild:BatchGetProjects", "scheduler:ListSchedules", "scheduler:GetSchedule", "budgets:ViewBudget",
    "budgets:ListTagsForResource", "logs:DescribeLogStreams",  # the janitor's
]
# Roles and managed policies under ROLE_PATH: what the IAM types under test do,
# AWS::IAM::ManagedPolicy included (create, version, attach to a test role).
TEST_ROLE_ACTIONS = [
    "iam:CreateRole", "iam:DeleteRole", "iam:UpdateRole", "iam:UpdateRoleDescription", "iam:TagRole", "iam:UntagRole", "iam:ListAttachedRolePolicies", "iam:ListRolePolicies",
    "iam:ListInstanceProfilesForRole",
]
TEST_ROLE_POLICY_ACTIONS = [  # permissions of a test role (runner_infra_policy)
    "iam:AttachRolePolicy", "iam:DetachRolePolicy", "iam:PutRolePolicy", "iam:DeleteRolePolicy", "iam:GetRolePolicy",
]
TEST_POLICY_ACTIONS = [
    "iam:CreatePolicy", "iam:DeletePolicy", "iam:CreatePolicyVersion", "iam:DeletePolicyVersion",
    "iam:SetDefaultPolicyVersion", "iam:ListPolicyVersions", "iam:TagPolicy", "iam:UntagPolicy",
]
# Granted under ROLE_PATH only (TestIam*), denied anywhere else (NoIamWritesElsewhere):
# a role or policy the tests create may carry permissions, the ceiling caps them all.
TEST_PATH_ONLY = [
    "iam:AttachRolePolicy", "iam:DetachRolePolicy", "iam:PutRolePolicy", "iam:DeleteRolePolicy",
    "iam:CreatePolicy", "iam:CreatePolicyVersion", "iam:DeletePolicy", "iam:DeletePolicyVersion",
    "iam:SetDefaultPolicyVersion", "iam:PassRole",
]
# the infra types' roles (test_infra_types), and the functions' (test_lambda)
PASSED_TO = ["codebuild.amazonaws.com", "scheduler.amazonaws.com", "lambda.amazonaws.com"]
# M4 infrastructure types (test_infra_types), on names carrying the prefix
# (runner_infra_policy: one managed policy holds 6144 characters at most).
LOG_GROUPS_UNDER_TEST = [
    "logs:CreateLogGroup", "logs:DeleteLogGroup", "logs:PutRetentionPolicy", "logs:DeleteRetentionPolicy",
    "logs:TagResource", "logs:UntagResource", "logs:TagLogGroup", "logs:UntagLogGroup", "logs:ListTagsLogGroup",
]
SECRETS_UNDER_TEST = [  # containers only: never a secret value (no Get/PutSecretValue)
    "secretsmanager:CreateSecret", "secretsmanager:UpdateSecret", "secretsmanager:DeleteSecret",
    "secretsmanager:DescribeSecret", "secretsmanager:TagResource", "secretsmanager:UntagResource",
]
# AWS::Lambda::Function and ::Permission (mappings/AWS/Lambda), on function names
# carrying the prefix. A permission may only name a service principal (no other
# account: like a bucket or key policy, it would share the function).
FUNCTIONS_UNDER_TEST = [
    "lambda:CreateFunction", "lambda:DeleteFunction", "lambda:UpdateFunctionConfiguration",
    "lambda:UpdateFunctionCode", "lambda:PutFunctionConcurrency", "lambda:DeleteFunctionConcurrency",
    "lambda:TagResource", "lambda:UntagResource", "lambda:RemovePermission",
]
# AWS::Lambda::EventSourceMapping: a mapping has no name (a UUID), so it is bound by
# the function it feeds (lambda:FunctionArn); tags on the mappings of the region.
MAPPINGS_UNDER_TEST = ["lambda:CreateEventSourceMapping", "lambda:UpdateEventSourceMapping",
                       "lambda:DeleteEventSourceMapping"]
MAPPING_TAGS = ["lambda:TagResource", "lambda:UntagResource"]
LAMBDA_READS = [  # a list reads every function and mapping of the region (by_owner)
    "lambda:ListFunctions", "lambda:GetFunction", "lambda:GetFunctionConfiguration", "lambda:ListTags",
    "lambda:GetPolicy", "lambda:ListEventSourceMappings", "lambda:GetEventSourceMapping",
    "lambda:GetFunctionConcurrency",
]
# sweep.py: the nightly project's builds still running (their stores are not swept)
OWN_BUILDS = ["codebuild:ListBuildsForProject", "codebuild:BatchGetBuilds"]
PROJECTS_UNDER_TEST = ["codebuild:CreateProject", "codebuild:UpdateProject", "codebuild:DeleteProject"]
SCHEDULES_UNDER_TEST = ["scheduler:CreateSchedule", "scheduler:UpdateSchedule", "scheduler:DeleteSchedule"]
BUDGETS_UNDER_TEST = ["budgets:ModifyBudget", "budgets:TagResource", "budgets:UntagResource"]
ESCALATION = [  # denied everywhere, test path included
    "iam:PutRolePermissionsBoundary", "iam:DeleteRolePermissionsBoundary", "iam:CreateUser", "iam:CreateAccessKey",
    "iam:CreateLoginProfile", "iam:UpdateLoginProfile", "iam:AttachUserPolicy", "iam:PutUserPolicy",
    "iam:AttachGroupPolicy", "iam:PutGroupPolicy", "iam:AddUserToGroup", "sts:AssumeRole",
    # a role's trust is set once, at create (no test changes it): a later change is how
    # a role would be opened to another account or to one of test-infra's (the ceiling's
    # NoSharing denies it too)
    "iam:UpdateAssumeRolePolicy",
]


def _in_region(region: str) -> dict[str, Any]:
    return {"StringEquals": {"aws:RequestedRegion": region}}


def runner_policy(*, account: str, region: str, secret_arn: str, log_group: str,
                  ceiling_arn: str) -> dict[str, Any]:
    role = f"arn:aws:iam::{account}:role{ROLE_PATH}*"
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "Read", "Effect": "Allow", "Resource": "*", "Action": READS},
            {"Sid": "ListedBucketsRead", "Effect": "Allow", "Action": BUCKET_READS, "Resource": "arn:aws:s3:::*"},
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
            {"Sid": "RolesUnderTest", "Effect": "Allow", "Action": TEST_ROLE_ACTIONS, "Resource": role},
            {"Sid": "GitHubApp", "Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
             "Resource": secret_arn},  # the bootstrap's output, random suffix included
            {"Sid": "OwnLogs", "Effect": "Allow", "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
             "Resource": f"arn:aws:logs:{region}:{account}:log-group:{log_group}:*"},
            {"Sid": "OwnBuilds", "Effect": "Allow", "Action": OWN_BUILDS,
             "Resource": f"arn:aws:codebuild:{region}:{account}:project/{NIGHTLY_PROJECT}"},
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


def runner_infra_policy(*, account: str, region: str) -> dict[str, Any]:
    """The runner's second document: the M4 infrastructure types and the managed
    policies, attachments and role passing they need, under the test path only."""
    role = f"arn:aws:iam::{account}:role{ROLE_PATH}*"
    policy = f"arn:aws:iam::{account}:policy{ROLE_PATH}*"
    return {
        "Version": "2012-10-17",
        "Statement": [
            {"Sid": "InfraRead", "Effect": "Allow", "Resource": "*", "Action": INFRA_READS},
            {"Sid": "LogGroupsUnderTest", "Effect": "Allow", "Action": LOG_GROUPS_UNDER_TEST,
             "Resource": f"arn:aws:logs:{region}:{account}:log-group:*{PREFIX}*"},
            {"Sid": "SecretsUnderTest", "Effect": "Allow", "Action": SECRETS_UNDER_TEST,
             "Resource": f"arn:aws:secretsmanager:{region}:{account}:secret:*{PREFIX}*"},
            {"Sid": "ProjectsUnderTest", "Effect": "Allow", "Action": PROJECTS_UNDER_TEST,
             "Resource": f"arn:aws:codebuild:{region}:{account}:project/*{PREFIX}*"},
            {"Sid": "SchedulesUnderTest", "Effect": "Allow", "Action": SCHEDULES_UNDER_TEST,
             "Resource": f"arn:aws:scheduler:{region}:{account}:schedule/default/*{PREFIX}*"},
            {"Sid": "BudgetsUnderTest", "Effect": "Allow", "Action": BUDGETS_UNDER_TEST,
             "Resource": f"arn:aws:budgets::{account}:budget/*{PREFIX}*"},
            {"Sid": "LambdaRead", "Effect": "Allow", "Resource": "*", "Action": LAMBDA_READS},
            {"Sid": "FunctionsUnderTest", "Effect": "Allow", "Action": FUNCTIONS_UNDER_TEST,
             "Resource": f"arn:aws:lambda:{region}:{account}:function:*{PREFIX}*"},
            {"Sid": "FunctionPermissionsForServices", "Effect": "Allow", "Action": "lambda:AddPermission",
             "Resource": f"arn:aws:lambda:{region}:{account}:function:*{PREFIX}*",
             "Condition": {"StringLike": {"lambda:Principal": "*.amazonaws.com"}}},
            {"Sid": "MappingsUnderTest", "Effect": "Allow", "Resource": "*", "Action": MAPPINGS_UNDER_TEST,
             "Condition": {"ArnLike": {"lambda:FunctionArn": f"arn:aws:lambda:{region}:{account}:function:*{PREFIX}*"}}},
            {"Sid": "MappingTags", "Effect": "Allow", "Action": MAPPING_TAGS,
             "Resource": f"arn:aws:lambda:{region}:{account}:event-source-mapping:*"},
            {"Sid": "TestIamRolePolicies", "Effect": "Allow", "Action": TEST_ROLE_POLICY_ACTIONS, "Resource": role},
            {"Sid": "TestIamPolicies", "Effect": "Allow", "Action": TEST_POLICY_ACTIONS, "Resource": policy},
            {"Sid": "TestIamPassRole", "Effect": "Allow", "Action": "iam:PassRole", "Resource": role,
             "Condition": {"StringEquals": {"iam:PassedToService": PASSED_TO}}},
            {"Sid": "NoIamWritesElsewhere", "Effect": "Deny", "Action": TEST_PATH_ONLY, "NotResource": [role, policy]},
            # a test role gets the tests' own policies only (not AdministratorAccess)
            {"Sid": "AttachTestPoliciesOnly", "Effect": "Deny", "Resource": "*",
             "Action": ["iam:AttachRolePolicy", "iam:DetachRolePolicy"],
             "Condition": {"ArnNotLike": {"iam:PolicyARN": policy}}},
            # nor test-infra's (the runner's own document on a role it may pass)
            {"Sid": "AttachNoInfrastructurePolicy", "Effect": "Deny", "Resource": "*",
             "Action": "iam:AttachRolePolicy",
             "Condition": {"ArnLike": {"iam:PolicyARN": f"arn:aws:iam::{account}:policy{ROLE_PATH}{INFRA}-*"}}},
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
