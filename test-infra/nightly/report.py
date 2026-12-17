"""Nightly report (docs/plan/m4-real-aws.md § Reporting): put the result of
the real-AWS run on GitHub.

- a commit status ``nightly-aws`` on the tested buldoz-aws commit, linking to
  the CodeBuild logs;
- one issue per failure streak (label ``nightly-aws``): opened by the first
  red night, a comment per red night after that, a comment and closed by the
  next green one. A red night = a failed or errored test, no test results at
  all (the suite crashed), a sweep that failed or left objects behind
  **(proposal)**: leftovers are a provider bug, or a janitor that failed
  (janitor.py). Stacks the sweep's time budget did not reach (``pending``)
  and what the janitor removed or had no time for are listed, not red.

A night whose cleanup the time budget cut (sweep stacks pending, janitor not
run or cut) is not red, but not ``success`` either: the status is
``pending``. deploy.py skips the nightly for a week after a ``success``; a
cleanup left unfinished must not wait that long, so the next night runs.

GitHub access is a GitHub App owned by buldoz-dev. Its id, installation id and
private key are one JSON secret in Secrets Manager
(``{"app_id": …, "installation_id": …, "private_key": "-----BEGIN…"}``); this
module signs a JWT with the key and exchanges it for a one-hour installation
token (buildspec.yml mints its own with openssl for the checkout, before this
repository is on disk). The token is never logged.

Usage::

    python report.py --secret-id buldoz-bootstrap/github-app --repo buldoz-dev/buldoz-aws \\
        --sha <commit> --engine <buldoz commit> --junit results.xml --sweep sweep.json \\
        [--janitor janitor.json] [--url <build url>]
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any

API = "https://api.github.com"
USER_AGENT = "buldoz-ci"  # the GitHub App's name (README § 3; buldoz-nightly until 12-17)
CONTEXT = "nightly-aws"
LABEL = "nightly-aws"
TITLE = "Nightly real-AWS run failing"
MAX_LISTED = 30  # failed tests / leftovers listed in one comment

# (method, url, headers, body) -> (status, parsed JSON or None)
Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, Any]]


class GitHubError(RuntimeError):
    pass


# The account id stays off GitHub (public repositories): an ARN's or a path's
# 12-digit field, and the account the job runs in wherever it appears.
_ACCOUNT_FIELD = re.compile(r"(?<=[:/])\d{12}(?=[:/]|$)")
_ACCOUNT_ENV = ("BULDOZ_TEST_AWS_ACCOUNT", "BULDOZ_CONFIG_AWS__ACCOUNT")  # nightly, deploy


def redact(value: Any, accounts: tuple[str, ...] | None = None) -> Any:
    """``value`` (text, or JSON made of lists and dicts) with every account id
    replaced by ``<account>``."""
    if accounts is None:
        accounts = tuple(a for a in map(os.environ.get, _ACCOUNT_ENV) if a and re.fullmatch(r"\d{12}", a))
    if isinstance(value, str):
        for account in accounts:
            value = value.replace(account, "<account>")
        return _ACCOUNT_FIELD.sub("<account>", value)
    if isinstance(value, list):
        return [redact(v, accounts) for v in value]
    if isinstance(value, dict):
        return {k: redact(v, accounts) for k, v in value.items()}
    return value


def urllib_transport(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, Any]:
    request = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as error:
        raw = error.read()
        try:
            return error.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return error.code, {"message": raw.decode("utf-8", "replace")[:500]}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def app_jwt(app_id: str | int, private_key_pem: str, now: float | None = None) -> str:
    """RS256 JWT for the App: valid 9 minutes, issued a minute in the past to
    absorb clock skew (GitHub refuses more than 10 minutes)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    now = int(time.time() if now is None else now)
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(json.dumps({"iat": now - 60, "exp": now + 540, "iss": str(app_id)},
                                 separators=(",", ":")).encode())
    key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    signature = key.sign(f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64url(signature)}"


# The report token is narrowed to what reporting needs, on the reported
# repository only; the App's contents:read (both repositories) is for the
# checkout token minted by buildspec.yml.
REPORT_PERMISSIONS = {"statuses": "write", "issues": "write", "metadata": "read"}


def installation_token(app: dict[str, Any], *, repository: str, transport: Transport = urllib_transport,
                       api: str = API) -> str:
    jwt = app_jwt(app["app_id"], app["private_key"])
    scope = json.dumps({"repositories": [repository], "permissions": REPORT_PERMISSIONS}).encode()
    status, body = transport("POST", f"{api}/app/installations/{app['installation_id']}/access_tokens",
                             {"Authorization": f"Bearer {jwt}", "Accept": "application/vnd.github+json",
                              "X-GitHub-Api-Version": "2022-11-28", "User-Agent": USER_AGENT,
                              "Content-Type": "application/json"}, scope)
    if status != 201 or not isinstance(body, dict) or "token" not in body:
        message = body.get("message") if isinstance(body, dict) else body
        raise GitHubError(f"installation token: HTTP {status}: {message}")
    return body["token"]


def pem(text: str) -> str:
    """The private key as PEM again when the console's key/value editor joined
    its lines: header, base64 body in 64-column lines, footer."""
    match = re.search(r"-----BEGIN ([A-Z ]+)-----(.*?)-----END \1-----", text, re.S)
    if not match:
        raise GitHubError("private_key: no PEM block (-----BEGIN … KEY-----)")
    body = re.sub(r"\s+", "", match.group(2))
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "\n".join([f"-----BEGIN {match.group(1)}-----", *lines, f"-----END {match.group(1)}-----", ""])


def app_from_secret(secret_id: str, region: str | None = None) -> dict[str, Any]:
    import botocore.session

    client = botocore.session.Session().create_client("secretsmanager", region_name=region)
    app = json.loads(client.get_secret_value(SecretId=secret_id)["SecretString"])
    missing = {"app_id", "installation_id", "private_key"} - set(app)
    if missing:
        raise GitHubError(f"secret {secret_id}: missing {sorted(missing)}")
    return {**app, "private_key": pem(app["private_key"])}


class GitHub:
    """One repository's REST API: statuses, issues (also used by deploy/deploy.py)."""

    def __init__(self, token: str, repo: str, transport: Transport = urllib_transport, api: str = API):
        self.token, self.repo, self.transport, self.api = token, repo, transport, api

    def call(self, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (200, 201)) -> Any:
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": USER_AGENT}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(redact(body)).encode()  # every text this job puts on GitHub
        status, parsed = self.transport(method, f"{self.api}/repos/{self.repo}{path}", headers, data)
        if status not in ok:
            message = parsed.get("message") if isinstance(parsed, dict) else parsed
            raise GitHubError(f"{method} {path}: HTTP {status}: {message}")
        return parsed

    def status(self, sha: str, state: str, description: str, url: str | None, context: str = CONTEXT) -> None:
        body = {"state": state, "context": context, "description": description[:140]}
        if url:
            body["target_url"] = url
        self.call("POST", f"/statuses/{sha}", body)

    def open_streak(self) -> dict[str, Any] | None:
        """The open streak issue: by label, else by title (GitHub drops a label
        it cannot apply, and a streak must not open an issue every night)."""
        for query in (f"state=open&labels={LABEL}&per_page=10", "state=open&per_page=100"):
            issues = [i for i in self.call("GET", f"/issues?{query}") or []
                      if "pull_request" not in i and (LABEL in query or i.get("title") == TITLE)]
            if issues:
                return min(issues, key=lambda i: i["number"])
        return None


# ---- results


def junit_results(path: Path) -> dict[str, Any]:
    """Counts and failed test ids from pytest's ``--junitxml`` file; a missing
    or unreadable file means the suite never finished."""
    if not path.is_file():
        return {"ran": False, "error": f"no test results ({path.name} missing): the suite did not finish"}
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as error:
        return {"ran": False, "error": f"unreadable test results: {error}"}
    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    failed: list[str] = []
    for case in root.iter("testcase"):
        counts["tests"] += 1
        name = f"{case.get('classname', '')}::{case.get('name', '')}".strip(":")
        for kind, key in (("failure", "failures"), ("error", "errors")):
            node = case.find(kind)
            if node is not None:
                counts[key] += 1
                first = (node.get("message") or "").splitlines()[0][:200] if node.get("message") else ""
                failed.append(f"{name}: {first}" if first else name)
        if case.find("skipped") is not None:
            counts["skipped"] += 1
    return {"ran": True, **counts, "failed": failed}


def sweep_results(path: Path | None) -> dict[str, Any]:
    if path is None:
        return {"ran": False}
    if not path.is_file():
        return {"ran": False, "error": f"no sweep report ({path.name} missing)"}
    report = json.loads(path.read_text())
    failed = [f"{s['stack']}: {s['failed_at']}" for s in report.get("stacks", [])
              if s.get("failed_at") and not s.get("budget_spent")]
    # calls that failed while listing (sweep.py goes on without them): what they hid is unswept
    failed += [f"listing: {e['call']} {e.get('resource') or ''}: {e['code']}".replace("  ", " ")
               for e in report.get("errors") or []]
    left = [arn for arns in (report.get("left") or {}).values() for arn in arns]
    # not reached (or cut) by the sweep's time budget: tomorrow's sweep, not a bug
    pending = [f"{stack} ({len(arns)} object{'s' if len(arns) != 1 else ''})"
               for stack, arns in sorted((report.get("pending") or {}).items())]
    return {"ran": True, "found": sorted(report.get("found") or {}), "failed": failed, "left": left,
            "pending": pending}


def janitor_results(path: Path | None) -> dict[str, Any]:
    """janitor.py's report: what failed (red), what it removed (what the
    teardown and the sweep missed: listed), what its time budget cut."""
    if path is None:
        return {"ran": False}
    if not path.is_file():
        return {"ran": False, "error": f"no janitor report ({path.name} missing)"}
    report = json.loads(path.read_text())
    failed = [f"{f['type']} {f['name']}: {f.get('reason') or 'failed'}" for f in report.get("failed") or []]
    failed += [str(e) for e in report.get("errors") or []]
    removed = [f"{kind} {name}" for kind, names in sorted((report.get("removed") or {}).items()) for name in names]
    unfinished = [f"{kind} {name}" for kind, names in sorted((report.get("unfinished") or {}).items())
                  for name in names]
    pending = report.get("skipped") or ("cut by the time budget" if report.get("budget_spent") else "")
    return {"ran": True, "failed": failed, "removed": removed, "unfinished": unfinished, "pending": pending}


def verdict(tests: dict[str, Any], sweep: dict[str, Any],
            janitor: dict[str, Any] | None = None) -> tuple[bool, str]:
    if not tests.get("ran"):
        return False, tests["error"]
    bad = tests["failures"] + tests["errors"]
    passed = tests["tests"] - bad - tests["skipped"]
    parts = [f"{passed} passed, {bad} failed, {tests['skipped']} skipped"]
    green = bad == 0
    if sweep.get("error"):
        parts.append(sweep["error"])
        green = False
    else:
        pending = sweep.get("pending") or []
        later = f", {len(pending)} stack(s) left to the next sweep (time budget)" if pending else ""
        if sweep.get("failed") or sweep.get("left"):
            parts.append(f"sweep: {len(sweep['failed'])} failure(s), {len(sweep['left'])} left over{later}")
            green = False
        elif pending:
            parts.append(f"sweep:{later.removeprefix(',')}")
    janitor = janitor or {}
    if janitor.get("error"):
        parts.append(janitor["error"])
        green = False
    elif janitor.get("ran"):
        said = [f"{len(janitor['failed'])} failure(s)"] if janitor["failed"] else []
        said += [f"{len(janitor['removed'])} removed"] if janitor["removed"] else []
        said += [f"{janitor['pending']}"] if janitor["pending"] else []
        if said:
            parts.append("janitor: " + ", ".join(said))
        green = green and not janitor["failed"]
    return green, "; ".join(parts)


def _listing(title: str, items: list[str]) -> str:
    if not items:
        return ""
    shown = "\n".join(f"- `{item}`" for item in items[:MAX_LISTED])
    more = f"\n- … and {len(items) - MAX_LISTED} more" if len(items) > MAX_LISTED else ""
    return f"\n\n**{title}**\n{shown}{more}"


def details(*, sha: str, engine: str, url: str | None, summary: str, tests: dict[str, Any],
            sweep: dict[str, Any], janitor: dict[str, Any] | None = None) -> str:
    logs = f" ([logs]({url}))" if url else ""
    text = f"Run on buldoz-aws `{sha[:12]}` with engine buldoz `{engine[:12]}`{logs}: {summary}."
    text += _listing("Failed tests", tests.get("failed") or [])
    text += _listing("Sweep failures", sweep.get("failed") or [])
    text += _listing("Left over after the sweep (a provider bug: deletion missed them)", sweep.get("left") or [])
    text += _listing("Not swept: the sweep's time budget was spent (the next night's sweep picks them up)",
                     sweep.get("pending") or [])
    janitor = janitor or {}
    text += _listing("Janitor failures", janitor.get("failed") or [])
    text += _listing("Removed by the janitor (missed by the tests' teardown and the sweep)",
                     janitor.get("removed") or [])
    text += _listing(f"Not removed by the janitor ({janitor.get('pending') or 'unfinished'}: the next night's)",
                     janitor.get("unfinished") or [])
    return text


def streak(gh: GitHub, *, green: bool, body: str, close: bool = True) -> tuple[str, int | None]:
    """The failure-streak issue: opened by the first red result, a comment per
    red one after that, a comment and closed by the next green one (unless
    ``close`` is false: a green deploy does not end a streak, the night does).
    Returns (action, issue number)."""
    issue = gh.open_streak()
    if not green and issue is None:
        issue = gh.call("POST", "/issues", {"title": TITLE, "labels": [LABEL], "body": body})
        return "opened", issue["number"]
    if not green:
        gh.call("POST", f"/issues/{issue['number']}/comments", {"body": body})
        return "commented", issue["number"]
    if issue is not None and close:
        gh.call("POST", f"/issues/{issue['number']}/comments", {"body": f"Green again. {body}"})
        gh.call("PATCH", f"/issues/{issue['number']}", {"state": "closed", "state_reason": "completed"})
        return "closed", issue["number"]
    return "none", issue and issue["number"]


def unfinished(sweep: dict[str, Any], janitor: dict[str, Any] | None) -> bool:
    """Whether the night's cleanup was cut short: sweep stacks pending, the
    janitor not run or cut by the time budget."""
    return bool(sweep.get("pending") or (janitor or {}).get("pending"))


def publish(gh: GitHub, *, sha: str, engine: str, url: str | None, tests: dict[str, Any],
            sweep: dict[str, Any], janitor: dict[str, Any] | None = None) -> dict[str, Any]:
    green, summary = verdict(tests, sweep, janitor)
    # not success while the cleanup is unfinished: a success skips the next nights (deploy.py)
    state = "failure" if not green else "pending" if unfinished(sweep, janitor) else "success"
    gh.status(sha, state, f"real AWS: {summary}", url)
    body = details(sha=sha, engine=engine, url=url, summary=summary, tests=tests, sweep=sweep, janitor=janitor)
    action, issue = streak(gh, green=green, body=body)
    return {"green": green, "state": state, "summary": summary, "issue": issue, "action": action}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--secret-id", default=os.environ.get("GITHUB_APP_SECRET"))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION"))
    parser.add_argument("--repo", default="buldoz-dev/buldoz-aws")
    parser.add_argument("--sha", required=True)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--junit", type=Path, required=True)
    parser.add_argument("--sweep", type=Path)
    parser.add_argument("--janitor", type=Path)
    parser.add_argument("--url", default=os.environ.get("CODEBUILD_BUILD_URL"))
    args = parser.parse_args(argv)
    if not args.secret_id:
        parser.error("--secret-id (or GITHUB_APP_SECRET) is required")
    token = installation_token(app_from_secret(args.secret_id, args.region), repository=args.repo.split("/")[1])
    outcome = publish(GitHub(token, args.repo), sha=args.sha, engine=args.engine, url=args.url,
                      tests=junit_results(args.junit), sweep=sweep_results(args.sweep),
                      janitor=janitor_results(args.janitor))
    print(json.dumps(outcome))
    return 0


if __name__ == "__main__":
    sys.exit(main())
