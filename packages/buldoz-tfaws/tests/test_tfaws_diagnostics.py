"""The tfaws diagnostics table (engine tf-aws.md § Design 9): an AWS error code
in a hashicorp/aws diagnostic gets the class the native provider gives it
(``buldoz_aws.errors``), through the engine's own classifier. Offline: no
provider, no bundle."""

from __future__ import annotations

import pytest

from buldoz_aws import errors
from buldoz_engine.plain import classify, load_overlay
from buldoz_tfaws import BASE
from buldoz_tfaws.build import diagnostics

# what the AWS SDK for Go v2 writes, as hashicorp/aws quotes it (SDKv2 resources: the summary)
SDK = ("creating SQS Queue (bdzt-q): operation error SQS: CreateQueue, https response error StatusCode: {status}, "
       "RequestID: 3f6c, api error {code}: {message}")
# the native table's choice for an expired session is Forbidden; the plain path refreshes the
# phase's credentials and asks again (the engine's default table and the fake's overlay do the same)
REFRESHED = {"ExpiredToken", "ExpiredTokenException", "RequestExpired"}


def _class(code: str, status: int = 400, message: str = "it failed", where: str = "summary") -> dict:
    text = SDK.format(status=status, code=code, message=message)
    diag = {"summary": text, "detail": ""} if where == "summary" else {"summary": "creating it", "detail": text}
    return classify([diag], diagnostics())


@pytest.mark.parametrize("code", sorted(errors.EXACT))
def test_every_native_code_gets_the_native_class(code):
    got = _class(code)
    if code in REFRESHED:
        assert (got["class"], got["refresh_credentials"]) == ("Transient", True)
    else:
        assert got["class"] == errors.classify(code, 400), code
    assert got["code"] == code


@pytest.mark.parametrize("code", ["InvalidVpcID.NotFound", "InvalidGroup.NotFound", "NoSuchBucketPolicy",
                                  "ReplicationConfigurationNotFoundError", "InvalidPermission.Duplicate",
                                  "RouteAlreadyExists", "VpcLimitExceeded", "InvalidAMIID.Malformed",
                                  "InvalidSubnetID", "SomethingNew"])
def test_pattern_codes_and_unknown_ones_as_native(code):
    """errors.PATTERNS, then the status: an unlisted code with a 400 is Fatal (never guessed retryable)."""
    assert _class(code)["class"] == errors.classify(code, 400)


@pytest.mark.parametrize(("status", "want"), [(429, "Throttled"), (500, "Transient"), (503, "Transient"),
                                              (404, "NotFound"), (403, "Forbidden")])
def test_status_decides_for_an_unlisted_code(status, want):
    assert _class("SomethingNew", status)["class"] == errors.classify("SomethingNew", status) == want


def test_message_cases_and_framework_details():
    assert _class("InvalidParameter", message="Topic already exists with different tags")["class"] == "AlreadyExists"
    assert _class("InvalidParameter", message="bad value")["class"] == "Invalid"
    assert _class("InvalidRequestException", message="the secret is scheduled for deletion")["class"] == \
        "OperationInProgress"
    # plugin-framework resources quote the SDK error in the detail
    assert _class("InvalidGroup.NotFound", where="detail")["class"] == "NotFound"
    assert classify([{"summary": "reading IAM Role (x): couldn't find resource", "detail": ""}],
                    diagnostics())["class"] == "NotFound"


def test_the_base_and_table_load_as_an_overlay():
    import json

    base = json.loads(BASE.read_text("utf-8"))
    overlay = load_overlay({**base, "diagnostics": diagnostics(),
                            "types": {"tfaws:aws_vpc": {"tf_type": "aws_vpc", "identity": ["id"]}}})
    assert overlay["identity"]["data_source"] == "aws_caller_identity"
    # never default_tags / ignore_tags: the markers are merged per resource (tf-aws.md § 4)
    assert not {"default_tags", "ignore_tags", "endpoints"} & set(overlay["provider_config"])
