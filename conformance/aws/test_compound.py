"""Engine 12 § A9 on Floci: an S3 bucket configured through the front-end's
compound property methods (conformance/fixtures/aws/compound.py) applies as
one resource, reads back as sent (an empty plan), and a rule added or a CORS
rule changed is an update of the bucket's lifecycle and cors steps; taking both
out of the program resets them (the steps' reset calls, engine 02 / 03). The IR
equal to the constructor form's: packages/buldoz-aws/tests/test_aws_methods.py.

S3 bucket configuration propagates for a while on real AWS (the run of 12-19
read the old lifecycle rules right after an update): the tests read S3 with
``eventually``; the provider's step read-back settles on the lifecycle rules
and the registry declares ``observe.lag``, so the next plans stay empty."""

from __future__ import annotations

import json
from typing import Any

from .conftest import botocore_client, eventually, finished

PROGRAM = "compound.py"


def _rules(name: str) -> dict[str, Any]:
    """The bucket's lifecycle rules by ID ({} when it has none)."""
    s3 = botocore_client("s3")
    try:
        return {r["ID"]: r for r in s3.get_bucket_lifecycle_configuration(Bucket=name)["Rules"]}
    except s3.exceptions.ClientError as err:
        assert err.response["Error"]["Code"] == "NoSuchLifecycleConfiguration", err
        return {}


def _cors(name: str) -> list[tuple[list[str], int]]:
    """The bucket's CORS rules as (methods, max age) ([] when it has none)."""
    s3 = botocore_client("s3")
    try:
        return [(c["AllowedMethods"], c.get("MaxAgeSeconds")) for c in s3.get_bucket_cors(Bucket=name)["CORSRules"]]
    except s3.exceptions.ClientError as err:
        assert err.response["Error"]["Code"] == "NoSuchCORSConfiguration", err
        return []


def test_bucket_configured_through_methods(aws_engine):
    name = f"site-{aws_engine.run_id}"
    try:
        created = finished(aws_engine.run(PROGRAM))
        assert [(a["address"], a["kind"]) for a in created["actions"]] == [("site", "create")]
        assert eventually(lambda: sorted(_rules(name)), ["logs", "uploads"]) == ["logs", "uploads"]
        rules = _rules(name)
        assert rules["logs"]["Filter"] == {"Prefix": "logs/"} and rules["logs"]["Expiration"] == {"Days": 30}
        assert rules["uploads"]["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 2}
        assert eventually(lambda: _cors(name), [(["GET", "HEAD"], 300)]) == [(["GET", "HEAD"], 300)]
        assert botocore_client("s3").get_bucket_versioning(Bucket=name)["Status"] == "Enabled"
        again = aws_engine.run(PROGRAM)["actions"]
        assert again == [], json.dumps(again, default=str)[:3000]  # read back as sent

        updated = finished(aws_engine.run(PROGRAM, case="update"))
        assert [(a["address"], a["kind"], sorted(a.get("steps") or [])) for a in updated["actions"]] == [
            ("site", "update", ["cors", "lifecycle"])]
        assert eventually(lambda: sorted(_rules(name)), ["logs", "tmp", "uploads"]) == ["logs", "tmp", "uploads"]
        assert eventually(lambda: _cors(name), [(["GET", "HEAD"], 600)]) == [(["GET", "HEAD"], 600)]
        again = aws_engine.run(PROGRAM, case="update")["actions"]
        assert again == [], json.dumps(again, default=str)[:3000]
    finally:
        finished(aws_engine.run(PROGRAM, case="empty"))
    assert not any(r.get("status") == "live" for r in aws_engine.state().values())


def test_removed_lifecycle_and_cors_are_reset(aws_engine):
    """Both properties applied by Buldoz, then taken out of the program: the plan
    updates the bucket's lifecycle and cors steps (their `reset`: the mapping's
    unset, DeleteBucketLifecycle / DeleteBucketCors); the bucket has neither
    after the apply, and versioning, still in the program, stays."""
    name = f"site-{aws_engine.run_id}"
    try:
        finished(aws_engine.run(PROGRAM))
        planned = aws_engine.run(PROGRAM, case="removed", plan_only=True)["actions"]
        assert [(a["address"], a["kind"], sorted(a.get("steps") or [])) for a in planned] == [
            ("site", "update", ["cors", "lifecycle"])], json.dumps(planned, default=str)[:3000]
        finished(aws_engine.run(PROGRAM, case="removed"))
        assert eventually(lambda: _rules(name), {}) == {}
        assert eventually(lambda: _cors(name), []) == []
        assert botocore_client("s3").get_bucket_versioning(Bucket=name)["Status"] == "Enabled"
        again = aws_engine.run(PROGRAM, case="removed")["actions"]
        assert again == [], json.dumps(again, default=str)[:3000]
    finally:
        finished(aws_engine.run(PROGRAM, case="empty"))
    assert not any(r.get("status") == "live" for r in aws_engine.state().values())
