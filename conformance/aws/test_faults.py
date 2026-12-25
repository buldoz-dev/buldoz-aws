"""M3 fault scenarios (docs/plan/m3-cloudcontrol-faults.md): the real engine
drives the AWS provider against Floci through ``buldoz_faultproxy``, which
injects throttling, 5xx, lost responses, a failed tag call after a create,
and long-running Cloud Control operations (the engine SIGKILLed while one is
pending, then ``recover``).

Each test ends by destroying what it created (``what=none``): runs share one Floci.
"""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import adapter

from .conftest import botocore_client, rewritten_bundle

MARKER = "buldoz:managed-by"


def _decode(lro_token: str) -> dict[str, Any]:
    from buldoz_aws.cloudcontrol import decode_token
    return decode_token(lro_token)


def _converged(fe, **config: Any) -> None:
    planned = fe.run(plan_only=True, **config)
    assert planned["actions"] == [], json.dumps(planned["actions"], indent=1, default=str)[:3000]
    assert fe.open_entries() == []


def _destroy(fe, **config: Any) -> None:
    fe.proxy.clear()
    gone = fe.run(what="none", **config)
    assert gone["status"] == "finished", gone["message"]
    assert fe.state() == {}


def _queues(name: str) -> list[str]:
    urls = botocore_client("sqs").list_queues(QueueNamePrefix=name).get("QueueUrls") or []
    return [u for u in urls if u.rstrip("/").rsplit("/", 1)[1] == name]


def _queue_id(url: str) -> tuple[str, str]:
    """A queue URL's identity, (account, name): its host is the endpoint's business
    (a URL seen through the proxy or Cloud Control need not match the direct one)."""
    account, name = url.rstrip("/").rsplit("/", 2)[1:]
    return account, name


def _vpcs_of(fe) -> list[dict[str, Any]]:
    """VPCs carrying this store's ownership marker (one store per test)."""
    tags = {t["Key"]: t["Value"] for t in fe.state()["vpc"]["observed"].get("Tags") or []}
    out = botocore_client("ec2").describe_vpcs(Filters=[{"Name": f"tag:{MARKER}", "Values": [tags[MARKER]]}])
    return out["Vpcs"]


def _calls(fe, action: str) -> list[dict[str, Any]]:
    return [e for e in fe.proxy.log() if e["action"] == action]


# -- throttling and 5xx -------------------------------------------------------------------


def test_throttling_aimd_same_client_token(fault_engine):
    """429 ThrottlingException on Cloud Control's CreateResource: the engine's
    AIMD limiter backs the op family off, and every retry carries the same
    client token (05 § error taxonomy, Throttled)."""
    fe = fault_engine
    fe.proxy.error(429, {"service": "cloudcontrolapi", "action": "CreateResource"}, times=3)
    result = fe.run(api="cloudcontrol")
    assert result["status"] == "finished", result["message"]
    assert result["stats"]["throttled"] == 3
    rate = result["stats"]["rates"]["aws/sqs:mutate"]
    assert rate["throttles"] == 3 and rate["rate"] < rate["declared"]
    creates = _calls(fe, "CreateResource")
    assert [c["status"] for c in creates] == [429, 429, 429, 200]
    assert len({c["client_token"] for c in creates}) == 1 and creates[0]["client_token"]
    assert len(_queues(f"jobs-{fe.run_id}")) == 1
    _converged(fe, api="cloudcontrol")
    _destroy(fe, api="cloudcontrol")


def test_throttling_native_ec2(fault_engine):
    """EC2's RequestLimitExceeded on CreateVpc (query protocol): retried, one VPC."""
    fe = fault_engine
    fe.proxy.error(429, {"service": "ec2", "action": "CreateVpc"}, times=2)
    result = fe.run(what="vpc")
    assert result["status"] == "finished", result["message"]
    assert result["stats"]["throttled"] == 2
    assert result["stats"]["rates"]["aws/ec2:mutate"]["throttles"] == 2
    assert [c["status"] for c in _calls(fe, "CreateVpc")] == [429, 429, 200]
    assert len(_vpcs_of(fe)) == 1
    _converged(fe, what="vpc")
    _destroy(fe)


def test_5xx_transient_retries(fault_engine):
    """503 on the native CreateQueue, then 500 on Cloud Control's status reads:
    both Transient, retried within the action deadline."""
    fe = fault_engine
    fe.proxy.error(503, {"service": "sqs", "action": "CreateQueue"}, times=2)
    native = fe.run()
    assert native["status"] == "finished", native["message"]
    assert native["stats"]["retries"] == 2
    assert [c["status"] for c in _calls(fe, "CreateQueue")] == [503, 503, 200]
    _destroy(fe)

    fe.proxy.lro({"service": "cloudcontrolapi"}, polls=1)  # one status read before the real status
    fe.proxy.error(500, {"service": "cloudcontrolapi", "action": "GetResourceRequestStatus"}, times=2)
    cc = fe.run(api="cloudcontrol")
    assert cc["status"] == "finished", cc["message"]
    assert cc["stats"]["retries"] >= 2
    assert [c["status"] for c in _calls(fe, "GetResourceRequestStatus")][:2] == [500, 500]
    assert len(_queues(f"jobs-{fe.run_id}")) == 1
    _converged(fe, api="cloudcontrol")
    _destroy(fe, api="cloudcontrol")


# -- lost responses -------------------------------------------------------------------------


@pytest.mark.parametrize(("what", "api", "action"), [
    ("queue", "native", "CreateQueue"),
    ("vpc", "native", "CreateVpc"),  # no client token, no natural key: found by its ownership tags
    ("queue", "cloudcontrol", "CreateResource"),
    ("vpc", "cloudcontrol", "CreateResource"),
])
def test_connection_cut_after_create_no_duplicate(fault_engine, what, api, action):
    """The create reaches AWS, the response is lost (TCP reset): the engine
    looks for the first attempt's object before sending again (03 § Recover)
    and finds it — one object, no duplicate."""
    fe = fault_engine
    fe.proxy.reset({"action": action}, forward=True)
    result = fe.run(what=what, api=api)
    assert result["status"] == "finished", result["message"]
    calls = _calls(fe, action)
    assert calls[0]["status"] == "reset" and calls[0]["upstream_status"] == 200
    if what == "queue":
        assert len(_queues(f"jobs-{fe.run_id}")) == 1
    else:
        assert result["stats"]["identified_existing"] == 1
        assert len(calls) == 1  # found before a second create was sent
        assert len(_vpcs_of(fe)) == 1
    _converged(fe, what=what, api=api)
    _destroy(fe, api=api)


# -- create succeeded, tagging failed ----------------------------------------------------------


# xdist (--dist loadgroup): both users of the bundle on one worker, built once
LATE_TAG = pytest.mark.xdist_group("late-tag-bundle")


@pytest.fixture(scope="session")
def late_tag_bundle(tmp_path_factory) -> Path:
    """The AWS bundle with SQS as a create-then-tag type (no ``tag_on_create``),
    like AWS APIs that cannot tag in the create call. Built once per session:
    the tests only read it."""
    def late_tag(entry: dict[str, Any]) -> None:
        entry["ownership"]["tag_on_create"] = False

    return rewritten_bundle(tmp_path_factory.mktemp("late-tag") / "bundle", "m3-late-tag",
                            {"aws:AWS::SQS::Queue": late_tag})


@LATE_TAG
def test_cut_between_create_and_tag_transient(fault_engine, late_tag_bundle):
    """CreateQueue succeeds, the TagQueue that follows is cut: the retry finds
    the untagged queue by its natural key, tags it — one queue, owned."""
    fe = fault_engine
    fe.use_bundle(late_tag_bundle)
    fe.proxy.reset({"service": "sqs", "action": "TagQueue"})
    result = fe.run()
    assert result["status"] == "finished", result["message"]
    assert _calls(fe, "TagQueue")[0]["status"] == "reset"
    urls = _queues(f"jobs-{fe.run_id}")
    assert len(urls) == 1
    tags = botocore_client("sqs").list_queue_tags(QueueUrl=urls[0]).get("Tags") or {}
    assert tags.get("buldoz:address") == "jobs"
    _converged(fe)
    _destroy(fe)


@LATE_TAG
def test_cut_between_create_and_tag_persistent(fault_engine, late_tag_bundle):
    """TagQueue keeps failing (AccessDenied, never retried): the engine keeps
    the created queue in its row (03 § Create-then-tag) instead of leaking it;
    once tagging works again, the next run restores the missing markers."""
    fe = fault_engine
    fe.use_bundle(late_tag_bundle)
    fe.proxy.error(403, {"service": "sqs", "action": "TagQueue"}, code="AccessDenied", times=-1)
    failed = fe.run()
    assert failed["status"] != "finished"
    urls = _queues(f"jobs-{fe.run_id}")
    assert len(urls) == 1
    row = fe.state()["jobs"]
    assert _queue_id(row["observed"]["QueueUrl"]) == _queue_id(urls[0])  # recorded, not leaked
    assert not (botocore_client("sqs").list_queue_tags(QueueUrl=urls[0]).get("Tags") or {})

    fe.proxy.clear()
    healed = fe.run()
    assert healed["status"] == "finished", healed["message"]
    assert len(_queues(f"jobs-{fe.run_id}")) == 1
    tags = botocore_client("sqs").list_queue_tags(QueueUrl=urls[0]).get("Tags") or {}
    assert tags.get("buldoz:address") == "jobs"
    _converged(fe)
    _destroy(fe)


# -- long-running operation, engine SIGKILLed while pending -----------------------------------------


def _kill_group(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _crash_while_pending(fe, action: str, **config: Any) -> str:
    """Run the engine as its own process with Cloud Control held in progress;
    SIGKILL it once it has journaled the LRO token and polled it. Returns the
    Cloud Control request token."""
    rule = fe.proxy.lro({"service": "cloudcontrolapi"})
    fe.jobs += 1
    proc = adapter.engine_process("run", fe.job({"lease_ttl": 0.6}, **config), str(fe.tmp / f"job{fe.jobs}.json"))
    try:
        event = fe.proxy.wait(90)
        assert event is not None and event["action"] == action, event
        token = event["request_token"]
        deadline = time.monotonic() + 60
        # The engine polls only after journaling the token (execute.py: journal, sleep, poll).
        while not any(e["action"] == "GetResourceRequestStatus" and e["request_token"] == token
                      for e in fe.proxy.log()):
            assert proc.poll() is None, proc.communicate()[1].decode()[-3000:]
            assert time.monotonic() < deadline, "the engine never polled the LRO"
            time.sleep(0.05)
    finally:
        _kill_group(proc)
        proc.communicate(timeout=30)
    assert proc.returncode == -signal.SIGKILL
    fe.proxy.release(rule)
    return token


@pytest.mark.parametrize("op", ["create", "delete"])
def test_lro_crash_recover_polls_same_token(fault_engine, op):
    """EN-24/25 on AWS: the engine dies while a Cloud Control operation is
    pending; ``recover`` polls the journaled request token (the same one) and
    finishes the operation — no duplicate, nothing lost, plan empty."""
    fe = fault_engine
    name = f"jobs-{fe.run_id}"
    if op == "delete":
        assert fe.run(api="cloudcontrol")["status"] == "finished"
    config = {"api": "cloudcontrol", **({"what": "none"} if op == "delete" else {})}
    action = "CreateResource" if op == "create" else "DeleteResource"
    token = _crash_while_pending(fe, action, **config)

    (entry,) = fe.open_entries()
    assert entry["op"] == op and entry["status"] == "pending"
    assert _decode(entry["lro_token"])["request_token"] == token

    since = fe.proxy.log()[-1]["seq"]
    report = fe.recover(**config)
    polls = [e for e in fe.proxy.log(since) if e["action"] == "GetResourceRequestStatus"]
    assert polls and {e["request_token"] for e in polls} == {token}
    assert not [e for e in fe.proxy.log(since) if e["action"] in ("CreateResource", "DeleteResource")]
    assert fe.open_entries() == [], report
    if op == "create":
        assert fe.state()["jobs"]["status"] == "live"
        assert len(_queues(name)) == 1
    else:
        assert fe.state() == {}
        assert _queues(name) == []
    _converged(fe, **config)
    if op == "create":
        _destroy(fe, api="cloudcontrol")


def test_lro_token_unknown_falls_back_to_identify(fault_engine):
    """A journaled token Cloud Control no longer knows (request history
    expired): ``poll`` answers NotFound and ``recover`` identifies the object
    by its ownership tags instead. A VPC: identifying by tags lists the type
    through Cloud Control (``ListResources``), which Floci has for VPCs, not queues."""
    fe = fault_engine
    token = _crash_while_pending(fe, "CreateResource", what="vpc", api="cloudcontrol")
    fe.proxy.error(400, {"service": "cloudcontrolapi", "action": "GetResourceRequestStatus"},
                   code="RequestTokenNotFoundException", times=-1)
    fe.recover(what="vpc", api="cloudcontrol")
    assert any(e["request_token"] == token and e["status"] == 400 for e in _calls(fe, "GetResourceRequestStatus"))
    assert fe.open_entries() == []
    assert fe.state()["vpc"]["status"] == "live"
    assert len(_vpcs_of(fe)) == 1
    fe.proxy.clear()
    _converged(fe, what="vpc", api="cloudcontrol")
    _destroy(fe, api="cloudcontrol")


# S3 lifecycle reads flap on real AWS for minutes after a put (new rules, old rules,
# NoSuchLifecycleConfiguration; runs of 12-19). The provider's step read-back settles,
# the registry declares observe.lag, and since engine d336d29 (buldoz#35, EN-57) a
# later run's refresh reads a lagging row again while it looks stale within the lag of
# its last apply, instead of planning it as drift.


def test_a_stale_lifecycle_read_after_an_apply_is_not_drift(fault_engine):
    """A no-op run right after an apply whose refresh reads the bucket's lifecycle
    rules from a replica that has none yet (one NoSuchLifecycleConfiguration
    injected, the next read current) changes nothing."""
    fe = fault_engine
    try:
        applied = fe.run("compound.py")
        assert applied["status"] == "finished", applied["message"]
        since = len(fe.proxy.log())
        fe.proxy.error(404, {"service": "s3", "action": "GetBucketLifecycle"}, code="NoSuchLifecycleConfiguration",
                       message="stale replica (injected)", times=1)
        again = fe.run("compound.py")
        assert any(e["action"] == "GetBucketLifecycle" and e.get("status") == 404 for e in fe.proxy.log(since))
        assert again["status"] == "finished", again["message"]
        assert again["actions"] == [], json.dumps(again["actions"], default=str)[:2000]
    finally:
        fe.proxy.clear()
        gone = fe.run("compound.py", case="empty")
        assert gone["status"] == "finished", gone["message"]


def test_a_lifecycle_read_back_none_by_the_cors_step_is_not_kept(fault_engine):
    """The nightly of 12-24: an update of both steps (lifecycle, then cors) whose
    cors step read the bucket back while a replica answered
    NoSuchLifecycleConfiguration. That read was the row's observation (a
    perpetual-diff suspect "provider returned None"), so the next run's stale
    read of no rules matched it, was not read again (EN-57) and the plan reverted
    the lifecycle step. Since engine EN-58 the row keeps the lifecycle step's own
    read-back: no suspect, and the no-op run that reads none once reads again and
    changes nothing. The injected answer goes to the first GetBucketLifecycle
    after PutBucketCors (held until the rule is in place): the cors step's
    read-back."""
    fe = fault_engine
    stale = {"service": "s3", "action": "GetBucketLifecycle"}
    try:
        applied = fe.run("compound.py")
        assert applied["status"] == "finished", applied["message"]
        held = fe.proxy.hold({"service": "s3", "action": "PutBucketCors"}, when="after")
        updated: dict[str, Any] = {}
        run = threading.Thread(target=lambda: updated.update(fe.run("compound.py", case="update")))
        run.start()
        event = fe.proxy.wait(120)
        assert event is not None and event["action"] == "PutBucketCors", event
        since = fe.proxy.log()[-1]["seq"]
        fe.proxy.error(404, stale, code="NoSuchLifecycleConfiguration", message="stale replica (injected)", times=1)
        fe.proxy.release(held)
        run.join(300)
        assert not run.is_alive(), "the update run did not finish"
        assert updated["status"] == "finished", updated["message"]
        assert [(a["address"], sorted(a["steps"])) for a in updated["actions"]] == [("site", ["cors", "lifecycle"])]
        assert [e for e in fe.proxy.log(since) if e["action"] == "GetBucketLifecycle" and e.get("status") == 404]
        assert updated["suspects"] == [], updated["suspects"]
        assert fe.state()["site"]["observed"]["LifecycleConfiguration"]["Rules"][-1]["Id"] == "tmp"

        since = fe.proxy.log()[-1]["seq"]
        fe.proxy.error(404, stale, code="NoSuchLifecycleConfiguration", message="stale replica (injected)", times=1)
        again = fe.run("compound.py", case="update")
        assert [e for e in fe.proxy.log(since) if e["action"] == "GetBucketLifecycle" and e.get("status") == 404]
        assert again["status"] == "finished", again["message"]
        assert again["actions"] == [], json.dumps(again["actions"], default=str)[:2000]
    finally:
        fe.proxy.clear()
        gone = fe.run("compound.py", case="empty")
        assert gone["status"] == "finished", gone["message"]
