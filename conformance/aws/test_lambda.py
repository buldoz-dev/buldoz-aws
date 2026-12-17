"""Lambda's IAM consistency pair (registry consistency pair, EN-32), Floci only:
"role cannot be assumed" injected through the fault proxy, through
conformance/fixtures/aws/functions.py. The Lambda types themselves run in the
per-type matrix (test_matrix.py; samples/AWS/Lambda/)."""

from __future__ import annotations

from .conftest import finished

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


def test_same_error_with_an_old_role_is_not_retried(fault_engine):
    """With a role from an earlier run, the same error is a real one: Invalid,
    reported at once (no retry); the next run creates the function."""
    fe = fault_engine
    try:
        finished(fe.run(PROGRAM, case="role"))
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
