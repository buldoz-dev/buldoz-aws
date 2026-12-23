"""The plain (tfplugin6) surface keeps the known spelling of a value AWS answers in
an equivalent one (provider.py ``Plain._equivalent``): IAM answered the sample
role's trust principals in another order from one GetRole to the next (night of
12-18, plain lifecycle "read after create differs")."""

from __future__ import annotations

import json

from buldoz_aws.cloud import AwsCloud
from buldoz_aws.provider import BUNDLE, Plain
from buldoz_aws.types.base import Ctx, Found
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf
from buldoz_provider.registry import Registry

REGISTRY = Registry(BUNDLE)
INSTANCE = {"partition": "aws", "account": "123456789012", "region": "eu-west-1"}
ARN = "arn:aws:iam::123456789012:role/buldoz-test/r"


def trust(*services: str) -> dict:
    return {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                    "Principal": {"Service": list(services)}}]}


SENT = trust("lambda.amazonaws.com", "codebuild.amazonaws.com", "scheduler.amazonaws.com")
REORDERED = trust("scheduler.amazonaws.com", "codebuild.amazonaws.com", "lambda.amazonaws.com")


class _Cloud(AwsCloud):
    """Reads answer ``trust`` as the role's trust policy, and ``description``."""

    def __init__(self) -> None:
        super().__init__(REGISTRY)
        self.trust, self.description = REORDERED, "worker"

    def op_read(self, instance, type, identifier):  # noqa: A002
        return {"pid": "p", "type": type, "identifier": identifier, "etag": "", "status": "ready",
                "properties": {"RoleName": "r", "Arn": ARN, "Path": "/buldoz-test/", "Description": self.description,
                               "AssumeRolePolicyDocument": self.trust, "MaxSessionDuration": 3600}}

    def op_update(self, instance, type, identifier, properties, step=None, etag=None):  # noqa: A002
        self.description = properties.get("Description", self.description)
        return {"done": self.op_read(instance, type, identifier)}


def _plain(cloud: _Cloud) -> Plain:
    plain = Plain(REGISTRY, cloud)
    plain._instance = dict(INSTANCE)  # ConfigureProvider's, without its identity check
    return plain


def _state(**props) -> dict:
    t = Plain(REGISTRY, AwsCloud(REGISTRY))._by_tf["aws_iam_role"]
    names = t.entry["schema"]["properties"]
    return {n: props.get(n) for n in names}


def _dv(value) -> tf.DynamicValue:
    return tf.DynamicValue(json=json.dumps(value).encode())


def test_a_read_answering_reordered_principals_keeps_the_state():
    cloud = _Cloud()
    current = _state(RoleName="r", Arn=ARN, Path="/buldoz-test/", Description="worker",
                     AssumeRolePolicyDocument=SENT, MaxSessionDuration=3600)
    read = _plain(cloud).ReadResource(tf.ReadResource.Request(type_name="aws_iam_role", current_state=_dv(current)),
                                      None)
    assert not read.diagnostics
    assert json.loads(read.new_state.json)["AssumeRolePolicyDocument"] == SENT
    cloud.trust = trust("lambda.amazonaws.com")  # a real change still shows
    read = _plain(cloud).ReadResource(tf.ReadResource.Request(type_name="aws_iam_role", current_state=_dv(current)),
                                      None)
    assert json.loads(read.new_state.json)["AssumeRolePolicyDocument"] == trust("lambda.amazonaws.com")


SECRET = "arn:aws:secretsmanager:eu-west-1:123456789012:secret:ci/n-abc123"


class _LaggingSecrets(AwsCloud):
    """A secret whose reads answer the old description ``lag`` more times after an
    update (DescribeSecret right after UpdateSecret, run of 12-18 (b)); the update's
    own answer has waited past it already (``_read_updated``)."""

    def __init__(self, lag: int) -> None:
        super().__init__(REGISTRY)
        self.description, self.lag, self.stale, self.reads = "app key", lag, 0, 0

    def _props(self) -> dict:
        self.reads += 1
        stale, self.stale = self.stale > 0, max(self.stale - 1, 0)
        return {"Id": SECRET, "Name": "ci/n", "Description": "app key" if stale else self.description}

    def _view(self, type, identifier, props):  # noqa: A002
        return {"pid": "p", "type": type, "identifier": identifier, "etag": "", "status": "ready", "properties": props}

    def op_read(self, instance, type, identifier):  # noqa: A002
        return self._view(type, identifier, self._props())

    def op_update(self, instance, type, identifier, properties, step=None, etag=None):  # noqa: A002
        self.description, self.stale = properties["Description"], self.lag
        return {"done": self._view(type, identifier, {"Id": SECRET, "Name": "ci/n", "Description": self.description})}

    def _ctx(self, instance, type_name, tier=None):
        cloud = self

        class Driver:
            def read(self, ctx, identifier):
                return Found(dict(identifier), cloud._props())

        return Ctx(None, instance, REGISTRY.get(type_name)), Driver()


def _secret(**props) -> dict:
    names = Plain(REGISTRY, AwsCloud(REGISTRY))._by_tf["aws_secretsmanager_secret"].entry["schema"]["properties"]
    return {n: props.get(n) for n in names}


def test_an_update_answers_the_value_it_set_past_a_lagging_read(monkeypatch):
    """Run of 12-18 (b): the plain lifecycle's update of a secret answered the old
    description although the update's read-back waits for it: the SDK reads once more
    after the update, and that read lagged. The plain surface reads again meanwhile."""
    monkeypatch.setattr("buldoz_aws.cloud.time.sleep", lambda s: None)
    prior = _secret(Id=SECRET, Name="ci/n", Description="app key")
    planned = {**prior, "Description": "app key v2"}
    cloud = _LaggingSecrets(lag=2)
    applied = _plain(cloud).ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="aws_secretsmanager_secret", prior_state=_dv(prior), planned_state=_dv(planned),
        config=_dv(planned)), None)
    assert not applied.diagnostics, applied.diagnostics
    assert json.loads(applied.new_state.json)["Description"] == "app key v2"
    assert cloud.reads == 3  # the SDK's read and one more stale, then the new value
    cloud = _LaggingSecrets(lag=0)  # no lag: no read beyond the SDK's
    applied = _plain(cloud).ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="aws_secretsmanager_secret", prior_state=_dv(prior), planned_state=_dv(planned),
        config=_dv(planned)), None)
    assert json.loads(applied.new_state.json)["Description"] == "app key v2" and cloud.reads == 1


class _Projects(AwsCloud):
    """A CodeBuild project read back as the mapping reads it: privilegedMode false left out."""

    ENV = {"Type": "ARM_CONTAINER", "Image": "img", "ComputeType": "BUILD_GENERAL1_SMALL"}

    def __init__(self) -> None:
        super().__init__(REGISTRY)

    def op_read(self, instance, type, identifier):  # noqa: A002
        return {"pid": "p", "type": type, "identifier": identifier, "etag": "", "status": "ready",
                "properties": {"Name": "p", "Environment": dict(self.ENV)}}


def test_a_nested_default_left_out_by_the_read_keeps_the_known_spelling():
    """Run of 12-18 (b): the plain lifecycle's no-op plan of a CodeBuild project differed
    from the state (AWS answers privilegedMode false, the program leaves it out); the
    read now leaves false out, and a program spelling false keeps it (registry nested
    default /Environment/PrivilegedMode: false), where Terraform compares as is."""
    names = Plain(REGISTRY, AwsCloud(REGISTRY))._by_tf["aws_codebuild_project"].entry["schema"]["properties"]
    env = {"Type": "ARM_CONTAINER", "Image": "img", "ComputeType": "BUILD_GENERAL1_SMALL",
           "PrivilegedMode": False, "EnvironmentVariables": None}
    current = {n: None for n in names} | {"Name": "p", "Environment": env}
    read = _plain(_Projects()).ReadResource(tf.ReadResource.Request(
        type_name="aws_codebuild_project", current_state=_dv(current)), None)
    assert not read.diagnostics
    assert json.loads(read.new_state.json)["Environment"] == env
    current["Environment"] = {**env, "PrivilegedMode": True}  # a real change still shows
    read = _plain(_Projects()).ReadResource(tf.ReadResource.Request(
        type_name="aws_codebuild_project", current_state=_dv(current)), None)
    assert json.loads(read.new_state.json)["Environment"] == _Projects.ENV


def test_an_apply_answers_the_planned_spelling():
    cloud = _Cloud()
    prior = _state(RoleName="r", Arn=ARN, Path="/buldoz-test/", Description="worker",
                   AssumeRolePolicyDocument=SENT, MaxSessionDuration=3600)
    planned = {**prior, "Description": "worker v2"}
    applied = _plain(cloud).ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="aws_iam_role", prior_state=_dv(prior), planned_state=_dv(planned), config=_dv(planned)), None)
    assert not applied.diagnostics, applied.diagnostics
    assert json.loads(applied.new_state.json) == planned


# A gateway endpoint as real AWS reads it (mapping vector EC2/VPCEndpoint/read-gateway):
# the full-access default policy in AWS's spelling, the record type and address type it
# chose, the service's region (the API's default: the current Region).
GATEWAY = {"Id": "vpce-0a1", "VpcId": "vpc-0a1", "ServiceName": "com.amazonaws.eu-west-3.s3",
           "VpcEndpointType": "Gateway", "RouteTableIds": ["rtb-0a1"], "PrivateDnsEnabled": False,
           "PolicyDocument": {"Version": "2008-10-17", "Statement": [
               {"Effect": "Allow", "Principal": "*", "Action": "*", "Resource": "*"}]},
           "IpAddressType": "ipv4", "DnsOptions": {"DnsRecordIpType": "service-defined"},
           "ServiceRegion": "eu-west-3", "CreationTimestamp": "2026-12-23T09:33:58Z"}


class _Endpoints(AwsCloud):
    """CreateVpcEndpoint and DescribeVpcEndpoints answering as real AWS does (A1 run of 12-23)."""

    def __init__(self) -> None:
        super().__init__(REGISTRY)
        self.sent: dict = {}

    def op_create(self, instance, type, properties, client_token=None, late_tags=None):  # noqa: A002
        self.sent = dict(properties)
        return {"done": {"identifier": {"Id": "vpce-0a1"}}}

    def op_read(self, instance, type, identifier):  # noqa: A002
        return {"pid": "p", "type": type, "identifier": identifier, "etag": "", "status": "ready",
                "properties": {**GATEWAY, "Tags": self.sent.get("Tags")}}


def test_a_gateway_endpoint_plans_no_change_after_its_create():
    """The A1 real-AWS plain lifecycle of 12-23: "no-op plan must equal the prior state"
    for an S3 gateway endpoint (Floci answers neither the region nor its own policy
    spelling). A configuration leaving ServiceRegion (create-only) and the policy out
    plans nothing once AWS answered both: ServiceRegion is provider-computed, the default
    policy is AWS's document."""
    plain = _plain(_Endpoints())
    t = "aws_ec2_vpc_endpoint"
    attributes = {a.name: a for a in plain.GetProviderSchema(None, None).resource_schemas[t].block.attributes}
    config = {n: None for n in attributes} | {
        "VpcId": "vpc-0a1", "ServiceName": "com.amazonaws.eu-west-3.s3", "VpcEndpointType": "Gateway",
        "RouteTableIds": ["rtb-0a1"], "Tags": [{"Key": "buldoz:stack", "Value": "plain"}]}
    plan = plain.PlanResourceChange(tf.PlanResourceChange.Request(
        type_name=t, prior_state=_dv(None), proposed_new_state=_dv(config), config=_dv(config)), None)
    assert not plan.diagnostics, plan.diagnostics
    applied = plain.ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name=t, prior_state=_dv(None), planned_state=plan.planned_state, config=_dv(config),
        planned_private=plan.planned_private), None)
    assert not applied.diagnostics, applied.diagnostics
    state = json.loads(applied.new_state.json)
    assert state["ServiceRegion"] == "eu-west-3"
    # Terraform core's proposal: the configuration, prior values for computed attributes it leaves null
    proposed = {n: state[n] if config[n] is None and attributes[n].computed else config[n] for n in attributes}
    noop = plain.PlanResourceChange(tf.PlanResourceChange.Request(
        type_name=t, prior_state=_dv(state), proposed_new_state=_dv(proposed), config=_dv(config)), None)
    assert not noop.diagnostics, noop.diagnostics
    assert not noop.requires_replace
    assert json.loads(noop.planned_state.json) == state
