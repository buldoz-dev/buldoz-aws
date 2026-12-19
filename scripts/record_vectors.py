"""Record the mapping test vectors (docs/specs/mapping-format.md § Conformance).

Each scenario below names a mapping, an operation, its inputs and the AWS
answers in the order the calls must come (service and operation checked); the
Python interpreter runs it against the stub client of
``conformance/mapping-vectors/vectorkit.py``, which records the parameters of
each call, and the outcome (result or error, sleeps) becomes the expectation.
No network, no AWS profile. Recorded vectors are reviewed by hand: once
committed they are the reference another implementation must match.

Also written: ``values.json`` (value and expression evaluation, the JMESPath
functions, the codecs) and ``classification.json`` (AWS error code → class).

    uv run python scripts/record_vectors.py            # (re)write every file
    uv run python scripts/record_vectors.py --check    # report files that would change
    uv run python scripts/record_vectors.py --only SQS/Queue
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
VECTORS = ROOT / "conformance" / "mapping-vectors"
sys.path.insert(0, str(VECTORS))

import vectorkit as vk  # noqa: E402
from botocore.exceptions import ClientError, ParamValidationError  # noqa: E402

from buldoz_aws.errors import EXACT, from_botocore  # noqa: E402
from buldoz_aws.native.expr import CODECS, Packer, compact, decode, encode, evaluate, zip_file  # noqa: E402

INSTANCE = {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}
EAST = {**INSTANCE, "region": "us-east-1"}
ACCOUNT = INSTANCE["account"]
MARKERS = {"buldoz:managed-by": "store", "buldoz:stack": "app", "buldoz:address": "jobs"}
TAGS = {"team": "platform", **MARKERS}
FOREIGN = {"team": "platform", "buldoz:managed-by": "other-store", "buldoz:stack": "app", "buldoz:address": "jobs"}
T0 = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)
T1 = dt.datetime(2026, 2, 3, 4, 5, 6, 789000, tzinfo=dt.UTC)


def kv(tags: dict[str, str], key: str = "Key", value: str = "Value") -> list[dict[str, str]]:
    return [{key: k, value: v} for k, v in sorted(tags.items())]


def ok(service: str, op: str, output: dict[str, Any] | None = None) -> dict[str, Any]:
    """A success answer; None members are left out (an answer has no nulls)."""
    return {"service": service, "op": op, "params": None, "response": {"output": vk.to_json(compact(output or {}))}}


def err(service: str, op: str, code: str, status: int = 400, message: str = "") -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "http_status": status}
    if message:
        error["message"] = message
    return {"service": service, "op": op, "params": None, "response": {"error": error}}


def sdk(service: str, op: str, name: str) -> dict[str, Any]:
    return {"service": service, "op": op, "params": None, "response": {"sdk_error": name}}


SCENARIOS: list[dict[str, Any]] = []


def vec(path: str, name: str, operation: str, description: str, calls: list[dict[str, Any]] | tuple = (), *,
        covers: tuple[str, ...] = (), instance: dict[str, str] = INSTANCE, exact_message: bool = False,
        **inputs: Any) -> None:
    SCENARIOS.append({"path": path, "name": name, "operation": operation, "description": description,
                      "calls": list(calls), "covers": list(covers), "instance": instance,
                      "exact_message": exact_message, "input": inputs})


# =========================================================================== SQS::Queue

SQS = "SQS/Queue"
QUEUE = f"https://sqs.eu-west-3.amazonaws.com/{ACCOUNT}/jobs"
QUEUE_ARN = f"arn:aws:sqs:eu-west-3:{ACCOUNT}:jobs"
DLQ_ARN = f"arn:aws:sqs:eu-west-3:{ACCOUNT}:jobs-dlq"
REDRIVE = {"maxReceiveCount": 3, "deadLetterTargetArn": DLQ_ARN}


def queue_attributes(**extra: str) -> dict[str, str]:
    return {"QueueArn": QUEUE_ARN, "ApproximateNumberOfMessages": "0", "CreatedTimestamp": "1767323045",
            "LastModifiedTimestamp": "1767323045", "VisibilityTimeout": "30", "MaximumMessageSize": "262144",
            "MessageRetentionPeriod": "345600", "DelaySeconds": "0", "ReceiveMessageWaitTimeSeconds": "0",
            "SqsManagedSseEnabled": "true", **extra}


def queue_read(**extra: str) -> list[dict[str, Any]]:
    return [ok("sqs", "GetQueueAttributes", {"Attributes": queue_attributes(**extra)}),
            ok("sqs", "ListQueueTags", {"Tags": TAGS})]


vec(SQS, "create", "create",
    "Attributes travel as strings through the codecs ($pack keeps the set ones); a standard queue omits the "
    "FIFO flags; None properties are dropped; the create answer is checked for our markers (returns_existing)",
    [ok("sqs", "CreateQueue", {"QueueUrl": QUEUE}), ok("sqs", "ListQueueTags", {"Tags": TAGS})],
    covers=("create.omit", "codec.int_string", "codec.json_string", "$pack", "create.returns_existing"),
    properties={"QueueName": "jobs", "VisibilityTimeout": 60, "FifoQueue": False, "ContentBasedDeduplication": False,
                "RedrivePolicy": REDRIVE, "DelaySeconds": None},
    tags=TAGS, client_token="tok-1")
vec(SQS, "create-fifo", "create",
    "A FIFO queue keeps its flags (bool_string); without ownership markers the returns_existing check is skipped",
    [ok("sqs", "CreateQueue", {"QueueUrl": QUEUE + ".fifo"})],
    covers=("create.omit", "codec.bool_string", "create.returns_existing"),
    properties={"QueueName": "jobs.fifo", "FifoQueue": True, "ContentBasedDeduplication": True}, tags=None)
vec(SQS, "create-foreign", "create",
    "CreateQueue answered with an existing queue whose markers are not ours: AlreadyExists with the mapping's code",
    [ok("sqs", "CreateQueue", {"QueueUrl": QUEUE}), ok("sqs", "ListQueueTags", {"Tags": FOREIGN})],
    covers=("create.returns_existing",), properties={"QueueName": "jobs"}, tags=TAGS)
vec(SQS, "plan-identifier", "plan_identifier",
    "The identifier needs the create answer (out): unknown at plan", properties={"QueueName": "jobs"})
vec(SQS, "read", "read",
    "unpack copies the listed attributes, codecs decode them; absent FIFO flags read as false; created_at from a "
    "numeric string", queue_read(VisibilityTimeout="60", RedrivePolicy=json.dumps(REDRIVE)),
    covers=("read.unpack", "codec.decode", "fn.epoch", "fn.last_segment", "fn.tag_list"),
    identifier={"QueueUrl": QUEUE})
vec(SQS, "read-not-found", "read", "The queue is gone: the read is NotFound",
    [err("sqs", "GetQueueAttributes", "AWS.SimpleQueueService.NonExistentQueue", 400, "The specified queue does "
         "not exist.")], identifier={"QueueUrl": QUEUE})
vec(SQS, "update", "update",
    "One SetQueueAttributes with the changed attributes only: a property back to None is sent as its registry "
    "default, else as the entry's cleared value",
    [ok("sqs", "SetQueueAttributes")],
    covers=("update.default", "update.cleared", "$pack"),
    identifier={"QueueUrl": QUEUE},
    patch={"VisibilityTimeout": 45, "DelaySeconds": None, "KmsMasterKeyId": None, "RedrivePolicy": REDRIVE},
    current={"QueueName": "jobs", "VisibilityTimeout": 30, "DelaySeconds": 5, "KmsMasterKeyId": "alias/k"})
vec(SQS, "update-create-only", "update",
    "A create-only property in the patch has no update entry: Invalid NotUpdatable, nothing sent (the engine "
    "replaces instead)", identifier={"QueueUrl": QUEUE}, patch={"QueueName": "other"},
    current={"QueueName": "jobs"})
vec(SQS, "delete", "delete", "DeleteQueue by URL", [ok("sqs", "DeleteQueue")], identifier={"QueueUrl": QUEUE})
vec(SQS, "delete-not-found", "delete", "A queue already gone: NotFound, which the engine takes as deleted",
    [err("sqs", "DeleteQueue", "AWS.SimpleQueueService.NonExistentQueue")], identifier={"QueueUrl": QUEUE})
vec(SQS, "tag", "tag", "Incremental tag API with the tags as a map", [ok("sqs", "TagQueue")],
    identifier={"QueueUrl": QUEUE}, tags={"env": "prod"})
vec(SQS, "untag", "untag", "Incremental untag API with the keys", [ok("sqs", "UntagQueue")],
    identifier={"QueueUrl": QUEUE}, keys=["env", "team"])
vec(SQS, "list-paginated", "list",
    "ListQueues paginated (page_size → MaxResults, NextToken), then one read per URL; a queue gone between the "
    "list and its read is skipped",
    [ok("sqs", "ListQueues", {"QueueUrls": [QUEUE + "-gone"], "NextToken": "page-2"}),
     ok("sqs", "ListQueues", {"QueueUrls": [QUEUE]}),
     err("sqs", "GetQueueAttributes", "AWS.SimpleQueueService.NonExistentQueue"),
     *queue_read()],
    covers=("call.items", "call.page_size", "pagination", "list.identifier"))
vec(SQS, "list-unreadable-foreign", "list",
    "A listed queue whose read is Forbidden is read through the unreadable calls alone (its tags): no markers, "
    "so it is someone else's and skipped",
    [ok("sqs", "ListQueues", {"QueueUrls": [QUEUE + "-foreign", QUEUE]}),
     err("sqs", "GetQueueAttributes", "AccessDenied", 403),
     ok("sqs", "ListQueueTags", {"Tags": {"team": "other"}}),
     *queue_read()],
    covers=("list.unreadable",))
vec(SQS, "list-unreadable-ours", "list",
    "A Forbidden queue whose tags carry ownership markers may be ours: the listing fails Forbidden",
    [ok("sqs", "ListQueues", {"QueueUrls": [QUEUE]}),
     err("sqs", "GetQueueAttributes", "AccessDenied", 403),
     ok("sqs", "ListQueueTags", {"Tags": MARKERS})],
    covers=("list.unreadable",))
vec(SQS, "lookup", "find_by_natural_key",
    "lookup: GetQueueUrl per key, then a full read; a name no queue answers to is skipped; nothing is listed",
    [ok("sqs", "GetQueueUrl", {"QueueUrl": QUEUE}), *queue_read(),
     err("sqs", "GetQueueUrl", "AWS.SimpleQueueService.NonExistentQueue")],
    covers=("lookup",), keys=[{"QueueName": "jobs"}, {"QueueName": "other"}])
_settle_reads = [queue_read(VisibilityTimeout=v) for v in ("60", "30", "60", "60", "60", "60", "60", "60")]
vec(SQS, "apply-update-settle", "apply_update",
    "settle {reads: 6, every: 5}: after SetQueueAttributes the read-back needs 6 reads in a row showing the value "
    "set; an old value read in between restarts the count",
    [*queue_read(), ok("sqs", "SetQueueAttributes"), *[c for r in _settle_reads for c in r]],
    covers=("settle", "shell.read_back"),
    identifier={"QueueUrl": QUEUE}, properties={"QueueName": "jobs", "VisibilityTimeout": 60})
_lag_reads = [queue_read(VisibilityTimeout=v) for v in ("60", "30") * 6 + ("60",)]
vec(SQS, "apply-update-settle-lag", "apply_update",
    "settle: reads answering old and new in turn never make 6 in a row; once observe.lag (PT1M) has passed since "
    "the update, one read showing the value is enough",
    [*queue_read(), ok("sqs", "SetQueueAttributes"), *[c for r in _lag_reads for c in r]],
    covers=("settle",),
    identifier={"QueueUrl": QUEUE}, properties={"QueueName": "jobs", "VisibilityTimeout": 60})
vec(SQS, "apply-update-settle-deadline", "apply_update",
    "settle stops at the engine's deadline with the last read, whatever it shows",
    [*queue_read(), ok("sqs", "SetQueueAttributes"),
     *queue_read(VisibilityTimeout="30"), *queue_read(VisibilityTimeout="60"), *queue_read(VisibilityTimeout="30")],
    covers=("settle", "deadline"),
    identifier={"QueueUrl": QUEUE}, properties={"QueueName": "jobs", "VisibilityTimeout": 60}, deadline=12)
vec(SQS, "apply-update-create-only", "apply_update",
    "The provider shell refuses a changed create-only property after reading the object: Invalid CreateOnly "
    "(the engine's replace signal), no update call",
    [*queue_read()], covers=("shell.create_only",),
    identifier={"QueueUrl": QUEUE}, properties={"QueueName": "renamed", "VisibilityTimeout": 30})


# =========================================================================== Logs::LogGroup

LOGS = "Logs/LogGroup"
GROUP_ARN = f"arn:aws:logs:eu-west-3:{ACCOUNT}:log-group:/app/jobs"


def log_group(name: str = "/app/jobs", **extra: Any) -> dict[str, Any]:
    return {"logGroupName": name, "creationTime": 1767323045123, "metricFilterCount": 0,
            "arn": f"arn:aws:logs:eu-west-3:{ACCOUNT}:log-group:{name}:*", "storedBytes": 0, **extra}


vec(LOGS, "create", "create",
    "CreateLogGroup with tags as a map, then the after_create entry for the retention set",
    [ok("logs", "CreateLogGroup"), ok("logs", "PutRetentionPolicy")],
    covers=("update.after_create",), properties={"LogGroupName": "/app/jobs", "RetentionInDays": 14}, tags=TAGS)
vec(LOGS, "plan-identifier", "plan_identifier", "The identifier is the name: known at plan",
    properties={"LogGroupName": "/app/jobs"})
vec(LOGS, "read", "read",
    "DescribeLogGroups by prefix; match picks the exact name; without logGroupArn the tag ARN is the arn minus "
    "':*'; created_at from milliseconds",
    [ok("logs", "DescribeLogGroups", {"logGroups": [log_group("/app/jobs", retentionInDays=14),
                                                    log_group("/app/jobs-old")]}),
     ok("logs", "ListTagsForResource", {"tags": TAGS})],
    covers=("call.match", "fn.remove_suffix", "fn.epoch_ms"), identifier={"LogGroupName": "/app/jobs"})
vec(LOGS, "read-not-found-paginated", "read",
    "Every page of the prefix search is read (nextToken); no item matches the name: NotFound with the "
    "mapping's not_found code",
    [ok("logs", "DescribeLogGroups", {"logGroups": [log_group("/app/jobs-a")], "nextToken": "t2"}),
     ok("logs", "DescribeLogGroups", {"logGroups": [log_group("/app/jobsx")]})],
    covers=("call.match", "call.not_found", "pagination"), identifier={"LogGroupName": "/app/jobs"})
vec(LOGS, "update", "update", "PutRetentionPolicy with the new value", [ok("logs", "PutRetentionPolicy")],
    identifier={"LogGroupName": "/app/jobs"}, patch={"RetentionInDays": 30},
    current={"LogGroupName": "/app/jobs", "RetentionInDays": 14})
vec(LOGS, "update-unset", "update",
    "Retention back to None (no default, no cleared): the unset call, since it was set",
    [ok("logs", "DeleteRetentionPolicy")], covers=("update.unset",),
    identifier={"LogGroupName": "/app/jobs"}, patch={"RetentionInDays": None},
    current={"LogGroupName": "/app/jobs", "RetentionInDays": 14})
vec(LOGS, "update-create-only", "update", "LogGroupName is create-only: NotUpdatable",
    identifier={"LogGroupName": "/app/jobs"}, patch={"LogGroupName": "/app/other"}, current={})
vec(LOGS, "delete", "delete", "DeleteLogGroup", [ok("logs", "DeleteLogGroup")],
    identifier={"LogGroupName": "/app/jobs"})
vec(LOGS, "delete-not-found", "delete", "Already gone: NotFound",
    [err("logs", "DeleteLogGroup", "ResourceNotFoundException")], identifier={"LogGroupName": "/app/jobs"})
vec(LOGS, "tag", "tag", "TagResource on the ARN built by let (template over instance and id)",
    [ok("logs", "TagResource")], covers=("let", "template"), identifier={"LogGroupName": "/app/jobs"},
    tags={"env": "prod"})
vec(LOGS, "untag", "untag", "UntagResource on the let ARN", [ok("logs", "UntagResource")],
    identifier={"LogGroupName": "/app/jobs"}, keys=["env"])
vec(LOGS, "list", "list",
    "list.as: each listed group is the read call bound as `group`; only the other read calls run",
    [ok("logs", "DescribeLogGroups", {"logGroups": [log_group("/app/a", logGroupArn=GROUP_ARN[:-4] + "a"),
                                                    log_group("/app/b")]}),
     ok("logs", "ListTagsForResource", {"tags": {"team": "a"}}),
     ok("logs", "ListTagsForResource", {"tags": {}})],
    covers=("list.as",))


# =========================================================================== IAM::ManagedPolicy

POLICY = "IAM/ManagedPolicy"
POLICY_ARN = f"arn:aws:iam::{ACCOUNT}:policy/app/jobs-policy"
DOC = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sqs:SendMessage", "Resource": "*"}]}
DOC2 = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sqs:*", "Resource": "*"}]}


def policy(**extra: Any) -> dict[str, Any]:
    return {"Policy": {"PolicyName": "jobs-policy", "PolicyId": "ANPAEXAMPLE1234567", "Arn": POLICY_ARN, "Path": "/app/",
                       "DefaultVersionId": "v2", "AttachmentCount": 1, "IsAttachable": True,
                       "CreateDate": T0, "UpdateDate": T1, **extra}}


def no_entities() -> dict[str, Any]:
    return {"PolicyGroups": [], "PolicyUsers": [], "PolicyRoles": [], "IsTruncated": False}


vec(POLICY, "create", "create",
    "CreatePolicy with the document through iam_json (JSON text), tags as [{Key, Value}]; then Roles "
    "(after_create, add/remove from nothing): one AttachRolePolicy per role, in sorted order",
    [ok("iam", "CreatePolicy", policy(DefaultVersionId="v1")),
     ok("iam", "AttachRolePolicy"), ok("iam", "AttachRolePolicy")],
    covers=("codec.iam_json", "update.add_remove", "update.after_create"),
    properties={"ManagedPolicyName": "jobs-policy", "Path": "/app/", "Description": "jobs",
                "PolicyDocument": DOC, "Roles": ["worker", "api"]}, tags=TAGS)
vec(POLICY, "create-attach-retry", "create",
    "AttachRolePolicy retried on NotFound (a role IAM does not see yet): delay 0.5 s, doubling",
    [ok("iam", "CreatePolicy", policy(DefaultVersionId="v1")),
     err("iam", "AttachRolePolicy", "NoSuchEntity", 404), err("iam", "AttachRolePolicy", "NoSuchEntity", 404),
     ok("iam", "AttachRolePolicy")],
    covers=("call.retry",), properties={"ManagedPolicyName": "jobs-policy", "PolicyDocument": DOC,
                                         "Roles": ["worker"]}, tags=None)
vec(POLICY, "plan-identifier", "plan_identifier", "The ARN comes from the create answer: unknown at plan",
    properties={"ManagedPolicyName": "jobs-policy", "Path": "/app/"})
vec(POLICY, "read", "read",
    "Four calls: the policy, its default version (the SDK hands the document decoded), its tags (paginated with "
    "IsTruncated/Marker) and the roles attached (sorted)",
    [ok("iam", "GetPolicy", policy(Description="jobs")),
     ok("iam", "GetPolicyVersion", {"PolicyVersion": {"Document": DOC, "VersionId": "v2", "IsDefaultVersion": True,
                                                      "CreateDate": T1}}),
     ok("iam", "ListPolicyTags", {"Tags": kv({"team": "platform"}), "IsTruncated": True, "Marker": "m2"}),
     ok("iam", "ListPolicyTags", {"Tags": kv(MARKERS), "IsTruncated": False}),
     ok("iam", "ListEntitiesForPolicy", {**no_entities(), "PolicyRoles": [
         {"RoleName": "worker", "RoleId": "AROAEXAMPLE1111111"}, {"RoleName": "api", "RoleId": "AROAEXAMPLE2222222"}]})],
    covers=("value.iam_policy_document", "pagination.more_results", "fn.nonempty"),
    identifier={"PolicyArn": POLICY_ARN})
vec(POLICY, "read-not-an-arn", "read",
    "An identifier botocore refuses (PolicyArn shorter than the model's min 20): ParamValidationError, which the "
    "call's errors table makes NotFound",
    [sdk("iam", "GetPolicy", "ParamValidationError")],
    covers=("call.errors", "sdk.param_validation"), identifier={"PolicyArn": "jobs-policy"})
vec(POLICY, "read-not-found", "read", "GetPolicy NoSuchEntity: NotFound",
    [err("iam", "GetPolicy", "NoSuchEntity", 404)], identifier={"PolicyArn": POLICY_ARN})
_versions = [{"VersionId": f"v{i}", "IsDefaultVersion": i == 3, "CreateDate": T0 + dt.timedelta(days=d)}
             for i, d in ((1, 4), (2, 1), (3, 5), (4, 2), (5, 3))]
vec(POLICY, "update-document-room", "update",
    "Hook iam_policy_version_room: at 5 versions the oldest non-default one (by CreateDate, not by name) is "
    "deleted before CreatePolicyVersion",
    [ok("iam", "ListPolicyVersions", {"Versions": _versions, "IsTruncated": False}),
     ok("iam", "DeletePolicyVersion"),
     ok("iam", "CreatePolicyVersion", {"PolicyVersion": {"VersionId": "v6", "IsDefaultVersion": True}})],
    covers=("hook.iam_policy_version_room",),
    identifier={"PolicyArn": POLICY_ARN}, patch={"PolicyDocument": DOC2}, current={"PolicyDocument": DOC})
vec(POLICY, "update-document", "update",
    "Under the quota the hook deletes nothing",
    [ok("iam", "ListPolicyVersions", {"Versions": _versions[:2], "IsTruncated": False}),
     ok("iam", "CreatePolicyVersion", {"PolicyVersion": {"VersionId": "v6", "IsDefaultVersion": True}})],
    covers=("hook.iam_policy_version_room",),
    identifier={"PolicyArn": POLICY_ARN}, patch={"PolicyDocument": DOC2}, current={"PolicyDocument": DOC})
vec(POLICY, "update-roles", "update",
    "Collection diff: remove per item gone (sorted), then add per new item (sorted)",
    [ok("iam", "DetachRolePolicy"), ok("iam", "DetachRolePolicy"), ok("iam", "AttachRolePolicy")],
    covers=("update.add_remove",),
    identifier={"PolicyArn": POLICY_ARN}, patch={"Roles": ["worker", "batch"]},
    current={"Roles": ["worker", "old-b", "old-a"]})
vec(POLICY, "update-create-only", "update", "ManagedPolicyName is create-only: NotUpdatable",
    identifier={"PolicyArn": POLICY_ARN}, patch={"ManagedPolicyName": "x"}, current={})
vec(POLICY, "delete", "delete",
    "for_each: detach every role, user and group, drop the non-default versions (filtered by the items "
    "expression), then DeletePolicy",
    [ok("iam", "ListEntitiesForPolicy", {**no_entities(), "PolicyRoles": [{"RoleName": "worker"}]}),
     ok("iam", "DetachRolePolicy"),
     ok("iam", "ListEntitiesForPolicy", {**no_entities(), "PolicyUsers": [{"UserName": "alice"}]}),
     ok("iam", "DetachUserPolicy"),
     ok("iam", "ListEntitiesForPolicy", no_entities()),
     ok("iam", "ListPolicyVersions", {"Versions": _versions[:3], "IsTruncated": False}),
     ok("iam", "DeletePolicyVersion"), ok("iam", "DeletePolicyVersion"),
     ok("iam", "DeletePolicy")],
    covers=("call.for_each",), identifier={"PolicyArn": POLICY_ARN})
vec(POLICY, "tag", "tag", "TagPolicy with [{Key, Value}] sorted by key", [ok("iam", "TagPolicy")],
    identifier={"PolicyArn": POLICY_ARN}, tags={"b": "2", "a": "1"})
vec(POLICY, "untag", "untag", "UntagPolicy", [ok("iam", "UntagPolicy")], identifier={"PolicyArn": POLICY_ARN},
    keys=["a"])
vec(POLICY, "list", "list",
    "ListPolicies (Scope Local), one full read per policy",
    [ok("iam", "ListPolicies", {"Policies": [policy()["Policy"]], "IsTruncated": False}),
     ok("iam", "GetPolicy", policy()),
     ok("iam", "GetPolicyVersion", {"PolicyVersion": {"Document": DOC, "VersionId": "v2", "IsDefaultVersion": True}}),
     ok("iam", "ListPolicyTags", {"Tags": [], "IsTruncated": False}),
     ok("iam", "ListEntitiesForPolicy", no_entities())])


# =========================================================================== IAM::Role

ROLE = "IAM/Role"
TRUST = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
                                                  "Action": "sts:AssumeRole"}]}
BOUNDARY = f"arn:aws:iam::{ACCOUNT}:policy/boundary"


def role(name: str = "worker", path: str = "/", **extra: Any) -> dict[str, Any]:
    return {"Path": path, "RoleName": name, "RoleId": "AROAEXAMPLE1234567", "Arn": f"arn:aws:iam::{ACCOUNT}:role{path}{name}",
            "CreateDate": T0, **extra}


POLICY_ARN = f"arn:aws:iam::{ACCOUNT}:policy/jobs-read"
INLINE = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sqs:ReceiveMessage", "Resource": "*"}]}


def role_policies(attached: tuple[str, ...] = (POLICY_ARN,), inline: tuple[str, ...] = ("inline",),
                  name: str = "worker") -> list[dict[str, Any]]:
    """The read calls after GetRole and ListRoleTags: attachments, then each inline policy (its
    document URL-encoded, as IAM answers it: botocore leaves GetRolePolicy's text alone)."""
    return [ok("iam", "ListAttachedRolePolicies", {"AttachedPolicies": [
                {"PolicyName": a.rsplit("/", 1)[-1], "PolicyArn": a} for a in attached], "IsTruncated": False}),
            ok("iam", "ListRolePolicies", {"PolicyNames": list(inline), "IsTruncated": False}),
            *[ok("iam", "GetRolePolicy", {"RoleName": name, "PolicyName": n,
                                          "PolicyDocument": quote(json.dumps(INLINE))}) for n in inline]]


vec(ROLE, "create", "create",
    "CreateRole: the trust policy as JSON text (iam_json), every optional parameter present only when set",
    [ok("iam", "CreateRole", {"Role": role()})], covers=("codec.iam_json",),
    properties={"RoleName": "worker", "AssumeRolePolicyDocument": TRUST, "MaxSessionDuration": 7200,
                "PermissionsBoundary": BOUNDARY}, tags=TAGS)
vec(ROLE, "plan-identifier", "plan_identifier", "The identifier is the name", properties={"RoleName": "worker"})
vec(ROLE, "read", "read",
    "GetRole (the trust policy decoded by the SDK, the boundary nested), tags paginated",
    [ok("iam", "GetRole", {"Role": role(AssumeRolePolicyDocument=TRUST, Description="", MaxSessionDuration=7200,
                                        PermissionsBoundary={"PermissionsBoundaryType": "Policy",
                                                             "PermissionsBoundaryArn": BOUNDARY})}),
     ok("iam", "ListRoleTags", {"Tags": kv(TAGS), "IsTruncated": False}),
     *role_policies(attached=(f"arn:aws:iam::{ACCOUNT}:policy/z-last", POLICY_ARN), inline=("inline", "second"))],
    covers=("value.iam_policy_document", "fn.nonempty", "fn.iam_json", "call.for_each"),
    identifier={"RoleName": "worker"})
vec(ROLE, "read-no-policies", "read",
    "No attachment and no inline policy read as [] (what a program detaching them all sends), not as unset",
    [ok("iam", "GetRole", {"Role": role(AssumeRolePolicyDocument=TRUST)}),
     ok("iam", "ListRoleTags", {"Tags": [], "IsTruncated": False}),
     *role_policies(attached=(), inline=())],
    identifier={"RoleName": "worker"})
vec(ROLE, "read-not-found", "read", "NoSuchEntity: NotFound", [err("iam", "GetRole", "NoSuchEntity", 404)],
    identifier={"RoleName": "worker"})
vec(ROLE, "update", "update",
    "Entries in order: the trust policy; one UpdateRole for Description (cleared \"\") and MaxSessionDuration "
    "(back to its default); the boundary removed runs its unset call",
    [ok("iam", "UpdateAssumeRolePolicy"), ok("iam", "UpdateRole"), ok("iam", "DeleteRolePermissionsBoundary")],
    covers=("update.cleared", "update.default", "update.unset"),
    identifier={"RoleName": "worker"},
    patch={"AssumeRolePolicyDocument": TRUST, "Description": None, "MaxSessionDuration": None,
           "PermissionsBoundary": None},
    current={"RoleName": "worker", "Description": "old", "MaxSessionDuration": 7200, "PermissionsBoundary": BOUNDARY})
vec(ROLE, "update-policies", "update",
    "Attachments diffed as a set (detach gone, attach new); inline policies diffed by name (update.key): one "
    "gone is deleted, a changed or new document is put (PutRolePolicy replaces: no delete in between)",
    [ok("iam", "DetachRolePolicy"), ok("iam", "AttachRolePolicy"),
     ok("iam", "DeleteRolePolicy"), ok("iam", "PutRolePolicy"), ok("iam", "PutRolePolicy")],
    covers=("update.add_remove", "update.key", "fn.json_encode"),
    identifier={"RoleName": "worker"},
    patch={"ManagedPolicyArns": [POLICY_ARN, f"arn:aws:iam::{ACCOUNT}:policy/new"],
           "Policies": [{"PolicyName": "changed", "PolicyDocument": INLINE},
                        {"PolicyName": "kept", "PolicyDocument": INLINE},
                        {"PolicyName": "added", "PolicyDocument": INLINE}]},
    current={"RoleName": "worker",
             "ManagedPolicyArns": [f"arn:aws:iam::{ACCOUNT}:policy/old", POLICY_ARN],
             "Policies": [{"PolicyName": "changed", "PolicyDocument": TRUST},
                          {"PolicyName": "gone", "PolicyDocument": INLINE},
                          {"PolicyName": "kept", "PolicyDocument": INLINE}]})
vec(ROLE, "update-unparsable-answer", "update",
    "An answer the SDK cannot parse (Floci's UpdateRole: KeyError) is listed in the call's optional codes: "
    "bound null, no error",
    [sdk("iam", "UpdateRole", "KeyError")], covers=("call.optional", "sdk.parse_failure"),
    identifier={"RoleName": "worker"}, patch={"Description": "new"}, current={"Description": "old"})
vec(ROLE, "update-create-only", "update", "RoleName is create-only: NotUpdatable",
    identifier={"RoleName": "worker"}, patch={"RoleName": "x"}, current={})
vec(ROLE, "delete", "delete",
    "IAM refuses to delete a role with policies: each attachment detached, each inline policy deleted, then "
    "DeleteRole",
    [ok("iam", "ListAttachedRolePolicies", {"AttachedPolicies": [{"PolicyName": "jobs-read", "PolicyArn": POLICY_ARN}],
                                            "IsTruncated": False}),
     ok("iam", "DetachRolePolicy"),
     ok("iam", "ListRolePolicies", {"PolicyNames": ["inline"], "IsTruncated": False}),
     ok("iam", "DeleteRolePolicy"),
     ok("iam", "DeleteRole")],
    covers=("call.for_each",), identifier={"RoleName": "worker"})
vec(ROLE, "tag", "tag", "TagRole", [ok("iam", "TagRole")], identifier={"RoleName": "worker"}, tags={"env": "prod"})
vec(ROLE, "untag", "untag", "UntagRole", [ok("iam", "UntagRole")], identifier={"RoleName": "worker"}, keys=["env"])
vec(ROLE, "list-where", "list",
    "where drops service-linked roles (path /aws-service-role/) before any read",
    [ok("iam", "ListRoles", {"Roles": [role("AWSServiceRoleForSupport", "/aws-service-role/support.amazonaws.com/"),
                                       role()], "IsTruncated": False}),
     ok("iam", "GetRole", {"Role": role(AssumeRolePolicyDocument=TRUST)}),
     ok("iam", "ListRoleTags", {"Tags": [], "IsTruncated": False}),
     *role_policies(attached=(), inline=())],
    covers=("list.where",))
vec(ROLE, "list-by-owner-tags-first", "list_by_owner",
    "tag_reads: every listed role's tags first (ListRoleTags alone); the full read, policies included, only for "
    "the role carrying the owner's tags",
    [ok("iam", "ListRoles", {"Roles": [role("bootstrap"), role()], "IsTruncated": False}),
     ok("iam", "ListRoleTags", {"Tags": kv({"team": "platform"}), "IsTruncated": False}),
     ok("iam", "ListRoleTags", {"Tags": kv(TAGS), "IsTruncated": False}),
     ok("iam", "GetRole", {"Role": role(AssumeRolePolicyDocument=TRUST)}),
     ok("iam", "ListRoleTags", {"Tags": kv(TAGS), "IsTruncated": False}),
     *role_policies(attached=(), inline=())],
    covers=("list.tag_reads",), tags=MARKERS)
vec(ROLE, "list-unreadable-foreign", "list",
    "A listed role whose policies may not be read (a bootstrap role: AccessDenied) is read through its tags "
    "alone (list.unreadable): no markers, so it is someone else's and skipped",
    [ok("iam", "ListRoles", {"Roles": [role("bootstrap"), role()], "IsTruncated": False}),
     ok("iam", "GetRole", {"Role": role("bootstrap", AssumeRolePolicyDocument=TRUST)}),
     ok("iam", "ListRoleTags", {"Tags": [], "IsTruncated": False}),
     err("iam", "ListAttachedRolePolicies", "AccessDenied", 403),
     ok("iam", "ListRoleTags", {"Tags": [], "IsTruncated": False}),
     ok("iam", "GetRole", {"Role": role(AssumeRolePolicyDocument=TRUST)}),
     ok("iam", "ListRoleTags", {"Tags": kv(TAGS), "IsTruncated": False}),
     *role_policies(attached=(), inline=())],
    covers=("list.unreadable",))
vec(ROLE, "lookup", "find_by_natural_key",
    "lookup: GetRole per name, then a full read; a name no role answers to is skipped; no role is listed",
    [ok("iam", "GetRole", {"Role": role()}),
     ok("iam", "GetRole", {"Role": role(AssumeRolePolicyDocument=TRUST)}),
     ok("iam", "ListRoleTags", {"Tags": kv(TAGS), "IsTruncated": False}),
     *role_policies(attached=(), inline=()),
     err("iam", "GetRole", "NoSuchEntity", 404)],
    covers=("lookup",), keys=[{"RoleName": "worker"}, {"RoleName": "other"}])
vec(ROLE, "lookup-unreadable-foreign", "find_by_natural_key",
    "A role of that name whose full read is Forbidden: its tags alone (list.unreadable's calls); without "
    "markers it is answered with the key and its tags (someone else's: the engine reports AlreadyExists)",
    [ok("iam", "GetRole", {"Role": role("bootstrap")}),
     ok("iam", "GetRole", {"Role": role("bootstrap", AssumeRolePolicyDocument=TRUST)}),
     ok("iam", "ListRoleTags", {"Tags": [], "IsTruncated": False}),
     err("iam", "ListAttachedRolePolicies", "AccessDenied", 403),
     ok("iam", "ListRoleTags", {"Tags": kv({"team": "platform"}), "IsTruncated": False})],
    covers=("lookup", "list.unreadable"), keys=[{"RoleName": "bootstrap"}])
vec(ROLE, "lookup-unreadable-ours", "find_by_natural_key",
    "A Forbidden role whose tags carry ownership markers may be ours: the full read's error stands",
    [ok("iam", "GetRole", {"Role": role()}),
     ok("iam", "GetRole", {"Role": role(AssumeRolePolicyDocument=TRUST)}),
     ok("iam", "ListRoleTags", {"Tags": kv(TAGS), "IsTruncated": False}),
     err("iam", "ListAttachedRolePolicies", "AccessDenied", 403),
     ok("iam", "ListRoleTags", {"Tags": kv(TAGS), "IsTruncated": False})],
    covers=("lookup", "list.unreadable"), keys=[{"RoleName": "worker"}])


# =========================================================================== SecretsManager::Secret

SECRET = "SecretsManager/Secret"
SECRET_ARN = f"arn:aws:secretsmanager:eu-west-3:{ACCOUNT}:secret:app/key-AbCdEf"


def secret(**extra: Any) -> dict[str, Any]:
    return {"ARN": SECRET_ARN, "Name": "app/key", "Description": "app key", "Tags": kv(TAGS), "CreatedDate": T0,
            "LastChangedDate": T1, **extra}


vec(SECRET, "create", "create",
    "CreateSecret (the SDK adds its own ClientRequestToken, not a mapping parameter); identifier from the answer",
    [ok("secretsmanager", "CreateSecret", {"ARN": SECRET_ARN, "Name": "app/key", "VersionId": "a1b2c3d4-5678-90ab-cdef-EXAMPLE11111"})],
    properties={"Name": "app/key", "Description": "app key"}, tags=TAGS)
vec(SECRET, "plan-identifier", "plan_identifier", "The ARN comes from the create answer: unknown at plan",
    properties={"Name": "app/key"})
vec(SECRET, "read", "read", "DescribeSecret carries everything, tags included",
    [ok("secretsmanager", "DescribeSecret", secret(KmsKeyId="alias/app"))], identifier={"Id": SECRET_ARN})
vec(SECRET, "read-scheduled-for-deletion", "read",
    "absent_if: a secret scheduled for deletion (DeletedDate, a timestamp: truthy) reads as gone",
    [ok("secretsmanager", "DescribeSecret", secret(DeletedDate=T1))],
    covers=("call.absent_if", "value.timestamp"), identifier={"Id": SECRET_ARN})
vec(SECRET, "read-not-found", "read", "ResourceNotFoundException: NotFound",
    [err("secretsmanager", "DescribeSecret", "ResourceNotFoundException")], identifier={"Id": SECRET_ARN})
vec(SECRET, "update", "update",
    "Only changed keys are sent; a KmsKeyId back to None is sent as its cleared value (per property)",
    [ok("secretsmanager", "UpdateSecret", {"ARN": SECRET_ARN, "Name": "app/key"})], covers=("update.cleared",),
    identifier={"Id": SECRET_ARN}, patch={"Description": "new", "KmsKeyId": None},
    current={"Description": "app key", "KmsKeyId": "alias/app"})
vec(SECRET, "update-create-only", "update", "Name is create-only: NotUpdatable",
    identifier={"Id": SECRET_ARN}, patch={"Name": "x"}, current={})
vec(SECRET, "delete-wait", "delete",
    "wait after the delete: polled at once, then after 2 s, until the secret reads gone or scheduled on 5 polls "
    "in a row, 2 s apart",
    [ok("secretsmanager", "DeleteSecret", {"ARN": SECRET_ARN, "Name": "app/key"}),
     ok("secretsmanager", "DescribeSecret", secret()),
     *[ok("secretsmanager", "DescribeSecret", secret(DeletedDate=T1)) for _ in range(5)]],
    covers=("wait", "wait.in_row"), identifier={"Id": SECRET_ARN})
vec(SECRET, "delete-wait-gone", "delete", "A poll answering NotFound binds poll null: `!poll` holds",
    [ok("secretsmanager", "DeleteSecret", {"ARN": SECRET_ARN}),
     *[err("secretsmanager", "DescribeSecret", "ResourceNotFoundException") for _ in range(5)]],
    covers=("wait", "wait.in_row"), identifier={"Id": SECRET_ARN})
vec(SECRET, "delete-wait-in-row", "delete",
    "in_row 5: DescribeSecret answers the deletion, then the secret again (replicas in turn, real AWS 12-19): the "
    "count starts again; the row's polls 2 s apart, the failed one's backoff doubling as before",
    [ok("secretsmanager", "DeleteSecret", {"ARN": SECRET_ARN}),
     ok("secretsmanager", "DescribeSecret", secret(DeletedDate=T1)),
     ok("secretsmanager", "DescribeSecret", secret()),
     err("secretsmanager", "DescribeSecret", "ResourceNotFoundException"),
     *[ok("secretsmanager", "DescribeSecret", secret(DeletedDate=T1)) for _ in range(4)]],
    covers=("wait", "wait.in_row"), identifier={"Id": SECRET_ARN})
vec(SECRET, "delete-wait-timeout", "delete",
    "No `until` within the wait's timeout (60 s): delays 2, 4, then 5 (max_delay); OperationInProgress "
    "WaitTimeout once the next delay would pass the timeout",
    [ok("secretsmanager", "DeleteSecret", {"ARN": SECRET_ARN}),
     *[ok("secretsmanager", "DescribeSecret", secret()) for _ in range(13)]],
    covers=("wait", "wait.timeout"), identifier={"Id": SECRET_ARN})
vec(SECRET, "delete-wait-deadline", "delete",
    "The engine's deadline (10 s, less the 1 s margin) cuts the wait before its own timeout",
    [ok("secretsmanager", "DeleteSecret", {"ARN": SECRET_ARN}),
     *[ok("secretsmanager", "DescribeSecret", secret()) for _ in range(3)]],
    covers=("wait", "deadline"), identifier={"Id": SECRET_ARN}, deadline=10)
vec(SECRET, "tag", "tag", "TagResource", [ok("secretsmanager", "TagResource")], identifier={"Id": SECRET_ARN},
    tags={"env": "prod"})
vec(SECRET, "untag", "untag", "UntagResource", [ok("secretsmanager", "UntagResource")],
    identifier={"Id": SECRET_ARN}, keys=["env"])
vec(SECRET, "list", "list",
    "ListSecrets: the items expression drops secrets scheduled for deletion; each item is the DescribeSecret "
    "answer (list.as), no other read call",
    [ok("secretsmanager", "ListSecrets", {"SecretList": [secret(), {**secret(), "ARN": SECRET_ARN + "x",
                                                                    "DeletedDate": T1}]})],
    covers=("list.as", "call.items"))
_secret_reads = ["app key v2", "app key", *["app key v2"] * 5]
vec(SECRET, "apply-update-settle", "apply_update",
    "settle {reads: 5, every: 2}: DescribeSecret answers the old and the new description in turn after "
    "UpdateSecret (M4 run of 12-18 (d)); the read-back needs 5 reads in a row showing the value set",
    [ok("secretsmanager", "DescribeSecret", secret()),
     ok("secretsmanager", "UpdateSecret", {"ARN": SECRET_ARN, "Name": "app/key"}),
     *[ok("secretsmanager", "DescribeSecret", secret(Description=d)) for d in _secret_reads]],
    covers=("settle", "shell.read_back"),
    identifier={"Id": SECRET_ARN}, properties={"Name": "app/key", "Description": "app key v2"})


# =========================================================================== SNS::Topic

TOPIC = "SNS/Topic"
TOPIC_ARN = f"arn:aws:sns:eu-west-3:{ACCOUNT}:events"


def topic_attributes(**extra: str) -> dict[str, Any]:
    return {"Attributes": {"TopicArn": TOPIC_ARN, "Owner": ACCOUNT, "DisplayName": "", "SubscriptionsConfirmed": "0",
                           "SubscriptionsPending": "0", "SubscriptionsDeleted": "0", **extra}}


vec(TOPIC, "create", "create",
    "CreateTopic: attributes as strings, the FIFO flags omitted on a standard topic; the identifier is built from "
    "the name (template), the answer checked for our markers",
    [ok("sns", "CreateTopic", {"TopicArn": TOPIC_ARN}), ok("sns", "ListTagsForResource", {"Tags": kv(TAGS)})],
    covers=("create.omit", "create.returns_existing", "template"),
    properties={"TopicName": "events", "DisplayName": "Events", "FifoTopic": False,
                "ContentBasedDeduplication": False}, tags=TAGS)
vec(TOPIC, "create-fifo", "create", "A FIFO topic sends its flags as bool_string",
    [ok("sns", "CreateTopic", {"TopicArn": TOPIC_ARN + ".fifo"})],
    covers=("codec.bool_string",),
    properties={"TopicName": "events.fifo", "FifoTopic": True, "ContentBasedDeduplication": True})
vec(TOPIC, "create-foreign", "create", "Another store's topic answered back: AlreadyExists TopicAlreadyExists",
    [ok("sns", "CreateTopic", {"TopicArn": TOPIC_ARN}), ok("sns", "ListTagsForResource", {"Tags": kv(FOREIGN)})],
    covers=("create.returns_existing",), properties={"TopicName": "events"}, tags=TAGS)
vec(TOPIC, "plan-identifier", "plan_identifier", "The ARN is a template over instance and name: known at plan",
    covers=("plan_identifier",), properties={"TopicName": "events"})
vec(TOPIC, "plan-identifier-unknown", "plan_identifier",
    "A template piece missing (no name yet) makes the identifier unknown", properties={})
vec(TOPIC, "read", "read",
    "Empty strings read as unset (nonempty); absent FIFO flags as false",
    [ok("sns", "GetTopicAttributes", topic_attributes(TracingConfig="Active", SignatureVersion="2")),
     ok("sns", "ListTagsForResource", {"Tags": kv(TAGS)})], identifier={"TopicArn": TOPIC_ARN})
vec(TOPIC, "read-not-found", "read", "NotFound (404)", [err("sns", "GetTopicAttributes", "NotFound", 404)],
    identifier={"TopicArn": TOPIC_ARN})
vec(TOPIC, "update", "update",
    "per_property: one SetTopicAttributes per changed property in covers order, wire values; None → registry "
    "default, else cleared",
    [ok("sns", "SetTopicAttributes"), ok("sns", "SetTopicAttributes"), ok("sns", "SetTopicAttributes"),
     ok("sns", "SetTopicAttributes")],
    covers=("update.per_property", "update.cleared", "update.default"),
    identifier={"TopicArn": TOPIC_ARN},
    patch={"TracingConfig": None, "DisplayName": "Events", "ContentBasedDeduplication": None, "KmsMasterKeyId": None},
    current={"TracingConfig": "Active", "KmsMasterKeyId": "alias/k"})
vec(TOPIC, "update-create-only", "update", "TopicName is create-only: NotUpdatable",
    identifier={"TopicArn": TOPIC_ARN}, patch={"TopicName": "x"}, current={})
vec(TOPIC, "delete", "delete", "DeleteTopic", [ok("sns", "DeleteTopic")], identifier={"TopicArn": TOPIC_ARN})
vec(TOPIC, "tag", "tag", "TagResource", [ok("sns", "TagResource")], identifier={"TopicArn": TOPIC_ARN},
    tags={"env": "prod"})
vec(TOPIC, "untag", "untag", "UntagResource", [ok("sns", "UntagResource")], identifier={"TopicArn": TOPIC_ARN},
    keys=["env"])
vec(TOPIC, "list-unreadable", "list",
    "A topic whose attributes are Forbidden and whose tags are Forbidden too counts as possibly ours: the "
    "listing fails",
    [ok("sns", "ListTopics", {"Topics": [{"TopicArn": TOPIC_ARN}]}),
     err("sns", "GetTopicAttributes", "AuthorizationError", 403),
     err("sns", "ListTagsForResource", "AuthorizationError", 403)],
    covers=("list.unreadable",))
vec(TOPIC, "find-by-natural-key", "find_by_natural_key",
    "No lookup: list everything and compare the key's top-level properties",
    [ok("sns", "ListTopics", {"Topics": [{"TopicArn": TOPIC_ARN}, {"TopicArn": TOPIC_ARN + "-b"}]}),
     ok("sns", "GetTopicAttributes", topic_attributes()), ok("sns", "ListTagsForResource", {"Tags": []}),
     ok("sns", "GetTopicAttributes", {"Attributes": {**topic_attributes()["Attributes"],
                                                     "TopicArn": TOPIC_ARN + "-b"}}),
     ok("sns", "ListTagsForResource", {"Tags": []})],
    covers=("natural_key",), keys=[{"TopicName": "events"}])


# =========================================================================== S3::Bucket

BUCKET = "S3/Bucket"
KMS_ARN = f"arn:aws:kms:eu-west-3:{ACCOUNT}:key/1234abcd-12ab-34cd-56ef-1234567890ab"
PAB = {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True}
# S3's answer: a Filter prefix, an empty Filter (the whole bucket), the legacy top-level Prefix, and
# TransitionDefaultMinimumObjectSize (always answered, not served)
LIFECYCLE_API = {"TransitionDefaultMinimumObjectSize": "all_storage_classes_128K", "Rules": [
    {"ID": "logs", "Status": "Enabled", "Filter": {"Prefix": "logs/"}, "Expiration": {"Days": 90},
     "Transitions": [{"Days": 30, "StorageClass": "STANDARD_IA"}]},
    {"ID": "uploads", "Status": "Enabled", "Filter": {}, "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 2},
     "NoncurrentVersionExpiration": {"NoncurrentDays": 7}},
    {"ID": "old", "Status": "Disabled", "Prefix": "tmp/", "Expiration": {"Days": 1}}]}
LIFECYCLE = {"Rules": [
    {"Id": "logs", "Status": "Enabled", "Prefix": "logs/", "ExpirationInDays": 90,
     "Transitions": [{"StorageClass": "STANDARD_IA", "TransitionInDays": 30}]},
    {"Id": "uploads", "Status": "Enabled", "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 2},
     "NoncurrentVersionExpiration": {"NoncurrentDays": 7}}]}
CORS = {"CorsRules": [{"Id": "site", "AllowedMethods": ["GET", "HEAD"], "AllowedOrigins": ["https://example.com"],
                       "ExposedHeaders": ["ETag"], "MaxAge": 300}]}


def bucket_read(tags: dict[str, str] | None = None, *, gone_at: str | None = None,
                lifecycle: dict[str, Any] | None = LIFECYCLE_API) -> list[dict[str, Any]]:
    calls = [ok("s3", "HeadBucket", {"BucketRegion": "eu-west-3", "AccessPointAlias": False}),
             ok("s3", "GetBucketTagging", {"TagSet": kv(TAGS if tags is None else tags)}) if tags != {} else
             err("s3", "GetBucketTagging", "NoSuchTagSet", 404),
             ok("s3", "GetPublicAccessBlock", {"PublicAccessBlockConfiguration": PAB}),
             ok("s3", "GetBucketEncryption", {"ServerSideEncryptionConfiguration": {"Rules": [
                 {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "aws:kms", "KMSMasterKeyID": KMS_ARN},
                  "BucketKeyEnabled": True}]}}),
             ok("s3", "GetBucketVersioning", {"Status": "Enabled", "MFADelete": "Disabled"}),
             err("s3", "GetBucketOwnershipControls", "OwnershipControlsNotFoundError", 404),
             err("s3", "GetObjectLockConfiguration", "ObjectLockConfigurationNotFoundError", 404),
             ok("s3", "GetBucketLifecycleConfiguration", lifecycle) if lifecycle else
             err("s3", "GetBucketLifecycleConfiguration", "NoSuchLifecycleConfiguration", 404),
             err("s3", "GetBucketCors", "NoSuchCORSConfiguration", 404)]
    if gone_at:
        index = next(i for i, c in enumerate(calls) if c["op"] == gone_at)
        calls = [*calls[:index], err("s3", gone_at, "NoSuchBucket", 404)]
    return calls


vec(BUCKET, "create", "create",
    "CreateBucket: LocationConstraint outside us-east-1 (when), tags in the configuration, object lock only when "
    "set; a composite runs no after_create entry (the engine runs the steps)",
    [ok("s3", "CreateBucket", {"Location": "http://app-bucket.s3.amazonaws.com/"})],
    covers=("fn.when", "composite"),
    properties={"BucketName": "app-bucket", "ObjectLockEnabled": True, "VersioningConfiguration": {
        "Status": "Enabled"}}, tags=TAGS)
vec(BUCKET, "create-us-east-1-looks-first", "create",
    "us-east-1: returns_existing.before reads the tags first; no bucket (NoSuchBucket) lets the create go on, "
    "without LocationConstraint",
    [err("s3", "GetBucketTagging", "NoSuchBucket", 404), ok("s3", "CreateBucket")],
    covers=("create.returns_existing.before",), instance=EAST, properties={"BucketName": "app-bucket"}, tags=TAGS)
vec(BUCKET, "create-us-east-1-foreign", "create",
    "us-east-1: an existing bucket without our markers is refused before CreateBucket could change it",
    [ok("s3", "GetBucketTagging", {"TagSet": kv({"team": "other"})})],
    covers=("create.returns_existing.before",), instance=EAST, properties={"BucketName": "app-bucket"}, tags=TAGS)
vec(BUCKET, "plan-identifier", "plan_identifier", "The identifier is the name",
    properties={"BucketName": "app-bucket"})
vec(BUCKET, "read", "read",
    "HeadBucket then the configuration reads; a sub-resource's NotFound (not in `gone`) is unset; encryption "
    "reshaped with a projection and compact",
    bucket_read(), covers=("call.optional", "fn.compact", "fn.to_bool"), identifier={"BucketName": "app-bucket"})
vec(BUCKET, "read-not-found", "read", "HeadBucket answers a bare 404: code \"404\", NotFound",
    [err("s3", "HeadBucket", "404", 404)], covers=("sdk.head_404",), identifier={"BucketName": "app-bucket"})
vec(BUCKET, "read-gone-midway", "read",
    "NoSuchBucket from a configuration read is in `gone`: the bucket itself is gone, not an unset sub-resource",
    bucket_read(gone_at="GetBucketTagging"), covers=("gone",), identifier={"BucketName": "app-bucket"})
vec(BUCKET, "update-step-tags", "update_step",
    "The tags step through a whole-set API: current foreign tags survive, AWS's own aws: tags are never sent",
    [ok("s3", "PutBucketTagging")], covers=("update_step", "tags.whole_set"),
    identifier={"BucketName": "app-bucket"}, step="tags",
    properties={"Tags": kv({"env": "b", **MARKERS})},
    current={"Tags": kv({"aws:cloudformation:stack-name": "s", "env": "a", "team": "x", **MARKERS})})
vec(BUCKET, "update-step-encryption", "update_step", "The encryption step puts the reshaped configuration",
    [ok("s3", "PutBucketEncryption")], covers=("update_step",),
    identifier={"BucketName": "app-bucket"}, step="encryption",
    properties={"BucketEncryption": {"ServerSideEncryptionConfiguration": [
        {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "aws:kms", "KMSMasterKeyID": KMS_ARN},
         "BucketKeyEnabled": True}]}}, current={})
vec(BUCKET, "update-step-unset", "update_step",
    "A step whose property was removed runs the unset call (no default substitution in a step)",
    [ok("s3", "DeletePublicAccessBlock")], covers=("update_step", "update.unset"),
    identifier={"BucketName": "app-bucket"}, step="public_access_block", properties={},
    current={"PublicAccessBlockConfiguration": PAB})
vec(BUCKET, "update-step-versioning-suspend", "update_step",
    "Versioning removed while Enabled: the unset call (a PutBucketVersioning Suspended, `when` the current is "
    "Enabled)", [ok("s3", "PutBucketVersioning")], covers=("call.when", "update.unset"),
    identifier={"BucketName": "app-bucket"}, step="versioning", properties={},
    current={"VersioningConfiguration": {"Status": "Enabled"}})
vec(BUCKET, "update-step-versioning-noop", "update_step",
    "Versioning removed while Suspended: the unset call's `when` is false, nothing sent",
    covers=("call.when",), identifier={"BucketName": "app-bucket"}, step="versioning", properties={},
    current={"VersioningConfiguration": {"Status": "Suspended"}})
vec(BUCKET, "update-step-lifecycle", "update_step",
    "The lifecycle step: every rule gets a Filter (empty without a prefix), Expiration only with days, "
    "transitions reshaped",
    [ok("s3", "PutBucketLifecycleConfiguration", {"TransitionDefaultMinimumObjectSize": "all_storage_classes_128K"})],
    covers=("update_step", "fn.compact"), identifier={"BucketName": "app-bucket"}, step="lifecycle",
    properties={"LifecycleConfiguration": LIFECYCLE}, current={})
vec(BUCKET, "update-step-lifecycle-unset", "update_step",
    "Lifecycle rules removed: the unset call (DeleteBucketLifecycle)",
    [ok("s3", "DeleteBucketLifecycle")], covers=("update_step", "update.unset"),
    identifier={"BucketName": "app-bucket"}, step="lifecycle", properties={},
    current={"LifecycleConfiguration": LIFECYCLE})
vec(BUCKET, "update-step-cors", "update_step", "The CORS step puts the rules with S3's member names",
    [ok("s3", "PutBucketCors")], covers=("update_step",), identifier={"BucketName": "app-bucket"}, step="cors",
    properties={"CorsConfiguration": CORS}, current={})
# S3's answer once LIFECYCLE is in place
LIFECYCLE_SET = {"TransitionDefaultMinimumObjectSize": "all_storage_classes_128K", "Rules": LIFECYCLE_API["Rules"][:2]}
# real S3 flaps between the new rules, the old ones and NoSuchLifecycleConfiguration (runs of 12-19)
_step_reads = [bucket_read(lifecycle=lc) for lc in (None, LIFECYCLE_SET, LIFECYCLE_API, LIFECYCLE_SET, None,
                                                     LIFECYCLE_SET, LIFECYCLE_SET, LIFECYCLE_SET)]
vec(BUCKET, "apply-update-step-lifecycle-settle", "apply_update",
    "The lifecycle step's read-back (the shell, a composite step): its entry's settle {reads: 3, every: 1} wants 3 "
    "reads in a row showing the rules sent; NoSuchLifecycleConfiguration (read as no rules) or the old rules in "
    "between are \"not yet\" and restart the count, never an error",
    [*bucket_read(lifecycle=None), ok("s3", "PutBucketLifecycleConfiguration"), *[c for r in _step_reads for c in r]],
    covers=("settle", "shell.read_back", "update_step"), identifier={"BucketName": "app-bucket"}, step="lifecycle",
    properties={"LifecycleConfiguration": LIFECYCLE})
vec(BUCKET, "apply-update-step-lifecycle-reset", "apply_update",
    "A step without its property (the engine's reset): the unset call, then the read-back waits, with the "
    "entry's settle, for the property to read gone 3 times in a row (the old rules read once in between)",
    [*bucket_read(), ok("s3", "DeleteBucketLifecycle"),
     *[c for lc in (LIFECYCLE_API, None, None, None) for c in bucket_read(lifecycle=lc)]],
    covers=("shell.read_back", "update.unset"), identifier={"BucketName": "app-bucket"}, step="lifecycle",
    properties={})
vec(BUCKET, "read-cors", "read", "A CORS configuration read back with the registry's member names",
    [*bucket_read()[:-1], ok("s3", "GetBucketCors", {"CORSRules": [
        {"ID": "site", "AllowedMethods": ["GET", "HEAD"], "AllowedOrigins": ["https://example.com"],
         "ExposeHeaders": ["ETag"], "MaxAgeSeconds": 300}]})],
    covers=("call.optional",), identifier={"BucketName": "app-bucket"})
vec(BUCKET, "update-create-only", "update", "BucketName has no update entry: NotUpdatable",
    identifier={"BucketName": "app-bucket"}, patch={"BucketName": "x"}, current={})
vec(BUCKET, "delete", "delete", "DeleteBucket", [ok("s3", "DeleteBucket")], identifier={"BucketName": "app-bucket"})
vec(BUCKET, "delete-step-empty", "delete_step",
    "The empty step: ListObjectVersions pages (IsTruncated, two input tokens) → one DeleteObjects per page "
    "(batch), versions and delete markers together",
    [ok("s3", "ListObjectVersions", {"IsTruncated": True, "NextKeyMarker": "b", "NextVersionIdMarker": "2",
                                     "Versions": [{"Key": "a", "VersionId": "1", "Size": 3, "IsLatest": True,
                                                   "LastModified": T0}],
                                     "DeleteMarkers": [{"Key": "b", "VersionId": "2", "IsLatest": True,
                                                        "LastModified": T1}]}),
     ok("s3", "DeleteObjects", {"Deleted": [{"Key": "a", "VersionId": "1"}, {"Key": "b", "VersionId": "2"}]}),
     ok("s3", "ListObjectVersions", {"IsTruncated": False, "Versions": [{"Key": "c", "VersionId": "3"}]}),
     ok("s3", "DeleteObjects", {"Deleted": [{"Key": "c", "VersionId": "3"}]})],
    covers=("call.for_each", "call.batch", "pagination.more_results"),
    identifier={"BucketName": "app-bucket"}, step="empty")
vec(BUCKET, "delete-step-empty-fails", "delete_step",
    "DeleteObjects answers 200 listing what it could not delete: `fail` with the first error's code, classified "
    "by the provider table (AccessDenied: Forbidden), message from the mapping",
    [ok("s3", "ListObjectVersions", {"IsTruncated": False, "Versions": [{"Key": "a", "VersionId": "1"}]}),
     ok("s3", "DeleteObjects", {"Errors": [{"Key": "a", "VersionId": "1", "Code": "AccessDenied",
                                            "Message": "locked"}]})],
    covers=("call.fail",), exact_message=True, identifier={"BucketName": "app-bucket"}, step="empty")
vec(BUCKET, "tag", "tag",
    "Whole-set tag API: the current set (full read) merged with the new tags, aws: tags dropped, then replaced",
    [*bucket_read({"aws:cloudformation:stack-name": "s", "env": "a", **MARKERS}), ok("s3", "PutBucketTagging")],
    covers=("tags.whole_set",), identifier={"BucketName": "app-bucket"}, tags={"env": "b"})
vec(BUCKET, "untag-clear", "untag", "Whole-set untag removing every tag left: the clear call",
    [*bucket_read({"env": "a"}), ok("s3", "DeleteBucketTagging")], covers=("tags.whole_set",),
    identifier={"BucketName": "app-bucket"}, keys=["env"])
vec(BUCKET, "list", "list",
    "ListBuckets with the instance region; where drops another region's bucket; created_at from the list item",
    [ok("s3", "ListBuckets", {"Buckets": [{"Name": "app-bucket", "CreationDate": T0, "BucketRegion": "eu-west-3"},
                                          {"Name": "far", "CreationDate": T0, "BucketRegion": "us-east-1"}],
                              "Owner": {"ID": "abc"}}),
     *bucket_read({})],
    covers=("list.where", "list.created_at"))


# =========================================================================== KMS::Key

KEY = "KMS/Key"
KEY_ID = "1234abcd-12ab-34cd-56ef-1234567890ab"
KEY_POLICY = {"Version": "2012-10-17", "Id": "custom", "Statement": [
    {"Sid": "root", "Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::{ACCOUNT}:root"}, "Action": "kms:*",
     "Resource": "*"}]}


def key_metadata(**extra: Any) -> dict[str, Any]:
    return {"KeyMetadata": {"AWSAccountId": ACCOUNT, "KeyId": KEY_ID, "Arn": KMS_ARN, "CreationDate": T0,
                            "Enabled": True, "Description": "app", "KeyUsage": "ENCRYPT_DECRYPT",
                            "KeyState": "Enabled", "Origin": "AWS_KMS", "KeyManager": "CUSTOMER",
                            "KeySpec": "SYMMETRIC_DEFAULT", **extra}}


def key_read(rotation: bool = True, **extra: Any) -> list[dict[str, Any]]:
    calls = [ok("kms", "DescribeKey", key_metadata(**extra)),
             ok("kms", "GetKeyPolicy", {"Policy": json.dumps(KEY_POLICY), "PolicyName": "default"})]
    if key_metadata(**extra)["KeyMetadata"]["KeySpec"] == "SYMMETRIC_DEFAULT":
        calls.append(ok("kms", "GetKeyRotationStatus", {"KeyRotationEnabled": rotation, "KeyId": KEY_ID}))
    calls.append(ok("kms", "ListResourceTags", {"Tags": kv(TAGS, "TagKey", "TagValue"), "Truncated": False}))
    return calls


vec(KEY, "create", "create",
    "CreateKey (policy through the json codec, tags as TagKey/TagValue); then the after_create entry in its "
    "order: rotation on before the key is disabled",
    [ok("kms", "CreateKey", key_metadata()), ok("kms", "EnableKeyRotation"), ok("kms", "DisableKey")],
    covers=("codec.json", "fn.kv_list", "update.after_create", "call.when"),
    properties={"Description": "app", "KeyPolicy": KEY_POLICY, "Enabled": False, "EnableKeyRotation": True},
    tags=TAGS)
vec(KEY, "read", "read",
    "DescribeKey, policy (json codec decodes), rotation (only for symmetric keys), tags (TagKey/TagValue → list)",
    key_read(), covers=("codec.json", "fn.kv_map"), identifier={"KeyId": KEY_ID})
vec(KEY, "read-asymmetric", "read",
    "An asymmetric key skips the rotation call (`when`): EnableKeyRotation reads false (to_bool of null)",
    key_read(KeySpec="RSA_2048", KeyUsage="SIGN_VERIFY"), covers=("call.when", "fn.to_bool"),
    identifier={"KeyId": KEY_ID})
vec(KEY, "read-pending-deletion", "read", "absent_if: a key pending deletion is gone",
    [ok("kms", "DescribeKey", key_metadata(KeyState="PendingDeletion", Enabled=False, DeletionDate=T1))],
    covers=("call.absent_if",), identifier={"KeyId": KEY_ID})
vec(KEY, "read-aws-managed", "read", "absent_if: an AWS-managed key is never ours: gone",
    [ok("kms", "DescribeKey", key_metadata(KeyManager="AWS"))], covers=("call.absent_if",),
    identifier={"KeyId": KEY_ID})
vec(KEY, "update-rotation-disabled-key", "update",
    "Rotation on a key that is and stays disabled: enable, rotate, disable again (calls gated by `when`)",
    [ok("kms", "EnableKey"), ok("kms", "EnableKeyRotation"), ok("kms", "DisableKey")], covers=("call.when",),
    identifier={"KeyId": KEY_ID}, patch={"EnableKeyRotation": True},
    current={"Enabled": False, "EnableKeyRotation": False})
vec(KEY, "update-cleared", "update",
    "Description back to None: cleared \"\"; KeyPolicy back to None (no default): the cleared template, KMS's "
    "default policy, sent as is (a cleared value is already wire form)",
    [ok("kms", "UpdateKeyDescription"), ok("kms", "PutKeyPolicy")], covers=("update.cleared", "template"),
    identifier={"KeyId": KEY_ID}, patch={"Description": None, "KeyPolicy": None},
    current={"Description": "app", "KeyPolicy": KEY_POLICY})
vec(KEY, "update-create-only", "update", "KeyUsage is create-only: NotUpdatable",
    identifier={"KeyId": KEY_ID}, patch={"KeyUsage": "SIGN_VERIFY"}, current={})
vec(KEY, "delete", "delete", "DescribeKey first (pending deletion = already gone), then ScheduleKeyDeletion",
    [ok("kms", "DescribeKey", key_metadata()),
     ok("kms", "ScheduleKeyDeletion", {"KeyId": KEY_ID, "DeletionDate": T1, "KeyState": "PendingDeletion",
                                       "PendingWindowInDays": 7})],
    identifier={"KeyId": KEY_ID})
vec(KEY, "delete-pending", "delete", "A key already pending deletion: NotFound, nothing scheduled",
    [ok("kms", "DescribeKey", key_metadata(KeyState="PendingDeletion"))], identifier={"KeyId": KEY_ID})
vec(KEY, "delete-busy", "delete",
    "KMSInvalidStateException on ScheduleKeyDeletion: the call's errors table makes it OperationInProgress",
    [ok("kms", "DescribeKey", key_metadata(KeyState="Creating")),
     err("kms", "ScheduleKeyDeletion", "KMSInvalidStateException")],
    covers=("call.errors",), identifier={"KeyId": KEY_ID})
vec(KEY, "tag", "tag", "TagResource with TagKey/TagValue", [ok("kms", "TagResource")], identifier={"KeyId": KEY_ID},
    tags={"env": "prod"})
vec(KEY, "untag", "untag", "UntagResource", [ok("kms", "UntagResource")], identifier={"KeyId": KEY_ID},
    keys=["env"])
vec(KEY, "list", "list",
    "ListKeys (Limit 1000); a key we may not describe is read through its tags alone (no markers: skipped); an "
    "AWS-managed key reads as gone (skipped); ours is read",
    [ok("kms", "ListKeys", {"Keys": [{"KeyId": "foreign"}, {"KeyId": "aws-managed"}, {"KeyId": KEY_ID}],
                            "Truncated": False}),
     err("kms", "DescribeKey", "AccessDeniedException"),
     ok("kms", "ListResourceTags", {"Tags": [], "Truncated": False}),
     ok("kms", "DescribeKey", key_metadata(KeyManager="AWS")),
     *key_read()],
    covers=("list.unreadable", "call.page_size"))
_key_reads = [False, True, *[False] * 5]  # rotation: back to false, read true once more, then settled
vec(KEY, "apply-update-settle-default", "apply_update",
    "settle {reads: 5, every: 2}: EnableKeyRotation removed goes back to its registry default (false, "
    "DisableKeyRotation) and the read-back waits for that default like any value set: a read still showing "
    "rotation on restarts the count (M4 run of 12-18 (d))",
    [*key_read(Description="app v2"),
     ok("kms", "DisableKeyRotation"), ok("kms", "UpdateKeyDescription"),
     *[c for r in _key_reads for c in key_read(rotation=r)]],
    covers=("settle", "shell.read_back"),
    identifier={"KeyId": KEY_ID}, properties={"Description": "app", "EnableKeyRotation": None})


# =========================================================================== Lambda::Function

FUNCTION = "Lambda/Function"
FN_ARN = f"arn:aws:lambda:eu-west-3:{ACCOUNT}:function:jobs"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/worker"
PY_SOURCE = "def handler(event, context):\n    return {'ok': True}\n"
JS_SOURCE = "exports.handler = async () => ({ ok: true });\n"
PY_SHA = base64.b64encode(hashlib.sha256(zip_file("index.py", PY_SOURCE)).digest()).decode()


def configuration(name: str = "jobs", **extra: Any) -> dict[str, Any]:
    return {"FunctionName": name, "FunctionArn": FN_ARN.replace(":jobs", ":" + name), "Runtime": "python3.12", "Role": ROLE_ARN,
            "Handler": "index.handler", "CodeSize": 300, "Description": "", "Timeout": 10, "MemorySize": 256,
            "LastModified": "2026-01-02T03:04:05.000+0000", "CodeSha256": PY_SHA, "Version": "$LATEST",
            "State": "Active", "LastUpdateStatus": "Successful", "Architectures": ["arm64"], **extra}


vec(FUNCTION, "create", "create",
    "CreateFunction with inline code zipped as index.py (deterministic bytes); waited until State leaves Pending; "
    "then the after_create concurrency",
    [ok("lambda", "CreateFunction", configuration(State="Pending")),
     ok("lambda", "GetFunctionConfiguration", configuration(State="Pending")),
     ok("lambda", "GetFunctionConfiguration", configuration()),
     ok("lambda", "PutFunctionConcurrency", {"ReservedConcurrentExecutions": 5})],
    covers=("fn.inline_zip", "value.bytes", "wait", "update.after_create"),
    properties={"FunctionName": "jobs", "Role": ROLE_ARN, "Runtime": "python3.12", "Handler": "index.handler",
                "Code": {"ZipFile": PY_SOURCE}, "MemorySize": 256, "Timeout": 10,
                "Environment": {"Variables": {"MODE": "prod"}}, "Architectures": ["arm64"],
                "ReservedConcurrentExecutions": 5}, tags=TAGS)
vec(FUNCTION, "create-failed-rolls-back", "create",
    "The create's wait reaches fail_if (State Failed): the function is deleted, the error carries the poll's "
    "code and message",
    [ok("lambda", "CreateFunction", configuration(State="Pending")),
     ok("lambda", "GetFunctionConfiguration", configuration(State="Failed", StateReasonCode="EniLimitExceeded",
                                                            StateReason="ENI limit reached")),
     ok("lambda", "DeleteFunction")],
    covers=("wait.fail_if", "create.rollback"), exact_message=True,
    properties={"FunctionName": "jobs", "Role": ROLE_ARN, "Runtime": "python3.12", "Handler": "index.handler",
                "Code": {"S3Bucket": "artifacts", "S3Key": "jobs.zip"}})
vec(FUNCTION, "plan-identifier", "plan_identifier", "The identifier is the name",
    properties={"FunctionName": "jobs"})
vec(FUNCTION, "read", "read",
    "GetFunction + ListTags on the let ARN; empty Description and no variables read as unset",
    [ok("lambda", "GetFunction", {"Configuration": configuration(), "Code": {"RepositoryType": "S3",
                                                                             "Location": "https://x"},
                                  "Concurrency": {"ReservedConcurrentExecutions": 5}, "Tags": TAGS}),
     ok("lambda", "ListTags", {"Tags": TAGS})],
    covers=("fn.nonempty", "value.drop_null"), identifier={"FunctionName": "jobs"})
vec(FUNCTION, "read-not-found", "read", "ResourceNotFoundException (404): NotFound",
    [err("lambda", "GetFunction", "ResourceNotFoundException", 404)], identifier={"FunctionName": "jobs"})
vec(FUNCTION, "update-configuration", "update",
    "UpdateFunctionConfiguration with the changed keys (cleared Description and Environment), retried once on a "
    "busy function (409 update in progress), then waited until LastUpdateStatus leaves InProgress",
    [err("lambda", "UpdateFunctionConfiguration", "ResourceConflictException", 409,
         "The operation cannot be performed at this time. An update is in progress for resource: " + FN_ARN),
     ok("lambda", "UpdateFunctionConfiguration", configuration(LastUpdateStatus="InProgress")),
     ok("lambda", "GetFunctionConfiguration", configuration(LastUpdateStatus="InProgress")),
     ok("lambda", "GetFunctionConfiguration", configuration())],
    covers=("call.retry", "wait", "update.cleared"),
    identifier={"FunctionName": "jobs"}, patch={"Timeout": 30, "Description": None, "Environment": None},
    current={"FunctionName": "jobs", "Runtime": "python3.12", "Timeout": 10, "Description": "d",
             "Environment": {"Variables": {"MODE": "prod"}}, "CodeSha256": PY_SHA, "Architectures": ["arm64"]})
vec(FUNCTION, "update-code-unchanged", "update",
    "Inline code that zips to the deployed CodeSha256 with the same architecture: no UpdateFunctionCode",
    covers=("fn.sha256_base64", "call.when"),
    identifier={"FunctionName": "jobs"}, patch={"Code": {"ZipFile": PY_SOURCE}},
    current={"FunctionName": "jobs", "Runtime": "python3.12", "CodeSha256": PY_SHA, "Architectures": ["arm64"]})
vec(FUNCTION, "update-code", "update",
    "New inline code for a Node.js runtime: zipped as index.js, sent with the architectures, waited for",
    [ok("lambda", "UpdateFunctionCode", configuration(Runtime="nodejs20.x", LastUpdateStatus="InProgress")),
     ok("lambda", "GetFunctionConfiguration", configuration(Runtime="nodejs20.x"))],
    covers=("fn.inline_zip", "wait"),
    identifier={"FunctionName": "jobs"}, patch={"Code": {"ZipFile": JS_SOURCE}},
    current={"FunctionName": "jobs", "Runtime": "nodejs20.x", "CodeSha256": PY_SHA, "Architectures": ["arm64"]})
vec(FUNCTION, "update-concurrency-unset", "update", "Reserved concurrency removed: its unset call",
    [ok("lambda", "DeleteFunctionConcurrency")], covers=("update.unset",),
    identifier={"FunctionName": "jobs"}, patch={"ReservedConcurrentExecutions": None},
    current={"ReservedConcurrentExecutions": 5})
vec(FUNCTION, "update-wait-failed", "update",
    "An update whose wait reaches fail_if (LastUpdateStatus Failed): Invalid with the poll's reason; no rollback "
    "outside create", [ok("lambda", "UpdateFunctionConfiguration", configuration(LastUpdateStatus="InProgress")),
                       ok("lambda", "GetFunctionConfiguration", configuration(
                           LastUpdateStatus="Failed", LastUpdateStatusReasonCode="SubnetOutOfIPAddresses",
                           LastUpdateStatusReason="no free IP"))],
    covers=("wait.fail_if",), exact_message=True,
    identifier={"FunctionName": "jobs"}, patch={"MemorySize": 512}, current={"MemorySize": 256})
vec(FUNCTION, "update-create-only", "update", "FunctionName is create-only: NotUpdatable",
    identifier={"FunctionName": "jobs"}, patch={"FunctionName": "x"}, current={})
vec(FUNCTION, "delete", "delete", "DeleteFunction", [ok("lambda", "DeleteFunction")],
    identifier={"FunctionName": "jobs"})
vec(FUNCTION, "tag", "tag", "TagResource on the let ARN", [ok("lambda", "TagResource")],
    identifier={"FunctionName": "jobs"}, tags={"env": "prod"})
vec(FUNCTION, "untag", "untag", "UntagResource", [ok("lambda", "UntagResource")],
    identifier={"FunctionName": "jobs"}, keys=["env"])
vec(FUNCTION, "list-paginated", "list",
    "ListFunctions (page_size 50 → MaxItems; Marker/NextMarker), one read per function",
    [ok("lambda", "ListFunctions", {"Functions": [configuration()], "NextMarker": "m2"}),
     ok("lambda", "ListFunctions", {"Functions": [configuration("other")]}),
     ok("lambda", "GetFunction", {"Configuration": configuration()}), ok("lambda", "ListTags", {"Tags": {}}),
     ok("lambda", "GetFunction", {"Configuration": configuration("other")}),
     ok("lambda", "ListTags", {"Tags": {}})],
    covers=("pagination", "call.page_size"))


# =========================================================================== Lambda::EventSourceMapping

ESM = "Lambda/EventSourceMapping"
UUID = "11111111-2222-3333-4444-555555555555"
ESM_ARN = f"arn:aws:lambda:eu-west-3:{ACCOUNT}:event-source-mapping:{UUID}"


def mapping(**extra: Any) -> dict[str, Any]:
    return {"UUID": UUID, "BatchSize": 10, "MaximumBatchingWindowInSeconds": 0, "EventSourceArn": QUEUE_ARN,
            "FunctionArn": FN_ARN, "LastModified": T0, "State": "Enabled", "StateTransitionReason": "USER_INITIATED",
            "FunctionResponseTypes": [], "EventSourceMappingArn": ESM_ARN, **extra}


vec(ESM, "create", "create",
    "The source's mappings listed first (none Deleting: no wait); CreateEventSourceMapping, waited until it "
    "leaves the transitional states; identifier from the answer (`out`: the last call's)",
    [ok("lambda", "ListEventSourceMappings", {"EventSourceMappings": []}),
     ok("lambda", "ListEventSourceMappings", {"EventSourceMappings": []}),
     ok("lambda", "CreateEventSourceMapping", mapping(State="Creating")),
     ok("lambda", "GetEventSourceMapping", mapping(State="Creating")),
     ok("lambda", "GetEventSourceMapping", mapping())],
    covers=("wait",),
    properties={"FunctionName": "jobs", "EventSourceArn": QUEUE_ARN, "BatchSize": 10, "Enabled": True}, tags=TAGS)
vec(ESM, "create-waits-out-deleting", "create",
    "A mapping of the same source still Deleting (DeleteEventSourceMapping is asynchronous) would make the create "
    "fail ResourceConflictException: waited until none is Deleting (delay 2), then created",
    [ok("lambda", "ListEventSourceMappings", {"EventSourceMappings": [
        mapping(UUID="99999999-2222-3333-4444-555555555555", State="Deleting")]}),
     ok("lambda", "ListEventSourceMappings", {"EventSourceMappings": [
        mapping(UUID="99999999-2222-3333-4444-555555555555", State="Deleting")]}),
     ok("lambda", "ListEventSourceMappings", {"EventSourceMappings": []}),
     ok("lambda", "CreateEventSourceMapping", mapping(State="Creating")),
     ok("lambda", "GetEventSourceMapping", mapping())],
    covers=("wait", "create.calls"),
    properties={"FunctionName": "jobs", "EventSourceArn": QUEUE_ARN, "BatchSize": 10, "Enabled": True}, tags=TAGS)
vec(ESM, "create-poll-throttled", "create",
    "A wait's poll answered Throttled (Lambda's shared control-plane quota, real AWS 12-19) or Transient is no "
    "answer: polled again, backing off as when `until` is false; never raised, the mapping exists (a create "
    "answering Throttled says nothing was made: the re-sent create met ResourceConflictException)",
    [ok("lambda", "ListEventSourceMappings", {"EventSourceMappings": []}),
     ok("lambda", "ListEventSourceMappings", {"EventSourceMappings": []}),
     ok("lambda", "CreateEventSourceMapping", mapping(State="Creating")),
     err("lambda", "GetEventSourceMapping", "TooManyRequestsException", 429, "Rate exceeded"),
     err("lambda", "GetEventSourceMapping", "ServiceException", 500),
     ok("lambda", "GetEventSourceMapping", mapping())],
    covers=("wait", "wait.poll_again"),
    properties={"FunctionName": "jobs", "EventSourceArn": QUEUE_ARN, "BatchSize": 10, "Enabled": True}, tags=TAGS)
vec(ESM, "delete-wait-throttled-timeout", "delete",
    "Polls throttled until the engine's deadline (20 s, less the 1 s margin): OperationInProgress WaitTimeout "
    "(the outcome is unknown), not Throttled",
    [ok("lambda", "DeleteEventSourceMapping", mapping(State="Deleting")),
     *[err("lambda", "GetEventSourceMapping", "TooManyRequestsException", 429) for _ in range(5)]],
    covers=("wait", "wait.poll_again", "deadline"), identifier={"Id": UUID}, deadline=20)
vec(ESM, "read", "read", "GetEventSourceMapping + ListTags on the let ARN",
    [ok("lambda", "GetEventSourceMapping", mapping(FunctionResponseTypes=["ReportBatchItemFailures"])),
     ok("lambda", "ListTags", {"Tags": TAGS})], identifier={"Id": UUID})
vec(ESM, "read-transitional", "read",
    "State Creating says nothing about Enabled: the property is left out (when → null → dropped)",
    [ok("lambda", "GetEventSourceMapping", mapping(State="Creating", EventSourceMappingArn=None)),
     ok("lambda", "ListTags", {"Tags": {}})],
    covers=("fn.when",), identifier={"Id": UUID})
vec(ESM, "read-deleting", "read", "absent_if: a mapping being deleted is gone",
    [ok("lambda", "GetEventSourceMapping", mapping(State="Deleting"))], covers=("call.absent_if",),
    identifier={"Id": UUID})
vec(ESM, "read-not-a-uuid", "read",
    "An Id botocore refuses (UUID shorter than its min 36): ParamValidationError, NotFound by the call's table",
    [sdk("lambda", "GetEventSourceMapping", "ParamValidationError")],
    covers=("call.errors", "sdk.param_validation"), identifier={"Id": "not-a-uuid"})
vec(ESM, "update", "update",
    "UpdateEventSourceMapping retried while busy (ResourceInUseException: OperationInProgress by the type's "
    "table), then waited on the answer's UUID",
    [err("lambda", "UpdateEventSourceMapping", "ResourceInUseException"),
     ok("lambda", "UpdateEventSourceMapping", mapping(State="Disabling", BatchSize=20)),
     ok("lambda", "GetEventSourceMapping", mapping(State="Disabled", BatchSize=20))],
    covers=("errors", "call.retry", "wait"),
    identifier={"Id": UUID}, patch={"BatchSize": 20, "Enabled": False}, current={"BatchSize": 10, "Enabled": True})
vec(ESM, "update-create-only", "update", "EventSourceArn is create-only: NotUpdatable",
    identifier={"Id": UUID}, patch={"EventSourceArn": "arn:x"}, current={})
vec(ESM, "delete", "delete",
    "DeleteEventSourceMapping, then waited until gone (delay 2): a NotFound poll binds null",
    [ok("lambda", "DeleteEventSourceMapping", mapping(State="Deleting")),
     ok("lambda", "GetEventSourceMapping", mapping(State="Deleting")),
     err("lambda", "GetEventSourceMapping", "ResourceNotFoundException", 404)],
    covers=("wait",), identifier={"Id": UUID})
vec(ESM, "tag", "tag", "TagResource on the let ARN", [ok("lambda", "TagResource")], identifier={"Id": UUID},
    tags={"env": "prod"})
vec(ESM, "untag", "untag", "UntagResource", [ok("lambda", "UntagResource")], identifier={"Id": UUID}, keys=["env"])
vec(ESM, "list", "list",
    "ListEventSourceMappings (MaxItems 100); where drops one being deleted; items are the read call (list.as)",
    [ok("lambda", "ListEventSourceMappings", {"EventSourceMappings": [
        mapping(), mapping(UUID="99999999-2222-3333-4444-555555555555", State="Deleting")]}),
     ok("lambda", "ListTags", {"Tags": TAGS})],
    covers=("list.as", "list.where"))


# =========================================================================== Lambda::Permission

PERMISSION = "Lambda/Permission"
STATEMENT = {"Sid": "allow-s3", "Effect": "Allow", "Principal": {"Service": "s3.amazonaws.com"},
             "Action": "lambda:InvokeFunction", "Resource": FN_ARN,
             "Condition": {"ArnLike": {"AWS:SourceArn": "arn:aws:s3:::app-bucket"},
                           "StringEquals": {"AWS:SourceAccount": ACCOUNT}}}
OTHER_STATEMENT = {"Sid": "allow-account", "Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::{ACCOUNT}:root"},
                   "Action": "lambda:InvokeFunction", "Resource": FN_ARN}


def function_policy(*statements: dict[str, Any]) -> dict[str, Any]:
    return {"Policy": json.dumps({"Version": "2012-10-17", "Id": "default", "Statement": list(statements)}),
            "RevisionId": "r1"}


vec(PERMISSION, "create", "create", "AddPermission; the identifier is (FunctionName, Id) from the inputs",
    [ok("lambda", "AddPermission", {"Statement": json.dumps(STATEMENT)})],
    properties={"FunctionName": "jobs", "Id": "allow-s3", "Action": "lambda:InvokeFunction",
                "Principal": "s3.amazonaws.com", "SourceArn": "arn:aws:s3:::app-bucket", "SourceAccount": ACCOUNT})
vec(PERMISSION, "plan-identifier", "plan_identifier", "Both identifier parts are inputs: known at plan",
    properties={"FunctionName": "jobs", "Id": "allow-s3"})
vec(PERMISSION, "read", "read",
    "GetPolicy (not paginated): items json_decode(Policy).Statement, match by Sid; quoted keys in expressions",
    [ok("lambda", "GetPolicy", function_policy(OTHER_STATEMENT, STATEMENT))],
    covers=("call.items", "call.match", "fn.json_decode"), identifier={"FunctionName": "jobs", "Id": "allow-s3"})
vec(PERMISSION, "read-account-principal", "read", "An AWS principal (no Service) reads as its ARN",
    [ok("lambda", "GetPolicy", function_policy(OTHER_STATEMENT))],
    identifier={"FunctionName": "jobs", "Id": "allow-account"})
vec(PERMISSION, "read-not-found", "read", "No statement with that Sid: NotFound with the mapping's code",
    [ok("lambda", "GetPolicy", function_policy(OTHER_STATEMENT))], covers=("call.match", "call.not_found"),
    identifier={"FunctionName": "jobs", "Id": "allow-s3"})
vec(PERMISSION, "read-no-policy", "read", "No policy at all: ResourceNotFoundException",
    [err("lambda", "GetPolicy", "ResourceNotFoundException", 404)],
    identifier={"FunctionName": "jobs", "Id": "allow-s3"})
vec(PERMISSION, "read-many", "read_many",
    "No list.params.by_ids: one read per identifier, NotFound ones answered absent",
    [ok("lambda", "GetPolicy", function_policy(STATEMENT)), ok("lambda", "GetPolicy", function_policy(STATEMENT))],
    identifiers=[{"FunctionName": "jobs", "Id": "allow-s3"}, {"FunctionName": "jobs", "Id": "gone"}])
vec(PERMISSION, "update-create-only", "update", "Every property is create-only: no update entry, NotUpdatable",
    identifier={"FunctionName": "jobs", "Id": "allow-s3"}, patch={"Principal": "sns.amazonaws.com"}, current={})
vec(PERMISSION, "delete", "delete", "RemovePermission", [ok("lambda", "RemovePermission")],
    identifier={"FunctionName": "jobs", "Id": "allow-s3"})
vec(PERMISSION, "tag-unsupported", "tag", "No tags key: Invalid TagsUnsupported",
    identifier={"FunctionName": "jobs", "Id": "allow-s3"}, tags={"k": "v"})
vec(PERMISSION, "list-unsupported", "list", "No list key: Invalid NoListApi")


# =========================================================================== Budgets::Budget

BUDGET = "Budgets/Budget"
BUDGET_DEF = {"BudgetName": "monthly", "BudgetType": "COST", "TimeUnit": "MONTHLY",
              "BudgetLimit": {"Amount": 20, "Unit": "USD"}}
NOTIFICATION = {"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 80.0}
SUBSCRIBER = {"SubscriptionType": "EMAIL", "Address": "ops@example.com"}


def budget(name: str = "monthly", **extra: Any) -> dict[str, Any]:
    return {"BudgetName": name, "BudgetLimit": {"Amount": "20.0", "Unit": "USD"}, "TimeUnit": "MONTHLY",
            "BudgetType": "COST", "TimePeriod": {"Start": T0, "End": dt.datetime(2087, 6, 15, tzinfo=dt.UTC)},
            "CostTypes": {"IncludeTax": True, "IncludeCredit": False}, **extra}


vec(BUDGET, "create", "create",
    "CreateBudget: the amount as a string (to_string), notifications compacted, tags in ResourceTags",
    [ok("budgets", "CreateBudget")], covers=("value.numbers",),
    properties={"Budget": BUDGET_DEF, "NotificationsWithSubscribers": [
        {"Notification": {**NOTIFICATION, "Threshold": 80, "ThresholdType": None}, "Subscribers": [SUBSCRIBER]}]},
    tags=TAGS)
vec(BUDGET, "plan-identifier", "plan_identifier", "The identifier is the nested name",
    properties={"Budget": BUDGET_DEF})
vec(BUDGET, "read", "read",
    "DescribeBudget (items on a call that cannot paginate); for_each over the notifications (paginated) with one "
    "subscriber listing each, bound as [{item, out}]; amounts back as numbers; the ThresholdType AWS leaves out "
    "reads as PERCENTAGE",
    [ok("budgets", "DescribeBudget", {"Budget": budget()}),
     ok("budgets", "DescribeNotificationsForBudget", {"Notifications": [{**NOTIFICATION, "NotificationState": "OK"}],
                                                      "NextToken": "n2"}),
     ok("budgets", "DescribeSubscribersForNotification", {"Subscribers": [SUBSCRIBER]}),
     ok("budgets", "DescribeNotificationsForBudget", {"Notifications": [
         {**NOTIFICATION, "Threshold": 100.5, "ThresholdType": "ABSOLUTE_VALUE"}]}),
     ok("budgets", "DescribeSubscribersForNotification", {"Subscribers": [SUBSCRIBER]}),
     ok("budgets", "ListTagsForResource", {"ResourceTags": kv(TAGS)})],
    covers=("call.for_each", "fn.number", "pagination"), identifier={"Id": "monthly"})
vec(BUDGET, "read-not-found", "read", "NotFoundException: NotFound (pattern)",
    [err("budgets", "DescribeBudget", "NotFoundException")], identifier={"Id": "monthly"})
vec(BUDGET, "update", "update",
    "UpdateBudget replaces the whole budget: the fields the mapping does not serve are sent back as read "
    "(timestamps pass through unchanged); YAML merge keys build the parameters",
    [ok("budgets", "DescribeBudget", {"Budget": budget()}), ok("budgets", "UpdateBudget")],
    covers=("value.timestamp", "yaml.merge"),
    identifier={"Id": "monthly"}, patch={"Budget": {**BUDGET_DEF, "BudgetLimit": {"Amount": 50.5, "Unit": "USD"}}},
    current={"Budget": BUDGET_DEF})
vec(BUDGET, "update-create-only", "update", "NotificationsWithSubscribers is create-only: NotUpdatable",
    identifier={"Id": "monthly"}, patch={"NotificationsWithSubscribers": []}, current={})
vec(BUDGET, "delete", "delete", "DeleteBudget", [ok("budgets", "DeleteBudget")], identifier={"Id": "monthly"})
vec(BUDGET, "tag", "tag", "TagResource on the let ARN", [ok("budgets", "TagResource")], identifier={"Id": "monthly"},
    tags={"env": "prod"})
vec(BUDGET, "untag", "untag", "UntagResource", [ok("budgets", "UntagResource")], identifier={"Id": "monthly"},
    keys=["env"])
vec(BUDGET, "find-by-natural-key", "find_by_natural_key",
    "natural_key [$Budget.BudgetName]: list everything (DescribeBudgets items as the read call) and compare inside "
    "the nested property",
    [ok("budgets", "DescribeBudgets", {"Budgets": [budget(), budget("yearly")]}),
     ok("budgets", "DescribeNotificationsForBudget", {"Notifications": []}),
     ok("budgets", "ListTagsForResource", {"ResourceTags": []}),
     ok("budgets", "DescribeNotificationsForBudget", {"Notifications": []}),
     ok("budgets", "ListTagsForResource", {"ResourceTags": []})],
    covers=("natural_key", "list.as"), keys=[{"Budget": {"BudgetName": "monthly", "TimeUnit": "ANNUALLY"}}])


# =========================================================================== CodeBuild::Project

PROJECT = "CodeBuild/Project"
PROJECT_ARN = f"arn:aws:codebuild:eu-west-3:{ACCOUNT}:project/build"
SOURCE = {"Type": "NO_SOURCE", "BuildSpec": "version: 0.2\n"}
ENVIRONMENT = {"Type": "LINUX_CONTAINER", "Image": "aws/codebuild/standard:7.0", "ComputeType": "BUILD_GENERAL1_SMALL",
               "EnvironmentVariables": [{"Name": "MODE", "Value": "prod"},
                                        {"Name": "TOKEN", "Value": "/app/token", "Type": "PARAMETER_STORE"}]}


def project(name: str = "build", **extra: Any) -> dict[str, Any]:
    return {"name": name, "arn": PROJECT_ARN.replace("/build", "/" + name), "description": "builds",
            "source": {"type": "NO_SOURCE", "buildspec": "version: 0.2\n", "insecureSsl": False},
            "artifacts": {"type": "NO_ARTIFACTS"},
            "environment": {"type": "LINUX_CONTAINER", "image": "aws/codebuild/standard:7.0",
                            "computeType": "BUILD_GENERAL1_SMALL", "privilegedMode": False,
                            "imagePullCredentialsType": "CODEBUILD",
                            "environmentVariables": [{"name": "MODE", "value": "prod", "type": "PLAINTEXT"},
                                                     {"name": "TOKEN", "value": "/app/token",
                                                      "type": "PARAMETER_STORE"}]},
            "serviceRole": ROLE_ARN, "timeoutInMinutes": 60, "queuedTimeoutInMinutes": 480,
            "tags": kv(TAGS, "key", "value"), "created": T0, "lastModified": T1,
            "logsConfig": {"cloudWatchLogs": {"status": "ENABLED"}, "s3Logs": {"status": "DISABLED"}}, **extra}


vec(PROJECT, "create", "create",
    "CreateProject: PascalCase properties to camelCase parameters, environment variables compacted, tags as "
    "key/value",
    [ok("codebuild", "CreateProject", {"project": project()})], covers=("fn.compact", "fn.kv_list"),
    properties={"Name": "build", "Description": "builds", "ServiceRole": ROLE_ARN, "Source": SOURCE,
                "Artifacts": {"Type": "NO_ARTIFACTS"}, "Environment": ENVIRONMENT,
                "LogsConfig": {"CloudWatchLogs": {"Status": "ENABLED"}}}, tags=TAGS)
vec(PROJECT, "plan-identifier", "plan_identifier", "The identifier is the name", properties={"Name": "build"})
vec(PROJECT, "read", "read",
    "BatchGetProjects (match by name); API defaults read as unset (privilegedMode false, PLAINTEXT)",
    [ok("codebuild", "BatchGetProjects", {"projects": [project()]})],
    covers=("call.match",), identifier={"Name": "build"})
vec(PROJECT, "read-not-found", "read", "BatchGetProjects answers the name not found: match fails, NotFound",
    [ok("codebuild", "BatchGetProjects", {"projects": [], "projectsNotFound": ["build"]})],
    covers=("call.match", "call.not_found"), identifier={"Name": "build"})
vec(PROJECT, "update-description", "update",
    "Only the description: the raw read is skipped (`when`), UpdateProject carries name and description only",
    [ok("codebuild", "UpdateProject", {"project": project()})], covers=("call.when", "value.drop_null"),
    identifier={"Name": "build"}, patch={"Description": "new"}, current={"Name": "build"})
vec(PROJECT, "update-environment", "update",
    "Environment changed: the project is read raw and the change set over it (fields not served survive); the "
    "variables the program dropped are not kept from the project (O-20): sent as none",
    [ok("codebuild", "BatchGetProjects", {"projects": [project()]}),
     ok("codebuild", "UpdateProject", {"project": project()})],
    covers=("fn.merge",), identifier={"Name": "build"},
    patch={"Environment": {**ENVIRONMENT, "ComputeType": "BUILD_GENERAL1_MEDIUM", "EnvironmentVariables": None}},
    current={"Name": "build", "Environment": ENVIRONMENT})
vec(PROJECT, "update-removed-members", "update",
    "Members the program removed are not kept from the project (O-20): privilegedMode back to its default false, "
    "only the listed variable, the source's location and clone depth dropped; what the subset does not serve "
    "(image pull credentials, insecureSsl) is still sent back",
    [ok("codebuild", "BatchGetProjects", {"projects": [project(
        source={"type": "GITHUB", "location": "https://github.com/o/r", "gitCloneDepth": 1,
                "buildspec": "version: 0.2\n", "insecureSsl": False},
        environment={"type": "LINUX_CONTAINER", "image": "aws/codebuild/standard:7.0",
                     "computeType": "BUILD_GENERAL1_SMALL", "privilegedMode": True,
                     "imagePullCredentialsType": "CODEBUILD",
                     "environmentVariables": [{"name": "MODE", "value": "prod", "type": "PLAINTEXT"},
                                              {"name": "OLD", "value": "1", "type": "PLAINTEXT"}]})]}),
     ok("codebuild", "UpdateProject", {"project": project()})],
    covers=("fn.merge", "fn.compact"), identifier={"Name": "build"},
    patch={"Source": SOURCE,
           "Environment": {**ENVIRONMENT, "EnvironmentVariables": [{"Name": "MODE", "Value": "prod"}]}},
    current={"Name": "build",
             "Source": {"Type": "GITHUB", "Location": "https://github.com/o/r", "GitCloneDepth": 1,
                        "BuildSpec": "version: 0.2\n"},
             "Environment": {**ENVIRONMENT, "PrivilegedMode": True,
                             "EnvironmentVariables": [{"Name": "MODE", "Value": "prod"}, {"Name": "OLD", "Value": "1"}]}})
vec(PROJECT, "update-location-removed-alone", "update",
    "Only Source.Location removed (O-20, shell part): the shell sends the source without it, the members the "
    "program never named kept from the project (here the build spec), so the location alone is dropped",
    [ok("codebuild", "BatchGetProjects", {"projects": [project(
        source={"type": "S3", "location": "bucket/src.zip", "buildspec": "version: 0.2\n", "insecureSsl": False})]}),
     ok("codebuild", "UpdateProject", {"project": project()})],
    covers=("fn.merge", "fn.compact"), identifier={"Name": "build"},
    patch={"Source": {"Type": "S3", "BuildSpec": "version: 0.2\n"}},
    current={"Name": "build", "Source": {"Type": "S3", "Location": "bucket/src.zip", "BuildSpec": "version: 0.2\n"}})
vec(PROJECT, "update-variables-removed-alone", "update",
    "Every environment variable removed, nothing else in Environment (O-20, shell part): sent as none",
    [ok("codebuild", "BatchGetProjects", {"projects": [project()]}),
     ok("codebuild", "UpdateProject", {"project": project()})],
    covers=("fn.merge", "fn.compact"), identifier={"Name": "build"},
    patch={"Environment": {k: v for k, v in ENVIRONMENT.items() if k != "EnvironmentVariables"}},
    current={"Name": "build", "Environment": ENVIRONMENT})
vec(PROJECT, "update-cleared", "update",
    "None values: TimeoutInMinutes its default, Description cleared \"\", LogsConfig cleared to its API default "
    "(a structure)",
    [ok("codebuild", "BatchGetProjects", {"projects": [project()]}),
     ok("codebuild", "UpdateProject", {"project": project()})],
    covers=("update.cleared", "update.default"), identifier={"Name": "build"},
    patch={"TimeoutInMinutes": None, "Description": None, "LogsConfig": None},
    current={"Name": "build", "TimeoutInMinutes": 30, "Description": "builds",
             "LogsConfig": {"CloudWatchLogs": {"Status": "DISABLED"}}})
vec(PROJECT, "update-create-only", "update", "Name is create-only: NotUpdatable", identifier={"Name": "build"},
    patch={"Name": "x"}, current={})
vec(PROJECT, "delete", "delete", "DeleteProject", [ok("codebuild", "DeleteProject")], identifier={"Name": "build"})
vec(PROJECT, "tag", "tag", "Whole-set tags (replace = UpdateProject tags): read, merge, replace",
    [ok("codebuild", "BatchGetProjects", {"projects": [project()]}),
     ok("codebuild", "UpdateProject", {"project": project()})],
    covers=("tags.whole_set",), identifier={"Name": "build"}, tags={"env": "prod"})
vec(PROJECT, "untag-clear", "untag", "Every tag removed: the clear call (UpdateProject tags [])",
    [ok("codebuild", "BatchGetProjects", {"projects": [project(tags=kv({"env": "a"}, "key", "value"))]}),
     ok("codebuild", "UpdateProject", {"project": project()})],
    covers=("tags.whole_set",), identifier={"Name": "build"}, keys=["env"])
vec(PROJECT, "list", "list",
    "A batched for_each as the list call: ListProjects pages (nextToken) → one BatchGetProjects per page; list.items "
    "[].out[] flattens the answers, each the read call (list.as)",
    [ok("codebuild", "ListProjects", {"projects": ["build"], "nextToken": "t2"}),
     ok("codebuild", "BatchGetProjects", {"projects": [project()]}),
     ok("codebuild", "ListProjects", {"projects": ["deploy"]}),
     ok("codebuild", "BatchGetProjects", {"projects": [project("deploy")]})],
    covers=("call.for_each", "call.batch", "list.items", "list.as"))


# =========================================================================== EC2::VPC

VPC = "EC2/VPC"


def vpc(vpc_id: str = "vpc-0a1", **extra: Any) -> dict[str, Any]:
    return {"VpcId": vpc_id, "CidrBlock": "10.0.0.0/16", "State": "available", "DhcpOptionsId": "dopt-1",
            "InstanceTenancy": "default", "IsDefault": False, "OwnerId": ACCOUNT, "Tags": kv(TAGS), **extra}


def vpc_attributes(vpc_id: str = "vpc-0a1", support: bool = True, hostnames: bool = False) -> list[dict[str, Any]]:
    return [ok("ec2", "DescribeVpcAttribute", {"VpcId": vpc_id, "EnableDnsSupport": {"Value": support}}),
            ok("ec2", "DescribeVpcAttribute", {"VpcId": vpc_id, "EnableDnsHostnames": {"Value": hostnames}})]


vec(VPC, "create", "create",
    "CreateVpc with TagSpecifications; waited until available (the wait call answers a structure, no items); "
    "then the after_create attributes, the second retried on NotFound (eventual consistency)",
    [ok("ec2", "CreateVpc", {"Vpc": vpc(State="pending", Tags=[])}),
     ok("ec2", "DescribeVpcs", {"Vpcs": [vpc(State="pending")]}),
     ok("ec2", "DescribeVpcs", {"Vpcs": [vpc()]}),
     ok("ec2", "ModifyVpcAttribute"),
     err("ec2", "ModifyVpcAttribute", "InvalidVpcID.NotFound"),
     ok("ec2", "ModifyVpcAttribute")],
    covers=("wait", "update.after_create", "call.retry"),
    properties={"CidrBlock": "10.0.0.0/16", "EnableDnsSupport": True, "EnableDnsHostnames": True}, tags=TAGS)
vec(VPC, "create-untagged", "create",
    "No tags: TagSpecifications is null (when) and dropped; no DNS property set: no after_create call",
    [ok("ec2", "CreateVpc", {"Vpc": vpc(Tags=[])}), ok("ec2", "DescribeVpcs", {"Vpcs": [vpc()]})],
    covers=("fn.when", "value.drop_null"), properties={"CidrBlock": "10.0.0.0/16"}, tags=None)
vec(VPC, "read", "read", "DescribeVpcs (match by id) and the two DNS attributes",
    [ok("ec2", "DescribeVpcs", {"Vpcs": [vpc()]}), *vpc_attributes()], identifier={"VpcId": "vpc-0a1"})
vec(VPC, "read-default", "read", "absent_if: the default VPC is AWS's: gone",
    [ok("ec2", "DescribeVpcs", {"Vpcs": [vpc(IsDefault=True)]})], covers=("call.absent_if",),
    identifier={"VpcId": "vpc-0a1"})
vec(VPC, "read-not-found", "read", "InvalidVpcID.NotFound (pattern): NotFound",
    [err("ec2", "DescribeVpcs", "InvalidVpcID.NotFound")], identifier={"VpcId": "vpc-0a1"})
vec(VPC, "update", "update", "ModifyVpcAttribute with a boolean value",
    [ok("ec2", "ModifyVpcAttribute")], identifier={"VpcId": "vpc-0a1"}, patch={"EnableDnsHostnames": True},
    current={"EnableDnsHostnames": False})
vec(VPC, "update-create-only", "update", "CidrBlock is create-only: NotUpdatable", identifier={"VpcId": "vpc-0a1"},
    patch={"CidrBlock": "10.1.0.0/16"}, current={})
vec(VPC, "delete", "delete", "DeleteVpc", [ok("ec2", "DeleteVpc")], identifier={"VpcId": "vpc-0a1"})
vec(VPC, "tag", "tag", "CreateTags", [ok("ec2", "CreateTags")], identifier={"VpcId": "vpc-0a1"},
    tags={"env": "prod"})
vec(VPC, "untag", "untag", "DeleteTags with [{Key}] built from the keys", [ok("ec2", "DeleteTags")],
    identifier={"VpcId": "vpc-0a1"}, keys=["env", "team"])
vec(VPC, "read-many", "read_many",
    "list.params.by_ids: one DescribeVpcs filtered by the ids; an id not answered is absent",
    [ok("ec2", "DescribeVpcs", {"Vpcs": [vpc()]}), *vpc_attributes()],
    covers=("list.params.by_ids",), identifiers=[{"VpcId": "vpc-0a1"}, {"VpcId": "vpc-0b2"}])
vec(VPC, "list-by-owner", "list_by_owner",
    "list.params.by_owner: tag filters on the server (one tag:<key> filter per tag)",
    [ok("ec2", "DescribeVpcs", {"Vpcs": [vpc()]}), *vpc_attributes()],
    covers=("list.params.by_owner",), tags=MARKERS)
vec(VPC, "list", "list", "DescribeVpcs paginated (NextToken); where drops the default VPC",
    [ok("ec2", "DescribeVpcs", {"Vpcs": [vpc("vpc-def", IsDefault=True)], "NextToken": "n2"}),
     ok("ec2", "DescribeVpcs", {"Vpcs": [vpc()]}), *vpc_attributes()],
    covers=("list.where", "pagination"))


# =========================================================================== EC2::Subnet

SUBNET = "EC2/Subnet"


def subnet(**extra: Any) -> dict[str, Any]:
    return {"SubnetId": "subnet-0a1", "VpcId": "vpc-0a1", "CidrBlock": "10.0.1.0/24", "AvailabilityZone": "eu-west-3a",
            "AvailableIpAddressCount": 251, "State": "available", "DefaultForAz": False, "MapPublicIpOnLaunch": False,
            "Tags": kv(TAGS), **extra}


vec(SUBNET, "create", "create", "CreateSubnet, waited available (first poll), then MapPublicIpOnLaunch",
    [ok("ec2", "CreateSubnet", {"Subnet": subnet(State="pending")}),
     ok("ec2", "DescribeSubnets", {"Subnets": [subnet()]}),
     ok("ec2", "ModifySubnetAttribute")],
    covers=("wait", "update.after_create"),
    properties={"VpcId": "vpc-0a1", "CidrBlock": "10.0.1.0/24", "AvailabilityZone": "eu-west-3a",
                "MapPublicIpOnLaunch": True}, tags=TAGS)
vec(SUBNET, "read", "read", "DescribeSubnets (match by id)", [ok("ec2", "DescribeSubnets", {"Subnets": [subnet()]})],
    identifier={"SubnetId": "subnet-0a1"})
vec(SUBNET, "read-default", "read", "absent_if: a default subnet is AWS's: gone",
    [ok("ec2", "DescribeSubnets", {"Subnets": [subnet(DefaultForAz=True)]})], covers=("call.absent_if",),
    identifier={"SubnetId": "subnet-0a1"})
vec(SUBNET, "read-not-found", "read", "InvalidSubnetID.NotFound: NotFound",
    [err("ec2", "DescribeSubnets", "InvalidSubnetID.NotFound")], identifier={"SubnetId": "subnet-0a1"})
vec(SUBNET, "update", "update", "MapPublicIpOnLaunch back to None: its registry default (false)",
    [ok("ec2", "ModifySubnetAttribute")], covers=("update.default",), identifier={"SubnetId": "subnet-0a1"},
    patch={"MapPublicIpOnLaunch": None}, current={"MapPublicIpOnLaunch": True})
vec(SUBNET, "update-create-only", "update", "CidrBlock is create-only: NotUpdatable",
    identifier={"SubnetId": "subnet-0a1"}, patch={"CidrBlock": "10.0.2.0/24"}, current={})
vec(SUBNET, "delete", "delete", "DeleteSubnet", [ok("ec2", "DeleteSubnet")], identifier={"SubnetId": "subnet-0a1"})
vec(SUBNET, "tag", "tag", "CreateTags", [ok("ec2", "CreateTags")], identifier={"SubnetId": "subnet-0a1"},
    tags={"env": "prod"})
vec(SUBNET, "untag", "untag", "DeleteTags", [ok("ec2", "DeleteTags")], identifier={"SubnetId": "subnet-0a1"},
    keys=["env"])
vec(SUBNET, "list", "list", "where drops default subnets",
    [ok("ec2", "DescribeSubnets", {"Subnets": [subnet(SubnetId="subnet-def", DefaultForAz=True), subnet()]})],
    covers=("list.where",))


# =========================================================================== EC2::SecurityGroup

GROUP = "EC2/SecurityGroup"


def group(**extra: Any) -> dict[str, Any]:
    return {"GroupId": "sg-0a1", "GroupName": "app", "Description": "app servers", "VpcId": "vpc-0a1",
            "OwnerId": ACCOUNT, "IpPermissions": [], "IpPermissionsEgress": [], "Tags": kv(TAGS), **extra}


vec(GROUP, "create", "create", "CreateSecurityGroup with TagSpecifications",
    [ok("ec2", "CreateSecurityGroup", {"GroupId": "sg-0a1"})],
    properties={"GroupName": "app", "GroupDescription": "app servers", "VpcId": "vpc-0a1"}, tags=TAGS)
vec(GROUP, "read", "read", "DescribeSecurityGroups (match by id)",
    [ok("ec2", "DescribeSecurityGroups", {"SecurityGroups": [group()]})], identifier={"Id": "sg-0a1"})
vec(GROUP, "read-default", "read", "absent_if: a VPC's default group is AWS's: gone",
    [ok("ec2", "DescribeSecurityGroups", {"SecurityGroups": [group(GroupName="default")]})],
    covers=("call.absent_if",), identifier={"Id": "sg-0a1"})
vec(GROUP, "read-not-found", "read", "InvalidGroup.NotFound: NotFound",
    [err("ec2", "DescribeSecurityGroups", "InvalidGroup.NotFound")], identifier={"Id": "sg-0a1"})
vec(GROUP, "update-create-only", "update",
    "No update entry at all (only tags change in place): any patch is NotUpdatable",
    identifier={"Id": "sg-0a1"}, patch={"GroupDescription": "x"}, current={})
vec(GROUP, "delete", "delete", "DeleteSecurityGroup", [ok("ec2", "DeleteSecurityGroup")], identifier={"Id": "sg-0a1"})
vec(GROUP, "delete-in-use", "delete", "DependencyViolation (still referenced): its class, retried by the engine",
    [err("ec2", "DeleteSecurityGroup", "DependencyViolation")], identifier={"Id": "sg-0a1"})
vec(GROUP, "tag", "tag", "CreateTags", [ok("ec2", "CreateTags")], identifier={"Id": "sg-0a1"}, tags={"env": "prod"})
vec(GROUP, "untag", "untag", "DeleteTags", [ok("ec2", "DeleteTags")], identifier={"Id": "sg-0a1"}, keys=["env"])
vec(GROUP, "list-by-owner", "list_by_owner", "Tag filters on the server; where drops default groups",
    [ok("ec2", "DescribeSecurityGroups", {"SecurityGroups": [group(GroupId="sg-def", GroupName="default"), group()]})],
    covers=("list.params.by_owner", "list.where"), tags={"buldoz:stack": "app"})


# =========================================================================== EC2::SecurityGroupIngress

INGRESS = "EC2/SecurityGroupIngress"


def rule(**extra: Any) -> dict[str, Any]:
    return {"SecurityGroupRuleId": "sgr-0a1", "GroupId": "sg-0a1", "GroupOwnerId": ACCOUNT, "IsEgress": False,
            "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "CidrIpv4": "10.0.0.0/8", "Description": "https",
            "Tags": [], **extra}


vec(INGRESS, "create", "create",
    "AuthorizeSecurityGroupIngress with one permission; the identifier is the one rule id answered",
    [ok("ec2", "AuthorizeSecurityGroupIngress", {"Return": True, "SecurityGroupRules": [rule()]})],
    covers=("fn.to_string",),
    properties={"GroupId": "sg-0a1", "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "CidrIp": "10.0.0.0/8",
                "Description": "https"})
vec(INGRESS, "create-two-rules", "create",
    "Two sources give two rules, which this type cannot be: `fail` (Fatal UnexpectedRules), message from the "
    "mapping", [ok("ec2", "AuthorizeSecurityGroupIngress", {"Return": True, "SecurityGroupRules": [
        rule(), rule(SecurityGroupRuleId="sgr-0b2", CidrIpv4=None, CidrIpv6="::/0")]})],
    covers=("call.fail", "template"), exact_message=True,
    properties={"GroupId": "sg-0a1", "IpProtocol": "-1", "CidrIp": "10.0.0.0/8", "CidrIpv6": "::/0"})
vec(INGRESS, "read", "read", "DescribeSecurityGroupRules (match id and IsEgress false)",
    [ok("ec2", "DescribeSecurityGroupRules", {"SecurityGroupRules": [rule()]})], identifier={"Id": "sgr-0a1"})
vec(INGRESS, "read-egress", "read", "A rule id that is an egress rule does not match: NotFound",
    [ok("ec2", "DescribeSecurityGroupRules", {"SecurityGroupRules": [rule(IsEgress=True)]})],
    covers=("call.match",), identifier={"Id": "sgr-0a1"})
vec(INGRESS, "update", "update",
    "Only the description changes in place: ModifySecurityGroupRules with the whole rule (group from current)",
    [ok("ec2", "ModifySecurityGroupRules", {"Return": True})], identifier={"Id": "sgr-0a1"},
    patch={"Description": None},
    current={"GroupId": "sg-0a1", "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "CidrIp": "10.0.0.0/8",
             "Description": "https"})
vec(INGRESS, "update-create-only", "update", "CidrIp is create-only: NotUpdatable", identifier={"Id": "sgr-0a1"},
    patch={"CidrIp": "0.0.0.0/0"}, current={})
vec(INGRESS, "delete", "delete", "The rule is read first (its group), then revoked",
    [ok("ec2", "DescribeSecurityGroupRules", {"SecurityGroupRules": [rule()]}),
     ok("ec2", "RevokeSecurityGroupIngress", {"Return": True})],
    identifier={"Id": "sgr-0a1"})
vec(INGRESS, "children", "children",
    "list.params.children_of: the group's rules on the server; where drops egress rules",
    [ok("ec2", "DescribeSecurityGroupRules", {"SecurityGroupRules": [rule(), rule(SecurityGroupRuleId="sgr-e",
                                                                                   IsEgress=True)]})],
    covers=("list.params.children_of", "list.where"), parent_id="sg-0a1")
vec(INGRESS, "read-many", "read_many", "list.params.by_ids filter",
    [ok("ec2", "DescribeSecurityGroupRules", {"SecurityGroupRules": [rule()]})],
    covers=("list.params.by_ids",), identifiers=[{"Id": "sgr-0a1"}])


# =========================================================================== Scheduler::Schedule

SCHEDULE = "Scheduler/Schedule"
SCHEDULE_ARN = f"arn:aws:scheduler:eu-west-3:{ACCOUNT}:schedule/default/nightly"
TARGET = {"Arn": FN_ARN, "RoleArn": ROLE_ARN, "Input": "{}"}


def schedule(**extra: Any) -> dict[str, Any]:
    return {"Arn": SCHEDULE_ARN, "GroupName": "default", "Name": "nightly", "ScheduleExpression": "cron(0 3 * * ? *)",
            "ScheduleExpressionTimezone": "Europe/Paris", "State": "ENABLED", "FlexibleTimeWindow": {"Mode": "OFF"},
            "Target": {**TARGET, "RetryPolicy": {"MaximumEventAgeInSeconds": 86400, "MaximumRetryAttempts": 185},
                       "DeadLetterConfig": {"Arn": DLQ_ARN}},
            "CreationDate": T0, "LastModificationDate": T1, "StartDate": T0, "KmsKeyArn": KMS_ARN, **extra}


vec(SCHEDULE, "create", "create",
    "CreateSchedule from the YAML-merged definition; the client token truncated to the API's 64 characters",
    [ok("scheduler", "CreateSchedule", {"ScheduleArn": SCHEDULE_ARN})], covers=("fn.truncate", "yaml.merge"),
    properties={"Name": "nightly", "ScheduleExpression": "cron(0 3 * * ? *)",
                "ScheduleExpressionTimezone": "Europe/Paris", "FlexibleTimeWindow": {"Mode": "OFF"},
                "Target": TARGET}, client_token="t" * 40 + "-" + "0123456789abcdef0123456789")
vec(SCHEDULE, "create-conflict", "create",
    "ConflictException on create is AlreadyExists (the call's table beats the type's OperationInProgress)",
    [err("scheduler", "CreateSchedule", "ConflictException", 409)], covers=("call.errors", "errors"),
    properties={"Name": "nightly", "ScheduleExpression": "rate(1 hour)", "FlexibleTimeWindow": {"Mode": "OFF"},
                "Target": TARGET}, client_token="tok")
_ROLE_NOT_YET = "The execution role you provide must allow AWS EventBridge Scheduler to assume the role."
vec(SCHEDULE, "create-role-propagating", "create",
    "retry.message: the ValidationException of a role IAM has not propagated yet is sent again (1, 2, 4 s, same "
    "client token) until the create goes through",
    [*[err("scheduler", "CreateSchedule", "ValidationException", 400, _ROLE_NOT_YET) for _ in range(3)],
     ok("scheduler", "CreateSchedule", {"ScheduleArn": SCHEDULE_ARN})],
    covers=("call.retry", "call.retry.message"),
    properties={"Name": "nightly", "ScheduleExpression": "rate(1 hour)", "FlexibleTimeWindow": {"Mode": "OFF"},
                "Target": TARGET}, client_token="tok")
vec(SCHEDULE, "create-invalid", "create",
    "retry.message: another ValidationException is not sent again: Invalid at once",
    [err("scheduler", "CreateSchedule", "ValidationException", 400, "Invalid Schedule Expression rate(1 hours).")],
    covers=("call.retry", "call.retry.message"),
    properties={"Name": "nightly", "ScheduleExpression": "rate(1 hours)", "FlexibleTimeWindow": {"Mode": "OFF"},
                "Target": TARGET}, client_token="tok")
vec(SCHEDULE, "plan-identifier", "plan_identifier", "The identifier is the name", properties={"Name": "nightly"})
vec(SCHEDULE, "read", "read", "GetSchedule; the target reduced to the served fields",
    [ok("scheduler", "GetSchedule", schedule())], identifier={"Name": "nightly"})
vec(SCHEDULE, "read-not-found", "read", "ResourceNotFoundException: NotFound",
    [err("scheduler", "GetSchedule", "ResourceNotFoundException", 404)], identifier={"Name": "nightly"})
SCHEDULE_CURRENT = {"Name": "nightly", "ScheduleExpression": "cron(0 3 * * ? *)",
                    "ScheduleExpressionTimezone": "Europe/Paris", "State": "ENABLED",
                    "FlexibleTimeWindow": {"Mode": "OFF"},
                    "Target": {**TARGET, "RetryPolicy": {"MaximumEventAgeInSeconds": 86400,
                                                         "MaximumRetryAttempts": 185}}}
vec(SCHEDULE, "update", "update",
    "UpdateSchedule replaces the definition: read raw first; unserved fields (start date: a timestamp, KMS key, "
    "the target's dead-letter queue via merge) are sent back",
    [ok("scheduler", "GetSchedule", schedule()), ok("scheduler", "UpdateSchedule", {"ScheduleArn": SCHEDULE_ARN})],
    covers=("value.timestamp", "fn.merge"), identifier={"Name": "nightly"},
    patch={"ScheduleExpression": "rate(2 hours)"}, current=SCHEDULE_CURRENT)
vec(SCHEDULE, "update-target-removed", "update",
    "Target members the program removed (Input, RetryPolicy) are not kept from the schedule (as CodeBuild's O-20): "
    "dropped, so the API's defaults apply; the unserved dead-letter queue is still sent back",
    [ok("scheduler", "GetSchedule", schedule()), ok("scheduler", "UpdateSchedule", {"ScheduleArn": SCHEDULE_ARN})],
    covers=("fn.merge", "fn.compact"), identifier={"Name": "nightly"},
    patch={"Target": {"Arn": FN_ARN, "RoleArn": ROLE_ARN}}, current=SCHEDULE_CURRENT)
vec(SCHEDULE, "update-create-only", "update", "Name is create-only: NotUpdatable", identifier={"Name": "nightly"},
    patch={"Name": "x"}, current={})
vec(SCHEDULE, "delete", "delete", "DeleteSchedule in the default group", [ok("scheduler", "DeleteSchedule")],
    identifier={"Name": "nightly"})
vec(SCHEDULE, "delete-busy", "delete", "ConflictException elsewhere: the type's table makes it OperationInProgress",
    [err("scheduler", "DeleteSchedule", "ConflictException", 409)], covers=("errors",),
    identifier={"Name": "nightly"})
vec(SCHEDULE, "list", "list", "ListSchedules in the default group, one read each",
    [ok("scheduler", "ListSchedules", {"Schedules": [{"Name": "nightly", "GroupName": "default",
                                                      "Arn": SCHEDULE_ARN, "State": "ENABLED"}]}),
     ok("scheduler", "GetSchedule", schedule())])


# =========================================================================== values.json

_TS = {"$timestamp": "2026-01-02T03:04:05Z"}
CONTEXT = {
    "props": {"name": "jobs", "n": 5, "flag": False, "empty": "", "zero": 0, "list": ["b", "a"],
              "nested": {"a": None, "b": 1}, "tags": {"b": "2", "a": "1"}},
    "instance": {"partition": "aws", "account": ACCOUNT, "region": "eu-west-3"},
    "id": {"QueueUrl": QUEUE},
    "out": {"CreatedAt": _TS, "Ms": 1767323045123, "Numeric": "1767323045", "Amount": "20.0", "Half": "20.5",
            "Policy": json.dumps({"Statement": [{"Sid": "a"}]}),
            "TagList": [{"Key": "b", "Value": "2"}, {"Key": "a"}],
            "KmsTags": [{"TagKey": "k", "TagValue": "v"}], "Arn": "arn:aws:logs:eu-west-3:1:log-group:/a:*"},
}

VALUE_CASES: list[tuple[str, Any, str]] = [
    # (description, value, note)
    ("a plain string is itself", "abc", ""),
    ("a string without a leading $ stays literal, even with $ inside", "a$b", ""),
    ("$$ escapes a leading $", "$$literal", ""),
    ("$$ also disables templates", "$${props.name}", ""),
    ("$ starts a JMESPath expression", "$props.name", ""),
    ("a missing path is null", "$props.missing", ""),
    ("JMESPath literals need backticks", "$`true`", ""),
    ("!a.b parses as (!a).b", "$!props.nested.b", ""),
    ("!(a.b) negates the path", "$!(props.nested.b)", ""),
    ("|| falls back on a false value (empty string)", "$props.empty || 'none'", ""),
    ("|| keeps 0 (JMESPath truthiness: 0 is true)", "$props.zero || `7`", ""),
    ("a template concatenates pieces", "arn:${instance.partition}:sqs:${instance.region}:${instance.account}:"
                                       "${props.name}", ""),
    ("a template piece that is null makes the whole value null", "x-${props.missing}-y", ""),
    ("a template piece that is a number is written in decimal", "n=${props.n}", ""),
    ("an empty string piece is kept", "[${props.empty}]", ""),
    ("an object drops null members", {"a": "$props.missing", "b": "$props.n", "c": "lit"}, ""),
    ("an object all of whose members are null is null", {"a": "$props.missing", "b": "$props.other"}, ""),
    ("an empty object literal stays an empty object", {}, ""),
    ("nested objects collapse bottom-up", {"outer": {"inner": "$props.missing"}, "keep": 1}, ""),
    ("a list drops null items", ["$props.missing", "a", "$props.n"], ""),
    ("an empty list stays an empty list", [], ""),
    ("a list whose items are all null is an empty list, not null", ["$props.missing"], ""),
    ("an object member that is an empty list is kept", {"a": []}, ""),
    ("non-string literals are themselves", {"i": 5, "f": 1.5, "t": True, "f2": False}, ""),
    ("false and 0 are values, never dropped", {"a": "$props.flag", "b": "$props.zero"}, ""),
]

FUNCTION_CASES: list[tuple[str, str]] = [
    ("tag_list from a map: sorted [{Key, Value}]", "$tag_list(props.tags)"),
    ("tag_list from a list: a missing Value is \"\"", "$tag_list(out.TagList)"),
    ("tag_list of null is []", "$tag_list(props.missing)"),
    ("tag_map from a list", "$tag_map(out.TagList)"),
    ("tag_map of null is {}", "$tag_map(props.missing)"),
    ("kv_list with other member names", "$kv_list(props.tags, 'TagKey', 'TagValue')"),
    ("kv_map with other member names", "$kv_map(out.KmsTags, 'TagKey', 'TagValue')"),
    ("json_encode: insertion order, ', ' and ': ' separators", "$json_encode(`{\"b\": 1, \"a\": [1, 2]}`)"),
    ("json_encode escapes non-ASCII", "$json_encode('é')"),
    ("json_encode of null is null", "$json_encode(props.missing)"),
    ("json_decode parses a string", "$json_decode(out.Policy)"),
    ("json_decode of \"\" is null", "$json_decode(props.empty)"),
    ("json_decode leaves a non-string as is", "$json_decode(props.tags)"),
    ("epoch of a timestamp: seconds (float)", "$epoch(out.CreatedAt)"),
    ("epoch of a numeric string", "$epoch(out.Numeric)"),
    ("epoch of a number", "$epoch(out.Ms)"),
    ("epoch of \"\" is null", "$epoch(props.empty)"),
    ("epoch_ms divides by 1000", "$epoch_ms(out.Ms)"),
    ("epoch_ms of null is null", "$epoch_ms(props.missing)"),
    ("when: the value when the condition is truthy", "$when(props.name, 'yes')"),
    ("when: 0 is truthy", "$when(props.zero, 'yes')"),
    ("when: \"\" is not", "$when(props.empty, 'yes')"),
    ("when: false is not", "$when(props.flag, 'yes')"),
    ("when: [] is not", "$when(`[]`, 'yes')"),
    ("nonempty: \"\" is null", "$nonempty(props.empty)"),
    ("nonempty: [] is null", "$nonempty(`[]`)"),
    ("nonempty: {} is null", "$nonempty(`{}`)"),
    ("nonempty keeps 0", "$nonempty(props.zero)"),
    ("nonempty keeps false", "$nonempty(props.flag)"),
    ("to_bool of a non-empty string is true, even 'false'", "$to_bool('false')"),
    ("to_bool of 0 is false", "$to_bool(props.zero)"),
    ("to_bool of null is false", "$to_bool(props.missing)"),
    ("to_bool of \"\" is false", "$to_bool(props.empty)"),
    ("last_segment", "$last_segment(id.QueueUrl, '/')"),
    ("last_segment ignores a trailing separator", "$last_segment('a/b/c/', '/')"),
    ("last_segment without separator is the whole string", "$last_segment('abc', '/')"),
    ("last_segment of null is null", "$last_segment(props.missing, '/')"),
    ("remove_suffix", "$remove_suffix(out.Arn, ':*')"),
    ("remove_suffix without the suffix", "$remove_suffix('abc', ':*')"),
    ("remove_suffix of null is null", "$remove_suffix(props.missing, ':*')"),
    ("number: a whole value is an integer", "$number(out.Amount)"),
    ("number: a fraction stays a float", "$number(out.Half)"),
    ("number of a number", "$number(`3`)"),
    ("number of \"\" is null", "$number(props.empty)"),
    ("number of an exponent string", "$number('1e3')"),
    ("truncate", "$truncate('abcdef', `3`)"),
    ("truncate counts characters (code points), not bytes", "$truncate('héllo', `2`)"),
    ("truncate of null is null", "$truncate(props.missing, `3`)"),
    ("compact drops null members recursively, keeps null list items",
     "$compact(`{\"a\": null, \"b\": {\"c\": null, \"d\": 1}, \"e\": [null, {\"f\": null}]}`)"),
    ("inline_zip: a Python runtime packages index.py", "$inline_zip('python3.12', 'print(1)\\n')"),
    ("inline_zip: any other runtime packages index.js", "$inline_zip('nodejs20.x', 'x')"),
    ("inline_zip: no runtime is index.js", "$inline_zip(props.missing, 'x')"),
    ("inline_zip without source is null", "$inline_zip('python3.12', props.missing)"),
    ("sha256_base64 of a string (UTF-8)", "$sha256_base64('abc')"),
    ("sha256_base64 of bytes", "$sha256_base64(inline_zip('python3.12', 'print(1)\\n'))"),
    ("sha256_base64 of null is null", "$sha256_base64(props.missing)"),
    ("iam_json of URL-encoded JSON text", "$iam_json('%7B%22Version%22%3A%20%222012-10-17%22%7D')"),
    ("iam_json of an object (decoded by the SDK) passes", "$iam_json(`{\"Version\": \"2012-10-17\"}`)"),
    ("iam_json of null is null", "$iam_json(props.missing)"),
    ("built-in to_string of a string is itself", "$to_string('x')"),
    ("built-in to_string of an integer", "$to_string(props.n)"),
    ("built-in to_string of a float", "$to_string(`20.5`)"),
    ("built-in merge: later wins", "$merge(`{\"a\": 1, \"b\": 1}`, `{\"b\": 2}`)"),
    ("built-in contains on a list", "$contains(['Enabled', 'Enabling'], 'Enabling')"),
    ("built-in starts_with", "$starts_with('/aws-service-role/x', '/aws-service-role/')"),
    ("built-in sort", "$sort(props.list)"),
    ("a projection with a multiselect hash", "$out.TagList[].{k: Key, v: Value}"),
    ("a filter", "$out.TagList[?Value == '2'].Key"),
    ("a timestamp passes through unchanged", "$out.CreatedAt"),
    ("a timestamp is truthy", "$when(out.CreatedAt, 'yes')"),
]

RAISING_CASES: list[tuple[str, str]] = [
    ("epoch of a non-numeric string fails", "$epoch('soon')"),
    ("epoch_ms of a string fails", "$epoch_ms('1000')"),
    ("number of a non-numeric string fails", "$number('abc')"),
    ("last_segment of a number fails (type)", "$last_segment(`5`, '/')"),
    ("an unknown function fails", "$no_such_function('x')"),
]

PACK_CASES: list[tuple[str, Any, dict[str, Any] | None]] = [
    ("$pack: the listed properties' wire values that are set", {"$pack": ["A", "B", "C"]},
     {"A": "30", "B": None, "D": "x"}),
    ("$pack with nothing set is {} (not null)", {"$pack": ["A"]}, {}),
    ("$pack outside create/update (no wire values) is {}", {"$pack": ["A"]}, None),
    ("$pack inside an object: an empty pack is kept", {"Name": "q", "Attributes": {"$pack": ["A"]}}, {}),
]

CODEC_CASES: list[tuple[str, str, Any]] = [
    ("int_string", "encode", 30), ("int_string", "decode", "45"), ("int_string", "decode", ""),
    ("int_string", "decode", 7),
    ("bool_string", "encode", True), ("bool_string", "encode", False), ("bool_string", "decode", "true"),
    ("bool_string", "decode", "TRUE"), ("bool_string", "decode", "false"), ("bool_string", "decode", ""),
    ("bool_string", "decode", True),
    ("json_string", "encode", {"b": 2, "a": {"d": 1, "c": [1, "é"]}}), ("json_string", "decode", '{"a":1}'),
    ("json_string", "decode", ""), ("json_string", "decode", {"a": 1}),
    ("json", "encode", {"b": 2, "a": 1.5}), ("json", "decode", '{"b": 2, "a": 1}'), ("json", "decode", ""),
    ("iam_json", "encode", {"Version": "2012-10-17", "Statement": []}),
    ("iam_json", "decode", quote(json.dumps({"Version": "2012-10-17"}))),
    ("iam_json", "decode", {"Version": "2012-10-17"}), ("iam_json", "decode", ""),
    ("int_string", "encode", None), ("json", "decode", None),
]


def values_file() -> dict[str, Any]:
    context = vk.from_json(CONTEXT)
    cases: list[dict[str, Any]] = []
    for description, value, _ in VALUE_CASES:
        cases.append({"description": description, "value": value, "result": vk.to_json(evaluate(value, context))})
    for description, expression in FUNCTION_CASES:
        cases.append({"description": description, "value": expression,
                      "result": vk.to_json(evaluate(expression, context))})
    for description, expression in RAISING_CASES:
        try:
            evaluate(expression, context)
        except Exception:  # noqa: BLE001 - any evaluation failure
            cases.append({"description": description, "value": expression, "raises": True})
        else:
            raise SystemExit(f"values: {expression!r} was expected to fail")
    for description, value, wire in PACK_CASES:
        scope = dict(context)
        if wire is not None:
            scope["__packer__"] = Packer(wire)
        case: dict[str, Any] = {"description": description, "value": value, "result": vk.to_json(evaluate(value, scope))}
        if wire is not None:
            case["wire"] = wire
        cases.append(case)
    codecs = []
    for name, direction, value in CODEC_CASES:
        result = (encode if direction == "encode" else decode)({"P": name}, "P", value)
        codecs.append({"codec": name, "direction": direction, "value": value, "result": result})
    assert {c["codec"] for c in codecs} == set(CODECS)
    return {"format": 1, "description": "Mapping values (§ Values), expressions and the JMESPath functions "
                                        "(§ Functions) evaluated against `context`; codecs (§ Codecs) both ways. "
                                        "`wire`: the wire values $pack draws from (absent: none in scope).",
            "context": CONTEXT, "cases": cases, "codecs": codecs}


# =========================================================================== classification.json

PATTERN_CASES = [("InvalidVpcID.NotFound", 400), ("NoSuchTagSet", 404), ("NotFoundException", 400),
                 ("ServerSideEncryptionConfigurationNotFoundError", 404), ("SomethingNotFound", 400),
                 ("InvalidGroup.Duplicate", 400), ("TopicAlreadyExists", 400), ("RulesPerSecurityGroupLimitExceeded", 400),
                 ("InvalidSubnetID.Malformed", 400), ("InvalidKmsKey", 400), ("KMSInvalidStateException", 400)]
STATUS_CASES = [("UnknownCode", 429), ("UnknownCode", 503), ("UnknownCode", 404), ("UnknownCode", 403),
                ("UnknownCode", 400), ("", 404), ("", 500)]
MESSAGE_CASES = [("InvalidParameter", "Invalid parameter: Tags Reason: Topic already exists with different tags"),
                 ("InvalidParameter", "Invalid parameter: Name"),
                 ("InvalidRequestException", "You can't create this secret because a secret with this name is "
                                             "already scheduled for deletion."),
                 ("ResourceConflictException", "Function already exist: jobs"),
                 ("ResourceConflictException", "The statement id (allow-s3) provided already exists."),
                 ("ResourceConflictException", "An update is in progress for resource: " + FN_ARN)]
SDK_CASES = ["ParamValidationError", "KeyError", "EndpointConnectionError", "ConnectTimeoutError", "ReadTimeoutError"]


def _classified(code: str, status: int, message: str = "") -> dict[str, Any]:
    exc = from_botocore(ClientError({"Error": {"Code": code, "Message": message},
                                     "ResponseMetadata": {"HTTPStatusCode": status}}, "Op"))
    case = {"code": code, "http_status": status, "message": message, "class": exc.error_class, "as_code": exc.code}
    if exc.retry_after:
        case["retry_after"] = exc.retry_after
    return case


def classification_file() -> dict[str, Any]:
    cases = [_classified(code, 400) for code in sorted(EXACT)]
    cases += [_classified(code, status) for code, status in PATTERN_CASES + STATUS_CASES]
    cases += [_classified(code, 400, message) for code, message in MESSAGE_CASES]
    sdk_cases = []
    for name in SDK_CASES:
        exc = ParamValidationError(report="vector") if name == "ParamValidationError" else vk._SDK_ERRORS[name]()
        cloud = from_botocore(exc)
        sdk_cases.append({"sdk_error": name, "class": cloud.error_class, "as_code": cloud.code})
    return {"format": 1,
            "description": "AWS error (code, HTTP status, message) → 05 class, as the provider's table classifies "
                           "it before any mapping `errors` (§ Errors). `as_code`: the code the error carries (the "
                           "status when the answer has none). `sdk`: failures of the SDK itself.",
            "cases": cases, "sdk": sdk_cases}


# =========================================================================== recording


def record(scenario: dict[str, Any]) -> dict[str, Any]:
    path, type_name = f"AWS/{scenario['path']}.yaml", "aws:AWS::" + scenario["path"].replace("/", "::")
    vector: dict[str, Any] = {
        "format": vk.FORMAT,
        "description": scenario["description"],
        "covers": scenario["covers"],
        "mapping": {"path": path, "type": type_name, "sha256": vk.mapping_digest(path)},
        "registry": vk.to_json(vk.registry_facts(vk.registry().get(type_name))),
        "instance": scenario["instance"],
        "operation": scenario["operation"],
        "input": vk.to_json(scenario["input"]),
        "calls": [dict(c) for c in scenario["calls"]],
        "expect": {},
    }
    if not vector["covers"]:
        del vector["covers"]
    outcome = vk.run(vector, record=True)
    name = f"{scenario['path']}/{scenario['name']}"
    if outcome["problems"]:
        raise SystemExit(f"{name}: " + "\n  ".join(outcome["problems"]) + f"\n  outcome: {outcome.get('error')}")
    if "error" in outcome:
        error = {"class": outcome["error"]["class"], "code": outcome["error"]["code"]}
        if scenario["exact_message"]:
            error["message"] = outcome["error"]["message"]
        vector["expect"]["error"] = error
    else:
        vector["expect"]["result"] = outcome["result"]
    vector["expect"]["sleeps"] = outcome["sleeps"]
    return vector


def dump(data: Any) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="write nothing; list the files that would change")
    parser.add_argument("--only", help="<Service>/<Type>: record that type's vectors only")
    args = parser.parse_args()
    files: dict[Path, str] = {}
    names = set()
    for scenario in SCENARIOS:
        key = f"{scenario['path']}/{scenario['name']}"
        if key in names:
            raise SystemExit(f"duplicate scenario {key}")
        names.add(key)
        if args.only and scenario["path"] != args.only:
            continue
        files[VECTORS / scenario["path"] / f"{scenario['name']}.json"] = dump(record(scenario))
    if not args.only:
        files[VECTORS / "values.json"] = dump(values_file())
        files[VECTORS / "classification.json"] = dump(classification_file())
    existing = {p for p in VECTORS.glob("*/*/*.json")
                if not args.only or p.parent.relative_to(VECTORS).as_posix() == args.only}
    changed = sorted(p for p, text in files.items() if not p.is_file() or p.read_text("utf-8") != text)
    stale = sorted(existing - set(files))
    if args.check:
        for p in changed:
            print(f"would write {p.relative_to(ROOT)}")
        for p in stale:
            print(f"would delete {p.relative_to(ROOT)}")
        return 1 if changed or stale else 0
    for p in changed:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(files[p], "utf-8")
    for p in stale:
        p.unlink()
    print(f"{len(files)} files, {len(changed)} written, {len(stale)} deleted")
    return 0


if __name__ == "__main__":
    sys.exit(main())
