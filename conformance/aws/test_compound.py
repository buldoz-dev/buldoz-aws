"""Engine 12 § A9 on Floci: an S3 bucket configured through the front-end's
compound property methods (conformance/fixtures/aws/compound.py) applies as
one resource, reads back as sent (an empty plan), and a rule added or a CORS
rule changed is an update of the bucket's lifecycle and cors steps; taking both
out of the program resets them (the steps' reset calls, engine 02 / 03). The IR equal to
the constructor form's: packages/buldoz-aws/tests/test_aws_methods.py."""

from __future__ import annotations

import json

import pytest

from .conftest import botocore_client, finished

PROGRAM = "compound.py"


def _s3(run: str) -> tuple[dict, dict, list]:
    s3 = botocore_client("s3")
    name = f"site-{run}"
    rules = {r["ID"]: r for r in s3.get_bucket_lifecycle_configuration(Bucket=name)["Rules"]}
    return s3.get_bucket_versioning(Bucket=name), rules, s3.get_bucket_cors(Bucket=name)["CORSRules"]


def test_bucket_configured_through_methods(aws_engine):
    run = aws_engine.run_id
    try:
        created = finished(aws_engine.run(PROGRAM))
        assert [(a["address"], a["kind"]) for a in created["actions"]] == [("site", "create")]
        versioning, rules, cors = _s3(run)
        assert versioning["Status"] == "Enabled"
        assert sorted(rules) == ["logs", "uploads"]
        assert rules["logs"]["Filter"] == {"Prefix": "logs/"} and rules["logs"]["Expiration"] == {"Days": 30}
        assert rules["uploads"]["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 2}
        assert [(c["AllowedMethods"], c["MaxAgeSeconds"]) for c in cors] == [(["GET", "HEAD"], 300)]
        again = aws_engine.run(PROGRAM)["actions"]
        assert again == [], json.dumps(again, default=str)[:3000]  # read back as sent

        updated = finished(aws_engine.run(PROGRAM, case="update"))
        assert [(a["address"], a["kind"], sorted(a.get("steps") or [])) for a in updated["actions"]] == [
            ("site", "update", ["cors", "lifecycle"])]
        _, rules, cors = _s3(run)
        assert sorted(rules) == ["logs", "tmp", "uploads"] and [c["MaxAgeSeconds"] for c in cors] == [600]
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
    run = aws_engine.run_id
    s3 = botocore_client("s3")
    name = f"site-{run}"
    try:
        finished(aws_engine.run(PROGRAM))
        planned = aws_engine.run(PROGRAM, case="removed", plan_only=True)["actions"]
        assert [(a["address"], a["kind"], sorted(a.get("steps") or [])) for a in planned] == [
            ("site", "update", ["cors", "lifecycle"])], json.dumps(planned, default=str)[:3000]
        finished(aws_engine.run(PROGRAM, case="removed"))
        for read, code in ((s3.get_bucket_lifecycle_configuration, "NoSuchLifecycleConfiguration"),
                           (s3.get_bucket_cors, "NoSuchCORSConfiguration")):
            with pytest.raises(s3.exceptions.ClientError) as gone:
                read(Bucket=name)
            assert gone.value.response["Error"]["Code"] == code
        assert s3.get_bucket_versioning(Bucket=name)["Status"] == "Enabled"
        again = aws_engine.run(PROGRAM, case="removed")["actions"]
        assert again == [], json.dumps(again, default=str)[:3000]
    finally:
        finished(aws_engine.run(PROGRAM, case="empty"))
    assert not any(r.get("status") == "live" for r in aws_engine.state().values())
