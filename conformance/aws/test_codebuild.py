"""CodeBuild::Project through the engine (conformance/fixtures/aws/codebuild.py):
members removed from the program leave the project (mapping-format O-20), so
the next plan is empty. The type's own lifecycle: the matrix (test_matrix.py)."""

from __future__ import annotations

import json

from .conftest import botocore_client, finished

PROGRAM = "codebuild.py"


def _environment(run: str) -> dict:
    return botocore_client("codebuild").batch_get_projects(names=[f"cb-{run}"])["projects"][0]["environment"]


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
