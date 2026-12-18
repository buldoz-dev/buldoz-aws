"""What an update sends (cloud.py ``_changes``): the provider compares the
program with what AWS answers as the engine's diff does (registry normalizers,
nested defaults, nested members the program leaves out), so a property AWS
spells differently is neither refused as a create-only change nor sent again
(review 12-18, finding 1)."""

from __future__ import annotations

import json

import pytest

from buldoz_aws import normalize
from buldoz_aws.cloud import AwsCloud
from buldoz_aws.provider import BUNDLE
from buldoz_aws.types.base import Ctx, Found
from buldoz_provider.errors import CloudError
from buldoz_provider.registry import Registry

REGISTRY = Registry(BUNDLE)
INSTANCE = {"partition": "aws", "account": "123456789012", "region": "eu-west-1"}
CLOUD = AwsCloud(REGISTRY)


def changes(type_name: str, desired: dict, current: dict) -> dict:
    ctx = Ctx(None, INSTANCE, REGISTRY.get(type_name))
    return CLOUD._changes(ctx, desired, Found({}, current))


NOTE = {"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 80}
SUBSCRIBERS = [{"SubscriptionType": "EMAIL", "Address": "a@example.com"}]
BUDGET = {"BudgetName": "b", "BudgetType": "COST", "TimeUnit": "MONTHLY", "BudgetLimit": {"Amount": 10, "Unit": "USD"}}


def test_budget_notifications_without_threshold_type_are_no_create_only_change():
    current = {"Budget": BUDGET, "ResourceTags": [],
               "NotificationsWithSubscribers": [{"Notification": {**NOTE, "ThresholdType": "PERCENTAGE"},
                                                 "Subscribers": SUBSCRIBERS}]}
    raised = {**BUDGET, "BudgetLimit": {"Amount": 20, "Unit": "USD"}}
    desired = {"Budget": raised, "NotificationsWithSubscribers": [{"Notification": NOTE, "Subscribers": SUBSCRIBERS}]}
    assert changes("aws:AWS::Budgets::Budget", desired, current) == {"Budget": raised}
    # a real change of the create-only notifications is still refused
    with pytest.raises(CloudError, match="NotificationsWithSubscribers cannot change"):
        changes("aws:AWS::Budgets::Budget", {"NotificationsWithSubscribers": [
            {"Notification": {**NOTE, "Threshold": 90}, "Subscribers": SUBSCRIBERS}]}, current)


@pytest.mark.parametrize("protocol", ["6", "TCP", "tcp"])
def test_ingress_protocol_spelled_otherwise_lets_the_description_change(protocol):
    current = {"Id": "sgr-1", "GroupId": "sg-1", "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
               "CidrIp": "10.0.0.0/8", "Description": "old"}
    desired = {"GroupId": "sg-1", "IpProtocol": protocol, "FromPort": "443", "ToPort": 443,
               "CidrIp": "10.0.0.1/8", "Description": "new"}
    assert changes("aws:AWS::EC2::SecurityGroupIngress", desired, current) == {"Description": "new"}
    with pytest.raises(CloudError, match="FromPort cannot change"):
        changes("aws:AWS::EC2::SecurityGroupIngress", {**desired, "FromPort": 8443}, current)


def test_all_traffic_ingress_ports_read_as_aws_answers_them():
    current = {"Id": "sgr-2", "GroupId": "sg-1", "IpProtocol": "-1", "FromPort": -1, "ToPort": -1,
               "CidrIp": "10.0.0.0/8"}
    desired = {"GroupId": "sg-1", "IpProtocol": "-1", "FromPort": -1, "ToPort": -1, "CidrIp": "10.0.0.0/8",
               "Description": "x"}
    assert changes("aws:AWS::EC2::SecurityGroupIngress", desired, current) == {"Description": "x"}


def test_an_equivalent_policy_is_not_sent_again():
    trust = {"Statement": {"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
                           "Action": "sts:AssumeRole"}}
    read = {"Version": "2008-10-17", "Statement": [{"Effect": "Allow", "Action": ["sts:AssumeRole"],
                                                    "Principal": {"Service": ["lambda.amazonaws.com"]}}]}
    assert changes("aws:AWS::IAM::Role", {"AssumeRolePolicyDocument": trust, "Description": "d"},
                   {"RoleName": "r", "AssumeRolePolicyDocument": read, "Description": "d"}) == {}


def test_a_nested_member_the_program_leaves_out_is_no_change():
    """Schedule's Target read back with AWS's default retry policy: an update of the
    description alone does not send the target again (UpdateSchedule then keeps it)."""
    target = {"Arn": "arn:aws:lambda:eu-west-1:123456789012:function:f", "RoleArn": "arn:aws:iam::1:role/r"}
    current = {"Name": "s", "ScheduleExpression": "rate(1 hour)", "Description": "a",
               "Target": {**target, "RetryPolicy": {"MaximumEventAgeInSeconds": 86400, "MaximumRetryAttempts": 185}}}
    desired = {"Name": "s", "ScheduleExpression": "rate(1 hour)", "Description": "b", "Target": target}
    assert changes("aws:AWS::Scheduler::Schedule", desired, current) == {"Description": "b"}
    moved = {**target, "Input": "{}"}
    assert changes("aws:AWS::Scheduler::Schedule", {**desired, "Target": moved}, current) == {
        "Description": "b", "Target": moved}


def test_a_cloud_control_update_compares_normalized(monkeypatch):
    """The generic tier: a JSON-string property equal to the model's object is no patch."""
    spec = REGISTRY.get("aws:AWS::SQS::Queue")
    cloud = AwsCloud(REGISTRY)
    sent: list = []

    class Client:
        def update_resource(self, **params):
            sent.append(params)
            return {"ProgressEvent": {"OperationStatus": "IN_PROGRESS", "RequestToken": "rt"}}

    class Driver:
        def read(self, ctx, identifier):
            return Found(identifier, {"QueueName": "q", "VisibilityTimeout": 30,
                                      "RedrivePolicy": {"deadLetterTargetArn": "arn:dlq", "maxReceiveCount": 3}})

    ctx = Ctx(type("C", (), {"get": lambda self, s: Client()})(), INSTANCE, spec)
    policy = json.dumps({"maxReceiveCount": 3, "deadLetterTargetArn": "arn:dlq"})
    out = cloud._cc_update(ctx, Driver(), {"QueueUrl": "u"}, {"RedrivePolicy": policy, "VisibilityTimeout": "30"})
    assert "done" in out and sent == []
    cloud._cc_update(ctx, Driver(), {"QueueUrl": "u"}, {"RedrivePolicy": policy, "VisibilityTimeout": 60})
    assert json.loads(sent[0]["PatchDocument"]) == [{"op": "replace", "path": "/VisibilityTimeout", "value": 60}]


def test_normalizers_follow_the_engine_catalog():
    ctx = {"partition": "aws", "account": "123456789012", "region": "eu-west-1"}
    template = "'arn:' + partition + ':lambda:' + region + ':' + account + ':function:' + name"
    assert normalize.normalize_property("f", {"normalize": ["arn_or_name@1"], "normalize_args": {"template": template}},
                                        ctx) == "arn:aws:lambda:eu-west-1:123456789012:function:f"
    assert normalize.normalize_property("f", {"normalize": ["arn_or_name@1"],
                                              "normalize_args": {"template": "name.upperAscii()"}}, ctx) == "f"
    assert normalize.normalize_property("10.0.0.1/8", {"normalize": ["cidr@1"]}) == "10.0.0.0/8"
    assert not normalize.exact({"normalize": [{"cel": "v"}]}) and normalize.exact({"normalize": ["set@1"]})
    assert normalize.nested_defaults("P", [{"N": {}}], {"/P/*/N/T": {"default": "X"}}) == [{"N": {"T": "X"}}]
