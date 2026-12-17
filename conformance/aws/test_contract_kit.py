"""CF-02 (07 § G) against the native AWS provider on Floci and real AWS, extension and plain modes.

Checks for roles this slice has no type for are skipped, each with its reason:
no AWS type of the slice lacks tag-on-create (``late_tag``), runs a long
operation through the native APIs (``lro``) or generates a secret (``secret``).
"""

from __future__ import annotations

import pytest

from buldoz_provider.contract_kit import CHECKS, PLAIN_CHECKS, Kit, PlainKit
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2, tfplugin6_pb2_grpc

from .conftest import tfplugin_group

NO_TYPE_IN_SLICE = {
    "tag_after_create": "every M2 type tags on create (no late_tag type)",
    "lro": "native AWS calls of the slice are synchronous (LROs: M3, Cloud Control)",
    "sensitive_marks": "no type of the slice generates a secret",
    "secrets": "no type of the slice has generated or write-only attributes",
}


def _name(check) -> str:
    return check.__name__.removeprefix("check_").removeprefix("plain_check_")


@pytest.mark.parametrize("check", CHECKS, ids=[_name(c) for c in CHECKS])
def test_cf02_extension_mode(check, provider, driver):
    if _name(check) in NO_TYPE_IN_SLICE:
        pytest.skip(NO_TYPE_IN_SLICE[_name(check)])
    check(Kit(provider.channel, driver))


@pytest.mark.parametrize("encoding", [pytest.param(e, marks=tfplugin_group(e)) for e in ("json", "msgpack")])
@pytest.mark.parametrize("check", PLAIN_CHECKS, ids=[_name(c) for c in PLAIN_CHECKS])
def test_cf02_plain_mode(check, encoding, plain_provider, driver):
    if _name(check) in NO_TYPE_IN_SLICE:
        pytest.skip(NO_TYPE_IN_SLICE[_name(check)])
    check(PlainKit(plain_provider(encoding).channel, driver, encoding=encoding))


@tfplugin_group("json")
def test_tfplugin6_lists_the_types(plain_provider):
    """Every type of the bundle: the native ones and the Cloud Control tier."""
    from buldoz_aws.provider import BUNDLE, tf_name
    from buldoz_core.registry import Bundle

    stub = tfplugin6_pb2_grpc.ProviderStub(plain_provider("json").channel)
    names = sorted(r.type_name for r in stub.GetMetadata(tfplugin6_pb2.GetMetadata.Request()).resources)
    assert names == sorted(tf_name(t) for t in Bundle.open(BUNDLE).index)
    assert len(set(names)) == len(names)  # no two types share a Terraform name
    assert {"aws_budgets_budget", "aws_codebuild_project", "aws_ec2_security_group",
            "aws_ec2_security_group_ingress", "aws_ec2_subnet", "aws_ec2_vpc", "aws_iam_managed_policy",
            "aws_iam_role", "aws_kms_key", "aws_logs_log_group", "aws_s3_bucket", "aws_scheduler_schedule",
            "aws_secretsmanager_secret", "aws_sqs_queue", "aws_sns_topic", "aws_lambda_function"} <= set(names)
