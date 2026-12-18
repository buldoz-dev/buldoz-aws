"""The plain (tfplugin6) surface keeps the known spelling of a value AWS answers in
an equivalent one (provider.py ``Plain._equivalent``): IAM answered the sample
role's trust principals in another order from one GetRole to the next (night of
12-18, plain lifecycle "read after create differs")."""

from __future__ import annotations

import json

from buldoz_aws.cloud import AwsCloud
from buldoz_aws.provider import BUNDLE, Plain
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


def test_an_apply_answers_the_planned_spelling():
    cloud = _Cloud()
    prior = _state(RoleName="r", Arn=ARN, Path="/buldoz-test/", Description="worker",
                   AssumeRolePolicyDocument=SENT, MaxSessionDuration=3600)
    planned = {**prior, "Description": "worker v2"}
    applied = _plain(cloud).ApplyResourceChange(tf.ApplyResourceChange.Request(
        type_name="aws_iam_role", prior_state=_dv(prior), planned_state=_dv(planned), config=_dv(planned)), None)
    assert not applied.diagnostics, applied.diagnostics
    assert json.loads(applied.new_state.json) == planned
