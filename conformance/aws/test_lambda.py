"""Lambda's IAM consistency pair (registry consistency pair, EN-32), Floci only:
"role cannot be assumed" injected through the fault proxy, through
conformance/fixtures/aws/functions.py. The Lambda types themselves run in the
per-type matrix (test_matrix.py; samples/AWS/Lambda/)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from .conftest import finished, rewritten_bundle

PROGRAM = "functions.py"


# -- IAM eventual consistency (registry consistency pair, EN-32): Floci only ---------------------

ROLE_NOT_READY = "The role defined for the function cannot be assumed by Lambda."


def _creates(fe) -> list[int]:
    return [e["status"] for e in fe.proxy.log() if e["action"] == "CreateFunction"]


def test_function_right_after_its_role_is_retried(fault_engine):
    """Real AWS refuses a function whose role was created seconds before
    (InvalidParameterValueException, class Invalid). The Function entry's
    consistency pair on /Role retries it while the role is new from this run;
    Floci does not reproduce the failure, so the proxy injects it."""
    fe = fault_engine
    fe.proxy.error(400, {"service": "lambda", "action": "CreateFunction"}, code="InvalidParameterValueException",
                   message=ROLE_NOT_READY, times=2)
    try:
        finished(fe.run(PROGRAM))
        assert _creates(fe) == [400, 400, 201]
        assert fe.run(PROGRAM)["actions"] == []
    finally:
        fe.proxy.clear()
        finished(fe.run(PROGRAM, case="empty"))


def test_role_from_an_earlier_run_is_retried(fault_engine):
    """EN-56: the role was created by the previous run, seconds ago (its row's
    ``applied_at`` opens the pair's window, PT2M): the refusal real AWS gives a
    function replaced 37 s after its role was made is retried, as in one run."""
    fe = fault_engine
    try:
        finished(fe.run(PROGRAM, case="role"))
        fe.proxy.error(400, {"service": "lambda", "action": "CreateFunction"}, code="InvalidParameterValueException",
                       message=ROLE_NOT_READY, times=2)
        finished(fe.run(PROGRAM))
        assert _creates(fe) == [400, 400, 201]
    finally:
        fe.proxy.clear()
        finished(fe.run(PROGRAM, case="empty"))


# xdist (--dist loadgroup): the bundle is built once, on one worker
SHORT_WINDOW = pytest.mark.xdist_group("lambda-short-window-bundle")


@pytest.fixture(scope="session")
def short_window_bundle(tmp_path_factory) -> Path:
    """The AWS bundle with the Function's consistency pair on /Role shortened
    to one second (the engine's EN-56 counter-cases shorten it the same way)."""
    def short(entry: dict[str, Any]) -> None:
        entry["properties"]["/Role"]["consistency"]["for"] = "PT1S"

    return rewritten_bundle(tmp_path_factory.mktemp("short-window") / "bundle", "m7-short-window",
                            {"aws:AWS::Lambda::Function": short})


@SHORT_WINDOW
def test_same_error_with_an_old_role_is_not_retried(fault_engine, short_window_bundle):
    """With a role written longer ago than the pair's window, the same error is
    a real one: Invalid, reported at once (no retry); the next run creates the
    function."""
    fe = fault_engine
    fe.use_bundle(short_window_bundle)
    try:
        finished(fe.run(PROGRAM, case="role"))
        time.sleep(1.2)  # applied_at has second precision: its age is never under-estimated
        fe.proxy.error(400, {"service": "lambda", "action": "CreateFunction"},
                       code="InvalidParameterValueException", message=ROLE_NOT_READY)
        failed = fe.run(PROGRAM)
        statuses = {o["address"]: o["status"] for o in failed["outcomes"].values()}
        assert statuses["fn"] == "failed", failed["outcomes"]
        assert _creates(fe) == [400]
        finished(fe.run(PROGRAM))
        assert _creates(fe) == [400, 201]
    finally:
        fe.proxy.clear()
        finished(fe.run(PROGRAM, case="empty"))


# -- a throttled poll after the create (real AWS, run of 12-19) ---------------------------------


def test_a_mapping_whose_poll_is_throttled_is_created_once(fault_engine):
    """Real AWS 12-19: Lambda's shared control-plane quota throttled the
    ``GetEventSourceMapping`` poll that waits for a new mapping to settle. The
    create answered ``Throttled`` with the mapping made; the engine (and the
    contract kit) send a ``Throttled`` create again (05: it made nothing), and the
    second ``CreateEventSourceMapping`` met the first ("already exists"). A
    throttled poll is no answer: polled again, the mapping created once."""
    fe = fault_engine
    fe.proxy.error(429, {"service": "lambda", "action": "GetEventSourceMapping"}, times=2)
    try:
        finished(fe.run(PROGRAM))
        log = fe.proxy.log()
        assert [e["status"] for e in log if e["action"] == "GetEventSourceMapping"][:2] == [429, 429]
        assert len([e for e in log if e["action"] == "CreateEventSourceMapping"]) == 1
        fe.proxy.clear()
        assert fe.run(PROGRAM)["actions"] == []
    finally:
        fe.proxy.clear()
        finished(fe.run(PROGRAM, case="empty"))
