"""The native mapping interpreter (docs/plan/m2-native-mapping.md), without an
endpoint: every mapping file validated against the format's JSON Schema, the
registry and the botocore models; each construct exercised call by call with
botocore's Stubber (exact parameters, in order)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import botocore.session
import jsonschema
import pytest
import yaml
from botocore.stub import Stubber

from buldoz_aws.cloud import _Guarded
from buldoz_aws.native import MAPPINGS, MappingError, check, load_all, schema
from buldoz_aws.native.driver import MappedDriver
from buldoz_aws.provider import BUNDLE
from buldoz_aws.types import DRIVERS, HAND_WRITTEN, MAPPED
from buldoz_aws.types.base import Ctx, Found
from buldoz_fake.client import CloudError
from buldoz_fake.registry import FakeRegistry

INSTANCE = {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}
REGISTRY = FakeRegistry(BUNDLE)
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
def aws():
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
    readable = spec.properties - spec.write_only - set(spec.derive)  # derived: the engine computes them
    read = set(doc["read"].get("properties") or {}) | set((doc["read"].get("unpack") or {}).get("props") or [])
    assert readable <= read, f"never read back: {sorted(readable - read)}"
    model = botocore.session.Session().get_service_model(doc["service"])
    from buldoz_aws.native import _walk_calls

    ops = {c["op"] for c in _walk_calls(doc) if "op" in c}
    assert ops <= set(model.operation_names), sorted(ops - set(model.operation_names))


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


def test_cloud_control_desired_state_applies_omit(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::SQS::Queue")
    assert driver.cc_desired(ctx, {"QueueName": "q", "FifoQueue": False, "ContentBasedDeduplication": False}, None) \
        == {"QueueName": "q"}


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
    driver.update_step(ctx, {"BucketName": "b"}, "create", {"BucketName": "b"}, Found({}, {}))
    with pytest.raises(CloudError, match="no step"):
        driver.update_step(ctx, {"BucketName": "b"}, "lifecycle", {}, Found({}, {}))


def test_empty_deletes_versions_one_batch_per_page(aws):
    ctx, driver = ctx_for(aws, "aws:AWS::S3::Bucket")
    s3 = aws.stub("s3")
    s3.add_response("list_object_versions", {"Versions": [{"Key": "a", "VersionId": "1", "Size": 3}],
                                             "DeleteMarkers": [{"Key": "b", "VersionId": "2"}]}, {"Bucket": "b"})
    s3.add_response("delete_objects", {}, {"Bucket": "b", "Delete": {"Quiet": True, "Objects": [
        {"Key": "a", "VersionId": "1"}, {"Key": "b", "VersionId": "2"}]}})
    driver.delete_step(ctx, {"BucketName": "b"}, "empty")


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
    kms.add_client_error("schedule_key_deletion", "KMSInvalidStateException", http_status_code=400)
    with pytest.raises(CloudError) as raised:
        driver.delete(ctx, {"KeyId": KEY})
    assert raised.value.error_class == "NotFound"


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
    monkeypatch.setattr(cloud, "clients", lambda instance, credentials=None: aws)
    kms = aws.stub("kms")
    _key_read(kms, Description="old")
    kms.add_response("update_key_description", {}, {"KeyId": KEY, "Description": "new"})
    _key_read(kms, Description="new")
    done = cloud.op_update(INSTANCE, "aws:AWS::KMS::Key", {"KeyId": KEY},
                           {"Description": "new", "KeyPolicy": None, "Enabled": None, "EnableKeyRotation": None})
    assert done["done"]["properties"]["Description"] == "new"


def test_a_key_policy_removed_still_resets_through_its_cleared_value(aws):
    """The driver's own reset path (a patch explicitly back to KMS's default
    policy) is unchanged: only an unasked null is left alone."""
    ctx, driver = ctx_for(aws, "aws:AWS::KMS::Key")
    kms = aws.stub("kms")
    kms.add_response("put_key_policy", {}, {"KeyId": KEY, "PolicyName": "default",
                                            "Policy": json.dumps(DEFAULT_KEY_POLICY, separators=(",", ":"))})
    driver.update(ctx, {"KeyId": KEY}, {"KeyPolicy": None},
                  Found({"KeyId": KEY}, {"KeyPolicy": {"Version": "2012-10-17", "Statement": []}}))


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
