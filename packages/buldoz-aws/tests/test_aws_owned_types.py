"""``owned_types`` (engine 05 § owned_types, ◆ proposal): the Tagging API
index behind ``state rebuild``'s owner sweep (tagindex.py). botocore's
``Stubber``: no network, every ``GetResources`` call checked."""

from __future__ import annotations

import json
from typing import Any

import botocore.session
import pytest
from botocore.stub import Stubber

from buldoz_aws import tagindex
from buldoz_aws.cloud import AwsCloud, _Guarded
from buldoz_aws.provider import BUNDLE, Extension
from buldoz_aws.registry import build as aws_build
from buldoz_aws.types import DRIVERS
from buldoz_core.registry import Bundle
from buldoz_provider.errors import CloudError
from buldoz_provider.extension import jv
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.registry import Registry

REGISTRY = Registry(BUNDLE)
INSTANCE = {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}
MARKERS = {"buldoz:managed-by": "store1", "buldoz:stack": "net"}
FILTERS = [{"Key": "buldoz:managed-by", "Values": ["store1"]}, {"Key": "buldoz:stack", "Values": ["net"]}]
VPC, SUBNET, QUEUE, BUCKET = ("aws:AWS::EC2::VPC", "aws:AWS::EC2::Subnet", "aws:AWS::SQS::Queue",
                              "aws:AWS::S3::Bucket")
ROLE, POLICY, ASG = "aws:AWS::IAM::Role", "aws:AWS::IAM::ManagedPolicy", "aws:AWS::AutoScaling::AutoScalingGroup"


def _arn(service: str, resource: str, region: str = "eu-west-3") -> str:
    return f"arn:aws:{service}:{region}:123456789012:{resource}"


def _item(arn: str, tags: dict[str, str] | None = None) -> dict[str, Any]:
    return {"ResourceARN": arn, "Tags": [{"Key": k, "Value": v} for k, v in (tags or MARKERS).items()]}


class _Clients:
    """Stands in for ``cloud.Clients``: one stubbed Tagging API client."""

    def __init__(self) -> None:
        raw = botocore.session.Session().create_client(
            "resourcegroupstaggingapi", region_name="eu-west-3", aws_access_key_id="k", aws_secret_access_key="s")
        self.stub = Stubber(raw)
        self._client = _Guarded(raw)
        self.instances: list[dict[str, Any]] = []

    def get(self, service: str) -> Any:
        assert service == "resourcegroupstaggingapi", service
        return self._client


@pytest.fixture
def aws(monkeypatch):
    cloud = AwsCloud(REGISTRY)
    cloud.owned_types_mode = "aws"
    clients = _Clients()

    def clients_for(instance, credentials=None):
        clients.instances.append(instance)
        return clients

    monkeypatch.setattr(cloud, "clients", clients_for)
    with clients.stub:
        yield cloud, clients
        clients.stub.assert_no_pending_responses()


# -- mode ---------------------------------------------------------------------------


def test_mode_default_on_aws_off_on_an_emulator():
    assert tagindex.mode({}) == "aws"
    assert tagindex.mode({"AWS_ENDPOINT_URL": "http://127.0.0.1:4566"}) is None
    assert tagindex.mode({"AWS_ENDPOINT_URL": "http://x", tagindex.MODE_ENV: "aws"}) == "aws"
    assert tagindex.mode({tagindex.MODE_ENV: "off"}) is None
    assert tagindex.mode({tagindex.MODE_ENV: " sqs, EC2 ,"}) == frozenset({"sqs", "ec2"})


# -- the table ----------------------------------------------------------------------


def test_table_matches_the_bundle_and_sources():
    """tag_index.json is what the registry build derives (the build writes it;
    `--check` and this test catch a stale one)."""
    bundle = Bundle.open(BUNDLE)
    derived = tagindex.derive((bundle.entry(t) for t in bundle.types()), aws_build.UPSTREAM, aws_build.ARCHIVE)
    assert derived == json.loads(tagindex.TABLE.read_text("utf-8"))


def test_coverage_leaves_out_what_get_resources_does_not_see():
    index = tagindex.load()
    complete = set(index.complete_for("aws"))
    # against AWS: the verified types only (GetResources covers a listed set of types, not all)
    assert complete == set(tagindex.VERIFIED_TYPES) == {VPC, SUBNET, "aws:AWS::EC2::SecurityGroup", QUEUE, BUCKET,
                                                         "aws:AWS::KMS::Key"}
    assert not {"aws:AWS::SNS::Topic", "aws:AWS::StepFunctions::StateMachine", "aws:AWS::EC2::Instance"} & complete
    # IAM users and roles, Auto Scaling groups: not in GetResources; global services: another region
    assert not {ROLE, POLICY, "aws:AWS::IAM::User", ASG, "aws:AWS::Budgets::Budget",
                "aws:AWS::CloudFront::Distribution", "aws:AWS::Route53::HostedZone"} & complete
    assert not any(t.startswith(("aws:AWS::IAM::", "aws:AWS::CloudFront::")) for t in complete)
    # every native tagged type is mapped (its ARNs never come back unmapped)
    tagged = {t for t in DRIVERS if REGISTRY.get(t).tag_property}
    assert tagged <= set(index.namespaces), tagged - set(index.namespaces)
    # a trusted-namespace list covers only types whose namespaces are all trusted
    assert set(index.complete_for(frozenset({"sqs", "iam"}))) == {QUEUE}


def test_arns_map_to_their_group_or_their_only_type():
    index = tagindex.load()
    assert index.types_of(_arn("ec2", "vpc/vpc-1")) == {VPC}
    assert index.types_of(_arn("ec2", "subnet/subnet-1")) == {SUBNET}
    instance = index.types_of(_arn("ec2", "instance/i-1"))
    assert "aws:AWS::EC2::Instance" in instance and VPC in instance and len(instance) > 50  # the whole group
    assert index.types_of(_arn("sqs", "jobs")) == {QUEUE}
    assert BUCKET in index.types_of("arn:aws:s3:::data")
    assert "aws:AWS::ElasticLoadBalancingV2::TargetGroup" in index.types_of(_arn("ec2", "x/y"))  # two namespaces
    assert index.types_of(_arn("nosuchservice", "x/y")) is None
    assert index.types_of("not-an-arn") is None


# -- op_owned_types -----------------------------------------------------------------


def test_owned_types_pages_through_get_resources(aws):
    cloud, clients = aws
    clients.stub.add_response("get_resources", {
        "ResourceTagMappingList": [_item(_arn("ec2", "vpc/vpc-1")), _item(_arn("sqs", "jobs"))],
        "PaginationToken": "p2"}, {"TagFilters": FILTERS, "ResourcesPerPage": 100})
    clients.stub.add_response("get_resources", {
        "ResourceTagMappingList": [_item("arn:aws:s3:::data"),
                                   # another stack: an emulator ignoring a filter is filtered here
                                   _item(_arn("logs", "log-group:x"), {**MARKERS, "buldoz:stack": "other"})],
        "PaginationToken": ""}, {"TagFilters": FILTERS, "ResourcesPerPage": 100, "PaginationToken": "p2"})
    out = cloud.cloud("owned_types", instance=INSTANCE, tags=MARKERS)
    assert {VPC, QUEUE, BUCKET} <= set(out["types"])
    assert not any(t.startswith("aws:AWS::Logs::") for t in out["types"])
    assert out["complete_for"] == tagindex.load().complete_for("aws")
    assert clients.instances == [INSTANCE]  # the backend's region


def test_owned_types_without_objects_is_complete_and_empty(aws):
    cloud, clients = aws
    clients.stub.add_response("get_resources", {"ResourceTagMappingList": []},
                              {"TagFilters": FILTERS, "ResourcesPerPage": 100})
    out = cloud.cloud("owned_types", instance=INSTANCE, tags=MARKERS)
    assert out["types"] == [] and out["complete_for"] == sorted(tagindex.VERIFIED_TYPES)


@pytest.mark.parametrize(("code", "status", "cls", "retry_after"), [
    ("ThrottledException", 400, "Throttled", 1.0),
    ("ThrottlingException", 400, "Throttled", 1.0),
    ("AccessDeniedException", 400, "Forbidden", None),
    ("PaginationTokenExpiredException", 400, "Transient", None),
    ("InternalServiceException", 500, "Transient", None),
    ("InvalidParameterException", 400, "Invalid", None),
])
def test_owned_types_errors(aws, code, status, cls, retry_after):
    cloud, clients = aws
    clients.stub.add_client_error("get_resources", service_error_code=code, http_status_code=status)
    with pytest.raises(CloudError) as raised:
        cloud.cloud("owned_types", instance=INSTANCE, tags=MARKERS)
    assert (raised.value.error_class, raised.value.code, raised.value.retry_after) == (cls, code, retry_after)


def test_an_unmapped_arn_fails_the_index(aws):
    """An ARN no group knows means the table is wrong for some type: no answer
    can be trusted complete, the engine lists every type."""
    cloud, clients = aws
    clients.stub.add_response("get_resources", {"ResourceTagMappingList": [
        _item(_arn("sqs", "jobs")), _item(_arn("brandnew", "thing/1"))]},
        {"TagFilters": FILTERS, "ResourcesPerPage": 100})
    with pytest.raises(CloudError) as raised:
        cloud.cloud("owned_types", instance=INSTANCE, tags=MARKERS)
    assert (raised.value.error_class, raised.value.code) == ("Fatal", "UnmappedArn")
    assert "brandnew" in raised.value.message


def test_owned_types_off_is_refused_without_a_call():
    cloud = AwsCloud(REGISTRY)
    cloud.owned_types_mode = None
    with pytest.raises(CloudError) as raised:
        cloud.cloud("owned_types", instance=INSTANCE, tags=MARKERS)
    assert raised.value.code == "NoTagIndex"


# -- the extension ------------------------------------------------------------------


def _extension(mode: Any) -> Extension:
    index = json.loads((BUNDLE / "index.json").read_text("utf-8"))
    cloud = AwsCloud(REGISTRY)
    cloud.owned_types_mode = mode
    return Extension(REGISTRY, index, cloud)


def _request() -> pb.OwnedTypesRequest:
    return pb.OwnedTypesRequest(phase=pb.PHASE_OBSERVE, encoded_store_id="store1", encoded_stack="net",
                                backend=pb.BackendConfig(backend_id="aws.paris", config=jv(INSTANCE)))


def test_describe_declares_the_capability_where_the_index_runs():
    assert _extension("aws").Describe(pb.DescribeRequest(), None).capabilities.owned_types
    assert _extension(frozenset({"sqs"})).Describe(pb.DescribeRequest(), None).capabilities.owned_types
    assert not _extension(None).Describe(pb.DescribeRequest(), None).capabilities.owned_types


def test_extension_owned_types_sends_the_codec_markers(monkeypatch):
    ext = _extension("aws")
    seen = []

    def owned_types(instance, tags):
        seen.append((instance, tags))
        return {"types": [QUEUE], "complete_for": [QUEUE, VPC]}

    monkeypatch.setattr(ext._aws, "op_owned_types", owned_types)  # noqa: SLF001
    out = ext.OwnedTypes(_request(), None)
    assert (list(out.types), list(out.complete_for), out.HasField("error")) == ([QUEUE], [QUEUE, VPC], False)
    assert seen == [(INSTANCE, MARKERS)]


def test_extension_owned_types_error_is_in_the_response(monkeypatch):
    ext = _extension("aws")

    def throttled(instance, tags):
        raise CloudError({"class": "Throttled", "code": "ThrottledException", "message": "slow", "retry_after": 1.0})

    monkeypatch.setattr(ext._aws, "op_owned_types", throttled)  # noqa: SLF001
    out = ext.OwnedTypes(_request(), None)
    assert out.error.raw.code == "ThrottledException" and out.error.retry_after.seconds == 1
    assert getattr(out.error, "class") == pb.Error.THROTTLED
