"""Deploy job of test-infra (docs/plan/m4-real-aws.md § Deploy): apply the
Buldoz stack test-infra, report on GitHub, then start the nightly run.

Runs in the bootstrap's deploy project (bootstrap.cfn.yaml: project and role
``buldoz-bootstrap-deploy``) after buildspec.yml checked the repositories out:

1. store: the first run initialises the empty S3 store (``BULDOZ_STORE``) with
   the stack's fixed store id;
2. ``bdz plan --out``: a plan file, rendered in the build log;
3. guard **(proposal)**: a plan that deletes, replaces or releases anything
   is refused unless the build was started with
   ``BULDOZ_DEPLOY_ALLOW_DESTRUCTIVE=1``; blocked actions are refused too.
   (The runner role is also ``protect``-ed in main.py: the engine refuses to
   plan its deletion or replacement at all.)
4. ``bdz apply <plan file>``: exactly what was planned and logged;
5. GitHub: commit status ``deploy-test-infra`` on the deployed commit; a
   failure also goes in the nightly's failure-streak issue (report.py), and
   the nightly is not started **(proposal)**;
6. ``codebuild:StartBuild`` of the nightly project on the same commit
   (``PROVIDER_REF``), unless that commit's latest ``nightly-aws`` status is
   green and less than a week old (``RERUN_AFTER``): nothing moved on main,
   so the night only re-applies test-infra; the weekly rerun still catches
   AWS-side changes. ``BULDOZ_NIGHTLY_FORCE=1`` runs it anyway.

Usage::

    python deploy.py --sha <buldoz-aws commit> --engine <buldoz commit> [--bdz bdz]
                     [--no-report] [--no-nightly]

Environment: ``BULDOZ_STORE`` and ``BULDOZ_CONFIG_*`` (read by bdz),
``GITHUB_APP_SECRET``, ``PROVIDER_REPO``, ``CODEBUILD_BUILD_URL``,
``BULDOZ_NIGHTLY_FORCE``; the ambient
AWS credentials (``AWS_ENDPOINT_URL`` when set: Floci).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]  # test-infra: buldoz.toml, main.py
sys.path[:0] = [str(ROOT), str(ROOT / "nightly")]

import policies  # noqa: E402
import report  # noqa: E402

STORE_ID = "m2gza2chktjdn7z6vmuvdztsad"  # the stack's for good: 26 of a-z, 2-7
CONTEXT = "deploy-test-infra"
DESTRUCTIVE = ("delete", "replace.create", "replace.delete", "release")
ALLOW_DESTRUCTIVE = "BULDOZ_DEPLOY_ALLOW_DESTRUCTIVE"
TAIL = 3000  # characters of a failed command's stderr kept
RERUN_AFTER = timedelta(days=7)  # a green commit is tested again after this
FORCE_NIGHTLY = "BULDOZ_NIGHTLY_FORCE"

Runner = Callable[[list[str], Path], subprocess.CompletedProcess]


class DeployFailed(Exception):
    def __init__(self, stage: str, message: str, actions: list[dict[str, Any]] | None = None):
        super().__init__(f"{stage}: {message}")
        self.stage, self.message, self.actions = stage, message, actions or []


def _run(command: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=1500)


def last_event(stdout: str, kind: str) -> dict[str, Any] | None:
    """The last ``--json`` event of ``kind`` (one JSON object per line)."""
    found = [event for event in _events(stdout) if event.get("event") == kind]
    return found[-1] if found else None


def _failure(proc: subprocess.CompletedProcess) -> str:
    """The ``error`` events' messages of a ``--json`` run, else the output's tail."""
    errors = [event.get("message", "") for stream in (proc.stdout, proc.stderr)
              for event in _events(stream) if event.get("event") == "error"]
    if errors:
        return "\n".join(errors)[-TAIL:]
    return (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[-TAIL:]


def _events(stream: str | None) -> list[dict[str, Any]]:
    events = []
    for line in (stream or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and "event" in event:
            events.append(event)
    return events


def store_initialised(s3: Any, url: str) -> bool:
    parsed = urlparse(url)
    prefix = parsed.path.strip("/")
    page = s3.list_objects_v2(Bucket=parsed.netloc, Prefix=f"{prefix}/" if prefix else "", MaxKeys=1)
    return bool(page.get("KeyCount") or page.get("Contents"))


def counts(actions: list[dict[str, Any]]) -> str:
    if not actions:
        return "no changes"
    return ", ".join(f"{n} {kind}" for kind, n in sorted(Counter(a["kind"] for a in actions).items()))


def guard(plan: dict[str, Any], *, allow_destructive: bool) -> list[str]:
    problems = [] if allow_destructive else [
        f"{a['kind']} {a['address']}" for a in plan.get("actions") or [] if a["kind"] in DESTRUCTIVE]
    problems += [f"blocked {b.get('address')}: {b.get('message', '')}"
                 for b in (plan.get("summary") or {}).get("blocked") or []]
    return problems


def build_bundle() -> Path:
    """The AWS registry bundle is built, not checked in (docs/plan/m2-cloudcontrol-generic.md):
    build it on the checked-out commit (about 25 s), refusing a root the report doesn't record."""
    from buldoz_aws.registry.build import ensure

    return ensure()


def deploy(*, bdz: list[str], s3: Any, store_url: str, allow_destructive: bool = False, run: Runner = _run,
           log: Callable[[str], None] = print, plan_dir: Path | None = None,
           bundle: Callable[[], Path] = build_bundle) -> dict[str, Any]:
    """Bundle → init (first run) → plan → guard → apply. ``DeployFailed`` names the stage."""
    try:
        log(f"registry bundle: {bundle()}")
    except Exception as exc:  # noqa: BLE001 - reported as the deploy's failed stage
        raise DeployFailed("bundle", f"{type(exc).__name__}: {exc}") from exc
    if not store_initialised(s3, store_url):
        log(f"empty store {store_url}: bdz state init --store-id {STORE_ID}")
        proc = run([*bdz, "state", "init", "--store-id", STORE_ID], ROOT)
        if proc.returncode:
            raise DeployFailed("init", _failure(proc))
    with tempfile.TemporaryDirectory(prefix="bdz-deploy-") as tmp:
        out = plan_dir or Path(tmp)
        proc = run([*bdz, "--json", "plan", "--out", str(out)], ROOT)
        plan = last_event(proc.stdout, "plan")
        if proc.returncode or plan is None or not plan.get("plan_path"):
            raise DeployFailed("plan", _failure(proc))
        actions = list(plan.get("actions") or [])
        path = str(ROOT / plan["plan_path"])  # an absolute plan_path stays as it is
        shown = run([*bdz, "show", path], ROOT)
        log(shown.stdout if shown.returncode == 0 else _failure(shown))
        problems = guard(plan, allow_destructive=allow_destructive)
        if problems:
            raise DeployFailed("guard", f"refused ({ALLOW_DESTRUCTIVE}=1 allows deletes and replaces): "
                                        + "; ".join(problems), actions)
        # --expect-hash: the plan this build made and just showed, so apply checks the file
        # still hashes to it. Needed since engine #47 when the store has no HMAC key (the
        # test-infra store is keyless): no .auth sidecar is written, and apply refuses an
        # unauthenticated plan unless the reviewed hash is given.
        proc = run([*bdz, "--json", "apply", path, "--expect-hash", plan["plan_hash"]], ROOT)
        applied = last_event(proc.stdout, "apply") or {}
        if proc.returncode:
            raise DeployFailed("apply", applied.get("message") or _failure(proc), actions)
    return {"ok": True, "summary": f"applied: {counts(actions)}", "actions": actions,
            "outcomes": applied.get("outcomes") or {}}


def details(*, sha: str, engine: str, url: str | None, outcome: dict[str, Any]) -> str:
    logs = f" ([logs]({url}))" if url else ""
    text = (f"Deploy of test-infra failed at **{outcome['stage']}** on buldoz-aws `{sha[:12]}` with engine "
            f"buldoz `{engine[:12]}`{logs}; the nightly run was not started.\n\n```\n{outcome['message']}\n```")
    planned = [f"{a['kind']} {a['address']}" for a in outcome.get("actions") or []]
    return text + report._listing("Planned", planned)


def publish(gh: report.GitHub, *, sha: str, engine: str, url: str | None, outcome: dict[str, Any]) -> dict[str, Any]:
    description = f"test-infra {outcome['summary']}" if outcome["ok"] else \
        f"test-infra failed at {outcome['stage']}: {outcome['message'].splitlines()[-1] if outcome['message'] else ''}"
    gh.status(sha, "success" if outcome["ok"] else "failure", description, url, context=CONTEXT)
    if outcome["ok"]:  # a green deploy does not end a red streak: the night does
        return {"action": "none"}
    action, issue = report.streak(gh, green=False, body=details(sha=sha, engine=engine, url=url, outcome=outcome))
    return {"action": action, "issue": issue}


def last_green_nightly(gh: report.GitHub, sha: str) -> datetime | None:
    """When ``sha``'s latest ``nightly-aws`` status was set, if it is green.

    GitHub lists a commit's statuses newest first; only the latest of the
    context counts (a red night after a green one means test again)."""
    for status in gh.call("GET", f"/commits/{sha}/statuses?per_page=100") or []:
        if status.get("context") == report.CONTEXT:
            if status.get("state") != "success":
                return None
            return datetime.fromisoformat(status["created_at"].replace("Z", "+00:00"))
    return None


def nightly_skip(gh: report.GitHub, sha: str, *, now: datetime) -> str | None:
    """Why the nightly is not needed on ``sha``, or None to run it."""
    green = last_green_nightly(gh, sha)
    if green is None or now - green >= RERUN_AFTER:
        return None
    age = now - green
    ago = f"{age.days}d" if age.days else f"{age.seconds // 3600}h"
    return f"nightly skipped: already green {ago} ago"


def nightly_running(codebuild: Any, project: str) -> str | None:
    """Why not to start ``project`` now: a build of it still running, or None.
    One night at a time (code review of 12-17): the per-run store ids keep two
    builds' tests apart, but a sweep or janitor still sees objects another
    build created after it looked. ``codebuild:ListBuildsForProject`` and
    ``BatchGetBuilds`` (the deploy role's ``NightlyBuilds``)."""
    ids = codebuild.list_builds_for_project(projectName=project, sortOrder="DESCENDING").get("ids", [])[:10]
    builds = codebuild.batch_get_builds(ids=ids).get("builds", []) if ids else []
    going = [b["id"] for b in builds if b.get("buildStatus") == "IN_PROGRESS"]
    return f"nightly not started: {', '.join(going)} still running" if going else None


def start_nightly(codebuild: Any, project: str, sha: str) -> str:
    """Start the nightly on ``sha``; ``<build id> (timeout N min)``. The timeout
    is asked explicitly: builds of the project ran with 45 min while it said
    60, then 90 (StartBuild answered 45 without any override; cause not visible
    to the reader role); the answer shows whether the override holds."""
    build = codebuild.start_build(projectName=project, timeoutInMinutesOverride=policies.NIGHTLY_TIMEOUT_MINUTES,
                                  environmentVariablesOverride=[
                                      {"name": "PROVIDER_REF", "value": sha, "type": "PLAINTEXT"}])["build"]
    return f"{build['id']} (timeout {build.get('timeoutInMinutes', '?')} min)"


def _client(service: str, region: str | None) -> Any:
    import botocore.session

    return botocore.session.Session().create_client(service, region_name=region)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--sha", required=True, help="the buldoz-aws commit deployed")
    parser.add_argument("--engine", required=True, help="the buldoz commit (BULDOZ_REV)")
    parser.add_argument("--bdz", default="bdz", help="the bdz command (split on spaces)")
    parser.add_argument("--repo", default=os.environ.get("PROVIDER_REPO", "buldoz-dev/buldoz-aws"))
    parser.add_argument("--secret-id", default=os.environ.get("GITHUB_APP_SECRET"))
    parser.add_argument("--url", default=os.environ.get("CODEBUILD_BUILD_URL"))
    parser.add_argument("--nightly", default=policies.NIGHTLY_PROJECT, help="project started after the deploy")
    parser.add_argument("--no-report", action="store_true", help="nothing on GitHub (local runs)")
    parser.add_argument("--no-nightly", action="store_true", help="do not start the nightly")
    args = parser.parse_args(argv)
    store_url = os.environ.get("BULDOZ_STORE", "")
    if not store_url.startswith("s3://"):
        parser.error("BULDOZ_STORE must be the bootstrap's S3 store (output StoreUrl), got " + repr(store_url))
    if not args.no_report and not args.secret_id:
        parser.error("--secret-id (or GITHUB_APP_SECRET) is required unless --no-report")
    region = (parse_qs(urlparse(store_url).query).get("region") or [None])[0]

    try:
        outcome = deploy(bdz=args.bdz.split(), s3=_client("s3", region), store_url=store_url,
                         allow_destructive=os.environ.get(ALLOW_DESTRUCTIVE) == "1")
    except DeployFailed as failed:
        outcome = {"ok": False, "stage": failed.stage, "message": failed.message, "actions": failed.actions,
                   "summary": f"failed at {failed.stage}"}
    print(json.dumps({k: v for k, v in outcome.items() if k != "outcomes"}, default=str))

    code = 0 if outcome["ok"] else 1
    gh = None
    if not args.no_report:
        try:
            app = report.app_from_secret(args.secret_id, region)
            token = report.installation_token(app, repository=args.repo.split("/")[1])
            gh = report.GitHub(token, args.repo)
        except Exception as exc:  # noqa: BLE001 - the deploy result stands; the build goes red
            print(f"GitHub report failed: {exc}", file=sys.stderr)
            code = 1
    skip = None
    if outcome["ok"] and not args.no_nightly and gh and os.environ.get(FORCE_NIGHTLY) != "1":
        try:
            skip = nightly_skip(gh, args.sha, now=datetime.now(UTC))
        except Exception as exc:  # noqa: BLE001 - when in doubt, test
            print(f"nightly status unknown, running it: {exc}", file=sys.stderr)
    if skip:
        outcome["summary"] = f"{outcome['summary']}; {skip}"
    if gh:
        try:
            print(json.dumps(publish(gh, sha=args.sha, engine=args.engine, url=args.url, outcome=outcome)))
        except Exception as exc:  # noqa: BLE001
            print(f"GitHub report failed: {exc}", file=sys.stderr)
            code = 1
    if skip:
        print(skip)
    elif outcome["ok"] and not args.no_nightly:
        codebuild = _client("codebuild", region)
        try:
            busy = nightly_running(codebuild, args.nightly)
        except Exception as exc:  # noqa: BLE001 - when in doubt, test (as nightly_skip)
            print(f"nightly builds unknown, starting it: {exc}", file=sys.stderr)
            busy = None
        print(busy or f"nightly started: {start_nightly(codebuild, args.nightly, args.sha)}")
    return code


if __name__ == "__main__":
    sys.exit(main())
