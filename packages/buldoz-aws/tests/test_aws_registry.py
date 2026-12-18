"""The AWS bundle: generated CloudFormation layer + curated overlays; every
driver has a curated registry type (the build itself: test_aws_scale.py)."""

from __future__ import annotations

import json

from buldoz_aws.cloud import identifier_from_pid, pid_for
from buldoz_aws.provider import BUNDLE, tf_name
from buldoz_aws.types import DRIVERS
from buldoz_core.registry import Bundle
from buldoz_provider.registry import Registry


def test_every_driver_has_a_curated_type():
    from buldoz_aws.registry.build import CURATED

    assert set(DRIVERS) <= set(Bundle.open(BUNDLE).types())
    curated = {"aws:" + "::".join(p.relative_to(CURATED).with_suffix("").parts) for p in CURATED.rglob("*.yaml")
               if p.parent != CURATED / "normalizers"}
    assert set(DRIVERS) <= curated


def test_pid_format_round_trips():
    registry = Registry(BUNDLE)
    instance = {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}
    queue = registry.get("aws:AWS::SQS::Queue")
    url = "https://sqs.eu-west-3.amazonaws.com/123456789012/jobs"
    pid = pid_for(queue, instance, {"QueueUrl": url})
    assert pid == "aws/aws/123456789012/eu-west-3/AWS::SQS::Queue/https%3A%2F%2Fsqs.eu-west-3.amazonaws.com%2F123456789012%2Fjobs"
    assert identifier_from_pid(queue, pid) == {"QueueUrl": url}
    role = registry.get("aws:AWS::IAM::Role")
    assert pid_for(role, instance, {"RoleName": "worker"}) == "aws/aws/123456789012/-/AWS::IAM::Role/worker"
    budget = registry.get("aws:AWS::Budgets::Budget")  # global, like IAM (us-east-1 API)
    assert pid_for(budget, instance, {"Id": "nightly"}) == "aws/aws/123456789012/-/AWS::Budgets::Budget/nightly"


def test_terraform_type_names():
    assert sorted(tf_name(t) for t in DRIVERS) == [
        "aws_budgets_budget", "aws_codebuild_project", "aws_ec2_security_group", "aws_ec2_security_group_ingress",
        "aws_ec2_subnet", "aws_ec2_vpc", "aws_iam_managed_policy", "aws_iam_role", "aws_kms_key",
        "aws_lambda_event_source_mapping", "aws_lambda_function", "aws_lambda_permission", "aws_logs_log_group",
        "aws_s3_bucket", "aws_scheduler_schedule", "aws_secretsmanager_secret", "aws_sns_topic", "aws_sqs_queue"]


def test_bundle_layers_and_provenance():
    """The bundle is the generated CloudFormation layer plus the curated
    overlays (step 16); the manifest names both, sources repo-relative."""
    manifest = json.loads((BUNDLE / "manifest.json").read_text())
    assert [(lay["layer"], lay["source"]) for lay in manifest["layers"]] == [
        ("generated", "registry/upstream/cloudformation + "
                      "registry/upstream/cloudformation-archive/CloudformationSchema.zip"),
        ("curated", "registry/aws/curated")]
    provenance = json.loads((BUNDLE / "provenance.json").read_text())
    entries = provenance.get("entries", provenance)
    # upstream values kept as is (no curated override)
    assert entries["aws:AWS::EC2::VPC"]["/identity"]["layer"] == "generated"
    assert entries["aws:AWS::EC2::Subnet"]["/ownership"]["layer"] == "generated"
    # reviewed values come from the curated overlay of the type
    assert entries["aws:AWS::SQS::Queue"]["/schema"] == {"layer": "curated", "source": "AWS/SQS/Queue.yaml"}
    # a type of the archive, no overlay
    assert entries["aws:AWS::StepFunctions::StateMachine"]["/schema"]["layer"] == "generated"


def test_upstream_change_fails_the_build_as_stale_override(tmp_path):
    """Refreshing the vendored CloudFormation schemas must make every
    override whose upstream value moved fail loudly (11 § Overlay files)."""
    import pytest

    from buldoz_aws.registry import build as aws_build
    from buldoz_registry.build import BuildError, cfn_layer, load_layer
    from buldoz_registry.build import build as build_layers

    generated = cfn_layer(aws_build.UPSTREAM)
    queue = next(o for o in generated.overlays if o.doc["type"] == "aws:AWS::SQS::Queue")
    queue.doc["schema"]["properties"]["NewUpstreamProperty"] = {"type": "string"}
    with pytest.raises(BuildError) as raised:
        build_layers([generated, load_layer("curated", aws_build.CURATED)], ns="aws", version="0")
    codes = {(d.code, tuple(d.path[:2])) for d in raised.value.diagnostics}
    assert ("registry.build.stale_override", ("aws:AWS::SQS::Queue", "/schema")) in codes


def test_global_apis_use_the_backends_partition(monkeypatch):
    """Review 12-18, finding 8: IAM and Budgets were pinned to us-east-1, so aws-cn
    and aws-us-gov backends signed for the wrong partition (InvalidClientTokenId).
    botocore resolves each partition's global endpoint from the backend's region."""
    import botocore.session

    from buldoz_aws.cloud import Clients

    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    keys = {"access_key_id": "k", "secret_access_key": "s"}
    for region, iam_host, budgets_host in (
            ("cn-north-1", "https://iam.cn-north-1.amazonaws.com.cn", "https://budgets.amazonaws.com.cn"),
            ("us-gov-west-1", "https://iam.us-gov.amazonaws.com", None),
            ("eu-west-3", "https://iam.amazonaws.com", "https://budgets.amazonaws.com")):
        clients = Clients(botocore.session.Session(), region, keys)
        for service, op, params, host in (("iam", "GetUser", {}, iam_host),
                                          ("budgets", "DescribeBudgets", {"AccountId": "1"}, budgets_host)):
            raw = clients.get(service)._client
            if host:
                model = raw._service_model.operation_model(op)
                assert raw._resolve_endpoint_ruleset(model, params, {})[0] == host, (service, region)


def test_identity_checks_never_share_a_credential_set():
    """Review 12-18, finding 9: every whoami used one set named "whoami", so two
    backends checked at once could create clients with each other's keys."""
    from buldoz_aws.cloud import AwsCloud

    cloud = AwsCloud(Registry(BUNDLE))
    seen: dict[str, str] = {}

    class Sts:
        def __init__(self, name):
            self.name = name

        def get_caller_identity(self):
            key = cloud._credentials[self.name]["access_key_id"]
            return {"Arn": f"arn:aws:iam::{key}:user/u", "Account": key}

    class Fake:
        def __init__(self, name):
            self.name = name

        def get(self, service):
            return Sts(self.name)

    def clients(instance, credentials=None):
        seen[credentials] = cloud._credentials[credentials]["access_key_id"]
        return Fake(credentials)

    cloud.clients = clients
    for account in ("111111111111", "222222222222"):
        out = cloud.op_whoami({"access_key_id": account, "secret_access_key": "s"})
        assert out["identity"]["account"] == account
    assert sorted(seen.values()) == ["111111111111", "222222222222"]  # two sets, each its own keys
