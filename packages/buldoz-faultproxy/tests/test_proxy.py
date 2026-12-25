"""Unit tests of the fault proxy against a tiny local upstream."""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from buldoz_faultproxy import FaultClient, FaultProxy

AUTH = "AWS4-HMAC-SHA256 Credential=test/20261213/eu-west-3/{svc}/aws4_request, SignedHeaders=host, Signature=x"


class Upstream:
    """Counts requests; answers JSON, Cloud Control-shaped for CloudApiService."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bytes]] = []
        upstream = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: Any) -> None:
                return

            def _go(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                upstream.calls.append((self.command, self.path, body))
                target = self.headers.get("X-Amz-Target", "")
                if target.startswith("CloudApiService."):
                    action = target.split(".")[1]
                    req = json.loads(body or b"{}")
                    token = req.get("RequestToken", "tok-1")
                    op = {"CreateResource": "CREATE", "DeleteResource": "DELETE"}.get(action, "CREATE")
                    out = {"ProgressEvent": {"RequestToken": token, "Operation": op, "OperationStatus": "SUCCESS",
                                             "Identifier": "id-1", "TypeName": "AWS::SQS::Queue"}}
                else:
                    out = {"ok": True, "n": len(upstream.calls)}
                data = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _go  # noqa: N815

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"


@pytest.fixture
def env() -> Iterator[tuple[Upstream, FaultProxy, FaultClient]]:
    up = Upstream()
    proxy = FaultProxy(up.url).start()
    yield up, proxy, FaultClient(proxy.url)
    proxy.stop()
    up.server.shutdown()


def call(proxy: FaultProxy, svc: str, target: str | None = None, *, method: str = "POST", path: str = "/",
         body: bytes = b"{}", form: str | None = None) -> tuple[int, dict[str, str], bytes]:
    host, port = proxy.url.removeprefix("http://").split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=10)
    headers = {"Authorization": AUTH.format(svc=svc)}
    if target:
        headers["X-Amz-Target"] = target
        headers["Content-Type"] = "application/x-amz-json-1.0"
    if form is not None:
        body = form.encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


def test_passthrough_and_log(env):
    up, proxy, fc = env
    status, _, body = call(proxy, "sqs", "AmazonSQS.CreateQueue")
    assert status == 200 and json.loads(body)["ok"]
    (entry,) = fc.log()
    assert (entry["service"], entry["action"], entry["status"], entry["fault"]) == ("sqs", "CreateQueue", 200, None)
    assert len(up.calls) == 1


def test_error_json_times_and_skip(env):
    up, proxy, fc = env
    fc.error(429, {"service": "sqs", "action": "CreateQueue"}, times=2, skip=1)
    statuses = [call(proxy, "sqs", "AmazonSQS.CreateQueue")[0] for _ in range(4)]
    assert statuses == [200, 429, 429, 200]
    status, headers, body = call(proxy, "sqs", "AmazonSQS.CreateQueue")
    assert status == 200
    assert len(up.calls) == 3  # the two errors never reached the upstream
    fc.error(429, {"action": "CreateQueue"})
    status, headers, body = call(proxy, "sqs", "AmazonSQS.CreateQueue")
    assert headers["x-amzn-ErrorType"] == "ThrottlingException"
    assert json.loads(body)["__type"] == "ThrottlingException"


def test_error_bodies_per_protocol(env):
    _, proxy, fc = env
    fc.error(503, {"service": "ec2"})
    status, _, body = call(proxy, "ec2", form="Action=CreateVpc&Version=2016-11-15")
    assert status == 503 and b"<Code>Unavailable</Code>" in body and b"<Errors>" in body
    fc.error(500, {"service": "iam", "action": "CreateRole"}, code="ServiceFailure")
    status, _, body = call(proxy, "iam", form="Action=CreateRole")
    assert b"<ErrorResponse>" in body and b"ServiceFailure" in body
    fc.error(503, {"service": "s3", "action": "PutBucketTagging"})
    status, _, body = call(proxy, "s3", method="PUT", path="/bucket-a?tagging", body=b"<Tagging/>")
    assert status == 503 and body.startswith(b"<Error><Code>SlowDown")


def test_rest_json_lambda(env):
    """Lambda speaks REST-JSON: the action comes from method + path, errors are JSON."""
    _, proxy, fc = env
    call(proxy, "lambda", method="POST", path="/2015-03-31/functions", body=b"{}")
    call(proxy, "lambda", method="GET", path="/2015-03-31/functions/fn-a", body=b"")
    call(proxy, "lambda", method="GET", path="/2015-03-31/functions/fn-a/configuration", body=b"")
    call(proxy, "lambda", method="PUT", path="/2015-03-31/functions/fn-a/code", body=b"{}")
    call(proxy, "lambda", method="POST", path="/2017-03-31/tags/arn%3Aaws%3Alambda", body=b"{}")
    call(proxy, "lambda", method="GET", path="/2015-03-31/functions/?MaxItems=50", body=b"")
    call(proxy, "lambda", method="POST", path="/2015-03-31/functions/fn-a/policy", body=b"{}")
    call(proxy, "lambda", method="DELETE", path="/2015-03-31/functions/fn-a/policy/sid-1", body=b"")
    call(proxy, "lambda", method="PUT", path="/2017-10-31/functions/fn-a/concurrency", body=b"{}")
    call(proxy, "lambda", method="POST", path="/2015-03-31/event-source-mappings/", body=b"{}")
    call(proxy, "lambda", method="PUT", path="/2015-03-31/event-source-mappings/0f1e", body=b"{}")
    assert [e["action"] for e in fc.log()] == ["CreateFunction", "GetFunction", "GetFunctionConfiguration",
                                              "UpdateFunctionCode", "TagResource", "ListFunctions",
                                              "AddPermission", "RemovePermission", "PutFunctionConcurrency",
                                              "CreateEventSourceMapping", "UpdateEventSourceMapping"]
    fc.error(400, {"service": "lambda", "action": "CreateFunction"}, code="InvalidParameterValueException",
             message="The role defined for the function cannot be assumed by Lambda.")
    status, headers, body = call(proxy, "lambda", method="POST", path="/2015-03-31/functions", body=b"{}")
    assert status == 400 and headers["x-amzn-ErrorType"] == "InvalidParameterValueException"
    assert json.loads(body)["Message"].startswith("The role defined")
    fc.error(429, {"service": "lambda"})
    status, headers, _ = call(proxy, "lambda", method="GET", path="/2015-03-31/functions/fn-a", body=b"")
    assert status == 429 and headers["x-amzn-ErrorType"] == "TooManyRequestsException"


def test_s3_action_names(env):
    _, proxy, fc = env
    call(proxy, "s3", method="PUT", path="/b1", body=b"")
    call(proxy, "s3", method="PUT", path="/b1?tagging", body=b"")
    call(proxy, "s3", method="PUT", path="/b1?cors", body=b"")
    call(proxy, "s3", method="DELETE", path="/b1", body=b"")
    assert [e["action"] for e in fc.log()] == ["CreateBucket", "PutBucketTagging", "PutBucketCors", "DeleteBucket"]


def test_reset_before_and_after_forward(env):
    up, proxy, fc = env
    fc.reset({"action": "CreateQueue"})
    with pytest.raises((ConnectionError, http.client.HTTPException)):
        call(proxy, "sqs", "AmazonSQS.CreateQueue")
    assert len(up.calls) == 0
    fc.reset({"action": "CreateQueue"}, forward=True)
    with pytest.raises((ConnectionError, http.client.HTTPException)):
        call(proxy, "sqs", "AmazonSQS.CreateQueue")
    assert len(up.calls) == 1  # applied upstream, answer lost
    assert [e["status"] for e in fc.log()] == ["reset", "reset"]


def test_error_after_forward(env):
    up, proxy, fc = env
    fc.error(500, {"action": "TagQueue"}, forward=True)
    assert call(proxy, "sqs", "AmazonSQS.TagQueue")[0] == 500
    assert len(up.calls) == 1


def test_hold_until_released(env):
    up, proxy, fc = env
    rule = fc.hold({"action": "CreateQueue"})
    result: dict[str, Any] = {}
    t = threading.Thread(target=lambda: result.setdefault("r", call(proxy, "sqs", "AmazonSQS.CreateQueue")))
    t.start()
    event = fc.wait(5)
    assert event and event["kind"] == "hold" and event["action"] == "CreateQueue"
    assert len(up.calls) == 1 and "r" not in result  # applied, answer withheld
    fc.release(rule)
    t.join(5)
    assert result["r"][0] == 200


def test_wait_times_out(env):
    _, _, fc = env
    assert fc.wait(0.2) is None


def test_lro_hold_polls_then_real_status(env):
    _, proxy, fc = env
    fc.lro(polls=2)
    _, _, body = call(proxy, "cloudcontrolapi", "CloudApiService.CreateResource",
                      body=json.dumps({"TypeName": "AWS::SQS::Queue", "ClientToken": "c1"}).encode())
    event = json.loads(body)["ProgressEvent"]
    assert event["OperationStatus"] == "IN_PROGRESS" and "Identifier" not in event
    ev = fc.wait(2)
    assert ev and ev["kind"] == "lro" and ev["request_token"] == "tok-1"
    poll = json.dumps({"RequestToken": "tok-1"}).encode()
    seen = [json.loads(call(proxy, "cloudcontrolapi", "CloudApiService.GetResourceRequestStatus", body=poll)[2])
            ["ProgressEvent"]["OperationStatus"] for _ in range(3)]
    assert seen == ["IN_PROGRESS", "IN_PROGRESS", "SUCCESS"]
    tokens = {e["request_token"] for e in fc.log()}
    assert tokens == {"tok-1"}
    assert fc.log()[0]["client_token"] == "c1"


def test_lro_until_released(env):
    _, proxy, fc = env
    rule = fc.lro()
    poll = json.dumps({"RequestToken": "t9"}).encode()
    for _ in range(3):
        _, _, b = call(proxy, "cloudcontrolapi", "CloudApiService.GetResourceRequestStatus", body=poll)
        assert json.loads(b)["ProgressEvent"]["OperationStatus"] == "IN_PROGRESS"
    fc.release(rule)
    _, _, b = call(proxy, "cloudcontrolapi", "CloudApiService.GetResourceRequestStatus", body=poll)
    assert json.loads(b)["ProgressEvent"]["OperationStatus"] == "SUCCESS"


def test_control_rejects_bad_rule(env):
    _, _, fc = env
    with pytest.raises(Exception, match="400"):
        fc.add({"kind": "explode"})
    with pytest.raises(Exception, match="400"):
        fc.add({"kind": "error"}, {"colour": "red"})


def test_rest_json_scheduler(env):
    """Review 12-18, finding 20: Scheduler speaks REST-JSON too; its faults went out
    as XML bodies botocore could not read, and its actions had no names."""
    _, proxy, fc = env
    call(proxy, "scheduler", method="POST", path="/schedules/s-1", body=b"{}")
    call(proxy, "scheduler", method="GET", path="/schedules/s-1?groupName=default", body=b"")
    call(proxy, "scheduler", method="PUT", path="/schedules/s-1", body=b"{}")
    call(proxy, "scheduler", method="DELETE", path="/schedules/s-1?groupName=default", body=b"")
    call(proxy, "scheduler", method="GET", path="/schedules?ScheduleGroup=default", body=b"")
    assert [e["action"] for e in fc.log()] == ["CreateSchedule", "GetSchedule", "UpdateSchedule", "DeleteSchedule",
                                              "ListSchedules"]
    fc.error(409, {"service": "scheduler", "action": "UpdateSchedule"}, code="ConflictException")
    status, headers, body = call(proxy, "scheduler", method="PUT", path="/schedules/s-1", body=b"{}")
    assert status == 409 and headers["x-amzn-ErrorType"] == "ConflictException" and json.loads(body)["Message"]


def test_error_messages_are_escaped_in_xml(env):
    _, proxy, fc = env
    fc.error(400, {"service": "iam"}, code="ValidationError", message="a <b> & 'c'")
    _, _, body = call(proxy, "iam", form="Action=CreateRole")
    assert b"<Message>a &lt;b&gt; &amp; 'c'</Message>" in body


def test_an_upstream_that_refuses_or_resets_is_a_bad_gateway():
    """A refused or reset upstream connection is answered 502 and logged as the
    upstream's failure, not as the client gone."""
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()  # nothing listens there: refused
    proxy = FaultProxy(f"http://127.0.0.1:{port}").start()
    try:
        status, headers, body = call(proxy, "sqs", "AmazonSQS.CreateQueue")
        assert status == 502 and json.loads(body)["__type"] == "BadGateway"
        (entry,) = FaultClient(proxy.url).log()
        assert entry["status"] == 502 and "ConnectionRefusedError" in entry["upstream_error"]
    finally:
        proxy.stop()
