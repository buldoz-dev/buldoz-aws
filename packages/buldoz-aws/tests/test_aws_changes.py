"""What an update sends (cloud.py ``_changes``): the provider compares the
program with what AWS answers as the engine's diff does (registry normalizers,
nested defaults, nested members the program leaves out), so a property AWS
spells differently is neither refused as a create-only change nor sent again
(review 12-18, finding 1); and what a create answers when its read-back fails
(finding 15)."""

from __future__ import annotations

import json

import pytest

from buldoz_aws import normalize
from buldoz_aws.cloud import AwsCloud
from buldoz_aws.provider import BUNDLE
from buldoz_aws.types.base import Ctx, Driver, Found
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


def test_a_trust_policy_whose_principals_iam_reordered_is_not_sent_again():
    """Night of 12-18 (main before review 12-18): IAM answered the sample's three
    service principals in another order, the update of the description sent
    UpdateAssumeRolePolicy too, which the runner may never call (explicit deny)."""
    def trust(*services):
        return {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                        "Principal": {"Service": list(services)}}]}
    sent = trust("lambda.amazonaws.com", "codebuild.amazonaws.com", "scheduler.amazonaws.com")
    read = trust("scheduler.amazonaws.com", "codebuild.amazonaws.com", "lambda.amazonaws.com")
    assert changes("aws:AWS::IAM::Role", {"AssumeRolePolicyDocument": sent, "Description": "worker v2"},
                   {"RoleName": "r", "AssumeRolePolicyDocument": read, "Description": "worker"}) == {
        "Description": "worker v2"}


def test_a_policy_read_with_an_empty_sid_is_not_sent_again():
    """Antoine 12-28: hashicorp/aws < 5.0 wrote ``"Sid": ""``, 6.x and converted
    programs omit it; iam_policy@2 takes both as one (IAM does), a real Sid differs."""
    def trust(**sid):
        return {"Version": "2012-10-17", "Statement": [{**sid, "Effect": "Allow", "Action": "sts:AssumeRole",
                                                        "Principal": {"Service": "lambda.amazonaws.com"}}]}
    current = {"RoleName": "r", "AssumeRolePolicyDocument": trust(Sid=""), "Description": "d"}
    assert changes("aws:AWS::IAM::Role", {"AssumeRolePolicyDocument": trust(), "Description": "d"}, current) == {}
    named = {"AssumeRolePolicyDocument": trust(Sid="Lambda"), "Description": "d"}
    assert set(changes("aws:AWS::IAM::Role", named, current)) == {"AssumeRolePolicyDocument"}


def test_the_provider_catalog_passes_the_bundle_vectors():
    """The provider's copy of the catalog answers every vector of the bundle (the
    engine runs the same file at registry build); ``cel`` ones are the engine's."""
    vectors = json.loads((BUNDLE / "normalizers" / "vectors.json").read_text())["normalizers"]
    assert "iam_policy@2" in vectors  # the bundle keeps the vectors of the refs it binds
    for ref, cases in vectors.items():
        if ref == "cel":
            continue
        assert ref in normalize.CATALOG, ref
        for case in cases:
            meta = {"normalize": [ref], "normalize_args": case.get("args") or {}}
            assert normalize.normalize_property(case["input"], meta, case.get("ctx")) == case["output"], (ref, case)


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


def test_codebuild_privileged_mode_false_is_the_unset_one():
    """Run of 12-18 (b): AWS answers privilegedMode false for a project created without
    it; the mapping reads false back as unset, the registry's nested default (false)
    makes a program spelling it compare equal, a real change still shows."""
    env = {"Type": "ARM_CONTAINER", "Image": "img", "ComputeType": "BUILD_GENERAL1_SMALL"}
    current = {"Name": "p", "Environment": env}
    project = "aws:AWS::CodeBuild::Project"
    assert changes(project, {"Environment": {**env, "PrivilegedMode": False}}, current) == {}
    assert changes(project, {"Environment": {**env, "PrivilegedMode": True}}, current) == {
        "Environment": {**env, "PrivilegedMode": True}}


PROJECT = "aws:AWS::CodeBuild::Project"
SOURCE = {"Type": "S3", "Location": "bucket/src.zip", "BuildSpec": "version: 0.2\n"}
ENV = {"Type": "ARM_CONTAINER", "Image": "img", "ComputeType": "BUILD_GENERAL1_SMALL"}
VARS = [{"Name": "MODE", "Value": "prod"}, {"Name": "OLD", "Value": "1"}]


def changes_after(type_name: str, desired: dict, current: dict, applied: dict | None) -> dict:
    ctx = Ctx(None, INSTANCE, REGISTRY.get(type_name))
    return CLOUD._changes(ctx, desired, Found({}, current), applied)


def test_a_nested_member_the_program_removed_is_a_change():
    """O-20: removing only Source.Location (or every variable, or Target.Input)
    sent nothing — the observed member was laid over the program's block as
    another's. In the applied inputs (Prior.applied) it is the program's: the
    update sends the block without it, so the mapping drops it."""
    source = {k: v for k, v in SOURCE.items() if k != "Location"}
    current = {"Name": "p", "Source": SOURCE, "Environment": {**ENV, "EnvironmentVariables": VARS}}
    applied = {"Name": "p", "Source": SOURCE, "Environment": {**ENV, "EnvironmentVariables": VARS}}
    desired = {"Name": "p", "Source": source, "Environment": ENV}
    assert changes_after(PROJECT, desired, current, applied) == {"Source": source, "Environment": ENV}
    # applied unknown (after a rebuild): as before, the observed members are kept, nothing sent
    assert changes_after(PROJECT, desired, current, None) == {}
    target = {"Arn": "arn:aws:lambda:eu-west-1:123456789012:function:f", "RoleArn": "arn:aws:iam::1:role/r"}
    current = {"Name": "s", "ScheduleExpression": "rate(1 hour)", "Target": {**target, "Input": "{}"}}
    desired = {"Name": "s", "ScheduleExpression": "rate(1 hour)", "Target": target}
    assert changes_after("aws:AWS::Scheduler::Schedule", desired, current, current) == {"Target": target}


def test_a_nested_member_never_applied_is_kept_and_sent_back():
    """A member the program never named is another's (03 § three-way diff,
    D=· A=·): never a change, and an update of a sibling sends it back as the
    object has it, so the mapping keeps it."""
    applied = {"Name": "p", "Source": {"Type": "S3", "Location": "bucket/src.zip"}}
    current = {"Name": "p", "Source": SOURCE}  # BuildSpec set by someone else
    assert changes_after(PROJECT, {"Name": "p", "Source": applied["Source"]}, current, applied) == {}
    moved = {"Type": "S3", "Location": "bucket/v2.zip"}
    assert changes_after(PROJECT, {"Name": "p", "Source": moved}, current, applied) == {
        "Source": {**SOURCE, "Location": "bucket/v2.zip"}}
    # a property the program names for the first time: nothing of it was applied
    assert changes_after(PROJECT, {"Name": "p", "Source": moved}, current, {"Name": "p"}) == {
        "Source": {**SOURCE, "Location": "bucket/v2.zip"}}
    # without applied inputs the program's value is sent as before
    assert changes_after(PROJECT, {"Name": "p", "Source": moved}, current, None) == {"Source": moved}


def test_a_sensitive_applied_member_counts_by_its_presence():
    """Applied sensitive values are HMAC markers: present = applied. A marker
    standing for a whole object tells nothing about its members: kept."""
    hmac = {"$t": "hmac", "k": "k1", "v": "0" * 64}
    current = {"Name": "p", "Source": SOURCE}
    source = {"Type": "S3", "BuildSpec": "version: 0.2\n"}
    assert changes_after(PROJECT, {"Name": "p", "Source": source}, current,
                         {"Source": {**source, "Location": hmac}}) == {"Source": source}
    assert changes_after(PROJECT, {"Name": "p", "Source": source}, current, {"Source": hmac}) == {}


def test_overlay_with_applied():
    have = {"a": 1, "b": {"x": 1, "y": 2}, "c": 3}
    assert normalize.overlay({"a": 2}, have) == {"a": 2, "b": {"x": 1, "y": 2}, "c": 3}
    assert normalize.overlay({"a": 2, "b": {"x": 1}}, have, {"a": 1, "b": {"x": 1, "y": 2}}) == {
        "a": 2, "b": {"x": 1}, "c": 3}
    assert normalize.overlay({"a": 2}, have, {"a": 1, "c": None}) == {"a": 2, "b": {"x": 1, "y": 2}, "c": 3}
    assert normalize.overlay({"a": 2}, have, "not an object") == have | {"a": 2}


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


class _Flaky(Driver):
    """A driver whose create succeeds and whose reads fail with ``errors`` first."""

    def __init__(self, errors):
        self.errors = list(errors)

    def create(self, ctx, props, tags, client_token):
        return {"Id": "sgr-1"}

    def read(self, ctx, identifier):
        if self.errors:
            raise CloudError({"class": self.errors.pop(0), "code": "X", "message": "x"})
        return Found(identifier, {"Id": "sgr-1", "GroupId": "sg-1", "Description": "read"})


def _create_with(monkeypatch, driver):
    cloud = AwsCloud(REGISTRY)
    monkeypatch.setattr("buldoz_aws.cloud.time.sleep", lambda s: None)
    monkeypatch.setattr(cloud, "_ctx", lambda instance, type_name, tier=None: (
        Ctx(None, INSTANCE, REGISTRY.get(type_name)), driver))
    return cloud.cloud("create", instance=INSTANCE, type="aws:AWS::EC2::SecurityGroupIngress",
                       properties={"GroupId": "sg-1", "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                                   "CidrIp": "10.0.0.0/8"})


def test_a_read_back_failing_for_a_moment_after_a_create_is_tried_again(monkeypatch):
    """Review 12-18, finding 15: a create that succeeded is not failed by a read that
    is throttled for a moment (the engine's retry would find AlreadyExists it cannot
    prove ours for a tagless type)."""
    done = _create_with(monkeypatch, _Flaky(["Throttled", "Transient", "NotFound"]))["done"]
    assert done["properties"]["Description"] == "read"


def test_a_read_back_still_failing_answers_what_the_create_sent(monkeypatch):
    done = _create_with(monkeypatch, _Flaky(["Throttled"] * 10))["done"]
    assert done["identifier"] == {"Id": "sgr-1"}
    assert done["properties"] == {"Id": "sgr-1", "GroupId": "sg-1", "IpProtocol": "tcp", "FromPort": 443,
                                  "ToPort": 443, "CidrIp": "10.0.0.0/8"}
    with pytest.raises(CloudError) as raised:  # anything else stands
        _create_with(monkeypatch, _Flaky(["Forbidden"]))
    assert raised.value.error_class == "Forbidden"


class _Lagging:
    """A secret whose reads answer the old description ``stale`` times after an update."""

    def __init__(self, stale: int):
        self.stale, self.updates = stale, []
        self.description = "app key"

    def read(self, ctx, identifier):
        if self.updates and self.stale:
            self.stale -= 1
            return Found(identifier, {"Id": identifier["Id"], "Name": "ci/s", "Description": "app key"})
        return Found(identifier, {"Id": identifier["Id"], "Name": "ci/s", "Description": self.description})

    def update(self, ctx, identifier, changes, current):
        self.updates.append(changes)
        self.description = changes.get("Description", self.description)


def _update_with(monkeypatch, driver, properties):
    cloud = AwsCloud(REGISTRY)
    slept: list[float] = []
    monkeypatch.setattr("buldoz_aws.cloud.time.sleep", slept.append)
    monkeypatch.setattr(cloud, "_ctx", lambda instance, type_name, tier=None: (
        Ctx(None, INSTANCE, REGISTRY.get(type_name)), driver))
    done = cloud.cloud("update", instance=INSTANCE, type="aws:AWS::SecretsManager::Secret",
                       identifier={"Id": "arn:s"}, properties=properties)["done"]
    return done, slept


def test_an_update_answers_the_value_it_set_when_the_read_lags(monkeypatch):
    """Night of 12-18: DescribeSecret answered the old description right after
    UpdateSecret; the update's answer (what the engine records) is read again."""
    driver = _Lagging(stale=2)
    done, slept = _update_with(monkeypatch, driver, {"Name": "ci/s", "Description": "app key v2"})
    assert driver.updates == [{"Description": "app key v2"}]
    assert done["properties"]["Description"] == "app key v2" and len(slept) == 2


def test_an_update_whose_read_never_shows_the_value_answers_the_last_read(monkeypatch):
    done, slept = _update_with(monkeypatch, _Lagging(stale=100), {"Name": "ci/s", "Description": "app key v2"})
    assert done["properties"]["Description"] == "app key" and sum(slept) < 12
    # nothing changed: one read, no wait
    done, slept = _update_with(monkeypatch, _Lagging(stale=0), {"Name": "ci/s", "Description": "app key"})
    assert done["properties"]["Description"] == "app key" and slept == []


class _Key(Driver):
    """An access key: Serial (write-only, create-only) is never read back."""

    def __init__(self):
        self.updates = []
        self.status = "Active"

    def read(self, ctx, identifier):
        return Found(identifier, {"Id": identifier["Id"], "UserName": "deploy", "Status": self.status})

    def update(self, ctx, identifier, changes, current):
        self.updates.append(changes)
        self.status = changes.get("Status", self.status)


def test_a_write_only_create_only_property_is_left_alone_by_a_native_update(monkeypatch):
    """Batch G1 (Floci matrix): an AccessKey's Serial is never read, so it always looked
    changed and every update was refused CreateOnly; as through Cloud Control it is left
    alone (a new serial: the planner replaces the key)."""
    cloud = AwsCloud(REGISTRY)
    driver = _Key()
    monkeypatch.setattr("buldoz_aws.cloud.time.sleep", lambda s: None)
    monkeypatch.setattr(cloud, "_ctx", lambda instance, type_name, tier=None: (
        Ctx(None, INSTANCE, REGISTRY.get(type_name)), driver))
    done = cloud.cloud("update", instance=INSTANCE, type="aws:AWS::IAM::AccessKey", identifier={"UserName": "deploy", "Id": "AKIA1"},
                       properties={"UserName": "deploy", "Serial": 1, "Status": "Inactive"})["done"]
    assert driver.updates == [{"Status": "Inactive"}]
    assert done["properties"]["Status"] == "Inactive"
