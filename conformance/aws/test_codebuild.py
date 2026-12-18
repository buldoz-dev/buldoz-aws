"""CodeBuild::Project through the engine (conformance/fixtures/aws/codebuild.py):
members removed from the program leave the project (mapping-format O-20), so
the next plan is empty. The type's own lifecycle: the matrix (test_matrix.py)."""

from __future__ import annotations

import json

from .conftest import botocore_client, finished

PROGRAM = "codebuild.py"


def _project(run: str) -> dict:
    return botocore_client("codebuild").batch_get_projects(names=[f"cb-{run}"])["projects"][0]


def _environment(run: str) -> dict:
    return _project(run)["environment"]


def _removed_alone(aws_engine, before: str, after: str) -> None:
    """``before`` (applied) converged, then ``after`` (one nested member
    removed, nothing else in its property changed): one update, an empty plan."""
    assert aws_engine.run(PROGRAM, case=before)["actions"] == []
    updated = aws_engine.run(PROGRAM, case=after)
    finished(updated)
    assert [(a["address"], a["kind"]) for a in updated["actions"]] == [("build", "update")]
    again = aws_engine.run(PROGRAM, case=after)["actions"]
    assert again == [], json.dumps(again, default=str)[:3000]


def test_removed_variable_and_privileged_mode_leave_the_project(aws_engine):
    run = aws_engine.run_id
    try:
        finished(aws_engine.run(PROGRAM))
        env = _environment(run)
        assert env["privilegedMode"] is True
        assert [v["name"] for v in env["environmentVariables"]] == ["STAGE", "LEVEL"]
        assert aws_engine.run(PROGRAM)["actions"] == []

        updated = aws_engine.run(PROGRAM, case="update")
        finished(updated)
        assert [(a["address"], a["kind"]) for a in updated["actions"]] == [("build", "update")]
        env = _environment(run)
        assert not env.get("privilegedMode")  # back to the API's default
        assert [v["name"] for v in env["environmentVariables"]] == ["STAGE"]
        again = aws_engine.run(PROGRAM, case="update")["actions"]
        assert again == [], json.dumps(again, default=str)[:3000]
    finally:
        finished(aws_engine.run(PROGRAM, case="empty"))


def test_every_variable_removed_alone_leaves_the_project(aws_engine):
    """O-20, shell part: the variables removed with nothing else changed in
    Environment were laid back from the project (a member the program does not
    name is another's) and the update sent nothing. The applied inputs
    (Prior.applied) name them: removed, sent without them."""
    run = aws_engine.run_id
    try:
        finished(aws_engine.run(PROGRAM, case="vars"))
        assert len(_environment(run)["environmentVariables"]) == 2
        _removed_alone(aws_engine, "vars", "no-vars")
        assert not _environment(run).get("environmentVariables")
    finally:
        finished(aws_engine.run(PROGRAM, case="empty"))


def test_source_location_removed_alone_leaves_the_project(aws_engine):
    """O-20, shell part: only Source.Location removed (an S3 source)."""
    run = aws_engine.run_id
    try:
        finished(aws_engine.run(PROGRAM, case="s3"))
        assert _project(run)["source"]["location"] == f"bdzt-src-{run}/src.zip"
        _removed_alone(aws_engine, "s3", "s3-no-location")
        source = _project(run)["source"]
        assert source["type"] == "S3" and not source.get("location"), source
    finally:
        finished(aws_engine.run(PROGRAM, case="empty"))
