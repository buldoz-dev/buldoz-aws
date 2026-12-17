"""report.py against a fake GitHub API (no network)."""

from __future__ import annotations

import base64
import json
from urllib.parse import parse_qs, urlparse

import pytest
import report
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

REPO = "buldoz-dev/buldoz-aws"
SHA = "a" * 40
ENGINE = "b" * 40


class FakeGitHub:
    """Statuses, issues and comments of one repository, plus the App token
    endpoint; checks the auth header of every call."""

    def __init__(self, public_key=None):
        self.public_key = public_key
        self.statuses: list[dict] = []
        self.issues: dict[int, dict] = {}
        self.comments: dict[int, list[str]] = {}
        self.calls: list[tuple[str, str]] = []
        self.next = 1
        self.drop_labels = False
        self.token_scope = None

    def __call__(self, method, url, headers, body):
        parsed = urlparse(url)
        path, query = parsed.path, parse_qs(parsed.query)
        self.calls.append((method, path))
        data = json.loads(body) if body else None
        if path.startswith("/app/installations/"):
            assert method == "POST" and path.endswith("/access_tokens")
            self._check_jwt(headers["Authorization"].removeprefix("Bearer "))
            self.token_scope = data
            return 201, {"token": "ghs_fake", "expires_at": "2026-12-14T12:00:00Z"}
        assert headers["Authorization"] == "Bearer ghs_fake"
        prefix = f"/repos/{REPO}"
        assert path.startswith(prefix), path
        path = path[len(prefix):]
        if method == "POST" and path.startswith("/statuses/"):
            self.statuses.append({"sha": path.rsplit("/", 1)[1], **data})
            return 201, data
        if method == "GET" and path == "/issues":
            labels = set(query["labels"][0].split(",")) if "labels" in query else set()
            found = [i for i in self.issues.values()
                     if i["state"] == query.get("state", ["open"])[0] and labels <= set(i["labels"])]
            return 200, found
        if method == "POST" and path == "/issues":
            number = self.next
            self.next += 1
            self.issues[number] = {"number": number, "state": "open", **data}
            if self.drop_labels:
                self.issues[number]["labels"] = []
            return 201, self.issues[number]
        if method == "POST" and path.endswith("/comments"):
            number = int(path.split("/")[2])
            self.comments.setdefault(number, []).append(data["body"])
            return 201, {"id": len(self.comments[number])}
        if method == "PATCH" and path.startswith("/issues/"):
            number = int(path.split("/")[2])
            self.issues[number].update(data)
            return 200, self.issues[number]
        return 404, {"message": f"fake: no route {method} {path}"}

    def _check_jwt(self, jwt):
        header, payload, signature = jwt.split(".")
        pad = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))  # noqa: E731
        claims = json.loads(pad(payload))
        assert json.loads(pad(header)) == {"alg": "RS256", "typ": "JWT"}
        assert claims["iss"] == "123" and claims["exp"] - claims["iat"] <= 600
        self.public_key.verify(pad(signature), f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())


def junit(tmp_path, failures=0, errors=0, skipped=0, passed=3):
    cases = [f'<testcase classname="conformance.aws.test_engine" name="ok{i}"/>' for i in range(passed)]
    cases += [f'<testcase classname="conformance.aws.test_engine" name="bad{i}">'
              f'<failure message="AssertionError: drift not reverted&#10;more">trace</failure></testcase>'
              for i in range(failures)]
    cases += [f'<testcase classname="conformance.aws.test_rebuild" name="err{i}"><error message="Forbidden"/>'
              f'</testcase>' for i in range(errors)]
    cases += [f'<testcase classname="conformance.aws.test_faults" name="skip{i}"><skipped/></testcase>'
              for i in range(skipped)]
    path = tmp_path / "results.xml"
    path.write_text(f'<testsuites><testsuite name="pytest">{"".join(cases)}</testsuite></testsuites>')
    return path


def sweep_file(tmp_path, left=None, failed_at=None):
    stacks = [{"stack": "net-bdzt1", **({"failed_at": failed_at} if failed_at else {})}]
    path = tmp_path / "sweep.json"
    path.write_text(json.dumps({"found": {"net-bdzt1": ["arn:a"]}, "stacks": stacks, "left": left or {}}))
    return path


def run(gh, tmp_path, **kwargs):
    sweep = kwargs.pop("sweep", None)
    return report.publish(report.GitHub("ghs_fake", REPO, transport=gh), sha=SHA, engine=ENGINE,
                          url="https://console.aws/build/1", tests=report.junit_results(junit(tmp_path, **kwargs)),
                          sweep=report.sweep_results(sweep))


def test_installation_token_signs_a_jwt_with_the_app_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    gh = FakeGitHub(key.public_key())
    token = report.installation_token({"app_id": 123, "installation_id": 77, "private_key": pem},
                                      repository="buldoz-aws", transport=gh)
    assert token == "ghs_fake"
    assert gh.calls == [("POST", "/app/installations/77/access_tokens")]
    assert gh.token_scope == {"repositories": ["buldoz-aws"],
                              "permissions": {"statuses": "write", "issues": "write", "metadata": "read"}}


def test_installation_token_refusal_is_an_error():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    with pytest.raises(report.GitHubError, match="HTTP 401: Bad credentials"):
        report.installation_token({"app_id": 1, "installation_id": 2, "private_key": pem}, repository="r",
                                  transport=lambda *a: (401, {"message": "Bad credentials"}))


def test_green_night_sets_a_success_status_and_opens_nothing(tmp_path):
    gh = FakeGitHub()
    outcome = run(gh, tmp_path, skipped=2, sweep=sweep_file(tmp_path))
    assert outcome == {"green": True, "state": "success", "summary": "3 passed, 0 failed, 2 skipped", "issue": None,
                       "action": "none"}
    assert gh.statuses == [{"sha": SHA, "state": "success", "context": "nightly-aws",
                            "description": "real AWS: 3 passed, 0 failed, 2 skipped",
                            "target_url": "https://console.aws/build/1"}]
    assert gh.issues == {}


def test_failure_streak_opens_one_issue_comments_then_closes(tmp_path):
    gh = FakeGitHub()
    first = run(gh, tmp_path, failures=1, errors=1)
    assert first["action"] == "opened" and not first["green"]
    issue = gh.issues[first["issue"]]
    assert issue["labels"] == ["nightly-aws"] and issue["title"] == report.TITLE
    assert "conformance.aws.test_engine::bad0: AssertionError: drift not reverted" in issue["body"]
    assert "conformance.aws.test_rebuild::err0: Forbidden" in issue["body"]
    assert f"`{ENGINE[:12]}`" in issue["body"] and f"`{SHA[:12]}`" in issue["body"]

    second = run(gh, tmp_path, failures=1)
    assert second == {**second, "action": "commented", "issue": first["issue"]}
    assert len(gh.issues) == 1 and len(gh.comments[first["issue"]]) == 1

    third = run(gh, tmp_path)
    assert third["action"] == "closed" and third["green"]
    assert gh.issues[first["issue"]]["state"] == "closed"
    assert gh.comments[first["issue"]][-1].startswith("Green again.")
    assert [s["state"] for s in gh.statuses] == ["failure", "failure", "success"]

    fourth = run(gh, tmp_path, errors=1)
    assert fourth["action"] == "opened" and fourth["issue"] != first["issue"]  # a new streak, a new issue


def test_missing_results_is_a_red_night(tmp_path):
    gh = FakeGitHub()
    outcome = report.publish(report.GitHub("ghs_fake", REPO, transport=gh), sha=SHA, engine=ENGINE, url=None,
                             tests=report.junit_results(tmp_path / "absent.xml"), sweep={"ran": False})
    assert not outcome["green"] and "suite did not finish" in outcome["summary"]
    assert "target_url" not in gh.statuses[0]


def test_sweep_leftovers_turn_a_passing_night_red(tmp_path):
    gh = FakeGitHub()
    outcome = run(gh, tmp_path, sweep=sweep_file(tmp_path, left={"net-bdzt1": ["arn:aws:sqs:eu-west-1:1:jobs"]}))
    assert not outcome["green"] and "1 left over" in outcome["summary"]
    assert "arn:aws:sqs:eu-west-1:1:jobs" in gh.issues[outcome["issue"]]["body"]


def test_sweep_listing_errors_turn_a_passing_night_red(tmp_path):
    path = sweep_file(tmp_path)
    data = json.loads(path.read_text())
    data["errors"] = [{"call": "iam:ListRoleTags", "resource": "worker-bdzt1", "code": "AccessDenied", "message": "no"}]
    path.write_text(json.dumps(data))
    gh = FakeGitHub()
    outcome = run(gh, tmp_path, sweep=path)
    assert not outcome["green"] and "sweep: 1 failure(s)" in outcome["summary"]
    assert "listing: iam:ListRoleTags worker-bdzt1: AccessDenied" in gh.issues[outcome["issue"]]["body"]


def test_stacks_the_sweep_budget_did_not_reach_are_listed_not_red(tmp_path):
    """12-16: the sweep ran into the build's timeout. Stacks it had no time for
    (or that it cut) are tomorrow's sweep, not a provider bug."""
    path = sweep_file(tmp_path)
    data = json.loads(path.read_text())
    data["stacks"] = [{"stack": "net-bdzt1"}, {"stack": "net-bdzt2", "failed_at": "rebuild", "budget_spent": True}]
    data["pending"] = {"net-bdzt2": ["arn:k1"], "net-bdzt3": ["arn:k2", "arn:q3"]}
    path.write_text(json.dumps(data))
    gh = FakeGitHub()
    outcome = run(gh, tmp_path, sweep=path)
    assert outcome["green"], outcome
    assert outcome["summary"] == "3 passed, 0 failed, 0 skipped; sweep: 2 stack(s) left to the next sweep (time budget)"
    # not red, not success either: a success would skip the next nights and leave the stacks a week
    assert gh.statuses[-1]["state"] == "pending" and "2 stack(s) left" in gh.statuses[-1]["description"]

    red = run(gh, tmp_path, failures=1, sweep=path)
    body = gh.issues[red["issue"]]["body"]
    assert "Not swept: the sweep's time budget was spent" in body
    assert "`net-bdzt2 (1 object)`" in body and "`net-bdzt3 (2 objects)`" in body
    assert "Sweep failures" not in body  # a stack cut by the budget is not a sweep failure


def test_long_listings_are_cut(tmp_path):
    gh = FakeGitHub()
    outcome = run(gh, tmp_path, failures=report.MAX_LISTED + 5)
    assert "… and 5 more" in gh.issues[outcome["issue"]]["body"]


def test_github_errors_surface(tmp_path):
    gh = report.GitHub("ghs_fake", REPO, transport=lambda *a: (403, {"message": "Resource not accessible"}))
    with pytest.raises(report.GitHubError, match="HTTP 403: Resource not accessible"):
        gh.status(SHA, "success", "x", None)


def test_a_dropped_label_still_finds_the_streak_by_title(tmp_path):
    gh = FakeGitHub()
    gh.drop_labels = True  # GitHub drops labels the token may not apply
    first = run(gh, tmp_path, failures=1)
    second = run(gh, tmp_path, failures=1)
    assert second["action"] == "commented" and second["issue"] == first["issue"] and len(gh.issues) == 1


def test_a_key_pasted_without_line_breaks_is_pem_again():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    original = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                 serialization.NoEncryption()).decode()
    flattened = " ".join(original.split("\n")).strip()  # the console's key/value field
    assert report.pem(flattened) == original == report.pem(original)
    with pytest.raises(report.GitHubError, match="no PEM block"):
        report.pem("not a key")


def janitor_file(tmp_path, **report):
    path = tmp_path / "janitor.json"
    path.write_text(json.dumps({"version": "v3.69.1", "removed": {}, "failed": [], "unfinished": {}, "errors": [],
                                "warnings": [], **report}))
    return path


def run_with_janitor(gh, tmp_path, janitor, **kwargs):
    return report.publish(report.GitHub("ghs_fake", REPO, transport=gh), sha=SHA, engine=ENGINE, url=None,
                          tests=report.junit_results(junit(tmp_path, **kwargs)),
                          sweep=report.sweep_results(sweep_file(tmp_path)), janitor=report.janitor_results(janitor))


def test_what_the_janitor_removed_is_listed_not_red(tmp_path):
    """The janitor (layer 3) removed what the teardown and the sweep missed:
    worth reading, but the sweep already says when a tagged object stayed."""
    gh = FakeGitHub()
    path = janitor_file(tmp_path, removed={"SQSQueue": ["https://sqs/1/bdztkit-q"], "KMSKey": ["k1", "k2"]})
    outcome = run_with_janitor(gh, tmp_path, path)
    assert outcome["green"] and outcome["summary"] == "3 passed, 0 failed, 0 skipped; janitor: 3 removed"
    body = report.details(sha=SHA, engine=ENGINE, url=None, summary="", tests={}, sweep={},
                          janitor=report.janitor_results(path))
    assert "Removed by the janitor" in body and "`KMSKey k1`" in body and "`SQSQueue https://sqs/1/bdztkit-q`" in body


def test_janitor_failures_turn_the_night_red(tmp_path):
    gh = FakeGitHub()
    path = janitor_file(tmp_path, removed={"SQSQueue": ["q"]},
                        failed=[{"type": "IAMRole", "name": "worker-bdzt1", "reason": "DeleteConflict: attached"}],
                        errors=["guard: refusing the run, the dry run would remove S3Bucket s3://x: names 'x'"])
    outcome = run_with_janitor(gh, tmp_path, path)
    assert not outcome["green"]
    assert outcome["summary"] == "3 passed, 0 failed, 0 skipped; janitor: 2 failure(s), 1 removed"
    body = gh.issues[outcome["issue"]]["body"]
    assert "**Janitor failures**" in body and "`IAMRole worker-bdzt1: DeleteConflict: attached`" in body
    assert "guard: refusing the run" in body


def test_a_missing_janitor_report_is_red_and_a_skipped_janitor_is_not(tmp_path):
    gh = FakeGitHub()
    outcome = run_with_janitor(gh, tmp_path, tmp_path / "absent.json")
    assert not outcome["green"] and outcome["summary"].endswith("no janitor report (absent.json missing)")

    gh = FakeGitHub()
    outcome = run_with_janitor(gh, tmp_path, janitor_file(tmp_path, skipped="time budget spent (40 s left)"))
    assert outcome["green"] and outcome["summary"].endswith("; janitor: time budget spent (40 s left)")
    assert outcome["state"] == gh.statuses[-1]["state"] == "pending"

    cut = janitor_file(tmp_path, budget_spent=True, removed={"SQSQueue": ["q"]}, unfinished={"EC2VPC": ["vpc-1"]})
    outcome = run_with_janitor(gh, tmp_path, cut, failures=1)  # red for the test, not for the janitor
    assert outcome["summary"].endswith("; janitor: 1 removed, cut by the time budget")
    body = gh.issues[outcome["issue"]]["body"]
    assert "Not removed by the janitor (cut by the time budget: the next night's)" in body and "`EC2VPC vpc-1`" in body


def test_no_account_id_reaches_github(tmp_path, monkeypatch):
    """ARNs and error tails in statuses and issues carry the account; GitHub gets
    ``<account>`` (security review of 12-17)."""
    monkeypatch.setenv("BULDOZ_TEST_AWS_ACCOUNT", "210987654321")
    gh = FakeGitHub()
    left = {"net-bdzt1": ["arn:aws:ec2:eu-north-1:123456789012:vpc/vpc-1", "AccessDenied for 210987654321 here"]}
    run(gh, tmp_path, failures=1, sweep=sweep_file(tmp_path, left=left))
    sent = json.dumps([gh.statuses, gh.issues, gh.comments])
    assert "123456789012" not in sent and "210987654321" not in sent
    assert "arn:aws:ec2:eu-north-1:<account>:vpc/vpc-1" in sent and "for <account> here" in sent
    assert report.redact({"u": ["https://x/codebuild/123456789012/projects/p"], "n": 7}, ()) == {
        "u": ["https://x/codebuild/<account>/projects/p"], "n": 7}
    assert report.redact("build 1734567890123 took 123456789012 ms", ()) == "build 1734567890123 took 123456789012 ms"
