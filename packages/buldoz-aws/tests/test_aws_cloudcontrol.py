"""Unit tests of the Cloud Control helpers (M3, generic tier): tier choice, LRO tokens, failures."""

from __future__ import annotations

import pytest

from buldoz_aws import cloudcontrol
from buldoz_provider.errors import CloudError

INSTANCE = {"partition": "aws", "account": "000000000000", "region": "eu-west-3"}


def test_mode_default_native_driver_else_cloudcontrol():
    assert cloudcontrol.mode(INSTANCE, "aws:AWS::SQS::Queue", native=True) == "native"
    assert cloudcontrol.mode(INSTANCE, "aws:AWS::SNS::Topic", native=False) == "cloudcontrol"
    cc = {**INSTANCE, "api": {"AWS::SQS::Queue": "cloudcontrol"}}
    assert cloudcontrol.mode(cc, "aws:AWS::SQS::Queue", native=True) == "cloudcontrol"
    assert cloudcontrol.mode(cc, "aws:AWS::EC2::VPC", native=True) == "native"


def test_mode_star_skips_unservable_explicit_refused():
    star = {**INSTANCE, "api": {"*": "cloudcontrol"}}
    assert cloudcontrol.mode(star, "aws:AWS::EC2::VPC", native=True) == "cloudcontrol"
    assert cloudcontrol.mode(star, "aws:AWS::S3::Bucket", native=True, composite=True) == "native"
    with pytest.raises(CloudError) as exc:
        cloudcontrol.mode({**INSTANCE, "api": {"AWS::S3::Bucket": "cloudcontrol"}}, "aws:AWS::S3::Bucket",
                          native=True, composite=True)
    assert exc.value.code == "CloudControlUnsupported"
    native_star = {**INSTANCE, "api": {"*": "native"}}
    assert cloudcontrol.mode(native_star, "aws:AWS::SNS::Topic", native=False) == "cloudcontrol"
    with pytest.raises(CloudError) as exc:
        cloudcontrol.mode({**INSTANCE, "api": {"AWS::SNS::Topic": "native"}}, "aws:AWS::SNS::Topic", native=False)
    assert (exc.value.error_class, exc.value.code) == ("Invalid", "NoNativeDriver")
    with pytest.raises(CloudError) as exc:
        cloudcontrol.mode({**INSTANCE, "api": {"*": "fast"}}, "aws:AWS::SQS::Queue", native=True)
    assert exc.value.code == "BadApiMode"


def test_a_type_cloud_control_cannot_provision_stays_native():
    """docs/plan/aws-coverage.md § Types not served at all today: no create or read handler upstream,
    so the native mapping is the only tier (``*`` skips it, an explicit choice is refused)."""
    policy = "aws:AWS::SQS::QueuePolicy"
    assert policy in cloudcontrol.NATIVE_ONLY
    assert cloudcontrol.mode({**INSTANCE, "api": {"*": "cloudcontrol"}}, policy, native=True) == "native"
    with pytest.raises(CloudError) as exc:
        cloudcontrol.mode({**INSTANCE, "api": {"AWS::SQS::QueuePolicy": "cloudcontrol"}}, policy, native=True)
    assert (exc.value.error_class, exc.value.code) == ("Invalid", "CloudControlUnsupported")
    assert "no Cloud Control handler" in exc.value.message


def test_token_roundtrip_is_self_contained():
    token = cloudcontrol.encode_token({**INSTANCE, "api": {"*": "cloudcontrol"}}, "delete", "aws:AWS::EC2::VPC",
                                      "rt-1", {"VpcId": "vpc-1"})
    assert token.startswith("cc1:")
    assert cloudcontrol.decode_token(token) == {
        "instance": INSTANCE, "op": "delete", "type": "aws:AWS::EC2::VPC", "request_token": "rt-1",
        "identifier": {"VpcId": "vpc-1"}, "markers": {}, "late_tags": {}, "attempt": 0}
    late = cloudcontrol.encode_token(INSTANCE, "create", "aws:AWS::SNS::Topic", "rt-2",
                                     markers={"buldoz:pid": "p"}, late_tags={"team": "a"}, attempt=2)
    decoded = cloudcontrol.decode_token(late)
    assert (decoded["identifier"], decoded["markers"], decoded["late_tags"], decoded["attempt"]) == (
        None, {"buldoz:pid": "p"}, {"team": "a"}, 2)
    for bad in ("", "lro-1", "cc1:!!!", "cc1:e30"):
        with pytest.raises(CloudError) as exc:
            cloudcontrol.decode_token(bad)
        assert exc.value.code == "BadLroToken"


@pytest.mark.parametrize(("code", "cls"), [
    ("Throttling", "Throttled"), ("AlreadyExists", "AlreadyExists"), ("NotFound", "NotFound"),
    ("ServiceInternalError", "Transient"), ("InvalidRequest", "Invalid"), (None, "Fatal"), ("Weird", "Fatal"),
])
def test_failure_classes(code, cls):
    event = {"OperationStatus": "FAILED", "Operation": "CREATE", "RequestToken": "rt"}
    if code:
        event["ErrorCode"] = code
    assert cloudcontrol.failure(event).error_class == cls


def test_identifier_mapping():
    assert cloudcontrol.identifier_of(["QueueUrl"], "http://h/1/q|x") == {"QueueUrl": "http://h/1/q|x"}
    assert cloudcontrol.identifier_of(["A", "B"], "a|b") == {"A": "a", "B": "b"}
    assert cloudcontrol.cc_identifier(["A", "B"], {"A": "a", "B": "b"}) == "a|b"
    with pytest.raises(CloudError):
        cloudcontrol.identifier_of(["A", "B"], "a")
