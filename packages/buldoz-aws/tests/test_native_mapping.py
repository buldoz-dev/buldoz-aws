"""The native mapping interpreter (docs/plan/m2-native-mapping.md), without an
endpoint: every mapping file validated against the format's JSON Schema, the
registry and the botocore models; each construct exercised call by call with
botocore's Stubber (exact parameters, in order)."""

from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path

import botocore.session
import jsonschema
import pytest
import yaml
from botocore.stub import Stubber
from jmespath.exceptions import JMESPathTypeError

from buldoz_aws.cloud import _Guarded
from buldoz_aws.native import MAPPINGS, MappingError, check, load_all, schema
from buldoz_aws.native import driver as native_driver
from buldoz_aws.native.driver import MappedDriver
from buldoz_aws.native.hooks import HOOKS
from buldoz_aws.provider import BUNDLE
from buldoz_aws.types import DRIVERS, HAND_WRITTEN, MAPPED
from buldoz_aws.types.base import Ctx, Found
from buldoz_provider.errors import CloudError
from buldoz_provider.registry import Registry

INSTANCE = {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}
REGISTRY = Registry(BUNDLE)
FILES = sorted(MAPPINGS.rglob("*.yaml"))
MARKERS = {"buldoz:managed-by": "store", "buldoz:stack": "app", "buldoz:address": "jobs"}


class Clients:
    """``cloud.Clients`` stand-in: one stubbed botocore client per service, guarded like the real ones."""

    def __init__(self) -> None:
        self._session = botocore.session.Session()
        self._raw: dict[str, object] = {}
        self.stubs: dict[str, Stubber] = {}

    def get(self, service: str):
        if service not in self._raw:
            client = self._session.create_client(service, region_name="eu-west-3", aws_access_key_id="k",
                                                 aws_secret_access_key="s")
            self._raw[service] = client
            self.stubs[service] = Stubber(client)
            self.stubs[service].activate()
        return _Guarded(self._raw[service])

    def stub(self, service: str) -> Stubber:
        self.get(service)
        return self.stubs[service]

    def done(self) -> None:
        for stub in self.stubs.values():
            stub.assert_no_pending_responses()


@pytest.fixture
def aws(monkeypatch):
    # the Stubber answers in order: listed objects are read one at a time here
    # (test_listing_reads_concurrently covers READ_CONCURRENCY)
    monkeypatch.setattr(native_driver, "READ_CONCURRENCY", 1)
    clients = Clients()
    yield clients
    clients.done()


def ctx_for(clients: Clients, type_name: str) -> tuple[Ctx, MappedDriver]:
    driver = MAPPED[type_name]
    assert isinstance(driver, MappedDriver)
    return Ctx(clients, INSTANCE, REGISTRY.get(type_name)), driver


# --------------------------------------------------------------------------- the files


def test_schema_is_a_valid_json_schema():
    jsonschema.Draft202012Validator.check_schema(schema())


@pytest.mark.parametrize("path", FILES, ids=[p.relative_to(MAPPINGS).as_posix() for p in FILES])
def test_mapping_file_is_valid(path: Path):
    doc = yaml.safe_load(path.read_text("utf-8"))
    jsonschema.validate(doc, schema())
    check(doc, path.name)
    assert path.relative_to(MAPPINGS).as_posix() == doc["type"].split(":", 1)[1].replace("::", "/") + ".yaml"


def _todos(node, at: str = "") -> list[str]:
    if isinstance(node, dict):
        return [t for k, v in node.items() for t in _todos(v, f"{at}.{k}" if at else str(k))]
    if isinstance(node, list):
        return [t for i, v in enumerate(node) for t in _todos(v, f"{at}[{i}]")]
    return [at] if isinstance(node, str) and node.startswith("TODO") else []


@pytest.mark.parametrize("path", FILES, ids=[p.relative_to(MAPPINGS).as_posix() for p in FILES])
def test_no_draft_left(path: Path):
    """A mapping drafted by scripts/draft_type.py is merged only once every x-draft note and
    TODO placeholder is resolved (docs/plan/aws-coverage.md § Draft generator)."""
    doc = yaml.safe_load(path.read_text("utf-8"))
    assert "x-draft" not in doc, [n.get("at") for n in doc["x-draft"]]
    assert not _todos(doc), _todos(doc)


def _props_named(doc) -> set[str]:
    named = set(doc.get("codecs") or {}) | set(doc["read"].get("properties") or {})
    named |= set((doc["read"].get("unpack") or {}).get("props") or [])
    for entry in doc.get("update") or []:
        named |= set(entry["covers"])
    for rule in (doc["create"].get("omit") or []):
        named |= set(rule["props"])
    return named


@pytest.mark.parametrize("path", FILES, ids=[p.relative_to(MAPPINGS).as_posix() for p in FILES])
def test_mapping_agrees_with_registry_and_botocore(path: Path):
    """Property names are the registry entry's; every property the planner may
    update has an update entry (composites: every step but ``create``); every
    readable (not derived) property is read back; every operation exists in the botocore model."""
    doc = yaml.safe_load(path.read_text("utf-8"))
    spec = REGISTRY.get(doc["type"])
    unknown = _props_named(doc) - spec.properties
    assert not unknown, f"not in the registry entry: {sorted(unknown)}"
    covered = {p for entry in doc.get("update") or [] for p in entry["covers"]}
    if spec.steps:
        stepped = {p[0] for s in spec.steps if s["name"] != "create" for p in s.get("covers") or []}
        assert stepped - {spec.tag_property} <= covered, sorted(stepped - covered)
    else:
        updatable = spec.properties - spec.read_only - spec.create_only - {spec.tag_property}
        assert updatable <= covered, f"no update entry for {sorted(updatable - covered)}"
    # derived: the engine computes them; generated secrets: only the create answers them (create.generated)
    readable = spec.properties - spec.write_only - set(spec.derive) - spec.generated_secrets
    read = set(doc["read"].get("properties") or {}) | set((doc["read"].get("unpack") or {}).get("props") or [])
    assert readable <= read, f"never read back: {sorted(readable - read)}"
    model = botocore.session.Session().get_service_model(doc["service"])
    from buldoz_aws.native import _walk_calls

    ops = {c["op"] for c in _walk_calls(doc) if "op" in c}
    assert ops <= set(model.operation_names), sorted(ops - set(model.operation_names))
    if doc.get("settle"):  # past observe.lag one read is enough: without it, the first read answers
        assert (spec.entry.get("observe") or {}).get("lag"), "settle without the registry's observe.lag"


def test_every_registry_type_is_served_once():
    assert not set(HAND_WRITTEN) & set(MAPPED)
    assert {"aws:AWS::SQS::Queue", "aws:AWS::S3::Bucket", "aws:AWS::IAM::ManagedPolicy",
            "aws:AWS::Logs::LogGroup", "aws:AWS::SecretsManager::Secret"} <= set(MAPPED)
    assert set(DRIVERS) == set(HAND_WRITTEN) | set(MAPPED)


def test_bad_mappings_are_refused(tmp_path):
    good = yaml.safe_load((MAPPINGS / "AWS/SQS/Queue.yaml").read_text())
    with pytest.raises(MappingError, match="format"):
        check({**good, "format": 2})
    with pytest.raises(MappingError, match="unknown hook"):
        check({**good, "delete": {"hook": "nope"}})
    with pytest.raises(MappingError, match="bad expression"):
        check({**good, "delete": {"op": "DeleteQueue", "params": {"QueueUrl": "$id.["}}})
    with pytest.raises(MappingError, match="update"):
        check({**good, "update": [{"covers": ["X"], "add": {"op": "A"}}]})  # add without remove
    (tmp_path / "a.yaml").write_text(yaml.safe_dump(good))
    (tmp_path / "b.yaml").write_text(yaml.safe_dump(good))
    with pytest.raises(MappingError, match="already mapped"):
        load_all(tmp_path)


# --------------------------------------------------------------------------- SQS: codecs, $pack, omit, returns_existing

QUEUE = "https://sqs.eu-west-3.amazonaws.com/123456789012/jobs"


def test_create_packs_wire_attributes_and_omits_fifo_flags(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::SQS::Queue")
    sqs = aws.stub("sqs")
    sqs.add_response("create_queue", {"QueueUrl": QUEUE}, {
        "QueueName": "jobs", "Attributes": {"VisibilityTimeout": "30", "RedrivePolicy": '{"a":1,"b":2}'},
        "tags": MARKERS})
    sqs.add_response("list_queue_tags", {"Tags": MARKERS}, {"QueueUrl": QUEUE})  # ours: not foreign
    props = {"QueueName": "jobs", "VisibilityTimeout": 30, "FifoQueue": False, "ContentBasedDeduplication": True,
             "RedrivePolicy": {"b": 2, "a": 1}}
    assert driver.create(ctx, props, dict(MARKERS), None) == {"QueueUrl": QUEUE}


def test_create_landing_on_a_foreign_queue_is_already_exists(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::SQS::Queue")
    sqs = aws.stub("sqs")
    sqs.add_response("create_queue", {"QueueUrl": QUEUE}, {"QueueName": "jobs", "Attributes": {}, "tags": MARKERS})
    sqs.add_response("list_queue_tags", {"Tags": {**MARKERS, "buldoz:address": "other"}}, {"QueueUrl": QUEUE})
    with pytest.raises(CloudError) as raised:
        driver.create(ctx, {"QueueName": "jobs"}, dict(MARKERS), None)
    assert (raised.value.error_class, raised.value.code) == ("AlreadyExists", "QueueAlreadyExists")


def test_read_decodes_wire_values(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::SQS::Queue")
    sqs = aws.stub("sqs")
    sqs.add_response("get_queue_attributes", {"Attributes": {
        "VisibilityTimeout": "45", "QueueArn": "arn:aws:sqs:eu-west-3:123456789012:jobs",
        "RedrivePolicy": '{"maxReceiveCount":3}', "CreatedTimestamp": "1700000000"}},
        {"QueueUrl": QUEUE, "AttributeNames": ["All"]})
    sqs.add_response("list_queue_tags", {"Tags": {"b": "2", "a": "1"}}, {"QueueUrl": QUEUE})
    found = driver.read(ctx, {"QueueUrl": QUEUE})
    assert found.identifier == {"QueueUrl": QUEUE}
    assert found.properties == {
        "VisibilityTimeout": 45, "RedrivePolicy": {"maxReceiveCount": 3}, "FifoQueue": False,
        "ContentBasedDeduplication": False, "QueueName": "jobs", "QueueUrl": QUEUE,
        "Arn": "arn:aws:sqs:eu-west-3:123456789012:jobs", "Tags": [{"Key": "a", "Value": "1"}, {"Key": "b", "Value": "2"}]}
    assert found.created_at == 1700000000.0


def test_update_sends_changed_attributes_defaults_and_cleared(aws):
    """A removed property goes back to its registry default (VisibilityTimeout 30);
    without one it is cleared with the entry's ``cleared`` wire value."""
    ctx, driver = ctx_for(aws, "aws:AWS::SQS::Queue")
    aws.stub("sqs").add_response("set_queue_attributes", {}, {"QueueUrl": QUEUE, "Attributes": {
        "DelaySeconds": "5", "VisibilityTimeout": "30", "KmsMasterKeyId": ""}})
    driver.update(ctx, {"QueueUrl": QUEUE}, {"DelaySeconds": 5, "VisibilityTimeout": None, "KmsMasterKeyId": None},
                  Found({"QueueUrl": QUEUE}, {"VisibilityTimeout": 60, "KmsMasterKeyId": "k"}))


def test_update_of_an_uncovered_property_is_refused(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::SQS::Queue")
    with pytest.raises(CloudError) as raised:
        driver.update(ctx, {"QueueUrl": QUEUE}, {"QueueName": "x"}, Found({}, {}))
    assert raised.value.code == "NotUpdatable"


def test_list_reads_each_listed_identifier_and_skips_vanished(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::SQS::Queue")
    sqs = aws.stub("sqs")
    gone = QUEUE + "-gone"
    sqs.add_response("list_queues", {"QueueUrls": [gone, QUEUE]}, {"MaxResults": 1000})
    sqs.add_client_error("get_queue_attributes", "AWS.SimpleQueueService.NonExistentQueue", http_status_code=400)
    sqs.add_response("get_queue_attributes", {"Attributes": {}}, {"QueueUrl": QUEUE, "AttributeNames": ["All"]})
    sqs.add_response("list_queue_tags", {}, {"QueueUrl": QUEUE})
    assert [f.identifier for f in driver.list_all(ctx)] == [{"QueueUrl": QUEUE}]


def test_natural_key_lookup_reads_by_name_without_listing(aws):
    """ListQueues lags CreateQueue (M4 nights of 12-16/17: a rebuild right after
    the create missed the queue); by_natural_key asks GetQueueUrl, then reads.
    A name no queue answers to is skipped; ListQueues is never called."""
    ctx, driver = ctx_for(aws, "aws:AWS::SQS::Queue")
    sqs = aws.stub("sqs")
    sqs.add_response("get_queue_url", {"QueueUrl": QUEUE}, {"QueueName": "jobs"})
    sqs.add_response("get_queue_attributes", {"Attributes": {}}, {"QueueUrl": QUEUE, "AttributeNames": ["All"]})
    sqs.add_response("list_queue_tags", {"Tags": MARKERS}, {"QueueUrl": QUEUE})
    sqs.add_client_error("get_queue_url", "AWS.SimpleQueueService.NonExistentQueue", http_status_code=400,
                         expected_params={"QueueName": "other"})
    [found] = driver.find_by_natural_key(ctx, [{"QueueName": "jobs"}, {"QueueName": "other"}])
    assert found.identifier == {"QueueUrl": QUEUE} and found.properties["QueueName"] == "jobs"


def test_natural_key_without_lookup_lists_and_matches(aws, monkeypatch):
    ctx, driver = ctx_for(aws, "aws:AWS::SNS::Topic")
    assert "lookup" not in driver.doc
    calls = []
    monkeypatch.setattr(driver, "list_all", lambda ctx: calls.append("list") or iter([
        Found({"TopicArn": "a"}, {"TopicName": "events"}), Found({"TopicArn": "b"}, {"TopicName": "other"})]))
    assert [f.identifier for f in driver.find_by_natural_key(ctx, [{"TopicName": "events"}])] == [{"TopicArn": "a"}]
    assert calls == ["list"]


def test_cloud_control_desired_state_applies_omit(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::SQS::Queue")
    assert driver.cc_desired(ctx, {"QueueName": "q", "FifoQueue": False, "ContentBasedDeduplication": False}, None) \
        == {"QueueName": "q"}


def test_a_native_type_forced_onto_cloud_control_writes_its_own_tag_property(aws):
    """Review 12-18, finding 18: the tags went under ``Tags`` whatever the type; a
    budget's are ``ResourceTags``, so our own create read back without markers and
    was reported AlreadyExists."""
    ctx, driver = ctx_for(aws, "aws:AWS::Budgets::Budget")
    budget = {"BudgetName": "b", "BudgetType": "COST", "TimeUnit": "MONTHLY"}
    assert driver.cc_desired(ctx, {"Budget": budget}, MARKERS) == {
        "Budget": budget, "ResourceTags": [{"Key": k, "Value": v} for k, v in sorted(MARKERS.items())]}


# --------------------------------------------------------------------------- LogGroup: match, let, after_create, unset


def test_read_matches_the_exact_name_or_is_not_found(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Logs::LogGroup")
    logs = aws.stub("logs")
    logs.add_response("describe_log_groups", {"logGroups": [{"logGroupName": "/a/bc", "arn": "x"}]},
                      {"logGroupNamePrefix": "/a/b"})
    with pytest.raises(CloudError) as raised:
        driver.read(ctx, {"LogGroupName": "/a/b"})
    assert (raised.value.error_class, raised.value.code) == ("NotFound", "ResourceNotFoundException")


def test_create_runs_after_create_entries_for_set_properties(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Logs::LogGroup")
    logs = aws.stub("logs")
    logs.add_response("create_log_group", {}, {"logGroupName": "/a/b", "tags": {"k": "v"}})
    logs.add_response("put_retention_policy", {}, {"logGroupName": "/a/b", "retentionInDays": 14})
    assert driver.create(ctx, {"LogGroupName": "/a/b", "RetentionInDays": 14}, {"k": "v"}, None) == {
        "LogGroupName": "/a/b"}


def test_removed_property_runs_the_unset_call(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Logs::LogGroup")
    aws.stub("logs").add_response("delete_retention_policy", {}, {"logGroupName": "/a/b"})
    driver.update(ctx, {"LogGroupName": "/a/b"}, {"RetentionInDays": None},
                  Found({"LogGroupName": "/a/b"}, {"RetentionInDays": 14}))


def test_tags_use_let_values(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Logs::LogGroup")
    arn = "arn:aws:logs:eu-west-3:123456789012:log-group:/a/b"
    aws.stub("logs").add_response("tag_resource", {}, {"resourceArn": arn, "tags": {"k": "v"}})
    aws.stub("logs").add_response("untag_resource", {}, {"resourceArn": arn, "tagKeys": ["k"]})
    driver.tag(ctx, {"LogGroupName": "/a/b"}, {"k": "v"})
    driver.untag(ctx, {"LogGroupName": "/a/b"}, ["k"])


def test_list_items_stand_for_the_bound_read_call(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Logs::LogGroup")
    logs = aws.stub("logs")
    group = {"logGroupName": "/a/b", "arn": "arn:aws:logs:eu-west-3:1:log-group:/a/b:*", "creationTime": 1700000000000}
    logs.add_response("describe_log_groups", {"logGroups": [group]}, {})
    logs.add_response("list_tags_for_resource", {"tags": {}}, {"resourceArn": "arn:aws:logs:eu-west-3:1:log-group:/a/b"})
    (found,) = driver.list_all(ctx)
    assert found.identifier == {"LogGroupName": "/a/b"} and found.created_at == 1700000000.0
    assert "RetentionInDays" not in found.properties


# --------------------------------------------------------------------------- ManagedPolicy: collections, retry, hooks, for_each

ARN = "arn:aws:iam::123456789012:policy/p"


def test_collection_diff_detaches_then_attaches_with_retry(aws, monkeypatch):
    sleeps = []
    monkeypatch.setattr("buldoz_aws.native.driver.time.sleep", sleeps.append)
    ctx, driver = ctx_for(aws, "aws:AWS::IAM::ManagedPolicy")
    iam = aws.stub("iam")
    iam.add_response("detach_role_policy", {}, {"RoleName": "a", "PolicyArn": ARN})
    iam.add_client_error("attach_role_policy", "NoSuchEntity", http_status_code=404)  # role not visible yet
    iam.add_response("attach_role_policy", {}, {"RoleName": "c", "PolicyArn": ARN})
    driver.update(ctx, {"PolicyArn": ARN}, {"Roles": ["b", "c"]}, Found({"PolicyArn": ARN}, {"Roles": ["a", "b"]}))
    assert sleeps == [0.5]


def test_document_change_makes_room_then_creates_a_version(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::IAM::ManagedPolicy")
    iam = aws.stub("iam")
    t = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    versions = [{"VersionId": f"v{i}", "IsDefaultVersion": i == 5, "CreateDate": t + dt.timedelta(days=i)}
                for i in range(1, 6)]
    iam.add_response("list_policy_versions", {"Versions": versions}, {"PolicyArn": ARN})
    iam.add_response("delete_policy_version", {}, {"PolicyArn": ARN, "VersionId": "v1"})
    doc = {"Version": "2012-10-17", "Statement": []}
    iam.add_response("create_policy_version", {}, {"PolicyArn": ARN, "PolicyDocument": json.dumps(doc),
                                                    "SetAsDefault": True})
    driver.update(ctx, {"PolicyArn": ARN}, {"PolicyDocument": doc}, Found({"PolicyArn": ARN}, {}))


def test_delete_detaches_and_drops_versions_first(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::IAM::ManagedPolicy")
    iam = aws.stub("iam")
    iam.add_response("list_entities_for_policy", {"PolicyRoles": [{"RoleName": "r"}]},
                     {"PolicyArn": ARN, "EntityFilter": "Role"})
    iam.add_response("detach_role_policy", {}, {"RoleName": "r", "PolicyArn": ARN})
    iam.add_response("list_entities_for_policy", {}, {"PolicyArn": ARN, "EntityFilter": "User"})
    iam.add_response("list_entities_for_policy", {}, {"PolicyArn": ARN, "EntityFilter": "Group"})
    iam.add_response("list_policy_versions", {"Versions": [{"VersionId": "v1", "IsDefaultVersion": False},
                                                           {"VersionId": "v2", "IsDefaultVersion": True}]},
                     {"PolicyArn": ARN})
    iam.add_response("delete_policy_version", {}, {"PolicyArn": ARN, "VersionId": "v1"})
    iam.add_response("delete_policy", {}, {"PolicyArn": ARN})
    driver.delete(ctx, {"PolicyArn": ARN})


# --------------------------------------------------------------------------- Secret: absent_if, cleared per property


def test_secret_scheduled_for_deletion_reads_as_not_found(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::SecretsManager::Secret")
    arn = "arn:aws:secretsmanager:eu-west-3:123456789012:secret:n-abc123"
    aws.stub("secretsmanager").add_response("describe_secret", {"ARN": arn, "Name": "n", "DeletedDate": dt.datetime(
        2026, 1, 1)}, {"SecretId": "a"})
    with pytest.raises(CloudError) as raised:
        driver.read(ctx, {"Id": "a"})
    assert (raised.value.error_class, raised.value.code) == ("NotFound", "ResourceNotFoundException")


def test_secret_delete_waits_until_the_secret_reads_as_gone(aws, no_sleep):
    """Real AWS, 12-18: DescribeSecret still answered a secret right after its forced
    DeleteSecret (no DeletedDate), so the kit's observe after the delete was not Absent.
    The delete now waits until it reads as gone (or scheduled for deletion), on 5 reads
    in a row (12-19: the read right after the wait's answered the secret again)."""
    ctx, driver = ctx_for(aws, "aws:AWS::SecretsManager::Secret")
    arn = "arn:aws:secretsmanager:eu-west-3:123456789012:secret:n-abc123"
    sm = aws.stub("secretsmanager")
    scheduled = {"ARN": arn, "Name": "n", "DeletedDate": dt.datetime(2026, 1, 1)}
    sm.add_response("delete_secret", {"ARN": arn, "Name": "n"}, {"SecretId": arn, "ForceDeleteWithoutRecovery": True})
    sm.add_response("describe_secret", {"ARN": arn, "Name": "n"}, {"SecretId": arn})  # still there
    sm.add_response("describe_secret", scheduled, {"SecretId": arn})
    sm.add_response("describe_secret", {"ARN": arn, "Name": "n"}, {"SecretId": arn})  # there again: counted anew
    for _ in range(5):
        sm.add_response("describe_secret", scheduled, {"SecretId": arn})
    driver.delete(ctx, {"Id": arn})
    sm.assert_no_pending_responses()
    assert no_sleep == [2.0, 2.0, 4.0, 2.0, 2.0, 2.0, 2.0]  # a failed poll backs off, the row's are 2 s apart
    no_sleep.clear()
    sm.add_response("delete_secret", {"ARN": arn, "Name": "n"}, {"SecretId": arn, "ForceDeleteWithoutRecovery": True})
    for _ in range(5):
        sm.add_client_error("describe_secret", "ResourceNotFoundException", http_status_code=400)
    driver.delete(ctx, {"Id": arn})  # gone at once: the row only
    sm.assert_no_pending_responses()
    assert no_sleep == [2.0] * 4


def test_schedule_create_sends_again_while_the_role_is_not_propagated(aws, no_sleep):
    """Real AWS, 12-19: a replace's CreateSchedule, 37 s after the role's CreateRole but in
    the next run (no consistency pair), was refused "must allow AWS EventBridge Scheduler to
    assume the role". Sent again, same client token, while that message comes back; any
    other ValidationException is Invalid at once, and so is the role's after ~1 min."""
    ctx, driver = ctx_for(aws, "aws:AWS::Scheduler::Schedule")
    scheduler = aws.stub("scheduler")
    props = {"Name": "s", "ScheduleExpression": "rate(1 hour)", "FlexibleTimeWindow": {"Mode": "OFF"},
             "Target": {"Arn": "arn:aws:sqs:eu-west-3:1:q", "RoleArn": "arn:aws:iam::1:role/r"}}
    sent = {"GroupName": "default", "ClientToken": "token", **props}
    role = "The execution role you provide must allow AWS EventBridge Scheduler to assume the role."
    for _ in range(2):
        scheduler.add_client_error("create_schedule", "ValidationException", http_status_code=400,
                                   service_message=role, expected_params=sent)
    scheduler.add_response("create_schedule", {"ScheduleArn": "arn:s"}, sent)
    driver.create(ctx, props, None, "token")
    scheduler.assert_no_pending_responses()
    assert no_sleep == [1.0, 2.0]

    no_sleep.clear()
    scheduler.add_client_error("create_schedule", "ValidationException", http_status_code=400,
                               service_message="Invalid Schedule Expression rate(1 hours).")
    with pytest.raises(CloudError) as raised:
        driver.create(ctx, props, None, "token")
    assert raised.value.error_class == "Invalid" and no_sleep == []

    for _ in range(10):
        scheduler.add_client_error("create_schedule", "ValidationException", http_status_code=400,
                                   service_message=role)
    with pytest.raises(CloudError) as raised:
        driver.create(ctx, props, None, "token")
    assert (raised.value.error_class, raised.value.message) == ("Invalid", role)
    assert sum(no_sleep) == 55.0  # 1, 2, 4, then 8 s each


def test_secret_update_sends_only_changed_keys_cleared_per_property(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::SecretsManager::Secret")
    aws.stub("secretsmanager").add_response("update_secret", {}, {"SecretId": "a",
                                                                  "KmsKeyId": "alias/aws/secretsmanager"})
    driver.update(ctx, {"Id": "a"}, {"KmsKeyId": None}, Found({"Id": "a"}, {"KmsKeyId": "k"}))


# --------------------------------------------------------------------------- S3: composite steps, optional, gone, batch


def test_optional_sub_resources_read_as_unset_but_a_gone_bucket_is_not_found(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    s3 = aws.stub("s3")
    b = {"Bucket": "b"}
    s3.add_response("head_bucket", {}, b)
    s3.add_client_error("get_bucket_tagging", "NoSuchTagSet", http_status_code=404)
    s3.add_client_error("get_public_access_block", "NoSuchPublicAccessBlockConfiguration", http_status_code=404)
    s3.add_response("get_bucket_encryption", {"ServerSideEncryptionConfiguration": {"Rules": [
        {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}, "BucketKeyEnabled": False}]}}, b)
    s3.add_response("get_bucket_versioning", {"Status": "Enabled"}, b)
    s3.add_client_error("get_bucket_ownership_controls", "SomeOtherNotFoundCode", http_status_code=404)
    s3.add_client_error("get_object_lock_configuration", "ObjectLockConfigurationNotFoundError", http_status_code=404)
    s3.add_client_error("get_bucket_lifecycle_configuration", "NoSuchLifecycleConfiguration", http_status_code=404)
    s3.add_client_error("get_bucket_cors", "NoSuchCORSConfiguration", http_status_code=404)
    found = driver.read(ctx, {"BucketName": "b"})
    assert found.properties == {
        "BucketName": "b", "Tags": [], "VersioningConfiguration": {"Status": "Enabled"}, "ObjectLockEnabled": False,
        "BucketEncryption": {"ServerSideEncryptionConfiguration": [
            {"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}, "BucketKeyEnabled": False}]},
        "Arn": "arn:aws:s3:::b"}
    s3.add_response("head_bucket", {}, b)
    s3.add_client_error("get_bucket_tagging", "NoSuchBucket", http_status_code=404)
    with pytest.raises(CloudError) as raised:
        driver.read(ctx, {"BucketName": "b"})
    assert raised.value.code == "NoSuchBucket"


def test_list_asks_for_the_instance_region_and_skips_other_regions(aws):
    """Real AWS answers ``BucketRegion`` (and filters) only when ListBuckets has a
    parameter; an endpoint that ignores it still has its buckets filtered by region."""
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    s3 = aws.stub("s3")
    s3.add_response("list_buckets", {"Buckets": [{"Name": "here", "BucketRegion": "eu-west-3"},
                                                 {"Name": "there", "BucketRegion": "us-east-1"}]},
                    {"BucketRegion": "eu-west-3"})
    b = {"Bucket": "here"}
    s3.add_response("head_bucket", {}, b)
    s3.add_client_error("get_bucket_tagging", "NoSuchTagSet", http_status_code=404)
    s3.add_client_error("get_public_access_block", "NoSuchPublicAccessBlockConfiguration", http_status_code=404)
    s3.add_client_error("get_bucket_encryption", "ServerSideEncryptionConfigurationNotFoundError",
                        http_status_code=404)
    s3.add_response("get_bucket_versioning", {}, b)
    s3.add_client_error("get_bucket_ownership_controls", "OwnershipControlsNotFoundError", http_status_code=404)
    s3.add_client_error("get_object_lock_configuration", "ObjectLockConfigurationNotFoundError", http_status_code=404)
    s3.add_client_error("get_bucket_lifecycle_configuration", "NoSuchLifecycleConfiguration", http_status_code=404)
    s3.add_client_error("get_bucket_cors", "NoSuchCORSConfiguration", http_status_code=404)
    assert [f.identifier for f in driver.list_all(ctx)] == [{"BucketName": "here"}]


def test_create_sends_location_and_tags_in_the_configuration(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    aws.stub("s3").add_response("create_bucket", {}, {
        "Bucket": "b", "ObjectLockEnabledForBucket": True,
        "CreateBucketConfiguration": {"LocationConstraint": "eu-west-3", "Tags": [{"Key": "k", "Value": "v"}]}})
    assert driver.create(ctx, {"BucketName": "b", "ObjectLockEnabled": True}, {"k": "v"}, None) == {"BucketName": "b"}


def test_steps_put_or_reset_only_what_the_step_covers(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    s3 = aws.stub("s3")
    s3.add_response("put_bucket_encryption", {}, {"Bucket": "b", "ServerSideEncryptionConfiguration": {"Rules": [
        {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "aws:kms", "KMSMasterKeyID": "k"}}]}})
    driver.update_step(ctx, {"BucketName": "b"}, "encryption", {"BucketEncryption": {
        "ServerSideEncryptionConfiguration": [{"ServerSideEncryptionByDefault": {
            "SSEAlgorithm": "aws:kms", "KMSMasterKeyID": "k"}}]}}, Found({}, {}))
    s3.add_response("delete_public_access_block", {}, {"Bucket": "b"})
    driver.update_step(ctx, {"BucketName": "b"}, "public_access_block", {"PublicAccessBlockConfiguration": None},
                       Found({}, {"PublicAccessBlockConfiguration": {"BlockPublicAcls": True}}))
    # nothing to reset: no call
    driver.update_step(ctx, {"BucketName": "b"}, "ownership_controls", {}, Found({}, {}))
    # versioning can only be suspended, and only once enabled
    driver.update_step(ctx, {"BucketName": "b"}, "versioning", {}, Found({}, {
        "VersioningConfiguration": {"Status": "Suspended"}}))
    s3.add_response("put_bucket_versioning", {}, {"Bucket": "b", "VersioningConfiguration": {"Status": "Suspended"}})
    driver.update_step(ctx, {"BucketName": "b"}, "versioning", {}, Found({}, {
        "VersioningConfiguration": {"Status": "Enabled"}}))
    # lifecycle rules: one Filter per rule (empty without a prefix), Expiration only with days
    s3.add_response("put_bucket_lifecycle_configuration", {}, {"Bucket": "b", "LifecycleConfiguration": {"Rules": [
        {"ID": "all", "Status": "Enabled", "Filter": {}, "Expiration": {"Days": 3}},
        {"ID": "mpu", "Status": "Disabled", "Filter": {"Prefix": "up/"},
         "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}}]}})
    driver.update_step(ctx, {"BucketName": "b"}, "lifecycle", {"LifecycleConfiguration": {"Rules": [
        {"Id": "all", "Status": "Enabled", "ExpirationInDays": 3},
        {"Id": "mpu", "Status": "Disabled", "Prefix": "up/", "AbortIncompleteMultipartUpload": {
            "DaysAfterInitiation": 1}}]}}, Found({}, {}))
    s3.add_response("delete_bucket_cors", {}, {"Bucket": "b"})
    driver.update_step(ctx, {"BucketName": "b"}, "cors", {}, Found({}, {"CorsConfiguration": {"CorsRules": [
        {"AllowedMethods": ["GET"], "AllowedOrigins": ["*"]}]}}))
    driver.update_step(ctx, {"BucketName": "b"}, "create", {"BucketName": "b"}, Found({}, {}))
    with pytest.raises(CloudError, match="no step"):
        driver.update_step(ctx, {"BucketName": "b"}, "website", {}, Found({}, {}))


RULES = {"Rules": [{"ID": "logs", "Status": "Enabled", "Filter": {"Prefix": "logs/"}, "Expiration": {"Days": 30}}]}


def _bucket_read(s3, lifecycle: dict | None) -> None:
    """One read of bucket ``b``: its lifecycle rules ``lifecycle`` (None: NoSuchLifecycleConfiguration)."""
    b = {"Bucket": "b"}
    s3.add_response("head_bucket", {"BucketRegion": "eu-west-3"}, b)
    s3.add_response("get_bucket_tagging", {"TagSet": []}, b)
    s3.add_client_error("get_public_access_block", "NoSuchPublicAccessBlockConfiguration", http_status_code=404)
    s3.add_client_error("get_bucket_encryption", "ServerSideEncryptionConfigurationNotFoundError",
                        http_status_code=404)
    s3.add_response("get_bucket_versioning", {"Status": "Enabled"}, b)
    s3.add_client_error("get_bucket_ownership_controls", "OwnershipControlsNotFoundError", http_status_code=404)
    s3.add_client_error("get_object_lock_configuration", "ObjectLockConfigurationNotFoundError", http_status_code=404)
    if lifecycle is None:
        s3.add_client_error("get_bucket_lifecycle_configuration", "NoSuchLifecycleConfiguration",
                            http_status_code=404)
    else:
        s3.add_response("get_bucket_lifecycle_configuration", lifecycle, b)
    s3.add_client_error("get_bucket_cors", "NoSuchCORSConfiguration", http_status_code=404)


def test_a_lagging_sub_resource_is_reset_whatever_the_read_before_shows(aws):
    """Runs of 12-23 (CloudTrail): the removal's lifecycle step never sent
    DeleteBucketLifecycle, the read before it answering NoSuchLifecycleConfiguration
    30 s to 2 min after the put (lifecycle reads flap for minutes); the rules stayed.
    An entry with its own ``settle`` (reads trail writes) runs its unset in a step
    even when ``current`` shows nothing; an entry without one still skips it."""
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    s3 = aws.stub("s3")
    s3.add_response("delete_bucket_lifecycle", {}, {"Bucket": "b"})
    driver.update_step(ctx, {"BucketName": "b"}, "lifecycle", {}, Found({}, {}))
    driver.update_step(ctx, {"BucketName": "b"}, "cors", {}, Found({}, {}))  # no settle: nothing to reset
    # at create (after_create) or in a patch, an entry never unsets blind
    driver._apply_entry(ctx, next(e for e in driver.entries if "LifecycleConfiguration" in e["covers"]),
                        {"BucketName": "b"}, {}, {"LifecycleConfiguration": None}, "create")


def _reset_lifecycle(aws, monkeypatch, reads_after: list[dict | None]) -> tuple[_Clock, dict]:
    """The removal's lifecycle step through the shell, its read before answering no
    rules (a stale replica), the reads after the reset answering ``reads_after``."""
    from buldoz_aws.cloud import AwsCloud

    cloud = AwsCloud(REGISTRY)
    clock = _Clock()
    monkeypatch.setattr(cloud, "clients", lambda instance, credentials=None: aws)
    monkeypatch.setattr("buldoz_aws.cloud.time", clock)
    s3 = aws.stub("s3")
    _bucket_read(s3, None)
    s3.add_response("delete_bucket_lifecycle", {}, {"Bucket": "b"})
    for lifecycle in reads_after:
        _bucket_read(s3, lifecycle)
    done = cloud.op_update(INSTANCE, "aws:AWS::S3::Bucket", {"BucketName": "b"}, {}, step="lifecycle")
    return clock, done["done"]


def test_a_lifecycle_reset_settles_on_the_rules_read_gone(aws, monkeypatch):
    """The reset's read-back settles as the put's does (the entry's settle {3, 1}):
    the old rules read in between (S3 documents a few minutes of propagation for a
    deletion too) restart the count; answered at the third read in a row without them."""
    clock, done = _reset_lifecycle(aws, monkeypatch, [None, RULES, None, None, None])
    assert "LifecycleConfiguration" not in done["properties"]
    assert clock.sleeps == [1.0] * 4


def test_a_lifecycle_reset_still_propagating_answers_the_last_read_at_the_lag(aws, monkeypatch):
    """The old rules read back until the registry's observe.lag (PT2M) plus the
    settle's 3 reads: the last read is answered (the call was made; the engine's own
    lag wait and the next plan read again)."""
    clock, done = _reset_lifecycle(aws, monkeypatch, [RULES] * 124)
    assert done["properties"]["LifecycleConfiguration"]["Rules"][0]["Id"] == "logs"
    assert clock.sleeps == [1.0] * 123  # reads at 0, 1, … 123 s


def test_empty_deletes_versions_one_batch_per_page(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    s3 = aws.stub("s3")
    s3.add_response("list_object_versions", {"Versions": [{"Key": "a", "VersionId": "1", "Size": 3}],
                                             "DeleteMarkers": [{"Key": "b", "VersionId": "2"}]}, {"Bucket": "b"})
    s3.add_response("delete_objects", {}, {"Bucket": "b", "Delete": {"Quiet": True, "Objects": [
        {"Key": "a", "VersionId": "1"}, {"Key": "b", "VersionId": "2"}]}})
    driver.delete_step(ctx, {"BucketName": "b"}, "empty")


@pytest.mark.parametrize(("code", "cls"), [("AccessDenied", "Forbidden"), ("InternalError", "Transient")])
def test_empty_fails_on_the_objects_it_could_not_delete(aws, code, cls):
    """Review 12-18, finding 7: DeleteObjects (quiet) answers 200 with the objects it
    could not delete; the step reported "emptied" and DeleteBucket then retried
    BucketNotEmpty until the deadline."""
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    s3 = aws.stub("s3")
    s3.add_response("list_object_versions", {"Versions": [{"Key": "a", "VersionId": "1", "Size": 3}]}, {"Bucket": "b"})
    s3.add_response("delete_objects", {"Errors": [{"Key": "a", "VersionId": "1", "Code": code, "Message": "locked"}]},
                    {"Bucket": "b", "Delete": {"Quiet": True, "Objects": [{"Key": "a", "VersionId": "1"}]}})
    with pytest.raises(CloudError) as raised:
        driver.delete_step(ctx, {"BucketName": "b"}, "empty")
    assert (raised.value.error_class, raised.value.code) == (cls, code)
    assert "a (1): locked" in raised.value.message


def test_whole_set_tag_api_merges_and_clears(aws, monkeypatch):
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    monkeypatch.setattr(driver, "_current_tags", lambda ctx, identifier: {"foreign": "1", "k": "old"})
    s3 = aws.stub("s3")
    s3.add_response("put_bucket_tagging", {}, {"Bucket": "b", "Tagging": {"TagSet": [
        {"Key": "foreign", "Value": "1"}, {"Key": "k", "Value": "v"}]}})
    driver.tag(ctx, {"BucketName": "b"}, {"k": "v"})
    s3.add_response("put_bucket_tagging", {}, {"Bucket": "b", "Tagging": {"TagSet": [{"Key": "k", "Value": "old"}]}})
    driver.untag(ctx, {"BucketName": "b"}, ["foreign"])
    s3.add_response("delete_bucket_tagging", {}, {"Bucket": "b"})
    driver.untag(ctx, {"BucketName": "b"}, ["foreign", "k"])


def test_the_tags_step_keeps_foreign_tags_and_never_sends_aws_ones(aws, monkeypatch):
    """Review 12-18, finding 4: the composite tags step sends the program's tags and
    the markers; through a whole-set API the current foreign tags stay, and AWS's own
    ``aws:`` tags (which S3 refuses from callers) are never sent back."""
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    s3 = aws.stub("s3")
    s3.add_response("put_bucket_tagging", {}, {"Bucket": "b", "Tagging": {"TagSet": [
        {"Key": "buldoz:stack", "Value": "app"}, {"Key": "env", "Value": "b"}, {"Key": "team", "Value": "x"}]}})
    current = Found({}, {"Tags": [{"Key": "aws:cloudformation:stack-name", "Value": "s"},
                                  {"Key": "buldoz:stack", "Value": "app"}, {"Key": "env", "Value": "a"},
                                  {"Key": "team", "Value": "x"}]})
    driver.update_step(ctx, {"BucketName": "b"}, "tags",
                       {"Tags": [{"Key": "buldoz:stack", "Value": "app"}, {"Key": "env", "Value": "b"}]}, current)
    s3.add_response("put_bucket_tagging", {}, {"Bucket": "b", "Tagging": {"TagSet": [
        {"Key": "env", "Value": "a"}, {"Key": "k", "Value": "v"}]}})
    monkeypatch.setattr(driver, "_current_tags", lambda ctx, identifier: {"aws:cloudformation:stack-name": "s",
                                                                          "env": "a"})
    driver.tag(ctx, {"BucketName": "b"}, {"k": "v"})


def _east(aws):
    return Ctx(aws, {**INSTANCE, "region": "us-east-1"}, REGISTRY.get("aws:AWS::S3::Bucket")), MAPPED["aws:AWS::S3::Bucket"]


def test_a_bucket_create_in_us_east_1_looks_first(aws):
    """Review 12-18, finding 2: us-east-1 answers 200 to CreateBucket on a bucket the
    account owns and replaces its tags: a bucket there without our markers is refused
    before the create; none there, or ours (a retried create), goes on."""
    ctx, driver = _east(aws)
    s3 = aws.stub("s3")
    s3.add_response("get_bucket_tagging", {"TagSet": [{"Key": "team", "Value": "x"}]}, {"Bucket": "b"})
    with pytest.raises(CloudError) as caught:
        driver.create(ctx, {"BucketName": "b"}, MARKERS, None)
    assert caught.value.error_class == "AlreadyExists"
    for answer in ({"service_error_code": "NoSuchBucket", "http_status_code": 404},
                   {"service_error_code": "AccessDenied", "http_status_code": 403}):  # another account's: the create says
        s3.add_client_error("get_bucket_tagging", expected_params={"Bucket": "b"}, **answer)
        s3.add_response("create_bucket", {}, {"Bucket": "b", "CreateBucketConfiguration": {
            "Tags": [{"Key": k, "Value": v} for k, v in sorted(MARKERS.items())]}})
        assert driver.create(ctx, {"BucketName": "b"}, MARKERS, None) == {"BucketName": "b"}
    s3.add_response("get_bucket_tagging", {"TagSet": [{"Key": k, "Value": v} for k, v in MARKERS.items()]},
                    {"Bucket": "b"})
    s3.add_response("create_bucket", {}, {"Bucket": "b", "CreateBucketConfiguration": {
        "Tags": [{"Key": k, "Value": v} for k, v in sorted(MARKERS.items())]}})
    driver.create(ctx, {"BucketName": "b"}, MARKERS, None)
    # elsewhere CreateBucket answers BucketAlreadyOwnedByYou itself: no look first
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    s3.add_response("create_bucket", {}, {"Bucket": "b", "CreateBucketConfiguration": {
        "LocationConstraint": "eu-west-3", "Tags": [{"Key": k, "Value": v} for k, v in sorted(MARKERS.items())]}})
    driver.create(ctx, {"BucketName": "b"}, MARKERS, None)


# --------------------------------------------------------------------------- error meaning


def test_type_and_call_error_tables_override_the_provider_table(aws):
    doc = yaml.safe_load((MAPPINGS / "AWS/SQS/Queue.yaml").read_text())
    doc["errors"] = {"QueueDeletedRecently": "Transient"}
    doc["delete"] = {"op": "DeleteQueue", "params": {"QueueUrl": "$id.QueueUrl"},
                     "errors": {"AWS.SimpleQueueService.NonExistentQueue": "Fatal"}}
    check(doc)
    driver = MappedDriver(doc)
    ctx = Ctx(aws, INSTANCE, REGISTRY.get("aws:AWS::SQS::Queue"))
    sqs = aws.stub("sqs")
    sqs.add_client_error("delete_queue", "AWS.SimpleQueueService.NonExistentQueue", http_status_code=400)
    with pytest.raises(CloudError) as raised:
        driver.delete(ctx, {"QueueUrl": QUEUE})
    assert (raised.value.error_class, raised.value.code) == ("Fatal", "AWS.SimpleQueueService.NonExistentQueue")
    sqs.add_client_error("delete_queue", "QueueDeletedRecently", http_status_code=400)
    with pytest.raises(CloudError) as raised:
        driver.delete(ctx, {"QueueUrl": QUEUE})
    assert raised.value.error_class == "Transient"


@pytest.mark.parametrize(("type_name", "service", "op", "call", "code", "expected"), [
    # review 12-18, finding 6: a change or delete while the mapping is Creating / Updating
    ("aws:AWS::Lambda::EventSourceMapping", "lambda", "delete_event_source_mapping", "delete",
     "ResourceInUseException", "OperationInProgress"),
    # finding 17: a concurrent change of the schedule; on create the name is taken
    ("aws:AWS::Scheduler::Schedule", "scheduler", "delete_schedule", "delete", "ConflictException",
     "OperationInProgress"),
    ("aws:AWS::Scheduler::Schedule", "scheduler", "create_schedule", "create", "ConflictException", "AlreadyExists"),
])
def test_busy_codes_of_a_type_are_operation_in_progress(aws, no_sleep, type_name, service, op, call, code, expected):
    ctx, driver = ctx_for(aws, type_name)
    stub = aws.stub(service)
    attempts = 8 if call == "delete" and service == "lambda" else 1  # the mapping's own retry first
    for _ in range(attempts):
        stub.add_client_error(op, code, http_status_code=409)
    with pytest.raises(CloudError) as raised:
        if call == "delete":
            driver.delete(ctx, {"Id": "11111111-2222-3333-4444-555555555555"} if service == "lambda" else {"Name": "s"})
        else:
            driver.create(ctx, {"Name": "s", "ScheduleExpression": "rate(1 hour)", "FlexibleTimeWindow": {"Mode": "OFF"},
                                "Target": {"Arn": "arn:aws:lambda:eu-west-3:1:function:f", "RoleArn": "arn:r"}},
                          None, "token")
    assert raised.value.error_class == expected


# --------------------------------------------------------------------------- drafted: SNS topic, KMS key

TOPIC = "arn:aws:sns:eu-west-3:123456789012:events"


def test_a_create_identifier_without_out_is_known_at_plan():
    """Identify PLAN: SNS builds its ARN from the name; SQS needs the create response."""
    sns, sqs = MAPPED["aws:AWS::SNS::Topic"], MAPPED["aws:AWS::SQS::Queue"]
    assert sns.plan_identifier(INSTANCE, {"TopicName": "events"}) == {"TopicArn": TOPIC}
    assert sns.plan_identifier(INSTANCE, {}) is None
    assert sqs.plan_identifier(INSTANCE, {"QueueName": "jobs"}) is None


def test_topic_update_sets_one_attribute_per_call_with_cleared_values(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::SNS::Topic")
    sns = aws.stub("sns")
    for name, value in (("DisplayName", "Events"), ("ContentBasedDeduplication", "true"),
                        ("TracingConfig", "PassThrough")):
        sns.add_response("set_topic_attributes", {}, {"TopicArn": TOPIC, "AttributeName": name,
                                                      "AttributeValue": value})
    driver.update(ctx, {"TopicArn": TOPIC},
                  {"DisplayName": "Events", "ContentBasedDeduplication": True, "TracingConfig": None},
                  Found({"TopicArn": TOPIC}, {"TracingConfig": "Active"}))


KEY = "1234abcd-12ab-34cd-56ef-1234567890ab"
KEY_ARN = f"arn:aws:kms:eu-west-3:123456789012:key/{KEY}"


def _key_metadata(**extra):
    return {"KeyMetadata": {"KeyId": KEY, "Arn": KEY_ARN, "Enabled": True, "KeyState": "Enabled",
                            "KeyManager": "CUSTOMER", "KeySpec": "SYMMETRIC_DEFAULT", **extra}}


def test_key_created_disabled_turns_rotation_on_before_disabling(aws):
    """The handler's order: rotation cannot change on a disabled key."""
    ctx, driver = ctx_for(aws, "aws:AWS::KMS::Key")
    kms = aws.stub("kms")
    kms.add_response("create_key", _key_metadata(), {"Description": "d", "Tags": [
        {"TagKey": "team", "TagValue": "x"}]})
    kms.add_response("enable_key_rotation", {}, {"KeyId": KEY})
    kms.add_response("disable_key", {}, {"KeyId": KEY})
    props = {"Description": "d", "Enabled": False, "EnableKeyRotation": True}
    assert driver.create(ctx, props, {"team": "x"}, None) == {"KeyId": KEY}


def test_key_pending_deletion_reads_as_gone_and_a_second_delete_is_not_found(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::KMS::Key")
    kms = aws.stub("kms")
    kms.add_response("describe_key", _key_metadata(Enabled=False, KeyState="PendingDeletion"), {"KeyId": KEY})
    with pytest.raises(CloudError) as raised:
        driver.read(ctx, {"KeyId": KEY})
    assert raised.value.error_class == "NotFound"
    kms.add_response("describe_key", _key_metadata(Enabled=False, KeyState="PendingDeletion"), {"KeyId": KEY})
    with pytest.raises(CloudError) as raised:
        driver.delete(ctx, {"KeyId": KEY})
    assert raised.value.error_class == "NotFound"


@pytest.mark.parametrize("state", ["Creating", "Updating"])
def test_a_key_kms_will_not_schedule_yet_is_busy_not_deleted(aws, state):
    """Review 12-18, finding 19: KMSInvalidStateException on delete was NotFound
    whatever the state, so a key still Creating or Updating was reported deleted."""
    ctx, driver = ctx_for(aws, "aws:AWS::KMS::Key")
    kms = aws.stub("kms")
    kms.add_response("describe_key", _key_metadata(KeyState=state), {"KeyId": KEY})
    kms.add_client_error("schedule_key_deletion", "KMSInvalidStateException", http_status_code=400,
                         expected_params={"KeyId": KEY, "PendingWindowInDays": 7})
    with pytest.raises(CloudError) as raised:
        driver.delete(ctx, {"KeyId": KEY})
    assert raised.value.error_class == "OperationInProgress"


@pytest.mark.parametrize(("enabled", "patch", "calls"), [
    # review 12-18, finding 19: rotation on a key that stays disabled
    (False, {"EnableKeyRotation": True}, ["enable_key", "enable_key_rotation", "disable_key"]),
    (False, {"EnableKeyRotation": False}, ["enable_key", "disable_key_rotation", "disable_key"]),
    (True, {"EnableKeyRotation": True}, ["enable_key_rotation"]),
    (False, {"Enabled": True, "EnableKeyRotation": True}, ["enable_key", "enable_key_rotation"]),
    (True, {"Enabled": False, "EnableKeyRotation": True}, ["enable_key_rotation", "disable_key"]),
    (False, {"Enabled": None}, ["enable_key"]),  # back to the default: enabled
    (True, {"Enabled": False}, ["disable_key"]),
])
def test_key_rotation_and_state_changes(aws, enabled, patch, calls):
    ctx, driver = ctx_for(aws, "aws:AWS::KMS::Key")
    kms = aws.stub("kms")
    for call in calls:
        kms.add_response(call, {}, {"KeyId": KEY})
    driver.update(ctx, {"KeyId": KEY}, patch, Found({"KeyId": KEY}, {"Enabled": enabled, "EnableKeyRotation": False}))


def test_key_read_skips_rotation_for_asymmetric_keys_and_decodes_the_policy(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::KMS::Key")
    kms = aws.stub("kms")
    kms.add_response("describe_key", _key_metadata(KeySpec="RSA_2048", KeyUsage="SIGN_VERIFY",
                                                   CreationDate=dt.datetime(2026, 1, 1)), {"KeyId": KEY})
    kms.add_response("get_key_policy", {"Policy": '{"Version": "2012-10-17"}'}, {"KeyId": KEY,
                                                                                 "PolicyName": "default"})
    kms.add_response("list_resource_tags", {"Tags": [{"TagKey": "team", "TagValue": "x"}]}, {"KeyId": KEY})
    found = driver.read(ctx, {"KeyId": KEY})
    assert found.properties["KeyPolicy"] == {"Version": "2012-10-17"}
    assert found.properties["EnableKeyRotation"] is False  # not asked: asymmetric keys do not rotate
    assert found.properties["Tags"] == [{"Key": "team", "Value": "x"}]


def _key_read(kms, **metadata) -> None:
    kms.add_response("describe_key", _key_metadata(**metadata), {"KeyId": KEY})
    kms.add_response("get_key_policy", {"Policy": json.dumps(DEFAULT_KEY_POLICY)},
                     {"KeyId": KEY, "PolicyName": "default"})
    kms.add_response("get_key_rotation_status", {"KeyRotationEnabled": False}, {"KeyId": KEY})
    kms.add_response("list_resource_tags", {"Tags": []}, {"KeyId": KEY})


DEFAULT_KEY_POLICY = {"Version": "2012-10-17", "Id": "key-default", "Statement": [{
    "Sid": "Enable IAM User Permissions", "Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::123456789012:root"},
    "Action": "kms:*", "Resource": "*"}]}


def test_an_update_leaving_out_the_key_policy_never_puts_one(aws, monkeypatch):
    """12-16 night: the contract kit's update (its prior = what it observed, so
    every property not desired came as null) sent PutKeyPolicy with KMS's
    default policy, which the runner may not call. A provider-computed property
    without a default left out is the provider's value: never reset."""
    from buldoz_aws.cloud import AwsCloud

    cloud = AwsCloud(REGISTRY)
    clock = _Clock()
    monkeypatch.setattr(cloud, "clients", lambda instance, credentials=None: aws)
    monkeypatch.setattr("buldoz_aws.cloud.time", clock)
    kms = aws.stub("kms")
    _key_read(kms, Description="old")
    kms.add_response("update_key_description", {}, {"KeyId": KEY, "Description": "new"})
    for _ in range(5):  # settle {reads: 5, every: 2}
        _key_read(kms, Description="new")
    done = cloud.op_update(INSTANCE, "aws:AWS::KMS::Key", {"KeyId": KEY},
                           {"Description": "new", "KeyPolicy": None, "Enabled": None, "EnableKeyRotation": None})
    assert done["done"]["properties"]["Description"] == "new"
    assert clock.sleeps == [2.0] * 4


def test_a_key_policy_removed_still_resets_through_its_cleared_value(aws):
    """The driver's own reset path (a patch explicitly back to KMS's default
    policy) is unchanged: only an unasked null is left alone."""
    ctx, driver = ctx_for(aws, "aws:AWS::KMS::Key")
    kms = aws.stub("kms")
    kms.add_response("put_key_policy", {}, {"KeyId": KEY, "PolicyName": "default",
                                            "Policy": json.dumps(DEFAULT_KEY_POLICY, separators=(",", ":"))})
    driver.update(ctx, {"KeyId": KEY}, {"KeyPolicy": None},
                  Found({"KeyId": KEY}, {"KeyPolicy": {"Version": "2012-10-17", "Statement": []}}))


class _Clock:
    """``time`` for cloud.py: ``sleep`` moves ``monotonic`` on."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _queue_read(sqs, visibility: int) -> None:
    sqs.add_response("get_queue_attributes", {"Attributes": {"VisibilityTimeout": str(visibility)}},
                     {"QueueUrl": QUEUE, "AttributeNames": ["All"]})
    sqs.add_response("list_queue_tags", {"Tags": {}}, {"QueueUrl": QUEUE})


def _queue_update(aws, monkeypatch, reads_after: list[int], deadline: float | None = None):
    """VisibilityTimeout 30 → 60, the reads after SetQueueAttributes answering ``reads_after``."""
    from buldoz_aws.cloud import AwsCloud
    from buldoz_aws.native.driver import call_deadline

    cloud = AwsCloud(REGISTRY)
    clock = _Clock()
    monkeypatch.setattr(cloud, "clients", lambda instance, credentials=None: aws)
    monkeypatch.setattr("buldoz_aws.cloud.time", clock)
    sqs = aws.stub("sqs")
    _queue_read(sqs, 30)
    sqs.add_response("set_queue_attributes", {}, {"QueueUrl": QUEUE, "Attributes": {"VisibilityTimeout": "60"}})
    for visibility in reads_after:
        _queue_read(sqs, visibility)
    with call_deadline(deadline):
        done = cloud.op_update(INSTANCE, "aws:AWS::SQS::Queue", {"QueueUrl": QUEUE}, {"VisibilityTimeout": 60})
    return cloud, clock, done["done"]


def test_a_queue_update_answers_once_its_attributes_have_settled(aws, monkeypatch):
    """M4 run of 12-18 (c): SetQueueAttributes propagates for up to 60 s, its reads
    answering the old and the new value in turn meanwhile. The update's read-back
    saw VisibilityTimeout 60 once and answered; the next plan read 30 and planned
    the update again. The read-back now answers after 6 reads in a row, 5 s apart,
    show it (mapping ``settle``), so the next read is past the propagation."""
    cloud, clock, done = _queue_update(aws, monkeypatch, [60, 30] + [60] * 6)
    _queue_read(aws.stub("sqs"), 60)  # the next plan's read
    assert done["properties"]["VisibilityTimeout"] == 60
    assert cloud.op_read(INSTANCE, "aws:AWS::SQS::Queue", {"QueueUrl": QUEUE})["properties"]["VisibilityTimeout"] == 60
    assert clock.sleeps == [5.0] * 7


def test_a_queue_update_read_alternating_answers_the_new_value_once_the_lag_has_passed(aws, monkeypatch):
    """Never 6 in a row: past the registry's observe.lag (PT1M) one read showing
    the value is enough (every replica has it by then)."""
    _, clock, done = _queue_update(aws, monkeypatch, [60, 30] * 6 + [60])
    assert done["properties"]["VisibilityTimeout"] == 60 and clock.now == 60


def test_a_queue_update_never_read_back_answers_the_last_read_within_its_bound(aws, monkeypatch):
    """Still the old value: the last read at the latest after the lag plus the 6
    reads (90 s, within the 2-minute update timeout), or the engine's deadline."""
    _, clock, done = _queue_update(aws, monkeypatch, [30] * 19)
    assert done["properties"]["VisibilityTimeout"] == 30 and clock.now == 90
    _, clock, done = _queue_update(aws, monkeypatch, [30] * 4, deadline=20.0)
    assert done["properties"]["VisibilityTimeout"] == 30 and clock.now == 15


def test_a_budget_notification_read_without_threshold_type_is_percentage(aws):
    """12-16 night: real AWS returns no ThresholdType for PERCENTAGE (Terraform's
    provider fills it the same way), so the create-only notifications never
    matched what was sent and drift became a replace."""
    from buldoz_aws.types import DRIVERS

    driver = DRIVERS["aws:AWS::Budgets::Budget"]
    ctx = Ctx(aws, INSTANCE, REGISTRY.get("aws:AWS::Budgets::Budget"))
    budgets = aws.stub("budgets")
    account = INSTANCE["account"]
    budgets.add_response("describe_budget", {"Budget": {
        "BudgetName": "nightly", "BudgetType": "COST", "TimeUnit": "MONTHLY",
        "BudgetLimit": {"Amount": "20.0", "Unit": "USD"}}}, {"AccountId": account, "BudgetName": "nightly"})
    sent = {"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 80.0}
    absolute = {**sent, "Threshold": 100.0, "ThresholdType": "ABSOLUTE_VALUE"}
    budgets.add_response("describe_notifications_for_budget", {"Notifications": [
        {**sent, "NotificationState": "OK"}, absolute]}, {"AccountId": account, "BudgetName": "nightly"})
    for notification in ({**sent, "NotificationState": "OK"}, absolute):
        budgets.add_response("describe_subscribers_for_notification", {"Subscribers": [
            {"SubscriptionType": "EMAIL", "Address": "nightly@example.com"}]},
            {"AccountId": account, "BudgetName": "nightly", "Notification": notification})
    budgets.add_response("list_tags_for_resource", {"ResourceTags": []},
                         {"ResourceARN": f"arn:aws:budgets::{account}:budget/nightly"})
    found = driver.read(ctx, {"Id": "nightly"})
    subscribers = [{"SubscriptionType": "EMAIL", "Address": "nightly@example.com"}]
    assert found.properties["NotificationsWithSubscribers"] == [
        {"Notification": {"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 80,
                          "ThresholdType": "PERCENTAGE"}, "Subscribers": subscribers},
        {"Notification": {"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 100,
                          "ThresholdType": "ABSOLUTE_VALUE"}, "Subscribers": subscribers}]


def test_a_nested_natural_key_compares_inside_the_property():
    """by_natural_key sends the key's top-level property whole (the desired Budget);
    the mapping's natural_key compares the name only, not a drifted limit."""
    from buldoz_aws.types import DRIVERS

    driver = DRIVERS["aws:AWS::Budgets::Budget"]
    found = Found({"Id": "nightly"}, {"Budget": {"BudgetName": "nightly", "BudgetLimit": {"Amount": 500}}})
    assert driver.matches(found, {"Budget": {"BudgetName": "nightly", "BudgetLimit": {"Amount": 20}}})
    assert not driver.matches(found, {"Budget": {"BudgetName": "other"}})
    assert not driver.matches(found, {"Budget": {}})  # no name: no match


def test_number_and_truncate():
    from buldoz_aws.native.expr import search

    assert search("[number(a), number(b), number(c), number(d)]", {"a": "20.0", "b": "20.5", "c": 3, "d": None}) == [
        20, 20.5, 3, None]
    assert isinstance(search("number(a)", {"a": "20.0"}), int)
    assert search("truncate(t, `4`)", {"t": "abcdef"}) == "abcd" and search("truncate(t, `4`)", {}) is None


def test_get_ci_reads_a_member_ignoring_case():
    from buldoz_aws.native.expr import search

    cond = {"AWS:SourceAccount": "1", "aws:sourcearn": "arn"}
    assert search("get_ci(c, 'aws:SourceAccount')", {"c": cond}) == "1"
    assert search("get_ci(c, 'AWS:SourceArn')", {"c": cond}) == "arn"
    assert search("get_ci(c, 'aws:PrincipalOrgID')", {"c": cond}) is None
    assert search("get_ci(c.missing, 'aws:SourceAccount')", {"c": cond}) is None
    # an exact match wins over an earlier member that differs only by case
    assert search("get_ci(c, 'aws:x')", {"c": {"AWS:x": "upper", "aws:x": "exact"}}) == "exact"
    assert search("get_ci(c, 'É')", {"c": {"é": 1}}) is None  # ASCII case only
    with pytest.raises(JMESPathTypeError):
        search("get_ci(c, 'k')", {"c": "text"})


def test_codebuild_project_update_and_read(aws):
    """One UpdateProject with the changed properties only: back to no value is the
    registry default (TimeoutInMinutes 60), "" (Description) or the API's default
    logs configuration; environment variables read back without the default PLAINTEXT."""
    ctx, driver = ctx_for(aws, "aws:AWS::CodeBuild::Project")
    codebuild = aws.stub("codebuild")
    # UpdateProject replaces environment and logsConfig whole: what the served subset
    # does not name is sent back as the project has it (review 12-18, finding 1)
    codebuild.add_response("batch_get_projects", {"projects": [{
        "name": "nightly", "environment": {"type": "LINUX_CONTAINER", "image": "old",
                                           "computeType": "BUILD_GENERAL1_SMALL",
                                           "imagePullCredentialsType": "SERVICE_ROLE",
                                           "registryCredential": {"credential": "arn:aws:secretsmanager:x",
                                                                  "credentialProvider": "SECRETS_MANAGER"}},
        "logsConfig": {"cloudWatchLogs": {"status": "DISABLED"},
                       "s3Logs": {"status": "ENABLED", "location": "logs-bucket/nightly"}}}]},
        {"names": ["nightly"]})
    codebuild.add_response("update_project", {}, {
        "name": "nightly", "description": "", "timeoutInMinutes": 60,
        "logsConfig": {"cloudWatchLogs": {"status": "ENABLED"},
                       "s3Logs": {"status": "ENABLED", "location": "logs-bucket/nightly"}},
        "environment": {"type": "ARM_CONTAINER", "image": "img", "computeType": "BUILD_GENERAL1_SMALL",
                        "privilegedMode": False, "environmentVariables": [{"name": "STAGE", "value": "x"}],
                        "imagePullCredentialsType": "SERVICE_ROLE",
                        "registryCredential": {"credential": "arn:aws:secretsmanager:x",
                                               "credentialProvider": "SECRETS_MANAGER"}}})
    driver.update(ctx, {"Name": "nightly"}, {"Description": None, "TimeoutInMinutes": None, "LogsConfig": None,
                                             "Environment": {"Type": "ARM_CONTAINER", "Image": "img",
                                                             "ComputeType": "BUILD_GENERAL1_SMALL",
                                                             "PrivilegedMode": False,
                                                             "EnvironmentVariables": [{"Name": "STAGE", "Value": "x"}]}},
                  Found({"Name": "nightly"}, {}))
    arn = "arn:aws:codebuild:eu-west-3:123456789012:project/nightly"
    codebuild.add_response("batch_get_projects", {"projects": [{
        "name": "nightly", "arn": arn, "description": "", "timeoutInMinutes": 60,
        "environment": {"type": "ARM_CONTAINER", "image": "img", "computeType": "BUILD_GENERAL1_SMALL",
                        "environmentVariables": [{"name": "A", "value": "1", "type": "PLAINTEXT"},
                                                 {"name": "B", "value": "s", "type": "SECRETS_MANAGER"}]},
        "logsConfig": {"cloudWatchLogs": {"status": "ENABLED"}, "s3Logs": {"status": "DISABLED"}},
        "tags": [{"key": "z", "value": "1"}, {"key": "a", "value": "2"}]}]}, {"names": ["nightly"]})
    props = driver.read(ctx, {"Name": "nightly"}).properties
    assert props == {"Name": "nightly", "TimeoutInMinutes": 60, "Arn": arn,
                     "Environment": {"Type": "ARM_CONTAINER", "Image": "img", "ComputeType": "BUILD_GENERAL1_SMALL",
                                     "EnvironmentVariables": [{"Name": "A", "Value": "1"},
                                                              {"Name": "B", "Value": "s", "Type": "SECRETS_MANAGER"}]},
                     "LogsConfig": {"CloudWatchLogs": {"Status": "ENABLED"}},
                     "Tags": [{"Key": "a", "Value": "2"}, {"Key": "z", "Value": "1"}]}


@pytest.mark.parametrize(("answered", "read"), [(False, None), (True, True), (None, None)])
def test_codebuild_privileged_mode_reads_false_as_unset(aws, answered, read):
    """Run of 12-18 (b): real AWS answers privilegedMode false for a project created
    without it (Floci leaves it out): read back unset, as programs write it."""
    ctx, driver = ctx_for(aws, "aws:AWS::CodeBuild::Project")
    env = {"type": "ARM_CONTAINER", "image": "img", "computeType": "BUILD_GENERAL1_SMALL"}
    if answered is not None:
        env["privilegedMode"] = answered
    aws.stub("codebuild").add_response("batch_get_projects", {"projects": [{"name": "proj", "environment": env}]},
                                       {"names": ["proj"]})
    assert driver.read(ctx, {"Name": "proj"}).properties["Environment"].get("PrivilegedMode") == read


def test_schedule_update_keeps_what_the_served_subset_does_not_name(aws):
    """UpdateSchedule replaces the whole definition: the target's dead-letter queue,
    the dates and the KMS key are sent back as the schedule has them (review 12-18,
    finding 1). The retry policy is served, so the program's alone: kept when the
    program names it, not sent back when it leaves it out (mapping-format O-20)."""
    ctx, driver = ctx_for(aws, "aws:AWS::Scheduler::Schedule")
    scheduler = aws.stub("scheduler")
    start = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    target = {"Arn": "arn:aws:lambda:eu-west-3:123456789012:function:f", "RoleArn": "arn:aws:iam::1:role/r"}
    retry = {"RetryPolicy": {"MaximumEventAgeInSeconds": 3600, "MaximumRetryAttempts": 3}}
    kept = {"DeadLetterConfig": {"Arn": "arn:aws:sqs:eu-west-3:123456789012:dlq"}}
    for wanted in ({**target, **retry, "Input": "new"}, {**target, "Input": "new"}):
        scheduler.add_response("get_schedule", {"Name": "s", "GroupName": "default",
                                                "ScheduleExpression": "rate(1 hour)",
                                                "FlexibleTimeWindow": {"Mode": "OFF"}, "StartDate": start,
                                                "KmsKeyArn": "arn:aws:kms:eu-west-3:123456789012:key/k",
                                                "Target": {**target, **retry, **kept, "Input": "old"}},
                               {"Name": "s", "GroupName": "default"})
        scheduler.add_response("update_schedule", {"ScheduleArn": "arn:s"}, {
            "GroupName": "default", "Name": "s", "ScheduleExpression": "rate(2 hours)",
            "FlexibleTimeWindow": {"Mode": "OFF"}, "Target": {**wanted, **kept}, "StartDate": start,
            "KmsKeyArn": "arn:aws:kms:eu-west-3:123456789012:key/k"})
        current = {"Name": "s", "ScheduleExpression": "rate(1 hour)", "FlexibleTimeWindow": {"Mode": "OFF"},
                   "Target": {**target, **retry, "Input": "old"}}
        driver.update(ctx, {"Name": "s"}, {"ScheduleExpression": "rate(2 hours)", "Target": wanted},
                      Found({"Name": "s"}, current))


def test_budget_update_keeps_what_the_served_subset_does_not_name(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Budgets::Budget")
    budgets = aws.stub("budgets")
    account = INSTANCE["account"]
    period = {"Start": dt.datetime(2026, 1, 1, tzinfo=dt.UTC), "End": dt.datetime(2087, 6, 15, tzinfo=dt.UTC)}
    budget = {"BudgetName": "b", "BudgetType": "COST", "TimeUnit": "MONTHLY"}
    costs = {"IncludeTax": False, "IncludeCredit": False}
    filters = {"Service": ["Amazon Simple Storage Service"]}
    budgets.add_response("describe_budget", {"Budget": {**budget, "BudgetLimit": {"Amount": "10.0", "Unit": "USD"},
                                                        "TimePeriod": period, "CostTypes": costs,
                                                        "CostFilters": filters}},
                         {"AccountId": account, "BudgetName": "b"})
    budgets.add_response("update_budget", {}, {"AccountId": account, "NewBudget": {
        **budget, "BudgetLimit": {"Amount": "20", "Unit": "USD"}, "TimePeriod": period, "CostTypes": costs,
        "CostFilters": filters}})
    driver.update(ctx, {"Id": "b"}, {"Budget": {**budget, "BudgetLimit": {"Amount": 20, "Unit": "USD"}}},
                  Found({"Id": "b"}, {"Budget": {**budget, "BudgetLimit": {"Amount": 10, "Unit": "USD"}}}))


def test_codebuild_projects_are_listed_a_page_per_batch(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::CodeBuild::Project")
    codebuild = aws.stub("codebuild")
    codebuild.add_response("list_projects", {"projects": ["p-a", "p-b"]}, {})
    codebuild.add_response("batch_get_projects", {"projects": [{"name": "p-a", "arn": "arn:a"},
                                                               {"name": "p-b", "arn": "arn:b"}]},
                           {"names": ["p-a", "p-b"]})
    assert [f.identifier for f in driver.list_all(ctx)] == [{"Name": "p-a"}, {"Name": "p-b"}]


def test_role_update_back_to_no_value(aws):
    """Description back to none is "" (clears), MaxSessionDuration its default, a
    removed boundary DeleteRolePermissionsBoundary; the trust policy as JSON."""
    ctx, driver = ctx_for(aws, "aws:AWS::IAM::Role")
    iam = aws.stub("iam")
    trust = {"Version": "2012-10-17", "Statement": []}
    iam.add_response("update_assume_role_policy", {}, {"RoleName": "w", "PolicyDocument": json.dumps(trust)})
    iam.add_response("update_role", {}, {"RoleName": "w", "Description": "", "MaxSessionDuration": 3600})
    iam.add_response("delete_role_permissions_boundary", {}, {"RoleName": "w"})
    driver.update(ctx, {"RoleName": "w"}, {"AssumeRolePolicyDocument": trust, "Description": None,
                                           "MaxSessionDuration": None, "PermissionsBoundary": None},
                  Found({"RoleName": "w"}, {"Description": "x", "PermissionsBoundary": "arn:aws:iam::1:policy/c"}))


# --------------------------------------------------------------------------- EC2: server-side selectors

VPC = "vpc-0123456789abcdef0"


def test_ec2_owner_search_filters_on_the_server_and_skips_the_default_vpc(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::EC2::VPC")
    ec2 = aws.stub("ec2")
    ec2.add_response("describe_vpcs", {"Vpcs": [
        {"VpcId": VPC, "CidrBlock": "10.0.0.0/16", "IsDefault": False, "Tags": [{"Key": "buldoz:stack", "Value": "app"}]},
        {"VpcId": "vpc-0000000000000000d", "CidrBlock": "172.31.0.0/16", "IsDefault": True}]},
        {"Filters": [{"Name": "tag:buldoz:address", "Values": ["vpc"]}, {"Name": "tag:buldoz:stack", "Values": ["app"]}]})
    ec2.add_response("describe_vpc_attribute", {"EnableDnsSupport": {"Value": True}},
                     {"VpcId": VPC, "Attribute": "enableDnsSupport"})
    ec2.add_response("describe_vpc_attribute", {"EnableDnsHostnames": {"Value": False}},
                     {"VpcId": VPC, "Attribute": "enableDnsHostnames"})
    (found,) = driver.list_tagged(ctx, {"buldoz:stack": "app", "buldoz:address": "vpc"})
    assert found.identifier == {"VpcId": VPC}
    assert found.properties == {"VpcId": VPC, "CidrBlock": "10.0.0.0/16", "InstanceTenancy": "default",
                                "EnableDnsSupport": True, "EnableDnsHostnames": False,
                                "Tags": [{"Key": "buldoz:stack", "Value": "app"}]}


def test_ec2_by_ids_is_one_describe_absent_ids_do_not_come_back(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::EC2::Subnet")
    ec2 = aws.stub("ec2")
    ec2.add_response("describe_subnets", {"Subnets": [
        {"SubnetId": "subnet-1", "VpcId": VPC, "CidrBlock": "10.0.1.0/24", "AvailabilityZone": "eu-west-3a"}]},
        {"Filters": [{"Name": "subnet-id", "Values": ["subnet-1", "subnet-2"]}]})
    found, absent = driver.read_many(ctx, [{"SubnetId": "subnet-1"}, {"SubnetId": "subnet-2"}])
    assert [f.properties["MapPublicIpOnLaunch"] for f in found] == [False]
    assert absent == [{"SubnetId": "subnet-2"}]


def test_ingress_children_and_a_create_answering_two_rules(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::EC2::SecurityGroupIngress")
    ec2 = aws.stub("ec2")
    ec2.add_response("describe_security_group_rules", {"SecurityGroupRules": [
        {"SecurityGroupRuleId": "sgr-1", "GroupId": "sg-1", "IsEgress": False, "IpProtocol": "-1",
         "FromPort": -1, "ToPort": -1, "CidrIpv4": "10.0.0.0/8"},
        {"SecurityGroupRuleId": "sgr-2", "GroupId": "sg-1", "IsEgress": True, "IpProtocol": "-1"}]},
        {"Filters": [{"Name": "group-id", "Values": ["sg-1"]}]})
    (rule,) = driver.children(ctx, "sg-1")
    assert rule.properties == {"Id": "sgr-1", "GroupId": "sg-1", "IpProtocol": "-1", "CidrIp": "10.0.0.0/8",
                               "FromPort": -1, "ToPort": -1}  # as AWS answers them
    ec2.add_response("authorize_security_group_ingress", {"Return": True, "SecurityGroupRules": [
        {"SecurityGroupRuleId": "sgr-3"}, {"SecurityGroupRuleId": "sgr-4"}]}, {
        "GroupId": "sg-1", "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                                              "IpRanges": [{"CidrIp": "10.0.0.0/8", "Description": "https"}],
                                              "Ipv6Ranges": [{"CidrIpv6": "::/0", "Description": "https"}]}]})
    with pytest.raises(CloudError) as raised:
        driver.create(ctx, {"GroupId": "sg-1", "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
                            "CidrIp": "10.0.0.0/8", "CidrIpv6": "::/0", "Description": "https"}, None, None)
    assert (raised.value.error_class, raised.value.code) == ("Fatal", "UnexpectedRules")


# --------------------------------------------------------------------------- Lambda: waits, inline zip, conflicts

FN = "worker"
FN_ARN = f"arn:aws:lambda:eu-west-3:123456789012:function:{FN}"
ROLE = "arn:aws:iam::123456789012:role/worker"
SRC = "def handler(event, context):\n    return 1\n"


def _config(**extra):
    return {"FunctionName": FN, "FunctionArn": FN_ARN, "Role": ROLE, "Runtime": "python3.12",
            "Handler": "index.handler", "MemorySize": 128, "Timeout": 3, "Architectures": ["x86_64"], **extra}


def _sha(source: str) -> str:
    import base64
    import hashlib

    from buldoz_aws.native.expr import zip_file
    return base64.b64encode(hashlib.sha256(zip_file("index.py", source)).digest()).decode()


@pytest.fixture
def no_sleep(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr("buldoz_aws.native.driver.time.sleep", sleeps.append)
    return sleeps


def test_inline_zip_is_deterministic_and_named_by_runtime():
    import io
    import zipfile

    from buldoz_aws.native.expr import search
    one = search("inline_zip(r, s)", {"r": "python3.12", "s": SRC})
    assert one == search("inline_zip(r, s)", {"r": "python3.13", "s": SRC})  # same bytes every time
    assert zipfile.ZipFile(io.BytesIO(one)).namelist() == ["index.py"]
    node = search("inline_zip(r, s)", {"r": "nodejs22.x", "s": "exports.handler = async () => 1;"})
    assert zipfile.ZipFile(io.BytesIO(node)).namelist() == ["index.js"]
    assert search("inline_zip(r, s)", {"r": "python3.12", "s": None}) is None
    assert search("sha256_base64(inline_zip(r, s))", {"r": "python3.12", "s": SRC}) == _sha(SRC)


def test_function_create_waits_until_active_then_reserves_concurrency(aws, no_sleep):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    lam = aws.stub("lambda")
    from buldoz_aws.native.expr import zip_file
    lam.add_response("create_function", _config(State="Pending"), {
        "FunctionName": FN, "Role": ROLE, "Runtime": "python3.12", "Handler": "index.handler",
        "Code": {"ZipFile": zip_file("index.py", SRC)}, "Environment": {"Variables": {"A": "1"}},
        "Tags": {"team": "x"}})
    lam.add_response("get_function_configuration", _config(State="Pending"), {"FunctionName": FN})
    lam.add_response("get_function_configuration", _config(State="Active"), {"FunctionName": FN})
    lam.add_response("put_function_concurrency", {"ReservedConcurrentExecutions": 0},
                     {"FunctionName": FN, "ReservedConcurrentExecutions": 0})  # 0 is a value: throttle all
    props = {"FunctionName": FN, "Role": ROLE, "Runtime": "python3.12", "Handler": "index.handler",
             "Code": {"ZipFile": SRC}, "Environment": {"Variables": {"A": "1"}}, "ReservedConcurrentExecutions": 0}
    assert driver.create(ctx, props, {"team": "x"}, None) == {"FunctionName": FN}
    assert no_sleep == [1.0]  # first poll at once, then the back-off


def test_function_failing_to_start_is_invalid_with_lambdas_reason_and_deleted(aws, no_sleep):
    """Engine 05 § apply (definite errors): the failed function is deleted before
    the create answers Invalid, else the engine's retry (the Role consistency
    pair retries Invalid) would find it with our markers and keep it."""
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    lam = aws.stub("lambda")
    lam.add_response("create_function", _config(State="Pending"))
    lam.add_response("get_function_configuration", _config(
        State="Failed", StateReasonCode="InvalidZipFileException", StateReason="bad zip"), {"FunctionName": FN})
    lam.add_response("delete_function", {}, {"FunctionName": FN})
    with pytest.raises(CloudError) as raised:
        driver.create(ctx, {"FunctionName": FN, "Role": ROLE, "Code": {"S3Bucket": "bkt", "S3Key": "k"}}, None, None)
    assert (raised.value.error_class, raised.value.code, raised.value.message) == (
        "Invalid", "InvalidZipFileException", "bad zip")


def test_a_failed_function_that_cannot_be_deleted_is_named_in_the_error(aws, no_sleep):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    lam = aws.stub("lambda")
    lam.add_response("create_function", _config(State="Pending"))
    lam.add_response("get_function_configuration", _config(
        State="Failed", StateReasonCode="InvalidZipFileException", StateReason="bad zip"), {"FunctionName": FN})
    lam.add_client_error("delete_function", "AccessDeniedException", http_status_code=403, service_message="no")
    with pytest.raises(CloudError) as raised:
        driver.create(ctx, {"FunctionName": FN, "Role": ROLE, "Code": {"S3Bucket": "bkt", "S3Key": "k"}}, None, None)
    assert (raised.value.error_class, raised.value.code) == ("Invalid", "InvalidZipFileException")
    assert "left behind" in raised.value.message and "AccessDeniedException" in raised.value.message


def test_a_wait_that_never_settles_is_operation_in_progress(aws, monkeypatch):
    doc = yaml.safe_load((MAPPINGS / "AWS/Lambda/Function.yaml").read_text())
    doc["create"]["call"]["wait"]["timeout"] = 1
    check(doc)
    driver = MappedDriver(doc)
    clock = iter(range(0, 100, 2))
    monkeypatch.setattr("buldoz_aws.native.driver.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("buldoz_aws.native.driver.time.sleep", lambda s: None)
    ctx = Ctx(aws, INSTANCE, REGISTRY.get("aws:AWS::Lambda::Function"))
    lam = aws.stub("lambda")
    lam.add_response("create_function", _config(State="Pending"))
    lam.add_response("get_function_configuration", _config(State="Pending"), {"FunctionName": FN})
    with pytest.raises(CloudError) as raised:
        driver.create(ctx, {"FunctionName": FN, "Role": ROLE, "Code": {"S3Bucket": "bkt", "S3Key": "k"}}, None, None)
    assert (raised.value.error_class, raised.value.code) == ("OperationInProgress", "WaitTimeout")


def test_a_wait_stops_before_the_engines_deadline(aws, monkeypatch):
    """Engine 05 § apply (Deadline): the engine sends the action's deadline; a
    wait (300 s for a function) stops before it rather than outlive the call."""
    from buldoz_aws.native.driver import call_deadline
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    clock = iter(range(0, 100, 2))
    monkeypatch.setattr("buldoz_aws.native.driver.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("buldoz_aws.native.driver.time.sleep", lambda s: None)
    lam = aws.stub("lambda")
    lam.add_response("create_function", _config(State="Pending"))
    for _ in range(2):
        lam.add_response("get_function_configuration", _config(State="Pending"), {"FunctionName": FN})
    with call_deadline(5.0), pytest.raises(CloudError) as raised:
        driver.create(ctx, {"FunctionName": FN, "Role": ROLE, "Code": {"S3Bucket": "bkt", "S3Key": "k"}}, None, None)
    assert (raised.value.error_class, raised.value.code) == ("OperationInProgress", "WaitTimeout")
    assert "engine's deadline" in raised.value.message


def test_busy_retries_stop_before_the_engines_deadline(aws, no_sleep):
    import time

    from buldoz_aws.native.driver import call_deadline
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    lam = aws.stub("lambda")
    lam.add_client_error("update_function_configuration", "ResourceConflictException", http_status_code=409,
                         service_message="The operation cannot be performed at this time. An update is in progress")
    with call_deadline(time.monotonic() + 1.5), pytest.raises(CloudError) as raised:
        driver.update(ctx, {"FunctionName": FN}, {"MemorySize": 256}, Found({"FunctionName": FN}, {"MemorySize": 128}))
    assert raised.value.error_class == "OperationInProgress"
    assert no_sleep == []  # one call: a retry would end after the deadline


def test_the_apply_deadline_is_read_from_the_request():
    import time

    from buldoz_aws.provider import request_deadline
    from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
    request = pb.ApplyRequest()
    assert request_deadline(request) is None
    request.deadline.FromDatetime(dt.datetime.now(dt.UTC).replace(tzinfo=None) + dt.timedelta(seconds=60))
    assert 55 < request_deadline(request) - time.monotonic() <= 60


def test_function_update_sends_configuration_then_skips_unchanged_inline_code(aws, no_sleep):
    """Code is write-only, so it is in every update patch; the inline source zips to
    the deployed CodeSha256: no UpdateFunctionCode. Cleared values: "" and no variables."""
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    lam = aws.stub("lambda")
    lam.add_response("update_function_configuration", _config(LastUpdateStatus="InProgress"), {
        "FunctionName": FN, "MemorySize": 256, "Timeout": 3, "Description": "", "Environment": {"Variables": {}}})
    lam.add_response("get_function_configuration", _config(LastUpdateStatus="InProgress"), {"FunctionName": FN})
    lam.add_response("get_function_configuration", _config(LastUpdateStatus="Successful"), {"FunctionName": FN})
    current = {"FunctionName": FN, "Runtime": "python3.12", "MemorySize": 128, "Timeout": 10, "Description": "d",
               "Environment": {"Variables": {"A": "1"}}, "Architectures": ["x86_64"], "CodeSha256": _sha(SRC)}
    driver.update(ctx, {"FunctionName": FN}, {"MemorySize": 256, "Timeout": None, "Description": None,
                                              "Environment": None, "Code": {"ZipFile": SRC}},
                  Found({"FunctionName": FN}, current))


def test_function_update_deploys_changed_inline_code_and_any_s3_code(aws, no_sleep):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    lam = aws.stub("lambda")
    from buldoz_aws.native.expr import zip_file
    current = {"FunctionName": FN, "Runtime": "python3.12", "Architectures": ["x86_64"], "CodeSha256": _sha(SRC)}
    lam.add_response("update_function_code", _config(), {
        "FunctionName": FN, "ZipFile": zip_file("index.py", SRC + "# v2\n"), "Architectures": ["x86_64"]})
    lam.add_response("get_function_configuration", _config(LastUpdateStatus="Successful"), {"FunctionName": FN})
    driver.update(ctx, {"FunctionName": FN}, {"Code": {"ZipFile": SRC + "# v2\n"}}, Found({"FunctionName": FN}, current))
    # S3: which object runs cannot be read back, so any update carrying it deploys it
    lam.add_response("update_function_code", _config(), {
        "FunctionName": FN, "S3Bucket": "bkt", "S3Key": "k", "Architectures": ["x86_64"]})
    lam.add_response("get_function_configuration", _config(LastUpdateStatus="Successful"), {"FunctionName": FN})
    driver.update(ctx, {"FunctionName": FN}, {"Code": {"S3Bucket": "bkt", "S3Key": "k"}},
                  Found({"FunctionName": FN}, current))
    # same inline code, other architecture: UpdateFunctionCode carries it
    lam.add_response("update_function_code", _config(), {
        "FunctionName": FN, "ZipFile": zip_file("index.py", SRC), "Architectures": ["arm64"]})
    lam.add_response("get_function_configuration", _config(LastUpdateStatus="Successful"), {"FunctionName": FN})
    driver.update(ctx, {"FunctionName": FN}, {"Code": {"ZipFile": SRC}, "Architectures": ["arm64"]},
                  Found({"FunctionName": FN}, current))


def test_function_update_in_progress_is_retried_then_failure_reported(aws, no_sleep):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    lam = aws.stub("lambda")
    lam.add_client_error("update_function_configuration", "ResourceConflictException", http_status_code=409,
                         service_message="The operation cannot be performed at this time. An update is in progress")
    lam.add_response("update_function_configuration", _config(), {"FunctionName": FN, "MemorySize": 256})
    lam.add_response("get_function_configuration", _config(
        LastUpdateStatus="Failed", LastUpdateStatusReasonCode="SubnetOutOfIPAddresses", LastUpdateStatusReason="no IP"),
        {"FunctionName": FN})
    with pytest.raises(CloudError) as raised:
        driver.update(ctx, {"FunctionName": FN}, {"MemorySize": 256}, Found({"FunctionName": FN}, {"MemorySize": 128}))
    assert (raised.value.error_class, raised.value.code) == ("Invalid", "SubnetOutOfIPAddresses")
    assert no_sleep == [1.0]  # the conflict's retry; the failed update is final at its first poll


def test_function_reserved_concurrency_removed_needs_its_delete_call(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    aws.stub("lambda").add_response("delete_function_concurrency", {}, {"FunctionName": FN})
    driver.update(ctx, {"FunctionName": FN}, {"ReservedConcurrentExecutions": None},
                  Found({"FunctionName": FN}, {"ReservedConcurrentExecutions": 5}))


def test_function_reads_configuration_concurrency_and_tags(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    lam = aws.stub("lambda")
    lam.add_response("get_function", {"Configuration": _config(Description="", Environment={"Variables": {}},
                                                               CodeSha256="abc="),
                                      "Concurrency": {"ReservedConcurrentExecutions": 3}}, {"FunctionName": FN})
    lam.add_response("list_tags", {"Tags": {"b": "2", "a": "1"}}, {"Resource": FN_ARN})
    found = driver.read(ctx, {"FunctionName": FN})
    assert found.properties == {
        "FunctionName": FN, "Arn": FN_ARN, "Role": ROLE, "Runtime": "python3.12", "Handler": "index.handler",
        "MemorySize": 128, "Timeout": 3, "Architectures": ["x86_64"], "ReservedConcurrentExecutions": 3,
        "CodeSha256": "abc=", "Tags": [{"Key": "a", "Value": "1"}, {"Key": "b", "Value": "2"}]}  # "" / {} = unset


def test_duplicate_function_or_statement_is_already_exists_and_an_update_conflict_is_not():
    from botocore.exceptions import ClientError

    from buldoz_aws.errors import from_botocore

    def conflict(message: str) -> str:
        return from_botocore(ClientError({"Error": {"Code": "ResourceConflictException", "Message": message},
                                          "ResponseMetadata": {"HTTPStatusCode": 409}}, "X")).error_class
    assert conflict("Function already exist: worker") == "AlreadyExists"
    assert conflict("The statement id (s3) provided already exists.") == "AlreadyExists"
    assert conflict("An update is in progress for resource: " + FN_ARN) == "OperationInProgress"


def test_permission_reads_its_statement_from_the_policy(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Permission")
    lam = aws.stub("lambda")
    policy = {"Version": "2012-10-17", "Id": "default", "Statement": [
        {"Sid": "other", "Effect": "Allow", "Principal": "*", "Action": "lambda:InvokeFunctionUrl",
         "Resource": FN_ARN, "Condition": {"StringEquals": {"lambda:FunctionUrlAuthType": "NONE"}}},
        {"Sid": "s3", "Effect": "Allow", "Principal": {"Service": "s3.amazonaws.com"},
         "Action": "lambda:InvokeFunction", "Resource": FN_ARN,
         "Condition": {"StringEquals": {"AWS:SourceAccount": "123456789012"},
                       "ArnLike": {"AWS:SourceArn": "arn:aws:s3:::b"}}},
        {"Sid": "acct", "Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::210987654321:root"},
         "Action": "lambda:InvokeFunction", "Resource": FN_ARN}]}
    for _ in range(3):
        lam.add_response("get_policy", {"Policy": json.dumps(policy)}, {"FunctionName": FN})
    assert driver.read(ctx, {"FunctionName": FN, "Id": "s3"}).properties == {
        "FunctionName": FN, "Id": "s3", "Action": "lambda:InvokeFunction", "Principal": "s3.amazonaws.com",
        "SourceArn": "arn:aws:s3:::b", "SourceAccount": "123456789012"}
    assert driver.read(ctx, {"FunctionName": FN, "Id": "other"}).properties["FunctionUrlAuthType"] == "NONE"
    assert driver.read(ctx, {"FunctionName": FN, "Id": "acct"}).properties["Principal"] == \
        "arn:aws:iam::210987654321:root"  # iam_principal@1 compares it with the account id


def test_permission_reads_condition_keys_whatever_their_case(aws):
    """Condition key names are case-insensitive: an answer spelling them aws:… reads the same."""
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Permission")
    policy = {"Statement": [
        {"Sid": "s3", "Effect": "Allow", "Principal": {"Service": "s3.amazonaws.com"},
         "Action": "lambda:InvokeFunction", "Resource": FN_ARN,
         "Condition": {"StringEquals": {"aws:sourceaccount": "123456789012", "AWS:PrincipalOrgID": "o-1"},
                       "ArnLike": {"aws:SourceArn": "arn:aws:s3:::b"}}}]}
    aws.stub("lambda").add_response("get_policy", {"Policy": json.dumps(policy)}, {"FunctionName": FN})
    props = driver.read(ctx, {"FunctionName": FN, "Id": "s3"}).properties
    assert (props["SourceArn"], props["SourceAccount"], props["PrincipalOrgID"]) == (
        "arn:aws:s3:::b", "123456789012", "o-1")


def test_permission_missing_from_the_policy_or_without_policy_is_not_found(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Permission")
    lam = aws.stub("lambda")
    lam.add_response("get_policy", {"Policy": json.dumps({"Statement": [{"Sid": "x"}]})}, {"FunctionName": FN})
    lam.add_client_error("get_policy", "ResourceNotFoundException", http_status_code=404)
    for _ in range(2):
        with pytest.raises(CloudError) as raised:
            driver.read(ctx, {"FunctionName": FN, "Id": "s3"})
        assert (raised.value.error_class, raised.value.code) == ("NotFound", "ResourceNotFoundException")
    assert MAPPED["aws:AWS::Lambda::Permission"].plan_identifier(INSTANCE, {"FunctionName": FN, "Id": "s3"}) == {
        "FunctionName": FN, "Id": "s3"}


ESM = "0f1e2d3c-0000-4000-8000-000000000001"


def test_event_source_mapping_waits_while_moving_and_delete_waits_until_gone(aws, no_sleep):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::EventSourceMapping")
    lam = aws.stub("lambda")
    queue = "arn:aws:sqs:eu-west-3:123456789012:jobs"
    for _ in range(2):  # no mapping of the source Deleting: the list, its first poll
        lam.add_response("list_event_source_mappings", {"EventSourceMappings": []}, {"EventSourceArn": queue})
    lam.add_response("create_event_source_mapping", {"UUID": ESM, "State": "Creating"}, {
        "FunctionName": FN, "EventSourceArn": queue, "BatchSize": 5, "Tags": {"t": "1"}})
    lam.add_response("get_event_source_mapping", {"UUID": ESM, "State": "Creating"}, {"UUID": ESM})
    lam.add_response("get_event_source_mapping", {"UUID": ESM, "State": "Enabled"}, {"UUID": ESM})
    assert driver.create(ctx, {"FunctionName": FN, "EventSourceArn": queue, "BatchSize": 5}, {"t": "1"}, None) == {
        "Id": ESM}
    lam.add_response("update_event_source_mapping", {"UUID": ESM, "State": "Disabling"}, {
        "UUID": ESM, "Enabled": False, "FunctionResponseTypes": []})
    lam.add_response("get_event_source_mapping", {"UUID": ESM, "State": "Disabled"}, {"UUID": ESM})
    driver.update(ctx, {"Id": ESM}, {"Enabled": False, "FunctionResponseTypes": None},
                  Found({"Id": ESM}, {"Enabled": True, "FunctionResponseTypes": ["ReportBatchItemFailures"]}))
    lam.add_response("delete_event_source_mapping", {"UUID": ESM, "State": "Deleting"}, {"UUID": ESM})
    lam.add_response("get_event_source_mapping", {"UUID": ESM, "State": "Deleting"}, {"UUID": ESM})
    lam.add_client_error("get_event_source_mapping", "ResourceNotFoundException", http_status_code=404)
    driver.delete(ctx, {"Id": ESM})
    assert no_sleep == [1.0, 2.0]


def test_event_source_mapping_being_deleted_or_malformed_reads_as_gone(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::EventSourceMapping")
    lam = aws.stub("lambda")
    lam.add_response("get_event_source_mapping", {"UUID": ESM, "State": "Deleting"}, {"UUID": ESM})
    # botocore refuses an identifier that is no UUID before sending (as the kit's missing one)
    lam.add_client_error("get_event_source_mapping", "ParamValidationError")
    for identifier in ({"Id": ESM}, {"Id": ESM}):
        with pytest.raises(CloudError) as raised:
            driver.read(ctx, identifier)
        assert raised.value.error_class == "NotFound"


@pytest.mark.parametrize(("state", "enabled"), [
    ("Enabled", True), ("Enabling", True), ("Disabled", False), ("Disabling", False),
    ("Creating", None), ("Updating", None),  # either way: not known, so no drift either way
])
def test_event_source_mapping_reads_enabled_only_from_states_that_say_it(aws, state, enabled):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::EventSourceMapping")
    lam = aws.stub("lambda")
    lam.add_response("get_event_source_mapping", {"UUID": ESM, "State": state}, {"UUID": ESM})
    lam.add_response("list_tags", {"Tags": {}}, {
        "Resource": f"arn:aws:lambda:eu-west-3:123456789012:event-source-mapping:{ESM}"})
    assert driver.read(ctx, {"Id": ESM}).properties.get("Enabled") is enabled


def test_bad_waits_are_refused():
    good = yaml.safe_load((MAPPINGS / "AWS/Lambda/Function.yaml").read_text())
    wait = good["create"]["call"]["wait"]
    # (create.call takes one call or a list: a bad one is "not valid under any of the given schemas")
    with pytest.raises(MappingError, match="until|not valid under any"):
        check({**good, "create": {**good["create"], "call": {**good["create"]["call"], "wait": {"call": wait["call"]}}}})
    with pytest.raises(MappingError, match="bad expression"):
        check({**good, "create": {**good["create"], "call": {**good["create"]["call"],
                                                             "wait": {**wait, "until": "$poll.["}}}})
    with pytest.raises(MappingError, match="in_row|not valid under any"):  # at least the one poll
        check({**good, "create": {**good["create"], "call": {**good["create"]["call"],
                                                             "wait": {**wait, "in_row": 0}}}})
    # a wait follows one API call: on a for_each or a hook the driver would never run it
    looped = {**good["create"]["call"], "for_each": {"op": "ListFunctions", "items": "Functions"}}
    with pytest.raises(MappingError, match="should not be valid under|not valid under any"):
        check({**good, "create": {**good["create"], "call": looped}})
    hooked = {"hook": next(iter(HOOKS)), "wait": wait}
    with pytest.raises(MappingError, match="should not be valid under|not valid under any"):
        check({**good, "create": {**good["create"], "call": hooked}})


# --------------------------------------------------------------------------- listings: objects we may not read


@pytest.mark.parametrize("tags", [[], [{"TagKey": "team", "TagValue": "x"}]])
def test_a_foreign_key_we_may_not_read_is_skipped_by_a_listing(aws, tags):
    """Review 12-18, finding 14: a key policy denying GetKeyPolicy made every
    listing of keys (owner sweep, unowned-since, inventory) fail. Its tags say it
    is not ours: skipped."""
    ctx, driver = ctx_for(aws, "aws:AWS::KMS::Key")
    kms = aws.stub("kms")
    kms.add_response("list_keys", {"Keys": [{"KeyId": KEY}]}, {"Limit": 1000})
    kms.add_response("describe_key", _key_metadata(), {"KeyId": KEY})
    kms.add_client_error("get_key_policy", "AccessDeniedException", http_status_code=400,
                         expected_params={"KeyId": KEY, "PolicyName": "default"})
    kms.add_response("list_resource_tags", {"Tags": tags}, {"KeyId": KEY})
    assert list(driver.list_all(ctx)) == []


@pytest.mark.parametrize("tags", [{"Tags": [{"TagKey": "buldoz:stack", "TagValue": "app"}]}, None])
def test_an_unreadable_key_that_may_be_ours_still_fails_the_listing(aws, tags):
    """Our markers on it, or tags we may not read either (a missing permission would
    otherwise hide every key from an owner search): the listing fails as before."""
    ctx, driver = ctx_for(aws, "aws:AWS::KMS::Key")
    kms = aws.stub("kms")
    kms.add_response("list_keys", {"Keys": [{"KeyId": KEY}]}, {"Limit": 1000})
    kms.add_response("describe_key", _key_metadata(), {"KeyId": KEY})
    kms.add_client_error("get_key_policy", "AccessDeniedException", http_status_code=400)
    if tags is None:
        kms.add_client_error("list_resource_tags", "AccessDeniedException", http_status_code=400)
    else:
        kms.add_response("list_resource_tags", tags, {"KeyId": KEY})
    with pytest.raises(CloudError) as caught:
        list(driver.list_all(ctx))
    assert caught.value.error_class == "Forbidden"


def test_a_listed_item_gone_before_its_seeded_read_is_skipped(aws):
    """Review 12-18, finding 5 (fixed with the budgets port): items standing for a
    read call (``as``) whose other reads answer not-found are skipped, not a failure."""
    ctx, driver = ctx_for(aws, "aws:AWS::Logs::LogGroup")
    logs = aws.stub("logs")
    gone = {"logGroupName": "/a/gone", "arn": "arn:aws:logs:eu-west-3:1:log-group:/a/gone:*"}
    group = {"logGroupName": "/a/b", "arn": "arn:aws:logs:eu-west-3:1:log-group:/a/b:*"}
    logs.add_response("describe_log_groups", {"logGroups": [gone, group]}, {})
    logs.add_client_error("list_tags_for_resource", "ResourceNotFoundException", http_status_code=400)
    logs.add_response("list_tags_for_resource", {"tags": {}}, {"resourceArn": "arn:aws:logs:eu-west-3:1:log-group:/a/b"})
    assert [f.identifier for f in driver.list_all(ctx)] == [{"LogGroupName": "/a/b"}]


def test_vpc_attributes_right_after_the_create_retry_not_found(aws, no_sleep):
    """Review 12-18, finding 10: EC2 is eventually consistent; an attribute set right
    after CreateVpc may not find the VPC yet. Retried instead of failing the create."""
    ctx, driver = ctx_for(aws, "aws:AWS::EC2::VPC")
    ec2 = aws.stub("ec2")
    ec2.add_response("create_vpc", {"Vpc": {"VpcId": VPC}}, {"CidrBlock": "10.0.0.0/16"})
    ec2.add_response("describe_vpcs", {"Vpcs": [{"VpcId": VPC, "State": "available"}]}, {"VpcIds": [VPC]})
    ec2.add_client_error("modify_vpc_attribute", "InvalidVpcID.NotFound", http_status_code=400)
    ec2.add_response("modify_vpc_attribute", {}, {"VpcId": VPC, "EnableDnsHostnames": {"Value": True}})
    assert driver.create(ctx, {"CidrBlock": "10.0.0.0/16", "EnableDnsHostnames": True}, None, None) == {"VpcId": VPC}


# type, create op, its params and answer, the read-by-id op, its params, its answer's list
# key and id key, the NotFound code, the identifier
_EC2_READ_LAG = [
    ("RouteTable", "create_route_table", {"VpcId": VPC}, {"RouteTable": {"RouteTableId": "rtb-1", "VpcId": VPC}},
     "describe_route_tables", {"RouteTableIds": ["rtb-1"]}, "RouteTables", "RouteTableId",
     "InvalidRouteTableID.NotFound", {"RouteTableId": "rtb-1"}),
    ("NetworkAcl", "create_network_acl", {"VpcId": VPC}, {"NetworkAcl": {"NetworkAclId": "acl-1", "VpcId": VPC}},
     "describe_network_acls", {"NetworkAclIds": ["acl-1"]}, "NetworkAcls", "NetworkAclId",
     "InvalidNetworkAclID.NotFound", {"Id": "acl-1"}),
    ("InternetGateway", "create_internet_gateway", {}, {"InternetGateway": {"InternetGatewayId": "igw-1"}},
     "describe_internet_gateways", {"InternetGatewayIds": ["igw-1"]}, "InternetGateways", "InternetGatewayId",
     "InvalidInternetGatewayID.NotFound", {"InternetGatewayId": "igw-1"}),
    ("SecurityGroup", "create_security_group", {"GroupName": "web", "Description": "web", "VpcId": VPC},
     {"GroupId": "sg-1"}, "describe_security_groups", {"GroupIds": ["sg-1"]}, "SecurityGroups", "GroupId",
     "InvalidGroup.NotFound", {"Id": "sg-1"}),
]


@pytest.mark.parametrize(("name", "create_op", "create_params", "created", "read_op", "read_params", "items",
                          "id_key", "not_found", "identifier"), _EC2_READ_LAG, ids=[c[0] for c in _EC2_READ_LAG])
def test_ec2_create_answers_once_a_read_by_id_finds_the_object(aws, no_sleep, name, create_op, create_params,
                                                               created, read_op, read_params, items, id_key,
                                                               not_found, identifier):
    """Real AWS, run of 12-25 (#53): DescribeRouteTables answered
    InvalidRouteTableID.NotFound for a table just created through the create's six
    read-back tries (~3 s) and the kit's import right after. EC2 reads by id lag a
    create; a type without a State to wait on polls until the read finds the object,
    as Subnet and VPC wait for ``available`` (NetworkAcl, InternetGateway and
    SecurityGroup alike: decision of 12-26)."""
    ctx, driver = ctx_for(aws, f"aws:AWS::EC2::{name}")
    ec2 = aws.stub("ec2")
    ec2.add_response(create_op, created, create_params)
    for _ in range(2):
        ec2.add_client_error(read_op, not_found, http_status_code=400, expected_params=read_params)
    [ident] = read_params.values()
    ec2.add_response(read_op, {items: [{id_key: ident[0]}]}, read_params)
    props = {"GroupName": "web", "GroupDescription": "web", "VpcId": VPC} if name == "SecurityGroup" else (
        {} if name == "InternetGateway" else {"VpcId": VPC})
    assert driver.create(ctx, props, None, None) == identifier
    assert len(no_sleep) == 2


def test_eventually_consistent_types_declare_their_lag_and_pairs():
    """Review 12-18, findings 10 and 12: a create whose answer was lost is looked for
    while the lists lag; a policy naming a role created in the same run is retried."""
    for name in ("EC2::VPC", "EC2::Subnet", "EC2::SecurityGroup", "Lambda::EventSourceMapping"):
        assert REGISTRY.get(f"aws:AWS::{name}").observe.get("lag"), name
    for name, prop in (("KMS::Key", "KeyPolicy"), ("IAM::Role", "AssumeRolePolicyDocument")):
        pair = REGISTRY.get(f"aws:AWS::{name}").meta(prop)["consistency"]
        assert pair["after"] == "aws:AWS::IAM::Role" and "Invalid" in pair["retry"], name


# --------------------------------------------------------------------------- owner listings (DX audit A5)

OTHER_QUEUE = "https://sqs.eu-west-3.amazonaws.com/123456789012/leftover"
QUEUE_ARN = "arn:aws:sqs:eu-west-3:123456789012:jobs"
OWNER = {"buldoz:managed-by": "store", "buldoz:stack": "app"}


def test_owner_listing_reads_the_tags_first(aws):
    """DX audit A5: ``by_owner`` with the client tag filter read every queue of
    the account in full (~300 leftovers on Floci: 2.7 s of a 4.3 s plan). The
    tags come first (``list.tag_reads``); only the owner's objects are read in
    full, their tags not asked again (real AWS 12-28: one call less per object of
    a listing that IAM throttled). A queue whose tags cannot be read is read in
    full (the read decides)."""
    ctx, driver = ctx_for(aws, "aws:AWS::SQS::Queue")
    sqs = aws.stub("sqs")
    sqs.add_response("list_queues", {"QueueUrls": [OTHER_QUEUE, QUEUE]}, {"MaxResults": 1000})
    sqs.add_response("list_queue_tags", {"Tags": {"team": "x"}}, {"QueueUrl": OTHER_QUEUE})
    sqs.add_response("list_queue_tags", {"Tags": MARKERS}, {"QueueUrl": QUEUE})
    sqs.add_response("get_queue_attributes", {"Attributes": {}}, {"QueueUrl": QUEUE, "AttributeNames": ["All"]})
    assert [f.identifier for f in driver.list_tagged(ctx, OWNER)] == [{"QueueUrl": QUEUE}]


def test_every_tag_read_is_a_read_call_of_the_mapping():
    good = yaml.safe_load((MAPPINGS / "AWS/SQS/Queue.yaml").read_text())
    with pytest.raises(MappingError, match="no read call binds it"):
        check({**good, "list": {**good["list"], "tag_reads": ["tags"]}})
    clients = {path.relative_to(MAPPINGS).as_posix() for path in FILES
               if (yaml.safe_load(path.read_text()).get("list") or {}).get("tag_reads")}
    assert {"AWS/SQS/Queue.yaml", "AWS/S3/Bucket.yaml", "AWS/Lambda/Function.yaml", "AWS/IAM/Role.yaml"} <= clients


def _cloud(clients: Clients, mode):
    from buldoz_aws.cloud import AwsCloud

    cloud = AwsCloud(REGISTRY)
    cloud.owned_types_mode = mode
    cloud.clients = lambda instance, credentials=None: clients
    return cloud


def test_owner_listing_through_the_tag_index(aws):
    """Where the Tagging API's index is trusted for the type (tagindex.py), the
    owner's queues come from ``GetResources`` on the owner's tags: no ListQueues,
    no read of another queue. An ARN the index still holds after a delete is skipped."""
    sqs, tagging = aws.stub("sqs"), aws.stub("resourcegroupstaggingapi")
    gone_arn = QUEUE_ARN + "-gone"
    tagging.add_response("get_resources", {"ResourceTagMappingList": [
        {"ResourceARN": QUEUE_ARN, "Tags": [{"Key": k, "Value": v} for k, v in MARKERS.items()]},
        {"ResourceARN": gone_arn, "Tags": [{"Key": k, "Value": v} for k, v in OWNER.items()]}]}, {
        "TagFilters": [{"Key": k, "Values": [v]} for k, v in sorted(OWNER.items())],
        "ResourceTypeFilters": ["sqs"], "ResourcesPerPage": 100})
    sqs.add_response("get_queue_url", {"QueueUrl": QUEUE}, {"QueueName": "jobs"})
    sqs.add_response("get_queue_attributes", {"Attributes": {}}, {"QueueUrl": QUEUE, "AttributeNames": ["All"]})
    sqs.add_response("list_queue_tags", {"Tags": MARKERS}, {"QueueUrl": QUEUE})
    sqs.add_client_error("get_queue_url", "AWS.SimpleQueueService.NonExistentQueue", http_status_code=400,
                         expected_params={"QueueName": "jobs-gone"})
    out = _cloud(aws, frozenset({"sqs"})).op_list(INSTANCE, "aws:AWS::SQS::Queue", {"by_owner": {"tags": OWNER}})
    assert [item["identifier"] for item in out["items"]] == [{"QueueUrl": QUEUE}]


@pytest.mark.parametrize("why", ["off", "denied", "untrusted"])
def test_owner_listing_lists_without_a_trusted_index(aws, why):
    """No index (an emulator by default), one not trusted for the namespace, or
    ``tag:GetResources`` denied: the queues are listed, tags first."""
    sqs = aws.stub("sqs")
    mode = {"off": None, "denied": "aws", "untrusted": frozenset({"sns"})}[why]
    if why == "denied":
        aws.stub("resourcegroupstaggingapi").add_client_error("get_resources", "AccessDeniedException",
                                                              http_status_code=400)
    sqs.add_response("list_queues", {"QueueUrls": [QUEUE]}, {"MaxResults": 1000})
    sqs.add_response("list_queue_tags", {"Tags": MARKERS}, {"QueueUrl": QUEUE})
    sqs.add_response("get_queue_attributes", {"Attributes": {}}, {"QueueUrl": QUEUE, "AttributeNames": ["All"]})
    out = _cloud(aws, mode).op_list(INSTANCE, "aws:AWS::SQS::Queue", {"by_owner": {"tags": OWNER}})
    assert [item["identifier"] for item in out["items"]] == [{"QueueUrl": QUEUE}]


def test_listing_reads_concurrently_in_order_under_the_deadline(monkeypatch):
    import threading
    import time

    from buldoz_aws.native.driver import _each, _engine_deadline, call_deadline

    monkeypatch.setattr(native_driver, "READ_CONCURRENCY", 8)
    seen: list[tuple[str, float | None]] = []

    def read(i: int) -> int:
        time.sleep(0.05)
        seen.append((threading.current_thread().name, _engine_deadline()))
        return i * 10

    start = time.monotonic()
    with call_deadline(1000.0):
        assert _each(list(range(16)), read) == [i * 10 for i in range(16)]
    assert time.monotonic() - start < 0.5  # 16 reads of 50 ms, 8 at a time
    assert len({name for name, _ in seen}) > 1
    assert {at for _, at in seen} == {1000.0 - native_driver.DEADLINE_MARGIN}


# --------------------------------------------------------------------------- served since the DX audit (A4)

POLICY_DOC = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sqs:*", "Resource": "*"}]}


def test_role_attachments_and_inline_policies_are_diffed(aws):
    """Role ``ManagedPolicyArns``: detach the ARNs gone, attach the new ones.
    ``Policies`` (keyed by name, ``key``): delete the names gone, put the new
    and the changed ones, with no removal in between (PutRolePolicy replaces)."""
    ctx, driver = ctx_for(aws, "aws:AWS::IAM::Role")
    iam = aws.stub("iam")
    old_arn, new_arn = "arn:aws:iam::123456789012:policy/old", "arn:aws:iam::123456789012:policy/new"
    changed = {**POLICY_DOC, "Statement": [{**POLICY_DOC["Statement"][0], "Action": "sqs:SendMessage"}]}
    current = Found({"RoleName": "r"}, {"ManagedPolicyArns": [old_arn, "arn:aws:iam::aws:policy/kept"],
                                        "Policies": [{"PolicyName": "gone", "PolicyDocument": POLICY_DOC},
                                                     {"PolicyName": "same", "PolicyDocument": POLICY_DOC},
                                                     {"PolicyName": "edit", "PolicyDocument": POLICY_DOC}]})
    iam.add_response("detach_role_policy", {}, {"RoleName": "r", "PolicyArn": old_arn})
    iam.add_response("attach_role_policy", {}, {"RoleName": "r", "PolicyArn": new_arn})
    iam.add_response("delete_role_policy", {}, {"RoleName": "r", "PolicyName": "gone"})
    iam.add_response("put_role_policy", {}, {"RoleName": "r", "PolicyName": "edit",
                                             "PolicyDocument": json.dumps(changed)})
    iam.add_response("put_role_policy", {}, {"RoleName": "r", "PolicyName": "new",
                                             "PolicyDocument": json.dumps(POLICY_DOC)})
    driver.update(ctx, {"RoleName": "r"}, {
        "ManagedPolicyArns": ["arn:aws:iam::aws:policy/kept", new_arn],
        "Policies": [{"PolicyName": "same", "PolicyDocument": POLICY_DOC},
                     {"PolicyName": "edit", "PolicyDocument": changed},
                     {"PolicyName": "new", "PolicyDocument": POLICY_DOC}]}, current)


def test_role_reads_its_policies_and_goes_without_them(aws):
    """Read: the attached ARNs (sorted) and the inline documents (URL-encoded JSON
    decoded); none read as empty lists. Delete: IAM refuses a role that still has
    policies (DeleteConflict), so they are detached and deleted first."""
    from urllib.parse import quote

    A_ARN, B_ARN = "arn:aws:iam::aws:policy/a-policy", "arn:aws:iam::aws:policy/b-policy"

    ctx, driver = ctx_for(aws, "aws:AWS::IAM::Role")
    iam = aws.stub("iam")
    role = {"RoleName": "r", "RoleId": "AROA1234567890ABCD", "Arn": "arn:aws:iam::123456789012:role/r", "Path": "/",
            "CreateDate": dt.datetime(2026, 12, 18), "AssumeRolePolicyDocument": quote(json.dumps(POLICY_DOC))}
    for attached, names in (([{"PolicyArn": B_ARN}, {"PolicyArn": A_ARN}], ["q"]), ([], [])):
        iam.add_response("get_role", {"Role": dict(role)}, {"RoleName": "r"})
        iam.add_response("list_role_tags", {"Tags": []}, {"RoleName": "r"})
        iam.add_response("list_attached_role_policies", {"AttachedPolicies": attached}, {"RoleName": "r"})
        iam.add_response("list_role_policies", {"PolicyNames": names}, {"RoleName": "r"})
        for name in names:
            iam.add_response("get_role_policy", {"RoleName": "r", "PolicyName": name,
                                                 "PolicyDocument": quote(json.dumps(POLICY_DOC))},
                             {"RoleName": "r", "PolicyName": name})
        props = driver.read(ctx, {"RoleName": "r"}).properties
        if names:
            assert props["ManagedPolicyArns"] == [A_ARN, B_ARN]
            assert props["Policies"] == [{"PolicyName": "q", "PolicyDocument": POLICY_DOC}]
        else:
            assert props["ManagedPolicyArns"] == [] and props["Policies"] == []
    iam.add_response("list_attached_role_policies", {"AttachedPolicies": [{"PolicyArn": A_ARN}]}, {"RoleName": "r"})
    iam.add_response("detach_role_policy", {}, {"RoleName": "r", "PolicyArn": A_ARN})
    iam.add_response("list_role_policies", {"PolicyNames": ["q"]}, {"RoleName": "r"})
    iam.add_response("delete_role_policy", {}, {"RoleName": "r", "PolicyName": "q"})
    iam.add_response("delete_role", {}, {"RoleName": "r"})
    driver.delete(ctx, {"RoleName": "r"})


def test_function_vpc_config_is_sent_read_and_cleared(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::Function")
    doc = driver.doc
    assert "VpcConfig" in doc["create"]["call"]["params"]
    [config] = [e for e in doc["update"] if "VpcConfig" in e["covers"]]
    assert config["cleared"]["VpcConfig"] == {"SubnetIds": [], "SecurityGroupIds": []}
    lam = aws.stub("lambda")
    arn = "arn:aws:lambda:eu-west-3:123456789012:function:f"
    for vpc, want in (({"SubnetIds": ["s-1"], "SecurityGroupIds": ["g-1"], "VpcId": "v",
                        "Ipv6AllowedForDualStack": False},
                       {"SubnetIds": ["s-1"], "SecurityGroupIds": ["g-1"], "Ipv6AllowedForDualStack": False}),
                      ({"SubnetIds": [], "SecurityGroupIds": [], "VpcId": ""}, None), (None, None)):
        configuration = {"FunctionName": "f", "FunctionArn": arn, **({"VpcConfig": vpc} if vpc else {})}
        lam.add_response("get_function", {"Configuration": configuration}, {"FunctionName": "f"})
        lam.add_response("list_tags", {"Tags": {}}, {"Resource": arn})
        assert driver.read(ctx, {"FunctionName": "f"}).properties.get("VpcConfig") == want


# --------------------------------------------------------------------------- real AWS run of 12-18 (e)

OLD_ESM = "0f1e2d3c-0000-4000-8000-000000000002"


def test_event_source_mapping_create_waits_out_a_mapping_being_deleted(aws, no_sleep):
    """Real AWS: a drift deleted the mapping and its function out of band; the
    revert created the function, then the mapping 14 s after the delete, while
    the old one was still Deleting: ResourceConflictException "already exists
    ... UUID <old>", classified AlreadyExists, never ours. The create now waits
    until no mapping of the source is Deleting."""
    ctx, driver = ctx_for(aws, "aws:AWS::Lambda::EventSourceMapping")
    lam = aws.stub("lambda")
    queue = "arn:aws:sqs:eu-west-3:123456789012:jobs"
    deleting = {"EventSourceMappings": [{"UUID": OLD_ESM, "State": "Deleting", "EventSourceArn": queue}]}
    lam.add_response("list_event_source_mappings", deleting, {"EventSourceArn": queue})
    lam.add_response("list_event_source_mappings", deleting, {"EventSourceArn": queue})  # first poll
    lam.add_response("list_event_source_mappings", {"EventSourceMappings": []}, {"EventSourceArn": queue})
    lam.add_response("create_event_source_mapping", {"UUID": ESM, "State": "Creating"}, {
        "FunctionName": FN, "EventSourceArn": queue, "Tags": {"t": "1"}})
    lam.add_response("get_event_source_mapping", {"UUID": ESM, "State": "Enabled"}, {"UUID": ESM})
    assert driver.create(ctx, {"FunctionName": FN, "EventSourceArn": queue}, {"t": "1"}, None) == {"Id": ESM}


ROLE_DOC = {"Version": "2012-10-17", "Statement": []}


def _role(name: str) -> dict:
    from urllib.parse import quote

    return {"RoleName": name, "RoleId": "AROA1234567890ABCD", "Arn": f"arn:aws:iam::123456789012:role/{name}",
            "Path": "/", "CreateDate": dt.datetime(2026, 12, 18), "AssumeRolePolicyDocument": quote(json.dumps(ROLE_DOC))}


def test_role_listings_need_no_policy_reads_on_foreign_roles(aws):
    """Since the Role reads its policies (A4), a full read of a role the caller
    may not read the policies of (the nightly's bootstrap roles) is Forbidden.
    by_owner reads the tags first (no policy read on a foreign role); a listing
    that reads every role (unowned_since, inventory) skips such a role when its
    tags say it is not ours (``unreadable``), and fails as before when they do."""
    ctx, driver = ctx_for(aws, "aws:AWS::IAM::Role")
    iam = aws.stub("iam")
    # by_owner: the foreign role costs its tags only
    iam.add_response("list_roles", {"Roles": [_role("buldoz-bootstrap-deploy")]}, {})
    iam.add_response("list_role_tags", {"Tags": [{"Key": "team", "Value": "infra"}]},
                     {"RoleName": "buldoz-bootstrap-deploy"})
    assert list(driver.list_tagged(ctx, OWNER)) == []
    # every role: the denied foreign one is skipped
    for marked, fails in (([{"Key": "team", "Value": "infra"}], False), ([{"Key": "buldoz:stack", "Value": "app"}], True)):
        iam.add_response("list_roles", {"Roles": [_role("buldoz-bootstrap-deploy")]}, {})
        iam.add_response("get_role", {"Role": _role("buldoz-bootstrap-deploy")}, {"RoleName": "buldoz-bootstrap-deploy"})
        iam.add_response("list_role_tags", {"Tags": marked}, {"RoleName": "buldoz-bootstrap-deploy"})
        iam.add_client_error("list_attached_role_policies", "AccessDenied", http_status_code=403)
        iam.add_response("list_role_tags", {"Tags": marked}, {"RoleName": "buldoz-bootstrap-deploy"})  # unreadable
        if fails:
            with pytest.raises(CloudError) as raised:
                list(driver.list_all(ctx))
            assert raised.value.error_class == "Forbidden"
        else:
            assert list(driver.list_all(ctx)) == []


def test_role_natural_key_reads_the_named_role_alone(aws):
    """by_natural_key asks GetRole for the name (``lookup``) instead of reading every
    role in full; a role of that name whose policies are denied is answered by its
    tags (another's: the engine then says AlreadyExists)."""
    ctx, driver = ctx_for(aws, "aws:AWS::IAM::Role")
    iam = aws.stub("iam")
    name = "buldoz-bootstrap-reader"
    iam.add_response("get_role", {"Role": _role(name)}, {"RoleName": name})  # lookup
    iam.add_response("get_role", {"Role": _role(name)}, {"RoleName": name})  # read
    iam.add_response("list_role_tags", {"Tags": [{"Key": "team", "Value": "infra"}]}, {"RoleName": name})
    iam.add_client_error("list_attached_role_policies", "AccessDenied", http_status_code=403)
    iam.add_response("list_role_tags", {"Tags": [{"Key": "team", "Value": "infra"}]}, {"RoleName": name})
    iam.add_client_error("get_role", "NoSuchEntity", http_status_code=404, expected_params={"RoleName": "none"})
    [found] = driver.find_by_natural_key(ctx, [{"RoleName": name}, {"RoleName": "none"}])
    assert found.identifier == {"RoleName": name}
    assert found.properties == {"RoleName": name, "Tags": [{"Key": "team", "Value": "infra"}]}


# --------------------------------------------------------------------------- IAM roles by owner (real AWS 12-28)


class IamAccount:
    """``cloud.Clients`` stand-in answering IAM from a model of the account's roles
    (``{RoleName: (tags, inline policy names)}``), safe across the listing's reads
    in flight; counts the calls by operation. ``throttle``: role names whose
    ``ListRoleTags`` answers ``Throttling`` at once (IAM's quotas are the
    account's); ``hold``: the other roles' ``ListRoleTags`` answer once it is set
    (reads in flight until then, whatever the threads' scheduling)."""

    def __init__(self, roles: dict[str, tuple[dict[str, str], list[str]]], throttle: frozenset[str] = frozenset(),
                 hold: threading.Event | None = None) -> None:
        from collections import Counter

        self.roles, self.throttle, self.hold = roles, throttle, hold
        self.calls: Counter[str] = Counter()
        self._lock = threading.Lock()

    def get(self, service: str):
        assert service == "iam"
        return _Guarded(self)

    def can_paginate(self, method: str) -> bool:
        return False

    def _call(self, op: str, throttled: bool = False) -> None:
        with self._lock:
            self.calls[op] += 1
        if throttled:  # refused at once
            from buldoz_aws.errors import cloud_error

            raise cloud_error("Throttled", "Throttling", "Rate exceeded")

    def list_roles(self) -> dict:
        self._call("ListRoles")
        return {"Roles": [_role(name) for name in self.roles]}

    def list_role_tags(self, RoleName: str) -> dict:  # noqa: N803
        self._call("ListRoleTags", throttled=RoleName in self.throttle)
        if self.hold is not None:
            assert self.hold.wait(timeout=30), "held read never released"
        return {"Tags": [{"Key": k, "Value": v} for k, v in self.roles[RoleName][0].items()]}

    def get_role(self, RoleName: str) -> dict:  # noqa: N803
        self._call("GetRole")
        return {"Role": _role(RoleName)}

    def list_attached_role_policies(self, RoleName: str) -> dict:  # noqa: N803
        self._call("ListAttachedRolePolicies")
        return {"AttachedPolicies": []}

    def list_role_policies(self, RoleName: str) -> dict:  # noqa: N803
        self._call("ListRolePolicies")
        return {"PolicyNames": self.roles[RoleName][1]}

    def get_role_policy(self, RoleName: str, PolicyName: str) -> dict:  # noqa: N803
        from urllib.parse import quote

        self._call("GetRolePolicy")
        return {"RoleName": RoleName, "PolicyName": PolicyName, "PolicyDocument": quote(json.dumps(POLICY_DOC))}


def _iam_account(foreign: int, **kwargs) -> IamAccount:
    """The owner's two roles (one with an inline policy) among ``foreign`` roles of others."""
    roles = {f"other-{i:02}": ({"team": "else"}, []) for i in range(foreign)}
    roles |= {"own-1": ({**OWNER, "buldoz:address": "a"}, ["inline"]), "own-2": ({**OWNER, "buldoz:address": "b"}, [])}
    return IamAccount(roles, **kwargs)


def test_role_owner_listing_reads_each_role_once_and_reports_every_call():
    """A Role by_owner: ListRoles, one ListRoleTags per role, then the owner's roles
    in full without their tags again (one IAM call less per owned role, of a
    listing IAM throttled on real AWS 12-28: ~20 calls, 8 in flight); every call,
    on the pool's threads too, is a step of the request (05 § observe, silence
    timeout)."""
    from buldoz_provider import progress

    account = _iam_account(10)
    ctx = Ctx(account, INSTANCE, REGISTRY.get("aws:AWS::IAM::Role"))
    driver = MAPPED["aws:AWS::IAM::Role"]
    assert native_driver.READ_CONCURRENCY == 8
    steps: list[int] = []
    with progress.reporting(lambda: steps.append(1)):
        found = list(driver.list_tagged(ctx, OWNER))
    assert sorted(f.identifier["RoleName"] for f in found) == ["own-1", "own-2"]
    assert next(f for f in found if f.identifier["RoleName"] == "own-1").properties["Tags"] == [
        {"Key": "buldoz:address", "Value": "a"}, {"Key": "buldoz:managed-by", "Value": "store"},
        {"Key": "buldoz:stack", "Value": "app"}]
    assert dict(account.calls) == {"ListRoles": 1, "ListRoleTags": 12, "GetRole": 2, "ListAttachedRolePolicies": 2,
                                   "ListRolePolicies": 2, "GetRolePolicy": 1}
    assert len(steps) == sum(account.calls.values())


def test_a_throttled_tag_read_stops_the_role_listing(monkeypatch):
    """Real AWS 12-28: one ListRoleTags throttled makes the listing Partial (the
    engine reads it again whole, 05 § observe ◆). No read starts once the
    failure is recorded, wherever it is in item order: of the 42 roles, only
    the reads in flight then (the other roles' tag reads are held until the
    failure is recorded, so none finished before), no full read."""
    from buldoz_aws import fanout

    recorded = threading.Event()
    each = fanout.each
    monkeypatch.setattr(fanout, "each", lambda items, fn, concurrency: each(items, fn, concurrency, on_stop=recorded.set))
    account = _iam_account(40, throttle=frozenset({"other-00"}), hold=recorded)
    ctx = Ctx(account, INSTANCE, REGISTRY.get("aws:AWS::IAM::Role"))
    with pytest.raises(CloudError) as raised:
        list(MAPPED["aws:AWS::IAM::Role"].list_tagged(ctx, OWNER))
    assert raised.value.error_class == "Throttled"
    assert recorded.is_set()
    assert 1 <= account.calls["ListRoleTags"] <= native_driver.READ_CONCURRENCY
    assert set(account.calls) == {"ListRoles", "ListRoleTags"}


def test_the_fan_out_raises_the_earliest_failure_and_runs_in_the_callers_context():
    import contextvars

    from buldoz_aws import fanout

    where: contextvars.ContextVar[str] = contextvars.ContextVar("where", default="pool")
    where.set("caller")
    assert fanout.each(list(range(6)), lambda i: where.get(), 3) == ["caller"] * 6

    recorded = threading.Event()
    started: list[int] = []

    def read(i: int) -> str:
        started.append(i)
        if i in (1, 2):
            # 2 fails at once; 0 and 1 are in flight until the failure is recorded,
            # then 1 fails too: the earliest in item order raises
            if i == 1:
                assert recorded.wait(timeout=30)
            raise ValueError(i)
        assert recorded.wait(timeout=30)
        return where.get()

    with pytest.raises(ValueError) as raised:
        fanout.each(list(range(30)), read, 3, on_stop=recorded.set)
    assert raised.value.args == (1,)
    assert sorted(started) == [0, 1, 2]  # 0 finished, none of the 27 queued was started


# --------------------------------------------------------------------------- KMS keys by owner (nightly 12-25)


class KmsAccount:
    """``cloud.Clients`` stand-in answering KMS and the Tagging API from a model of
    the account's keys (``{KeyId: (KeyState, tags)}``), counting the calls by
    operation: what an owner search costs in an account full of other keys."""

    def __init__(self, keys: dict[str, tuple[str, dict[str, str]]]) -> None:
        from collections import Counter

        self.keys = keys
        self.calls: Counter[str] = Counter()
        self._session = botocore.session.Session()
        self._clients: dict[str, object] = {}
        self._params: dict = {}

    def arn(self, key_id: str) -> str:
        return f"arn:aws:kms:eu-west-3:123456789012:key/{key_id}"

    def get(self, service: str):
        if service not in self._clients:
            client = self._session.create_client(service, region_name="eu-west-3", aws_access_key_id="k",
                                                 aws_secret_access_key="s")
            client.meta.events.register_first("before-parameter-build.*.*", self._seen)
            client.meta.events.register("before-call.*.*", self._answer)
            self._clients[service] = client
        return _Guarded(self._clients[service])

    def _seen(self, params, **_):
        self._params = dict(params)

    def _answer(self, model, **_):
        from botocore.awsrequest import AWSResponse

        self.calls[model.name] += 1
        p, out = self._params, None
        if model.name == "ListKeys":
            out = {"Keys": [{"KeyId": k, "KeyArn": self.arn(k)} for k in self.keys], "Truncated": False}
        elif model.name == "GetResources":
            want = {f["Key"]: f["Values"][0] for f in p.get("TagFilters") or []}
            assert p.get("ResourceTypeFilters") == ["kms:key"]
            out = {"PaginationToken": "", "ResourceTagMappingList": [
                {"ResourceARN": self.arn(k), "Tags": [{"Key": a, "Value": b} for a, b in tags.items()]}
                for k, (_, tags) in self.keys.items() if all(tags.get(a) == b for a, b in want.items())]}
        elif p["KeyId"] not in self.keys:
            return AWSResponse(None, 400, {}, None), {"Error": {"Code": "NotFoundException", "Message": ""},
                                                      "ResponseMetadata": {"HTTPStatusCode": 400}}
        else:
            key_id = p["KeyId"]
            state, tags = self.keys[key_id]
            out = {
                "ListResourceTags": {"Tags": [{"TagKey": a, "TagValue": b} for a, b in tags.items()], "Truncated": False},
                "DescribeKey": {"KeyMetadata": {"KeyId": key_id, "Arn": self.arn(key_id), "KeyState": state,
                                                "Enabled": state == "Enabled", "KeyManager": "CUSTOMER",
                                                "KeyUsage": "ENCRYPT_DECRYPT", "KeySpec": "SYMMETRIC_DEFAULT",
                                                "CreationDate": dt.datetime(2026, 12, 25, tzinfo=dt.UTC)}},
                "GetKeyPolicy": {"Policy": '{"Version": "2012-10-17", "Statement": []}', "PolicyName": "default"},
                "GetKeyRotationStatus": {"KeyRotationEnabled": False},
            }[model.name]
        return AWSResponse(None, 200, {}, None), {**out, "ResponseMetadata": {"HTTPStatusCode": 200}}


def _kms_account(others: int) -> KmsAccount:
    """The owner's two keys and one it deleted (pending deletion), among ``others``
    keys: leftovers of other stacks pending deletion (the nightly's ~580), and
    keys of someone else."""
    own = {**OWNER, "buldoz:address": "a"}
    keys = {"own-1": ("Enabled", own), "own-2": ("Disabled", {**own, "buldoz:address": "b"}),
            "own-deleted": ("PendingDeletion", {**own, "buldoz:address": "old"})}
    for i in range(others):
        keys[f"other-{i}"] = (("PendingDeletion", {**OWNER, "buldoz:stack": f"run-{i}"}) if i % 2
                              else ("Enabled", {"team": "else"}))
    return KmsAccount(keys)


@pytest.mark.parametrize("others", [0, 10, 600])
def test_kms_owner_search_does_not_grow_with_the_accounts_other_keys(monkeypatch, others):
    """Nightly of 12-25: 583 keys in the account (nearly all test leftovers pending
    deletion), and every by_owner search of AWS::KMS::Key read the tags of each
    (ListKeys says no state): ~6,200 ListResourceTags a night. Through the Tagging
    API's index (``list.owned``, KMS::Key verified in tagindex.py): one GetResources
    page, then a full read of the owner's keys only; the owner's deleted key, still
    in the index, costs its DescribeKey (it reads as gone)."""
    monkeypatch.setattr(native_driver, "READ_CONCURRENCY", 1)
    account = _kms_account(others)
    out = _cloud(account, "aws").op_list(INSTANCE, "aws:AWS::KMS::Key", {"by_owner": {"tags": OWNER}})
    assert sorted(item["identifier"]["KeyId"] for item in out["items"]) == ["own-1", "own-2"]
    assert dict(account.calls) == {"GetResources": 1, "DescribeKey": 3, "GetKeyPolicy": 2,
                                   "GetKeyRotationStatus": 2, "ListResourceTags": 2}


@pytest.mark.parametrize("why", ["no index", "one address"])
def test_kms_owner_search_lists_the_keys_without_the_index(monkeypatch, why):
    """Without a trusted index (an emulator, tag:GetResources denied), or for a
    search naming one address (identify RECOVER after a lost CreateKey answer: the
    index lags fresh keys, and a key has no natural key), the keys are listed: one
    ListResourceTags per key of the account, a full read for the owner's only."""
    monkeypatch.setattr(native_driver, "READ_CONCURRENCY", 1)
    account = _kms_account(10)
    tags = OWNER if why == "no index" else {**OWNER, "buldoz:address": "a"}
    out = _cloud(account, None if why == "no index" else "aws").op_list(
        INSTANCE, "aws:AWS::KMS::Key", {"by_owner": {"tags": tags}})
    owned = ["own-1", "own-2"] if why == "no index" else ["own-1"]
    assert sorted(item["identifier"]["KeyId"] for item in out["items"]) == owned
    # 13 keys' tags, then the owner's matches in full, their tags not asked again:
    # own-deleted reads as gone at its DescribeKey
    deleted = 1 if why == "no index" else 0
    assert dict(account.calls) == {"ListKeys": 1, "ListResourceTags": 13, "DescribeKey": len(owned) + deleted,
                                   "GetKeyPolicy": len(owned), "GetKeyRotationStatus": len(owned)}
