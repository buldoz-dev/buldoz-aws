"""deploy.py with a fake bdz, a fake S3 listing and a fake GitHub API (no
network). The real flow on Floci (CloudFormation bootstrap + bdz) is in
docs/plan/m4-real-aws.md § Checks."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import deploy
import pytest
import report

REPO = "buldoz-dev/buldoz-aws"
SHA, ENGINE = "c" * 40, "d" * 40
STORE = "s3://buldoz-bootstrap-state-123456789012/test-infra?region=eu-west-1"

PLAN_HASH = "sha256:abababababababababababababababababababababababababababababababab"


class FakeS3:
    def __init__(self, keys: int):
        self.keys, self.calls = keys, []

    def list_objects_v2(self, **kwargs):
        self.calls.append(kwargs)
        return {"KeyCount": self.keys}


class FakeBdz:
    """Answers the commands deploy.py runs, as ``bdz --json`` does."""

    def __init__(self, actions=(), *, plan_exit=0, apply_exit=0, blocked=()):
        self.actions = [{"id": f"a{i}", "kind": k, "address": a, "type": "aws:T"}
                        for i, (k, a) in enumerate(actions, 1)]
        self.plan_exit, self.apply_exit, self.blocked = plan_exit, apply_exit, list(blocked)
        self.commands: list[list[str]] = []

    def __call__(self, command, cwd):
        assert cwd == deploy.ROOT
        self.commands.append(command[1:])
        verb = [c for c in command[1:] if not c.startswith("-")][0]
        out, err, code = "", "", 0
        if verb == "plan":
            if self.plan_exit:
                err = json.dumps({"event": "error", "message": "PlanError: plan.protected: runner is protected"})
                code = self.plan_exit
            else:
                out = json.dumps({"event": "plan", "status": "planned", "plan_path": "/tmp/p/test-infra.0.bdz-plan",
                                  "plan_hash": PLAN_HASH,
                                  "actions": self.actions, "summary": {"blocked": self.blocked}})
        elif verb == "show":
            out = "Stack test-infra\n  ~ update runner-policy\n"
        elif verb == "apply":
            code = self.apply_exit
            out = json.dumps({"event": "apply", "status": "failed" if code else "finished",
                              "message": "AccessDenied: iam:CreatePolicyVersion" if code else "",
                              "outcomes": {a["id"]: {"status": "done"} for a in self.actions}})
        return subprocess.CompletedProcess(command, code, out, err)

    def verbs(self):
        return [[c for c in cmd if not c.startswith("-")][0] for cmd in self.commands]


def run(bdz, s3=None, **kwargs):
    kwargs.setdefault("bundle", lambda: Path("/bundle"))
    return deploy.deploy(bdz=["bdz"], s3=s3 or FakeS3(3), store_url=STORE, run=bdz, log=lambda _: None,
                         **kwargs)


def test_the_bundle_is_built_first_and_a_failed_build_stops_the_deploy():
    def broken():
        raise RuntimeError("the registry build gives sha256:x, the report records sha256:y")

    bdz = FakeBdz([("create", "runner")])
    with pytest.raises(deploy.DeployFailed) as failed:
        run(bdz, bundle=broken)
    assert failed.value.stage == "bundle" and "sha256:y" in failed.value.message
    assert bdz.commands == []  # nothing ran: no init, no plan


def test_first_run_initialises_the_store_with_the_fixed_id():
    bdz, s3 = FakeBdz([("create", "runner"), ("create", "nightly")]), FakeS3(0)
    outcome = run(bdz, s3)
    assert s3.calls == [{"Bucket": "buldoz-bootstrap-state-123456789012", "Prefix": "test-infra/", "MaxKeys": 1}]
    assert bdz.commands[0] == ["state", "init", "--store-id", "m2gza2chktjdn7z6vmuvdztsad"]
    assert bdz.verbs() == ["state", "plan", "show", "apply"]
    # the plan file, as logged, and the hash this build reviewed (a keyless store writes no .auth)
    assert bdz.commands[-1][:3] == ["--json", "apply", "/tmp/p/test-infra.0.bdz-plan"]
    assert bdz.commands[-1][3:] == ["--expect-hash", PLAN_HASH]
    assert outcome["ok"] and outcome["summary"] == "applied: 2 create"


def test_later_runs_apply_the_plan_file():
    bdz = FakeBdz([("update", "runner-policy")])
    outcome = run(bdz)
    assert bdz.verbs() == ["plan", "show", "apply"]
    assert outcome["summary"] == "applied: 1 update"
    assert run(FakeBdz())["summary"] == "applied: no changes"


@pytest.mark.parametrize("kind", ["delete", "replace.create", "release"])
def test_destructive_plans_are_refused_unless_allowed(kind):
    bdz = FakeBdz([(kind, "nightly"), ("update", "runner-policy")])
    with pytest.raises(deploy.DeployFailed) as failed:
        run(bdz)
    assert failed.value.stage == "guard" and f"{kind} nightly" in failed.value.message
    assert "BULDOZ_DEPLOY_ALLOW_DESTRUCTIVE=1" in failed.value.message
    assert "apply" not in bdz.verbs() and len(failed.value.actions) == 2
    assert run(FakeBdz([(kind, "nightly")]), allow_destructive=True)["ok"]


def test_blocked_actions_are_refused_even_when_destruction_is_allowed():
    bdz = FakeBdz([("update", "nightly")], blocked=[{"address": "nightly", "message": "depends on a failed read"}])
    with pytest.raises(deploy.DeployFailed, match="blocked nightly: depends on a failed read"):
        run(bdz, allow_destructive=True)


def test_plan_errors_are_reported_by_their_message():
    with pytest.raises(deploy.DeployFailed) as failed:
        run(FakeBdz(plan_exit=1))
    assert failed.value.stage == "plan" and failed.value.message == "PlanError: plan.protected: runner is protected"


def test_apply_failure_keeps_the_planned_actions():
    with pytest.raises(deploy.DeployFailed) as failed:
        run(FakeBdz([("update", "runner-policy")], apply_exit=6))
    assert failed.value.stage == "apply" and "AccessDenied" in failed.value.message
    assert [a["address"] for a in failed.value.actions] == ["runner-policy"]


class FakeGitHub:
    def __init__(self, open_issue=None):
        self.statuses, self.issues, self.comments = [], [], []
        self.open_issue = open_issue
        self.commit_statuses = []

    def __call__(self, method, url, headers, body):
        path = url.split(f"/repos/{REPO}", 1)[1]
        data = json.loads(body) if body else None
        if method == "POST" and path.startswith("/statuses/"):
            self.statuses.append({"sha": path.rsplit("/", 1)[1], **data})
            return 201, data
        if method == "GET" and path.startswith("/commits/"):
            return 200, self.commit_statuses
        if method == "GET" and path.startswith("/issues"):
            return 200, [self.open_issue] if self.open_issue else []
        if method == "POST" and path == "/issues":
            self.issues.append(data)
            return 201, {"number": 7, **data}
        if method == "POST" and path.endswith("/comments"):
            self.comments.append((path, data["body"]))
            return 201, {}
        return 404, {"message": f"no route {method} {path}"}


def publish(gh, outcome):
    return deploy.publish(report.GitHub("t", REPO, transport=gh), sha=SHA, engine=ENGINE,
                          url="https://console.aws/build/9", outcome=outcome)


def test_success_sets_the_deploy_status_and_leaves_the_streak_to_the_night():
    gh = FakeGitHub(open_issue={"number": 3, "title": report.TITLE, "labels": ["nightly-aws"]})
    assert publish(gh, {"ok": True, "summary": "applied: 1 update"}) == {"action": "none"}
    assert gh.statuses == [{"sha": SHA, "state": "success", "context": "deploy-test-infra",
                            "description": "test-infra applied: 1 update", "target_url": "https://console.aws/build/9"}]
    assert gh.comments == [] and gh.issues == []


def test_failure_opens_or_feeds_the_one_streak_issue():
    failure = {"ok": False, "stage": "apply", "message": "AccessDenied: iam:CreatePolicyVersion",
               "actions": [{"kind": "update", "address": "runner-policy"}], "summary": "failed at apply"}
    gh = FakeGitHub()
    assert publish(gh, failure) == {"action": "opened", "issue": 7}
    assert gh.statuses[0]["state"] == "failure" and gh.statuses[0]["context"] == "deploy-test-infra"
    assert "failed at apply" in gh.statuses[0]["description"]
    (issue,) = gh.issues
    assert issue["title"] == report.TITLE and issue["labels"] == ["nightly-aws"]
    assert "failed at **apply**" in issue["body"] and "nightly run was not started" in issue["body"]
    assert "`update runner-policy`" in issue["body"] and "AccessDenied" in issue["body"]

    gh = FakeGitHub(open_issue={"number": 3, "title": report.TITLE, "labels": ["nightly-aws"]})
    assert publish(gh, failure) == {"action": "commented", "issue": 3}
    assert gh.comments[0][0] == "/issues/3/comments"


def test_the_nightly_starts_on_the_deployed_commit():
    class FakeCodeBuild:
        def start_build(self, **kwargs):
            self.kwargs = kwargs
            return {"build": {"id": "buldoz-nightly-aws:12", "timeoutInMinutes": 45}}

    codebuild = FakeCodeBuild()
    # the build's own timeout in the log: 45 so far whatever the project said
    assert deploy.start_nightly(codebuild, "buldoz-nightly-aws", SHA) == "buldoz-nightly-aws:12 (timeout 45 min)"
    assert codebuild.kwargs == {"projectName": "buldoz-nightly-aws", "timeoutInMinutesOverride": 90,
                                "environmentVariablesOverride": [
                                    {"name": "PROVIDER_REF", "value": SHA, "type": "PLAINTEXT"}]}


NOW = datetime(2026, 12, 16, 3, 0, tzinfo=UTC)


def _status(context, state, days):
    return {"context": context, "state": state,
            "created_at": (NOW - timedelta(days=days)).isoformat().replace("+00:00", "Z")}


@pytest.mark.parametrize("statuses,skipped", [
    ([], False),                                                          # never tested
    ([_status("nightly-aws", "success", 1)], True),                       # green yesterday
    ([_status("deploy-test-infra", "success", 0), _status("nightly-aws", "success", 6.9)], True),
    ([_status("nightly-aws", "success", 7)], False),                      # the weekly rerun
    ([_status("nightly-aws", "failure", 1), _status("nightly-aws", "success", 2)], False),  # latest red
    # tests green but the cleanup cut by the time budget (report.py: pending): the next night runs
    ([_status("nightly-aws", "pending", 1), _status("nightly-aws", "success", 2)], False),
    ([_status("deploy-test-infra", "success", 0)], False),               # deployed, never tested
])
def test_the_nightly_is_skipped_only_on_a_recent_green_commit(statuses, skipped):
    gh = FakeGitHub()
    gh.commit_statuses = statuses
    reason = deploy.nightly_skip(report.GitHub("t", REPO, transport=gh), SHA, now=NOW)
    assert (reason is not None) == skipped
    if skipped:
        assert reason.startswith("nightly skipped: already green")


def _main(monkeypatch, gh, *, force=False, codebuild=None):
    started = []
    monkeypatch.setenv("BULDOZ_STORE", "s3://bucket/test-infra?region=eu-north-1")
    if force:
        monkeypatch.setenv("BULDOZ_NIGHTLY_FORCE", "1")
    monkeypatch.setattr(deploy, "deploy", lambda **_: {"ok": True, "summary": "applied: no changes"})
    monkeypatch.setattr(deploy, "_client", lambda *_: codebuild or object())
    monkeypatch.setattr(report, "app_from_secret", lambda *_: {})
    monkeypatch.setattr(report, "installation_token", lambda *_, **__: "t")
    real = report.GitHub
    monkeypatch.setattr(report, "GitHub", lambda token, repo: real(token, repo, transport=gh))
    monkeypatch.setattr(deploy, "start_nightly", lambda *_: started.append(1) or "buldoz-nightly-aws:1")
    code = deploy.main(["--sha", SHA, "--engine", ENGINE, "--secret-id", "s"])
    return code, started


def test_a_skipped_nightly_is_said_in_the_deploy_status(monkeypatch, capsys):
    gh = FakeGitHub()
    gh.commit_statuses = [{"context": "nightly-aws", "state": "success",
                           "created_at": datetime.now(UTC).isoformat()}]
    code, started = _main(monkeypatch, gh)
    assert code == 0 and started == []
    assert "nightly skipped: already green" in gh.statuses[0]["description"]
    assert "nightly skipped" in capsys.readouterr().out


def test_force_runs_the_nightly_on_a_green_commit(monkeypatch):
    gh = FakeGitHub()
    gh.commit_statuses = [{"context": "nightly-aws", "state": "success",
                           "created_at": datetime.now(UTC).isoformat()}]
    code, started = _main(monkeypatch, gh, force=True)
    assert code == 0 and started == [1]
    assert "skipped" not in gh.statuses[0]["description"]


def test_a_new_commit_runs_the_nightly(monkeypatch):
    code, started = _main(monkeypatch, FakeGitHub())
    assert code == 0 and started == [1]


class Builds:
    def __init__(self, *states):
        self.states = states

    def list_builds_for_project(self, projectName, sortOrder):  # noqa: N803 - botocore names
        return {"ids": [f"{projectName}:{i}" for i in range(len(self.states))]}

    def batch_get_builds(self, ids):
        return {"builds": [{"id": i, "buildStatus": s} for i, s in zip(ids, self.states, strict=True)]}


def test_no_nightly_starts_while_one_runs(monkeypatch, capsys):
    """Code review of 12-17: one night at a time, so no sweep or janitor sees
    another build's objects."""
    assert deploy.nightly_running(Builds("SUCCEEDED", "TIMED_OUT"), "buldoz-nightly-aws") is None
    assert deploy.nightly_running(Builds("IN_PROGRESS", "FAILED"), "buldoz-nightly-aws") == (
        "nightly not started: buldoz-nightly-aws:0 still running")
    code, started = _main(monkeypatch, FakeGitHub(), force=True, codebuild=Builds("IN_PROGRESS"))  # forced or not
    assert code == 0 and started == []
    assert "still running" in capsys.readouterr().out


def test_a_local_store_is_refused(monkeypatch, capsys):
    monkeypatch.setenv("BULDOZ_STORE", "sqlite:.buldoz/state.db")
    with pytest.raises(SystemExit):
        deploy.main(["--sha", SHA, "--engine", ENGINE, "--no-report"])
    assert "BULDOZ_STORE must be the bootstrap's S3 store" in capsys.readouterr().err


def test_the_nightly_buildspec_checks_out_the_deployed_commit():
    spec = (Path(deploy.ROOT) / "nightly" / "buildspec.yml").read_text("utf-8")
    assert 'fetch -q --depth 1 "https://github.com/$PROVIDER_REPO.git" "$PROVIDER_REF"' in spec


@pytest.mark.skipif(not (shutil.which("jq") and shutil.which("openssl")), reason="jq or openssl missing")
@pytest.mark.parametrize("spec", ["deploy/buildspec.yml", "nightly/buildspec.yml"])
def test_the_buildspecs_rebuild_a_flattened_key(tmp_path, spec):
    """The bash twin of report.pem: the key as the console's key/value editor stores it."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    text = (Path(deploy.ROOT) / spec).read_text("utf-8")
    snippet = text[text.index("        pem=$("):text.index("        unset pem")]
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    original = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                 serialization.NoEncryption()).decode()
    for value in (original, " ".join(original.split("\n")).strip()):
        app = json.dumps({"private_key": value})
        script = f"set -euo pipefail\napp={shlex.quote(app)}\nkey={tmp_path}/key.pem\n{snippet}\n"
        subprocess.run(["bash", "-c", script], check=True)
        assert (tmp_path / "key.pem").read_text() == original
        signed = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(tmp_path / "key.pem")], input=b"x",
                                capture_output=True, check=True)
        assert len(signed.stdout) == 256
