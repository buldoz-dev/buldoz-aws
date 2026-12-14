"""Unit tests of the generic Cloud Control tier (generic.py, cloud.py) with
botocore's ``Stubber``: no network, every Cloud Control call checked.

Types used (generated entries, no native driver): ``AWS::SNS::Topic`` (list
tags, bulk), ``AWS::SSM::Parameter`` (map tags), ``AWS::Route53::HealthCheck``
(no tag on create), ``AWS::Logs::LogStream`` (compound identifier, no bulk)."""

from __future__ import annotations

import dataclasses
import json
import threading
import time
from typing import Any

import botocore.session
import pytest
from botocore.stub import Stubber

from buldoz_aws import cloudcontrol, generic
from buldoz_aws.cloud import AwsCloud, _Guarded
from buldoz_aws.provider import BUNDLE, Extension
from buldoz_aws.types.base import Ctx
from buldoz_fake.client import CloudError
from buldoz_fake.provider import jv
from buldoz_fake.registry import FakeRegistry
from buldoz_plugin.gen.buldoz.v1 import extension_pb2 as pb

REGISTRY = FakeRegistry(BUNDLE)
INSTANCE = {"partition": "aws", "account": "123456789012", "region": "eu-west-1"}
TOPIC = "aws:AWS::SNS::Topic"
PARAM = "aws:AWS::SSM::Parameter"
CHECK = "aws:AWS::Route53::HealthCheck"
STREAM = "aws:AWS::Logs::LogStream"
ARN = "arn:aws:sns:eu-west-1:123456789012:t"
OURS = {"buldoz:pid": "p-1"}


class _Clients:
    """Stands in for ``cloud.Clients``: one stubbed Cloud Control client."""

    def __init__(self) -> None:
        raw = botocore.session.Session().create_client(
            "cloudcontrol", region_name="eu-west-1", aws_access_key_id="k", aws_secret_access_key="s")
        self.stub = Stubber(raw)
        self._client = _Guarded(raw)

    def get(self, service: str) -> Any:
        assert service == "cloudcontrol", service
        return self._client


@pytest.fixture
def aws(monkeypatch):
    cloud = AwsCloud(REGISTRY)
    clients = _Clients()
    monkeypatch.setattr(cloud, "clients", lambda instance, credentials=None: clients)
    with clients.stub:
        yield cloud, clients.stub
        clients.stub.assert_no_pending_responses()


def _local(type_name: str) -> str:
    return type_name.split(":", 1)[1]


def _event(type_name: str, status: str, op: str = "CREATE", ident: str | None = None, rt: str = "rt-1",
           **extra: Any) -> dict[str, Any]:
    event = {"TypeName": _local(type_name), "Operation": op, "OperationStatus": status, "RequestToken": rt, **extra}
    if ident:
        event["Identifier"] = ident
    return event


def _get(stub: Stubber, type_name: str, ident: str, props: dict[str, Any]) -> None:
    stub.add_response("get_resource", {"TypeName": _local(type_name), "ResourceDescription": {
        "Identifier": ident, "Properties": json.dumps(props)}}, {"TypeName": _local(type_name), "Identifier": ident})


def _status(stub: Stubber, event: dict[str, Any]) -> None:
    stub.add_response("get_resource_request_status", {"ProgressEvent": event},
                      {"RequestToken": event["RequestToken"]})


def _kv(tags: dict[str, str]) -> list[dict[str, str]]:
    return [{"Key": k, "Value": v} for k, v in sorted(tags.items())]


# --------------------------------------------------------------------------- tiers


def test_tier_default_and_override():
    cloud = AwsCloud(REGISTRY)
    assert cloud.tier(INSTANCE, REGISTRY.get(TOPIC)) == "cloudcontrol"
    assert cloud.tier(INSTANCE, REGISTRY.get("aws:AWS::SQS::Queue")) == "native"
    forced = {**INSTANCE, "api": {"AWS::SQS::Queue": "cloudcontrol"}}
    assert cloud.tier(forced, REGISTRY.get("aws:AWS::SQS::Queue")) == "cloudcontrol"
    assert cloud.tier({**INSTANCE, "api": {"*": "cloudcontrol"}}, REGISTRY.get("aws:AWS::S3::Bucket")) == "native"


def test_native_type_forced_to_cloudcontrol_reads_through_get_resource(aws):
    cloud, stub = aws
    url = "https://sqs.eu-west-1.amazonaws.com/123456789012/q"
    _get(stub, "aws:AWS::SQS::Queue", url, {"QueueName": "q", "VisibilityTimeout": 30, "Id": "ignored"})
    view = cloud.cloud("read", instance={**INSTANCE, "api": {"*": "cloudcontrol"}}, type="aws:AWS::SQS::Queue",
                       identifier={"QueueUrl": url})
    assert view["properties"] == {"QueueName": "q", "VisibilityTimeout": 30, "QueueUrl": url}


# --------------------------------------------------------------------------- create


def test_create_sync_sends_desired_state_with_tags(aws):
    cloud, stub = aws
    desired = {"Tags": _kv({**OURS, "team": "a"}), "TopicName": "t"}
    stub.add_response("create_resource", {"ProgressEvent": _event(TOPIC, "SUCCESS", ident=ARN)},
                      {"TypeName": "AWS::SNS::Topic", "DesiredState": json.dumps(desired, sort_keys=True),
                       "ClientToken": "ct-1"})
    _get(stub, TOPIC, ARN, {"TopicName": "t", "Tags": _kv({"team": "a", **OURS}), "NotInTheSchema": 1})
    out = cloud.cloud("create", instance=INSTANCE, type=TOPIC, client_token="ct-1",
                      properties={"TopicName": "t", "Tags": _kv({**OURS, "team": "a"})})
    done = out["done"]
    assert done["identifier"] == {"TopicArn": ARN}
    assert done["properties"] == {"TopicName": "t", "Tags": _kv({**OURS, "team": "a"}), "TopicArn": ARN}
    assert done["pid"] == f"aws/aws/123456789012/eu-west-1/AWS::SNS::Topic/{ARN.replace(':', '%3A')}"


def test_create_async_map_tags_pending_then_poll(aws):
    cloud, stub = aws
    desired = {"Name": "/app/x", "Tags": {**OURS, "team": "a"}, "Type": "String", "Value": "v"}
    stub.add_response("create_resource", {"ProgressEvent": _event(PARAM, "IN_PROGRESS")},
                      {"TypeName": "AWS::SSM::Parameter", "DesiredState": json.dumps(desired, sort_keys=True)})
    out = cloud.cloud("create", instance=INSTANCE, type=PARAM,
                      properties={"Name": "/app/x", "Type": "String", "Value": "v", "Tags": {"team": "a", **OURS}})
    token = out["pending"]["token"]
    assert out["pending"]["identifier"] is None
    lro = cloudcontrol.decode_token(token)
    assert (lro["op"], lro["type"], lro["markers"], lro["late_tags"]) == ("create", PARAM, OURS, {})
    _status(stub, _event(PARAM, "SUCCESS", ident="/app/x"))
    _get(stub, PARAM, "/app/x", {"Name": "/app/x", "Type": "String", "Value": "v", "Tags": {**OURS, "team": "a"}})
    done = cloud.cloud("poll", token=token)["done"]
    assert done["identifier"] == {"Name": "/app/x"} and done["properties"]["Tags"] == {**OURS, "team": "a"}


def test_create_landing_on_a_foreign_object_is_already_exists(aws):
    cloud, stub = aws
    stub.add_response("create_resource", {"ProgressEvent": _event(TOPIC, "SUCCESS", ident=ARN)})
    _get(stub, TOPIC, ARN, {"TopicName": "t", "Tags": _kv({"buldoz:pid": "someone-else"})})
    with pytest.raises(CloudError) as exc:
        cloud.cloud("create", instance=INSTANCE, type=TOPIC, properties={"TopicName": "t", "Tags": _kv(OURS)})
    assert exc.value.error_class == "AlreadyExists"


HC = {"Type": "HTTPS", "FullyQualifiedDomainName": "example.org"}


def test_create_without_tag_on_create_writes_late_tags(aws):
    cloud, stub = aws
    assert not REGISTRY.get(CHECK).tag_on_create
    stub.add_response("create_resource", {"ProgressEvent": _event(CHECK, "SUCCESS", ident="hc-1")},
                      {"TypeName": "AWS::Route53::HealthCheck", "DesiredState": json.dumps({"HealthCheckConfig": HC}, sort_keys=True)})
    _get(stub, CHECK, "hc-1", {"HealthCheckId": "hc-1", "HealthCheckConfig": HC})
    patch = [{"op": "add", "path": "/HealthCheckTags", "value": _kv({**OURS, "team": "a"})}]
    stub.add_response("update_resource", {"ProgressEvent": _event(CHECK, "IN_PROGRESS", op="UPDATE", rt="rt-2")},
                      {"TypeName": "AWS::Route53::HealthCheck", "Identifier": "hc-1",
                       "PatchDocument": json.dumps(patch)})
    out = cloud.cloud("create", instance=INSTANCE, type=CHECK, properties={"HealthCheckConfig": HC},
                      late_tags={**OURS, "team": "a"})
    assert out["pending"]["identifier"] == {"HealthCheckId": "hc-1"}
    lro = cloudcontrol.decode_token(out["pending"]["token"])
    assert (lro["op"], lro["request_token"]) == ("update", "rt-2")
    _status(stub, _event(CHECK, "SUCCESS", op="UPDATE", ident="hc-1", rt="rt-2"))
    _get(stub, CHECK, "hc-1", {"HealthCheckId": "hc-1", "HealthCheckConfig": HC,
                               "HealthCheckTags": _kv({**OURS, "team": "a"})})
    done = cloud.cloud("poll", token=out["pending"]["token"])["done"]
    assert done["properties"]["HealthCheckTags"] == _kv({**OURS, "team": "a"})


def test_late_tags_poll_is_idempotent(aws):
    """A create token polled again (recover) finds the tags there: done, no
    update; a tag update still running: pending on the create token again."""
    cloud, stub = aws
    token = cloudcontrol.encode_token(INSTANCE, "create", CHECK, "rt-1", late_tags=OURS)
    _status(stub, _event(CHECK, "SUCCESS", ident="hc-1"))
    _get(stub, CHECK, "hc-1", {"HealthCheckId": "hc-1", "HealthCheckTags": _kv(OURS)})
    assert cloud.cloud("poll", token=token)["done"]["identifier"] == {"HealthCheckId": "hc-1"}

    _status(stub, _event(CHECK, "SUCCESS", ident="hc-1"))
    _get(stub, CHECK, "hc-1", {"HealthCheckId": "hc-1"})
    stub.add_client_error("update_resource", service_error_code="ConcurrentOperationException", http_status_code=400)
    again = cloud.cloud("poll", token=token)["pending"]
    assert again["identifier"] == {"HealthCheckId": "hc-1"}
    assert cloudcontrol.decode_token(again["token"]) == cloudcontrol.decode_token(token)


# --------------------------------------------------------------------------- update


def test_json_patch_top_level_ops_arrays_tags_and_escaping():
    spec = REGISTRY.get(TOPIC)
    current = {"TopicArn": ARN, "DisplayName": "old", "KmsMasterKeyId": "k",
               "Subscription": [{"Endpoint": "a", "Protocol": "sqs"}],
               "Tags": _kv({"b": "2", "a": "1"})}
    changes = {"DisplayName": "new", "KmsMasterKeyId": None, "SignatureVersion": "2", "TracingConfig": None,
               "Subscription": [{"Endpoint": "a", "Protocol": "sqs"}, {"Endpoint": "b", "Protocol": "sqs"}],
               "Tags": [{"Key": "a", "Value": "1"}, {"Key": "b", "Value": "2"}], "a/b~c": 1}
    assert generic.json_patch(spec, current, changes) == [
        {"op": "replace", "path": "/DisplayName", "value": "new"},
        {"op": "remove", "path": "/KmsMasterKeyId"},
        {"op": "add", "path": "/SignatureVersion", "value": "2"},
        {"op": "replace", "path": "/Subscription", "value": changes["Subscription"]},  # arrays whole
        {"op": "add", "path": "/a~1b~0c", "value": 1},
    ]  # same tags in another order: no op; TracingConfig absent and None: no op
    changed = generic.json_patch(spec, current, {"Tags": _kv({"a": "1", "b": "3"})})
    assert changed == [{"op": "replace", "path": "/Tags", "value": _kv({"a": "1", "b": "3"})}]
    param = REGISTRY.get(PARAM)
    assert generic.json_patch(param, {"Tags": {"a": "1"}}, {"Tags": {"a": "1"}}) == []
    assert generic.json_patch(param, {}, {"Tags": {"a": "1"}}) == [{"op": "add", "path": "/Tags",
                                                                     "value": {"a": "1"}}]


def test_update_sends_the_patch_and_reads_back(aws):
    cloud, stub = aws
    current = {"TopicArn": ARN, "TopicName": "t", "DisplayName": "old", "Tags": _kv({**OURS, "x": "1"})}
    _get(stub, TOPIC, ARN, current)
    patch = [{"op": "replace", "path": "/DisplayName", "value": "new"},
             {"op": "replace", "path": "/Tags", "value": _kv({**OURS, "x": "1", "team": "a"})}]
    stub.add_response("update_resource", {"ProgressEvent": _event(TOPIC, "SUCCESS", op="UPDATE", ident=ARN)},
                      {"TypeName": "AWS::SNS::Topic", "Identifier": ARN, "PatchDocument": json.dumps(patch)})
    _get(stub, TOPIC, ARN, {**current, "DisplayName": "new", "Tags": _kv({**OURS, "x": "1", "team": "a"})})
    out = cloud.cloud("update", instance=INSTANCE, type=TOPIC, identifier={"TopicArn": ARN},
                      properties={"TopicName": "t", "DisplayName": "new",
                                  "Tags": _kv({**OURS, "x": "1", "team": "a"})})
    assert out["done"]["properties"]["DisplayName"] == "new"


def test_update_without_changes_sends_nothing_and_create_only_is_refused(aws):
    cloud, stub = aws
    current = {"TopicArn": ARN, "TopicName": "t", "Tags": _kv(OURS)}
    _get(stub, TOPIC, ARN, current)
    out = cloud.cloud("update", instance=INSTANCE, type=TOPIC, identifier={"TopicArn": ARN},
                      properties={"TopicName": "t", "Tags": list(reversed(_kv(OURS)))})
    assert out["done"]["properties"] == current
    _get(stub, TOPIC, ARN, current)
    with pytest.raises(CloudError) as exc:
        cloud.cloud("update", instance=INSTANCE, type=TOPIC, identifier={"TopicArn": ARN},
                    properties={"TopicName": "renamed"})
    assert exc.value.code == "CreateOnly"


def test_update_async_then_poll(aws):
    cloud, stub = aws
    _get(stub, TOPIC, ARN, {"TopicArn": ARN, "DisplayName": "old"})
    stub.add_response("update_resource", {"ProgressEvent": _event(TOPIC, "IN_PROGRESS", op="UPDATE", rt="rt-u")})
    pending = cloud.cloud("update", instance=INSTANCE, type=TOPIC, identifier={"TopicArn": ARN},
                          properties={"DisplayName": "new"})["pending"]
    assert pending["identifier"] == {"TopicArn": ARN}
    assert cloudcontrol.decode_token(pending["token"])["identifier"] == {"TopicArn": ARN}
    _status(stub, _event(TOPIC, "FAILED", op="UPDATE", rt="rt-u", ErrorCode="NotUpdatable",
                         StatusMessage="nope"))
    with pytest.raises(CloudError) as exc:
        cloud.cloud("poll", token=pending["token"])
    assert (exc.value.error_class, exc.value.code) == ("Invalid", "NotUpdatable")


def test_tag_and_untag_patch_the_tag_property(aws):
    cloud, stub = aws
    _get(stub, PARAM, "/app/x", {"Name": "/app/x", "Tags": {"keep": "1", "drop": "2"}})
    _get(stub, PARAM, "/app/x", {"Name": "/app/x", "Tags": {"keep": "1", "drop": "2"}})
    patch = [{"op": "replace", "path": "/Tags", "value": {"keep": "1"}}]
    stub.add_response("update_resource", {"ProgressEvent": _event(PARAM, "IN_PROGRESS", op="UPDATE")},
                      {"TypeName": "AWS::SSM::Parameter", "Identifier": "/app/x", "PatchDocument": json.dumps(patch)})
    out = cloud.cloud("untag", instance=INSTANCE, type=PARAM, identifier={"Name": "/app/x"}, keys=["drop"])
    assert "pending" in out


# --------------------------------------------------------------------------- delete / errors


def test_delete_compound_identifier_async(aws):
    cloud, stub = aws
    ident = {"LogGroupName": "g", "LogStreamName": "s"}
    stub.add_response("delete_resource", {"ProgressEvent": _event(STREAM, "IN_PROGRESS", op="DELETE")},
                      {"TypeName": "AWS::Logs::LogStream", "Identifier": "g|s"})
    pending = cloud.cloud("delete", instance=INSTANCE, type=STREAM, identifier=ident)["pending"]
    assert pending["identifier"] == ident
    _status(stub, _event(STREAM, "SUCCESS", op="DELETE", ident="g|s"))
    done = cloud.cloud("poll", token=pending["token"])["done"]
    assert done == {"pid": "aws/aws/123456789012/eu-west-1/AWS::Logs::LogStream/g|s", "deleted": True}


@pytest.mark.parametrize(("code", "cls"), [("AlreadyExists", "AlreadyExists"), ("Throttling", "Throttled"),
                                           ("ServiceLimitExceeded", "QuotaExceeded"), (None, "Fatal")])
def test_failed_operation_error_classes(aws, code, cls):
    cloud, stub = aws
    extra = {"ErrorCode": code} if code else {}
    stub.add_response("create_resource", {"ProgressEvent": _event(TOPIC, "FAILED", **extra)})
    with pytest.raises(CloudError) as exc:
        cloud.cloud("create", instance=INSTANCE, type=TOPIC, properties={"TopicName": "t"})
    assert exc.value.error_class == cls


@pytest.mark.parametrize(("code", "status", "cls"), [
    ("ThrottlingException", 400, "Throttled"), ("ResourceNotFoundException", 404, "NotFound"),
    ("ConcurrentOperationException", 400, "OperationInProgress"), ("NotUpdatableException", 400, "Invalid"),
    ("HandlerFailureException", 400, "Fatal"), ("ServiceInternalErrorException", 502, "Transient"),
    ("UnsupportedActionException", 400, "Invalid"),
])
def test_api_errors_map_to_classes(aws, code, status, cls):
    cloud, stub = aws
    stub.add_client_error("get_resource", service_error_code=code, http_status_code=status)
    with pytest.raises(CloudError) as exc:
        cloud.cloud("read", instance=INSTANCE, type=TOPIC, identifier={"TopicArn": ARN})
    assert (exc.value.error_class, exc.value.code) == (cls, code)


def test_poll_of_an_unknown_request_is_not_found(aws):
    cloud, stub = aws
    stub.add_client_error("get_resource_request_status", service_error_code="RequestTokenNotFoundException",
                          http_status_code=400)
    with pytest.raises(CloudError) as exc:
        cloud.cloud("poll", token=cloudcontrol.encode_token(INSTANCE, "create", TOPIC, "rt-gone"))
    assert exc.value.error_class == "NotFound"


# --------------------------------------------------------------------------- list


def _list(stub: Stubber, type_name: str, items: list[tuple[str, dict[str, Any]]], next_token: str | None = None,
          token: str | None = None) -> None:
    response: dict[str, Any] = {"TypeName": _local(type_name), "ResourceDescriptions": [
        {"Identifier": i, "Properties": json.dumps(p)} for i, p in items]}
    if next_token:
        response["NextToken"] = next_token
    expected = {"TypeName": _local(type_name), **({"NextToken": token} if token else {})}
    stub.add_response("list_resources", response, expected)


def test_by_owner_lists_every_page_and_reads_identifier_only_items(aws, monkeypatch):
    """Listed models are not trusted (no ``list_complete``): an item listed
    with its tags is pre-filtered, every kept item is read back."""
    monkeypatch.setattr(generic, "READ_CONCURRENCY", 1)  # Stubber answers in order
    cloud, stub = aws
    arn = [f"{ARN}-{i}" for i in range(4)]
    _list(stub, TOPIC, [(arn[0], {"TopicArn": arn[0]}),  # identifiers only
                        (arn[1], {"TopicArn": arn[1], "Tags": _kv({"buldoz:pid": "other"})})], next_token="n1")
    _list(stub, TOPIC, [(arn[2], {"TopicArn": arn[2]}),
                        (arn[3], {"TopicArn": arn[3], "Tags": _kv(OURS)})], token="n1")
    _get(stub, TOPIC, arn[0], {"TopicArn": arn[0], "TopicName": "a", "Tags": _kv(OURS)})
    _get(stub, TOPIC, arn[2], {"TopicArn": arn[2], "TopicName": "c", "Tags": _kv({"buldoz:pid": "other"})})
    _get(stub, TOPIC, arn[3], {"TopicArn": arn[3], "TopicName": "d", "Tags": _kv(OURS)})
    out = cloud.cloud("list", instance=INSTANCE, type=TOPIC, selector={"by_owner": {"tags": OURS}})
    assert [v["identifier"]["TopicArn"] for v in out["items"]] == [arn[0], arn[3]]
    assert out["items"][1]["properties"]["TopicName"] == "d"  # the read, not the listed model


def test_by_ids_drops_objects_gone_and_reports_absent(aws, monkeypatch):
    monkeypatch.setattr(generic, "READ_CONCURRENCY", 1)
    cloud, stub = aws
    ident = {"LogGroupName": "g", "LogStreamName": "s"}
    _get(stub, STREAM, "g|s", {"LogGroupName": "g", "LogStreamName": "s"})
    stub.add_client_error("get_resource", service_error_code="ResourceNotFoundException", http_status_code=404)
    out = cloud.cloud("list", instance=INSTANCE, type=STREAM,
                      selector={"by_ids": [ident, {"LogGroupName": "g", "LogStreamName": "gone"}]})
    assert [v["identifier"] for v in out["items"]] == [ident]
    assert out["absent"] == [{"LogGroupName": "g", "LogStreamName": "gone"}]


def test_list_complete_trusts_listed_models(aws):
    cloud, stub = aws
    spec = REGISTRY.get(TOPIC)
    spec = dataclasses.replace(spec, entry={**spec.entry, "observe": {**spec.observe, "list_complete": True}})
    driver = generic.CloudControlDriver(spec)
    _list(stub, TOPIC, [(ARN, {"TopicArn": ARN, "TopicName": "t", "Tags": _kv(OURS)})])
    ctx = Ctx(cloud.clients(INSTANCE), INSTANCE, spec)
    found = list(driver.list_tagged(ctx, OURS))
    assert [f.properties["TopicName"] for f in found] == ["t"]


def test_list_without_bulk_is_refused():
    spec = REGISTRY.get(STREAM)
    with pytest.raises(CloudError) as exc:
        list(generic.CloudControlDriver(spec).list_all(Ctx(None, INSTANCE, spec)))
    assert exc.value.code == "NoListApi"


def test_fallback_reads_are_bounded_and_ordered():
    """``GetResource`` fallback: at most READ_CONCURRENCY in flight, results in list order."""
    spec = REGISTRY.get(TOPIC)
    lock = threading.Lock()
    state = {"now": 0, "max": 0}

    class Client:
        def get_resource(self, TypeName: str, Identifier: str) -> dict[str, Any]:  # noqa: N803
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            time.sleep(0.01)
            with lock:
                state["now"] -= 1
            return {"ResourceDescription": {"Identifier": Identifier, "Properties": json.dumps({"TopicName": "x"})}}

    class Clients:
        def get(self, service: str) -> Client:
            return Client()

    ids = [{"TopicArn": f"{ARN}-{i}"} for i in range(40)]
    found, absent = generic.CloudControlDriver(spec).read_many(Ctx(Clients(), INSTANCE, spec), ids)
    assert [f.identifier for f in found] == ids and absent == []
    assert 1 < state["max"] <= generic.READ_CONCURRENCY


# --------------------------------------------------------------------------- extension routing


class _Recorder:
    def __init__(self, answers: dict[str, Any]):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._answers = answers

    def cloud(self, op: str, /, **params: Any) -> Any:
        self.calls.append((op, {k: v for k, v in params.items() if v is not None}))
        return self._answers[op]


def _extension() -> Extension:
    index = json.loads((BUNDLE / "index.json").read_text("utf-8"))
    return Extension(REGISTRY, index, AwsCloud(REGISTRY))


def _backend(**extra: Any) -> pb.BackendConfig:
    return pb.BackendConfig(backend_id="aws.ireland", config=jv({**INSTANCE, **extra}))


def test_extension_instance_carries_api_and_describe_lists_every_type():
    ext = _extension()
    assert ext._instance(_backend(api={"*": "cloudcontrol"}))["api"] == {"*": "cloudcontrol"}  # noqa: SLF001
    assert "api" not in ext._instance(_backend())  # noqa: SLF001
    described = ext.Describe(pb.DescribeRequest(), None)
    assert len(described.types) == len(REGISTRY.types)
    families = described.concurrency.op_family
    assert families[TOPIC].by_op["create"] == "cloudcontrol:mutate"
    assert families["aws:AWS::SQS::Queue"].by_op["create"] == "sqs:mutate"


def test_extension_create_without_tag_on_create_hands_late_tags():
    ext = _extension()
    pending = {"pending": {"token": "cc1:x", "identifier": None}}
    cloud = _Recorder({"create": pending})
    request = pb.ApplyRequest(op=pb.ApplyRequest.CREATE, type=CHECK, backend=_backend(),
                              desired=jv({"HealthCheckConfig": HC, "HealthCheckTags": _kv({"team": "a"})}),
                              ownership_tags=OURS, client_token="ct")
    result = ext._apply(REGISTRY.get(CHECK), INSTANCE, request, cloud)  # noqa: SLF001
    assert result.pending.lro_token == "cc1:x"
    assert cloud.calls == [("create", {"instance": INSTANCE, "type": CHECK, "properties": {"HealthCheckConfig": HC},
                                       "client_token": "ct", "late_tags": {"team": "a", **OURS}})]


def test_extension_update_patches_tags_inline():
    """``tag_api: separate`` in the entry, but a Cloud Control type's tags go
    in the same UpdateResource: no tag/untag calls."""
    ext = _extension()
    assert REGISTRY.get(TOPIC).tag_api == "separate"
    view = {"pid": "p", "type": TOPIC, "identifier": {"TopicArn": ARN}, "etag": "", "created_at": None,
            "status": "ready", "properties": {"TopicArn": ARN, "Tags": _kv({"foreign": "1", "gone": "x"})}}
    cloud = _Recorder({"read": view, "update": {"done": view}})
    request = pb.ApplyRequest(op=pb.ApplyRequest.UPDATE, type=TOPIC, backend=_backend(),
                              identifier=jv({"TopicArn": ARN}), desired=jv({"DisplayName": "d"}),
                              prior=pb.Prior(applied=jv({"Tags": _kv({"gone": "x"})})), ownership_tags=OURS)
    ext._apply(REGISTRY.get(TOPIC), INSTANCE, request, cloud)  # noqa: SLF001
    assert [op for op, _ in cloud.calls] == ["read", "update"]
    assert cloud.calls[1][1]["properties"] == {"DisplayName": "d", "Tags": _kv({"foreign": "1", **OURS})}
