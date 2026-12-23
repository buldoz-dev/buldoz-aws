"""Recorded exchanges (buldoz_aws/recording.py): scrubbing, stable placeholders,
the scrub check refusing planted secrets, the recorder end to end on a stubbed
botocore client. Offline; no account ID is written in this file (they are
built at run time)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import botocore.session
import pytest
from botocore.stub import Stubber

from buldoz_aws import recording
from buldoz_aws.cloud import AwsCloud

pytestmark = pytest.mark.offline

ACCOUNT = str(10**11 + 42)  # 12 digits, made at run time
OTHER_ACCOUNT = str(10**11 + 77)
ACCESS_KEY_ID = "AKIA" + "Q" * 16
# Built at run time so no secret scanner mistakes the test for a leak.
_KEY = "RSA " + "PRIVATE KEY"
PEM = f"-----BEGIN {_KEY}-----\nMIIB\n-----END {_KEY}-----"
QUEUE = "aws:AWS::SQS::Queue"


def _session() -> botocore.session.Session:
    session = botocore.session.Session()
    session.set_config_variable("config_file", "/dev/null")
    session.set_config_variable("credentials_file", "/dev/null")
    return session


def _model(service: str, op: str) -> Any:
    return _session().get_service_model(service).operation_model(op)


# --------------------------------------------------------------------------- stateless scrubbing


def test_members_marked_sensitive_are_blanked_in_parameters_and_answers():
    created = _model("iam", "CreateAccessKey")
    answer = {"AccessKey": {"UserName": "u", "AccessKeyId": "x", "SecretAccessKey": "s3cr3t", "Status": "Active"}}
    out = recording.scrub_shape(answer, created.output_shape)
    assert out["AccessKey"]["SecretAccessKey"] == recording.SENSITIVE
    assert out["AccessKey"]["UserName"] == "u"
    secret = _model("secretsmanager", "CreateSecret")
    out = recording.scrub_shape({"Name": "n", "SecretString": "hunter2"}, secret.input_shape)
    assert out == {"Name": "n", "SecretString": recording.SENSITIVE}
    # through a list of structures
    params = _model("ssm", "GetParameters")
    out = recording.scrub_shape({"Parameters": [{"Name": "a", "Value": "v1"}, {"Name": "b", "Value": "v2"}]},
                                params.output_shape)
    assert [p["Value"] for p in out["Parameters"]] == [recording.SENSITIVE] * 2
    # a blob stays of a type botocore validates
    assert recording.scrub_shape({"SecretBinary": b"\x00\x01"}, secret.input_shape)["SecretBinary"] == \
        recording.SENSITIVE


def test_the_deny_list_covers_secrets_the_models_leave_unmarked():
    assumed = {"Credentials": {"AccessKeyId": ACCESS_KEY_ID, "SessionToken": "tok", "Expiration": "x"}}
    assert not _model("sts", "AssumeRole").output_shape.members["Credentials"].members["SessionToken"].metadata
    out = recording.scrub_tree(assumed)
    assert out["Credentials"] == {"AccessKeyId": recording.SENSITIVE, "SessionToken": recording.SENSITIVE,
                                  "Expiration": recording.SENSITIVE}  # "credentials" itself is denied: all of it
    out = recording.scrub_tree({"MasterUserPassword": "p", "db_password": "p", "Name": "keep"})
    assert out == {"MasterUserPassword": recording.SENSITIVE, "db_password": recording.SENSITIVE, "Name": "keep"}
    # a secret sink's value (15 § Sinks), in and out
    out = recording.scrub_op({"op": "put_secret", "input": {"uri": "ssm:/x", "value": "v"}, "result": {}})
    assert out["input"]["value"] == recording.SENSITIVE
    out = recording.scrub_op({"op": "get_secret", "input": {"uri": "ssm:/x"}, "result": {"value": "v"}})
    assert out["result"]["value"] == recording.SENSITIVE


def test_account_ids_and_the_endpoint_become_placeholders():
    value = {"QueueUrl": f"http://127.0.0.1:19593/{ACCOUNT}/q", "Arn": f"arn:aws:sqs:eu-west-3:{ACCOUNT}:q",
             ACCOUNT: "a key too", "Longer": ACCOUNT + "9"}
    out = recording.scrub_tree(value, (ACCOUNT,), ("http://127.0.0.1:19593",))
    assert out == {"QueueUrl": "<endpoint>/<acct>/q", "Arn": "arn:aws:sqs:eu-west-3:<acct>:q",
                   "<acct>": "a key too", "Longer": ACCOUNT + "9"}  # 13 digits: not the account


# --------------------------------------------------------------------------- the check


@pytest.mark.parametrize(("planted", "says"), [
    ({"Description": f"owned by {OTHER_ACCOUNT}"}, "12-digit"),
    ({"Arn": f"arn:aws:iam::{OTHER_ACCOUNT}:role/x"}, "12-digit"),
    ({"Size": int(OTHER_ACCOUNT)}, "12-digit"),
    ({"Description": f"key {ACCESS_KEY_ID}"}, "access key id"),
    ({"Notes": "ASIA" + "7" * 16}, "access key id"),
    ({"Tags": [{"Key": "cert", "Value": PEM}]}, "PEM"),
    ({"MyApiSecretValue": "c2VjcmV0LXZhbHVlLXRoYXQtaXMtbG9uZw=="}, "long base64"),
    ({"client_credential": "A" * 40}, "long base64"),
])
def test_the_check_finds_planted_secrets(planted, says):
    found = recording.problems({"op": "read", "result": planted}, "op")
    assert found and says in found[0]
    assert all(str(v) not in " ".join(found) for v in planted.values() if not isinstance(v, list)), \
        "a problem names its path, never the value"


def test_the_check_lets_placeholders_and_ordinary_values_pass():
    clean = {"Arn": "arn:aws:sqs:eu-west-3:<acct>:q", "SecretString": recording.SENSITIVE,
             "RequestToken": "00000000-0000-4000-8000-a00000000001", "created_at": 1000000003.0,
             "creationTime": 1000000003000, "NextToken": "page-1", "SecretId": "arn:aws:secretsmanager:x:<acct>:s",
             "KmsKeyId": "00000000-0000-4000-8000-a00000000002", "PrivateDnsName": "ip-10-0-0-1.ec2.internal"}
    assert recording.problems(clean) == []


# --------------------------------------------------------------------------- stable placeholders


def _raw_ops(run: str, suffix: str, store: str, token: str, created: int, ns: int) -> list[dict[str, Any]]:
    """Two operations of one test as a provider writes them, with what a run makes up."""
    url = f"<endpoint>/<acct>/bdzt{run}-q"
    return [
        {"op": "create", "pid": 4242 + ns, "seq": 1, "start_ns": ns, "end_ns": ns + 10, "owned_types": None,
         "input": {"type": QUEUE, "instance": {"account": "<acct>", "region": "eu-west-3"},
                   "properties": {"QueueName": f"bdzt{run}-q", "Tags": [{"Key": "buldoz:managed-by", "Value": store},
                                                                      {"Key": "buldoz:stack", "Value": f"kit-{suffix}"}]},
                   "client_token": token},
         "result": {"done": {"identifier": {"QueueUrl": url}, "created_at": float(created)}},
         "calls": [{"service": "sqs", "operation": "CreateQueue", "params": {"QueueName": f"bdzt{run}-q"},
                    "output": {"QueueUrl": url}},
                   {"service": "sqs", "operation": "GetQueueAttributes", "params": {"QueueUrl": url},
                    "output": {"Attributes": {"CreatedTimestamp": str(created),
                                              "LastModifiedTimestamp": str(created + 5)}}}]},
        {"op": "read", "pid": 4242 + ns, "seq": 2, "start_ns": ns + 20, "end_ns": ns + 30, "owned_types": None,
         "input": {"type": QUEUE, "identifier": {"QueueUrl": url}},
         "result": {"identifier": {"QueueUrl": url}, "created_at": float(created)},
         "calls": [{"service": "logs", "operation": "DescribeLogGroups", "params": {},
                    "output": {"logGroups": [{"creationTime": created * 1000}],
                               "nextToken": f"opaque{token}"}}]},
    ]


def _spool(directory: Path, key: str, ops: list[dict[str, Any]]) -> None:
    spool = directory / recording.SPOOL / key
    spool.mkdir(parents=True)
    for op in ops:
        (spool / f"{op['start_ns']:020d}-{op['pid']}-{op['seq']:06d}.json").write_text(json.dumps(op), "utf-8")


HEADER = {"source": "floci", "test": "conformance/aws/test_matrix.py::test_engine[SQS.Queue]", "type": QUEUE,
          "types": [QUEUE], "region": "eu-west-3"}


def test_recording_unchanged_behaviour_again_gives_the_same_file(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    _spool(first, "k", _raw_ops("1f3a9c2e", "0b7e21", "gidsjhsll7zaqz23da5pixyfvy", "9" * 32, 1798004669, 10**18))
    _spool(second, "k", _raw_ops("7c9919ab", "ee7b77", "u4tqb6m2o5ekzrj3qm5h6ycvxe", "a1" * 16, 1798099999,
                                 2 * 10**18))
    a, b = recording.finalize(first, "k", HEADER), recording.finalize(second, "k", HEADER)
    assert a is not None and b is not None
    assert a.relative_to(first) == Path("SQS/Queue/test_matrix.test_engine.SQS.Queue.jsonl")
    assert a.read_text("utf-8") == b.read_text("utf-8")
    assert not (first / recording.SPOOL / "k").exists(), "the spool is removed"
    text = a.read_text("utf-8")
    assert "bdzt00000001-q" in text and "kit-000001" in text and "1798" not in text
    header, ops = recording.load(a)
    assert header["kind"] == "header" and header["format"] == recording.FORMAT and header["source"] == "floci"
    assert [o["op"]["op"] for o in ops] == ["create", "read"] and [o["op"]["proc"] for o in ops] == [1, 1]
    create, read = ops
    # one instant, four spellings: the same placeholder in each
    assert create["op"]["result"]["done"]["created_at"] == 1000000001.0
    assert create["calls"][1]["output"]["Attributes"] == {"CreatedTimestamp": "1000000001",
                                                           "LastModifiedTimestamp": "1000000002"}
    assert read["calls"][0]["output"]["logGroups"][0]["creationTime"] == 1000000001000
    assert read["calls"][0]["output"]["nextToken"] == "page-1"


def test_instants_keep_their_order_and_spelling():
    normalized = recording.normalize([{"a": {"$timestamp": "2026-12-23T10:00:05Z"},
                                       "b": "2026-12-23T10:00:01.123+0000", "LastModified": "2026-12-23T10:00:03Z"}])
    assert normalized == [{"a": {"$timestamp": "2001-09-09T01:46:43Z"}, "b": "2001-09-09T01:46:41.000+0000",
                           "LastModified": "2001-09-09T01:46:42Z"}]


def test_concurrent_operations_are_ordered_by_what_they_are(tmp_path):
    """Two reads the engine ran at the same time keep one order however they started."""
    def ops(first: str) -> list[dict[str, Any]]:
        names = [first, "b" if first == "a" else "a"]
        return [{"op": "read", "pid": 1, "seq": i, "start_ns": 100 + i, "end_ns": 200, "owned_types": None,
                 "input": {"type": QUEUE, "identifier": {"QueueUrl": f"<endpoint>/<acct>/{n}"}},
                 "result": {}, "calls": []} for i, n in enumerate(names, 1)]

    _spool(tmp_path / "x", "k", ops("a"))
    _spool(tmp_path / "y", "k", ops("b"))
    assert recording.finalize(tmp_path / "x", "k", HEADER).read_text() == \
        recording.finalize(tmp_path / "y", "k", HEADER).read_text()


# --------------------------------------------------------------------------- the recorder, end to end


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    context = tmp_path / "context.json"
    context.write_text(json.dumps({"key": "k1", "test": HEADER["test"], "types": [QUEUE], "accounts": [ACCOUNT]}))
    return recording.Recorder(str(tmp_path / "out"), str(context))


def _client(recorder: recording.Recorder, service: str) -> tuple[Any, Stubber]:
    client = _session().create_client(service, region_name="eu-west-3", aws_access_key_id="x",
                                      aws_secret_access_key="y")
    recorder.attach(client)
    stub = Stubber(client)
    stub.activate()
    return client, stub


INSTANCE = {"partition": "aws", "account": ACCOUNT, "region": "eu-west-3"}


def test_the_recorder_writes_one_file_per_test(recorder, tmp_path):
    sqs, stub = _client(recorder, "sqs")
    url = f"https://sqs.eu-west-3.amazonaws.com/{ACCOUNT}/bdzt1a2b3c4d-q"
    stub.add_response("create_queue", {"QueueUrl": url})
    stub.add_client_error("get_queue_attributes", "AWS.SimpleQueueService.NonExistentQueue", "gone",
                          http_status_code=400)
    with recorder.operation("create", {"instance": INSTANCE, "type": QUEUE, "properties": {}}) as op:
        assert op is not None
        sqs.create_queue(QueueName="bdzt1a2b3c4d-q")
        with pytest.raises(Exception):  # noqa: B017 - the stubbed error
            sqs.get_queue_attributes(QueueUrl=url)
        op.result({"done": {"identifier": {"QueueUrl": url}}})
    # an operation on a type the test does not record, and calls outside any operation: nothing
    with recorder.operation("read", {"instance": INSTANCE, "type": "aws:AWS::S3::Bucket"}) as other:
        assert other is None
    path = recording.finalize(tmp_path / "out", "k1", HEADER)
    header, ops = recording.load(path)
    [create] = ops
    assert create["op"]["input"]["instance"]["account"] == "<acct>"
    assert create["calls"][0] == {"kind": "call", "n": 1, "service": "sqs", "operation": "CreateQueue",
                                  "params": {"QueueName": "bdzt00000001-q"},
                                  "output": {"QueueUrl": "https://sqs.eu-west-3.amazonaws.com/<acct>/bdzt00000001-q"}}
    assert create["calls"][1]["error"] == {"code": "AWS.SimpleQueueService.NonExistentQueue", "message": "gone",
                                           "http_status": 400}
    assert ACCOUNT not in path.read_text("utf-8")


def test_parameters_are_recorded_as_the_provider_passed_them(recorder, tmp_path):
    """Before botocore fills in an idempotency token: the replay compares what the mapping sent."""
    sm, stub = _client(recorder, "secretsmanager")
    stub.add_response("create_secret", {"ARN": "arn:aws:secretsmanager:eu-west-3:<acct>:secret:s", "Name": "s"})
    with recorder.operation("create", {"instance": INSTANCE, "type": QUEUE}) as op:
        sm.create_secret(Name="s", SecretString="hunter2")
        op.result({})
    [create] = recording.load(recording.finalize(tmp_path / "out", "k1", HEADER))[1]
    assert create["calls"][0]["params"] == {"Name": "s", "SecretString": recording.SENSITIVE}


@pytest.mark.parametrize("planted", [
    {"Description": f"made by {OTHER_ACCOUNT}"},
    {"Description": ACCESS_KEY_ID},
    {"Policy": PEM},
])
def test_a_planted_secret_refuses_the_file_and_nothing_is_written(recorder, tmp_path, planted):
    sqs, stub = _client(recorder, "sqs")
    stub.add_response("get_queue_attributes", {"Attributes": planted})
    with recorder.operation("read", {"instance": INSTANCE, "type": QUEUE, "identifier": {}}) as op:
        sqs.get_queue_attributes(QueueUrl="u")
        op.result({})
    spool = tmp_path / "out" / recording.SPOOL / "k1"
    assert not list(spool.glob("*.json")), "a refused operation never reaches the disk"
    assert str(next(iter(planted.values()))) not in "".join(p.read_text() for p in spool.iterdir())
    with pytest.raises(recording.Refused, match="refused by the scrub check"):
        recording.finalize(tmp_path / "out", "k1", HEADER)
    assert not list((tmp_path / "out").rglob("*.jsonl"))


def test_a_planted_secret_the_normalizing_would_not_hide_refuses_at_finalize(tmp_path):
    """The check runs again on the whole file, after the placeholders."""
    ops = _raw_ops("1f3a9c2e", "0b7e21", "gidsjhsll7zaqz23da5pixyfvy", "9" * 32, 1798004669, 10**18)
    ops[1]["calls"][0]["output"]["logGroups"][0]["kmsKeyId"] = f"arn:aws:kms:eu-west-3:{OTHER_ACCOUNT}:key/x"
    _spool(tmp_path, "k", ops)
    with pytest.raises(recording.Refused, match="12-digit"):
        recording.finalize(tmp_path, "k", HEADER)
    assert not list(tmp_path.rglob("*.jsonl"))


def test_the_provider_records_its_operations(tmp_path, monkeypatch):
    """``AwsCloud.cloud`` under BULDOZ_AWS_RECORD: the operation, its outcome, its calls."""
    from buldoz_aws.provider import BUNDLE
    from buldoz_provider.registry import Registry

    context = tmp_path / "context.json"
    context.write_text(json.dumps({"key": "k2", "test": HEADER["test"], "types": [QUEUE], "accounts": [ACCOUNT]}))
    monkeypatch.setenv(recording.RECORD_ENV, str(tmp_path / "out"))
    monkeypatch.setenv(recording.CONTEXT_ENV, str(context))
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "y")
    monkeypatch.setattr(recording, "_recorder", None)
    from buldoz_aws import generic
    from buldoz_aws.native import driver

    for module in (generic, driver):  # a recording process reads one object at a time: restored after
        monkeypatch.setattr(module, "READ_CONCURRENCY", module.READ_CONCURRENCY)
    cloud = AwsCloud(Registry(BUNDLE))
    sqs = cloud.clients(INSTANCE).get("sqs")
    stub = Stubber(sqs._client)
    stub.activate()
    stub.add_client_error("get_queue_attributes", "AWS.SimpleQueueService.NonExistentQueue", "gone",
                          http_status_code=400)
    url = f"https://sqs.eu-west-3.amazonaws.com/{ACCOUNT}/q"
    with pytest.raises(Exception) as raised:  # noqa: B017 - NotFound
        cloud.cloud("read", instance=INSTANCE, type=QUEUE, identifier={"QueueUrl": url})
    assert raised.value.error_class == "NotFound"
    [op] = recording.load(recording.finalize(tmp_path / "out", "k2", HEADER))[1]
    assert op["op"]["op"] == "read" and op["op"]["error"]["class"] == "NotFound"
    assert op["op"]["input"]["identifier"] == {"QueueUrl": "https://sqs.eu-west-3.amazonaws.com/<acct>/q"}
    assert [c["operation"] for c in op["calls"]] == ["GetQueueAttributes"]
    assert driver.READ_CONCURRENCY == generic.READ_CONCURRENCY == 1
    monkeypatch.setattr(recording, "_recorder", None)


def test_timestamps_are_the_vectors_form():
    when = dt.datetime(2026, 12, 23, 10, 0, 1, 500000, tzinfo=dt.UTC)
    assert recording.to_json({"t": when, "b": b"\x01"}) == {"t": {"$timestamp": "2026-12-23T10:00:01.5Z"},
                                                            "b": {"$bytes": "AQ=="}}


def test_file_names_travel_in_artifacts():
    assert recording.test_file_name("conformance/aws/test_matrix.py::test_kit[SQS.Queue-lifecycle]") == \
        "test_matrix.test_kit.SQS.Queue-lifecycle"
    assert recording.type_dir("aws:AWS::Logs::LogGroup") == Path("Logs/LogGroup")


def test_a_random_token_with_12_digits_in_a_row_is_no_account(recorder, tmp_path):
    """A client token (uuid4().hex) may hold 12 digits in a row: its placeholder does not
    (Floci run of 12-23: two kit tests refused before the check ran on placeholders)."""
    token = "ab" + "".join(str(d % 10) for d in range(1, 13)) + "c" * 18
    with recorder.operation("create", {"instance": INSTANCE, "type": QUEUE, "client_token": token}) as op:
        op.result({})
    [create] = recording.load(recording.finalize(tmp_path / "out", "k1", HEADER))[1]
    assert create["op"]["input"]["client_token"] == "0" * 31 + "1"


def test_members_keep_their_order():
    """A policy document's members go out in the order the program wrote them: the
    replay must send the same JSON text (Floci run of 12-23, IAM.Role)."""
    [line] = recording.normalize([{"input": {"Policy": {"Version": "2012-10-17", "Statement": []}, "a": 1}}])
    assert list(line["input"]["Policy"]) == ["Version", "Statement"] and list(line["input"]) == ["Policy", "a"]


def test_the_store_id_is_a_placeholder_whatever_its_shape():
    """The marker's value: a random base32 id may hold no digit (Floci run of 12-23), the
    nightly's is derived from its build id."""
    [line] = recording.normalize([{"tags": {"buldoz:managed-by": "gcbndnqzstmiwjspubzpvvhcre"},
                                   "Tags": [{"Key": "buldoz:managed-by", "Value": "gcbndnqzstmiwjspubzpvvhcre"},
                                            {"Key": "buldoz:managed-by", "Value": "nightly-build-42"}]}])
    assert line == {"tags": {"buldoz:managed-by": "0" * 25 + "1"},
                    "Tags": [{"Key": "buldoz:managed-by", "Value": "0" * 25 + "1"},
                             {"Key": "buldoz:managed-by", "Value": "0" * 25 + "2"}]}


def test_a_problem_never_shows_a_key_that_is_itself_the_secret():
    found = recording.problems({"map": {ACCESS_KEY_ID: "x"}})
    assert found == ["/map/<a key>: an access key id (AKIA…/ASIA…)"]


def test_a_floci_recording_never_replaces_a_real_one(tmp_path):
    ops = _raw_ops("1f3a9c2e", "0b7e21", "gidsjhsll7zaqz23da5pixyfvy", "9" * 32, 1798004669, 10**18)
    _spool(tmp_path, "real", ops)
    real = recording.finalize(tmp_path, "real", {**HEADER, "source": "aws"})
    before = real.read_text("utf-8")
    _spool(tmp_path, "floci", ops)
    with pytest.raises(recording.Refused, match="real-AWS recording"):
        recording.finalize(tmp_path, "floci", HEADER)
    assert real.read_text("utf-8") == before


def test_maps_come_out_in_key_order(recorder, tmp_path):
    """Their order on the wire varies (Floci's SQS attributes; a selector's markers from a
    protobuf map): sorted, a test recorded again gives the same file."""
    attributes = _model("sqs", "GetQueueAttributes").output_shape
    out = recording.scrub_shape({"Attributes": {"VisibilityTimeout": "30", "DelaySeconds": "0"}}, attributes)
    assert list(out["Attributes"]) == ["DelaySeconds", "VisibilityTimeout"]
    selector = {"by_owner": {"tags": {"buldoz:stack": "s", "buldoz:address": "a"}}}
    with recorder.operation("list", {"instance": INSTANCE, "type": QUEUE, "selector": selector}) as op:
        op.result({})
    [listed] = recording.load(recording.finalize(tmp_path / "out", "k1", HEADER))[1]
    assert list(listed["op"]["input"]["selector"]["by_owner"]["tags"]) == ["buldoz:address", "buldoz:stack"]
