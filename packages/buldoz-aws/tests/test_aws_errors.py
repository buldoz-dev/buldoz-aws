"""Error classification table (05 § Error taxonomy) — no endpoint needed."""

from __future__ import annotations

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from buldoz_aws.errors import classify, from_botocore


@pytest.mark.parametrize(("code", "status", "expected"), [
    ("Throttling", 400, "Throttled"),
    ("RequestLimitExceeded", 503, "Throttled"),
    ("InvalidVpcID.NotFound", 400, "NotFound"),
    ("InvalidSecurityGroupRuleId.NotFound", 400, "NotFound"),
    ("NoSuchEntity", 404, "NotFound"),
    ("AWS.SimpleQueueService.NonExistentQueue", 400, "NotFound"),
    ("NoSuchPublicAccessBlockConfiguration", 404, "NotFound"),
    ("EntityAlreadyExists", 409, "AlreadyExists"),
    ("InvalidPermission.Duplicate", 400, "AlreadyExists"),
    ("BucketAlreadyOwnedByYou", 409, "AlreadyExists"),
    ("DependencyViolation", 400, "DependencyViolation"),
    ("DeleteConflict", 409, "DependencyViolation"),
    ("BucketNotEmpty", 409, "DependencyViolation"),
    ("OperationAborted", 409, "OperationInProgress"),
    ("AWS.SimpleQueueService.QueueDeletedRecently", 400, "OperationInProgress"),
    ("UnauthorizedOperation", 403, "Forbidden"),
    ("ExpiredToken", 400, "Forbidden"),
    ("InvalidClientTokenId", 403, "Forbidden"),
    ("VpcLimitExceeded", 400, "QuotaExceeded"),
    ("MalformedPolicyDocument", 400, "Invalid"),
    ("InvalidParameterValue", 400, "Invalid"),
    ("InvalidVpcRange", 400, "Invalid"),
    ("InternalError", 500, "Transient"),
    ("SomethingNew", 503, "Transient"),
    ("SomethingNew", 429, "Throttled"),
    ("SomethingNew", 400, "Fatal"),
    ("ResourceNotFoundException", 404, "NotFound"),
    ("ResourceAlreadyExistsException", 400, "AlreadyExists"),
    ("InvalidParameterValueException", 400, "Invalid"),
    ("TooManyRequestsException", 429, "Throttled"),
    ("ResourceConflictException", 409, "OperationInProgress"),
])
def test_classify(code, status, expected):
    assert classify(code, status) == expected


def test_client_error_keeps_raw_code_and_retry_after():
    exc = ClientError({"Error": {"Code": "AWS.SimpleQueueService.QueueDeletedRecently", "Message": "wait"},
                       "ResponseMetadata": {"HTTPStatusCode": 400, "RequestId": "r-1"}}, "CreateQueue")
    err = from_botocore(exc)
    assert (err.error_class, err.code, err.message) == ("OperationInProgress",
                                                         "AWS.SimpleQueueService.QueueDeletedRecently", "wait")
    assert err.retry_after == 60.0 and err.raw["request_id"] == "r-1"


def test_connection_errors_are_transient():
    assert from_botocore(EndpointConnectionError(endpoint_url="http://x")).error_class == "Transient"


@pytest.mark.parametrize(("message", "expected"), [
    ("Function already exist: worker", "AlreadyExists"),  # Floci's wording
    ("Function already exists: worker", "AlreadyExists"),
    ("The statement id (s3) provided already exists. Please specify a new statement id, or remove the "
     "existing statement.", "AlreadyExists"),
    ("The operation cannot be performed at this time. An update is in progress for resource: arn:…",
     "OperationInProgress"),
])
def test_lambda_conflict_is_told_apart_by_its_message(message, expected):
    exc = ClientError({"Error": {"Code": "ResourceConflictException", "Message": message},
                       "ResponseMetadata": {"HTTPStatusCode": 409}}, "CreateFunction")
    assert from_botocore(exc).error_class == expected


@pytest.mark.parametrize(("code", "message", "expected"), [
    # review 12-18, finding 11: CreateTopic on an existing name with other tags or attributes
    ("InvalidParameter", "Invalid parameter: Tags Reason: Topic already exists with different tags", "AlreadyExists"),
    ("InvalidParameter", "Invalid parameter: Name", "Invalid"),
    # finding 13: a forced delete frees the name shortly after
    ("InvalidRequestException", "You can't create this secret because a secret with this name is already "
                                "scheduled for deletion.", "OperationInProgress"),
    ("InvalidRequestException", "You can't perform this operation on the secret because it was marked for "
                                "deletion.", "Invalid"),
    # findings 12 and 17
    ("MalformedPolicyDocumentException", "Policy contains a statement with one or more invalid principals.",
     "Invalid"),
    ("OperationAbortedException", "Multiple concurrent requests to update the same resource were in conflict.",
     "OperationInProgress"),
])
def test_codes_told_apart_by_their_message_and_busy_codes(code, message, expected):
    exc = ClientError({"Error": {"Code": code, "Message": message}, "ResponseMetadata": {"HTTPStatusCode": 400}}, "X")
    assert from_botocore(exc).error_class == expected
