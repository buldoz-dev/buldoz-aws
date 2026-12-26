"""Engine 12 § A9 on Floci: an S3 bucket configured through the front-end's
compound property methods (conformance/fixtures/aws/compound.py) applies as
one resource, reads back as sent (an empty plan), and a rule added or a CORS
rule changed is an update of the bucket's lifecycle and cors steps; taking both
out of the program resets them (the steps' reset calls, engine 02 / 03). The IR
equal to the constructor form's: packages/buldoz-aws/tests/test_aws_methods.py.

S3 bucket configuration propagates for a while on real AWS: lifecycle reads
flap between the new rules, the old ones and NoSuchLifecycleConfiguration,
even after agreeing reads (runs of 12-19). So every S3 read here goes through
``eventually`` and the assertion is on the value it read, never on a second
read; an empty plan is asked again within the same window (a plan reading a
stale replica proposes the step again) before the run that must change
nothing. The provider's step read-back settles on the lifecycle rules, the
registry declares ``observe.lag``, and the engine keeps that read-back of the
rules, not the cors step's, which a replica may answer without them (engine
EN-58, nightly of 12-24: test_faults.py reproduces it on Floci)."""

from __future__ import annotations

import json
import time
from typing import Any

from .conftest import TARGET, botocore_client, eventually, finished

PROGRAM = "compound.py"
PATIENCE = 120.0 if TARGET == "aws" else 0.0  # how long real AWS may take to show a write


def _rules(name: str) -> dict[str, tuple[str, int | None, int | None]]:
    """The bucket's lifecycle rules by ID, as (prefix, expiration days, multipart
    upload abort days); {} when it has none (or a replica answers none yet)."""
    s3 = botocore_client("s3")
    try:
        rules = s3.get_bucket_lifecycle_configuration(Bucket=name)["Rules"]
    except s3.exceptions.ClientError as err:
        assert err.response["Error"]["Code"] == "NoSuchLifecycleConfiguration", err
        return {}
    return {r["ID"]: ((r.get("Filter") or {}).get("Prefix") or r.get("Prefix") or "",
                      (r.get("Expiration") or {}).get("Days"),
                      (r.get("AbortIncompleteMultipartUpload") or {}).get("DaysAfterInitiation")) for r in rules}


def _cors(name: str) -> list[tuple[list[str], int]]:
    """The bucket's CORS rules as (methods, max age) ([] when it has none)."""
    s3 = botocore_client("s3")
    try:
        return [(c["AllowedMethods"], c.get("MaxAgeSeconds")) for c in s3.get_bucket_cors(Bucket=name)["CORSRules"]]
    except s3.exceptions.ClientError as err:
        assert err.response["Error"]["Code"] == "NoSuchCORSConfiguration", err
        return []


def _versioning(name: str) -> str | None:
    return botocore_client("s3").get_bucket_versioning(Bucket=name).get("Status")


def _settled(read: Any, want: Any) -> None:
    got = eventually(read, want)
    assert got == want, f"read {got!r}, want {want!r}"


def _steps(actions: list[dict[str, Any]]) -> list[tuple[str, str, list[str]]]:
    return [(a["address"], a["kind"], sorted(a.get("steps") or [])) for a in actions]


def _plans(engine: Any, want: list[tuple[str, str, list[str]]], **config: Any) -> None:
    """The plan proposes ``want``, asked again while real AWS may still answer a
    stale replica (the engine plans from what it reads)."""
    deadline = time.monotonic() + PATIENCE
    while True:
        planned = engine.run(PROGRAM, plan_only=True, **config)["actions"]
        if _steps(planned) == want or time.monotonic() > deadline:
            break
        time.sleep(3)
    assert _steps(planned) == want, json.dumps(planned, default=str)[:3000]


def _no_change(engine: Any, **config: Any) -> None:
    """The plan is empty (``_plans``), then a run changes nothing."""
    _plans(engine, [], **config)
    again = engine.run(PROGRAM, **config)["actions"]
    assert again == [], json.dumps(again, default=str)[:3000]


def test_bucket_configured_through_methods(aws_engine):
    name = f"{aws_engine.run_id}-site"
    try:
        created = finished(aws_engine.run(PROGRAM))
        assert [(a["address"], a["kind"]) for a in created["actions"]] == [("site", "create")]
        _settled(lambda: _rules(name), {"logs": ("logs/", 30, None), "uploads": ("", None, 2)})
        _settled(lambda: _cors(name), [(["GET", "HEAD"], 300)])
        _settled(lambda: _versioning(name), "Enabled")
        _no_change(aws_engine)  # read back as sent

        updated = finished(aws_engine.run(PROGRAM, case="update"))
        assert _steps(updated["actions"]) == [("site", "update", ["cors", "lifecycle"])]
        _settled(lambda: _rules(name), {"logs": ("logs/", 30, None), "uploads": ("", None, 2),
                                        "tmp": ("tmp/", 1, None)})
        _settled(lambda: _cors(name), [(["GET", "HEAD"], 600)])
        _no_change(aws_engine, case="update")
    finally:
        finished(aws_engine.run(PROGRAM, case="empty"))
    assert not any(r.get("status") == "live" for r in aws_engine.state().values())


def test_removed_lifecycle_and_cors_are_reset(aws_engine):
    """Both properties applied by Buldoz, then taken out of the program: the plan
    updates the bucket's lifecycle and cors steps (their `reset`: the mapping's
    unset, DeleteBucketLifecycle / DeleteBucketCors); the bucket has neither
    after the apply, and versioning, still in the program, stays."""
    name = f"{aws_engine.run_id}-site"
    try:
        finished(aws_engine.run(PROGRAM))
        _settled(lambda: sorted(_rules(name)), ["logs", "uploads"])  # applied before it is taken out
        _plans(aws_engine, [("site", "update", ["cors", "lifecycle"])], case="removed")
        finished(aws_engine.run(PROGRAM, case="removed"))
        _settled(lambda: _rules(name), {})
        _settled(lambda: _cors(name), [])
        _settled(lambda: _versioning(name), "Enabled")
        _no_change(aws_engine, case="removed")
    finally:
        finished(aws_engine.run(PROGRAM, case="empty"))
    assert not any(r.get("status") == "live" for r in aws_engine.state().values())
