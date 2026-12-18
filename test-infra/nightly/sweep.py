"""Nightly sweep (docs/plan/m4-real-aws.md § Sweep): destroy whatever the
real-AWS tests left behind, found through Buldoz's own ownership markers.

Every real-AWS test store of a run carries one store id
(``BULDOZ_TEST_STORE_ID``: the buildspec derives it from the build id,
``store_id_for``; default ``buldoznightlytests22222222``, the one id of the runs
before 12-18), so every object a test created is tagged
``buldoz:managed-by=<that id>`` and ``buldoz:stack=<the test's stack>``. The
sweep takes this run's store, and the stores of the project's other builds
once they are over (``--project``, ``finished_runs``): two runs may overlap,
neither sweeps what the other is still using, and a run cut by its timeout is
swept by the next. For each stack found (``--jobs`` at a time):

1. a throwaway project (``buldoz.toml`` + a program declaring only the AWS
   backend) and a SQLite store initialised under the test store id;
2. ``bdz state rebuild``: rows rebuilt from the markers (the program only
   names the backend: ``--no-program`` has no backends to search);
3. ``bdz apply --destroy --yes``: everything rebuilt is deleted;
4. the objects of the rebuild's conflicts are deleted directly, through the
   provider's own delete (KMS: ``ScheduleKeyDeletion``). Two objects claiming
   one address are a conflict rebuild never resolves (engine RB-03): no row,
   nothing for the destroy. The contract kit makes them on purpose
   (``identify_recover``) and by reusing fixed stacks night after night
   (``kit-plan``, ``kit-import``): 9 such objects outlived the sweep of 12-17.

Then the markers are listed again: what is still there is reported as left
over (a provider bug worth an issue). An object already being deleted is not
left over, nor swept again: a KMS key pending deletion keeps its tags for the
7-day window, a secret scheduled for deletion too (``deleting`` in the
report). A call that fails while listing (an AccessDenied) is recorded in
``errors`` and the sweep goes on with what it found. Output: a JSON report on
stdout or ``--out``, read by report.py.

Time budget: each stack takes a rebuild (~3 min on real AWS), and the build
must still have time for report.py (12-16: the sweep ran into CodeBuild's
timeout, nothing was reported). Once ``--budget-seconds`` are spent no stack
is started: those left are reported as ``pending`` (the next night's sweep
picks them up), and a running stack's commands are cut at the budget.
Default: until ``RESERVE`` + ``JANITOR_RESERVE`` seconds before the build's
timeout (``CODEBUILD_START_TIME`` + ``BULDOZ_NIGHTLY_TIMEOUT_MINUTES``, both
set in CodeBuild: janitor.py runs next, until ``RESERVE``), else
``DEFAULT_BUDGET``.

Usage::

    python sweep.py --account 123456789012 --region eu-north-1 [--bdz bdz] [--out sweep.json] \
        [--budget-seconds N] [--jobs N] [--project buldoz-nightly-aws] [--store-id ID]
    python sweep.py --store-id-for "$CODEBUILD_BUILD_ID"   # the run's store id

Uses the ambient AWS credentials (and ``AWS_ENDPOINT_URL`` when set: Floci).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

MANAGED_BY = "buldoz:managed-by"
# every nightly run's store id starts so (store_id_for), the store of the runs
# before 12-18 (buldoznightlytests22222222) included
RUN_PREFIX = "buldoznightly"
LEGACY_STORE_ID = "buldoznightlytests22222222"
STACK = "buldoz:stack"
# What a stack and a store id may be (the IR's stack pattern, docs/specs/m0/ir.schema.json;
# a store id is 26 base32 characters): both become paths and command arguments, and the
# tags they come from are anyone's who may tag an object of the account.
VALID_STACK = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
VALID_STORE = re.compile(r"[a-z2-7]{26}")


def valid_owner(store: str, stack: str) -> bool:
    """Whether ``store`` and ``stack`` (tag values) are a store id and a stack name."""
    return bool(VALID_STORE.fullmatch(store) and VALID_STACK.fullmatch(stack))
ROLE_PATH = "/buldoz-test/"
# test-infra's own roles share the path; they are never a test stack (and the
# runner may only read them: policies.py, HandsOffTheInfrastructure)
INFRA_ROLES = "buldoz-nightly-"
STACK_TIMEOUT = 1800.0  # one bdz command of one stack, at most
RESERVE = 300.0  # left for report.py (and the build's own teardown) before the build's timeout
JANITOR_RESERVE = 600.0  # left for janitor.py, which runs after the sweep (and spends up to RESERVE)
DEFAULT_BUDGET = 1800.0  # outside CodeBuild, or without its timeout
# stacks swept at a time (main); each runs bdz and a provider process, mostly waiting
# on AWS (12-17: 6 stacks of ~3 min each left to the next night by the budget)
JOBS = 4

PROGRAM = '''from buldoz import Config
from buldoz.providers import aws

aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))
'''

TOML = '''[project]
name = "nightly-sweep"
entry = "main.py"
stack = "{stack}"

[config]
"aws:region" = "{region}"
"aws:account" = "{account}"

[store]
url = "sqlite:.buldoz/state.db"

[registries]
aws = {{ path = "{bundle}" }}

[providers]
# pass_env: a `command` provider gets only what it is given (engine 13 § Provider
# environment); AWS_* carries CodeBuild's container credentials and the region
aws = {{ command = ["python", "-m", "buldoz_aws.provider"], pass_env = ["AWS_*"] }}
'''


def _tags(raw: Iterable[dict[str, str]]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in raw}


def _error(errors: list[dict[str, str]], call: str, exc: Exception, resource: str = "") -> None:
    code = getattr(exc, "response", {}).get("Error", {}).get("Code") or type(exc).__name__
    errors.append({"call": call, "resource": resource, "code": code, "message": str(exc)[:500]})


def store_id_for(build_id: str) -> str:
    """The store id of one nightly build (``BULDOZ_TEST_STORE_ID``, set by the
    buildspec from ``CODEBUILD_BUILD_ID``): ``RUN_PREFIX`` + 13 base32
    characters of the build id's SHA-256, 26 of a-z/2-7 as the engine wants. Each
    run tags its objects with its own id, so two runs never sweep each other's."""
    digest = base64.b32encode(hashlib.sha256(build_id.encode()).digest()).decode().lower()
    return (RUN_PREFIX + digest)[:26]


def _discover(tagging: Any, iam: Any, accept: Callable[[str], bool], values: list[str] | None,
              errors: list[dict[str, str]]) -> dict[tuple[str, str], list[str]]:
    """``{(store id, stack): [arn, …]}`` of every object whose managed-by marker
    ``accept`` takes: regional objects through the Resource Groups Tagging API
    (filtered on ``values`` there when given), IAM roles (global, not in the
    regional API) under the test role path. A failed call is appended to
    ``errors`` (a list that ends early, a role skipped), never raised."""
    found: dict[tuple[str, str], list[str]] = {}
    token = ""
    while True:
        kwargs: dict[str, Any] = {"TagFilters": [{"Key": MANAGED_BY, **({"Values": values} if values else {})}]}
        if token:
            kwargs["PaginationToken"] = token
        try:
            page = tagging.get_resources(**kwargs)
        except Exception as exc:  # noqa: BLE001 - recorded, the rest still swept
            _error(errors, "tag:GetResources", exc)
            break
        for item in page.get("ResourceTagMappingList", []):
            tags = _tags(item.get("Tags", []))
            if tags.get(STACK) and accept(tags.get(MANAGED_BY, "")):
                if not valid_owner(tags[MANAGED_BY], tags[STACK]):
                    _error(errors, "invalid markers", ValueError(f"{tags[MANAGED_BY]!r}/{tags[STACK]!r}"), item["ResourceARN"])
                    continue
                found.setdefault((tags[MANAGED_BY], tags[STACK]), []).append(item["ResourceARN"])
        token = page.get("PaginationToken") or ""
        if not token:
            break
    marker = ""
    while True:
        kwargs = {"PathPrefix": ROLE_PATH}
        if marker:
            kwargs["Marker"] = marker
        try:
            page = iam.list_roles(**kwargs)
        except Exception as exc:  # noqa: BLE001
            _error(errors, "iam:ListRoles", exc)
            break
        for role in page.get("Roles", []):
            if role["RoleName"].startswith(INFRA_ROLES):
                continue
            try:
                tags = _tags(iam.list_role_tags(RoleName=role["RoleName"]).get("Tags", []))
            except Exception as exc:  # noqa: BLE001
                _error(errors, "iam:ListRoleTags", exc, role["RoleName"])
                continue
            if tags.get(STACK) and accept(tags.get(MANAGED_BY, "")):
                if not valid_owner(tags[MANAGED_BY], tags[STACK]):
                    _error(errors, "invalid markers", ValueError(f"{tags[MANAGED_BY]!r}/{tags[STACK]!r}"), role["Arn"])
                    continue
                found.setdefault((tags[MANAGED_BY], tags[STACK]), []).append(role["Arn"])
        marker = page.get("Marker") or ""
        if not page.get("IsTruncated"):
            break
    return {key: sorted(arns) for key, arns in sorted(found.items())}


def discover(tagging: Any, iam: Any, store_id: str,
             errors: list[dict[str, str]] | None = None) -> dict[str, list[str]]:
    """``{stack: [arn, …]}`` of every object marked as managed by ``store_id``
    (``_discover``: a failed call is appended to ``errors``, never raised)."""
    found = _discover(tagging, iam, lambda s: s == store_id, [store_id], [] if errors is None else errors)
    return {stack: arns for (_, stack), arns in found.items()}


# store id -> True when its objects may be swept (its run is over)
Finished = Callable[[str], bool]


def build_states(codebuild: Any, project: str, errors: list[dict[str, str]],
                 recent: int = 25) -> dict[str, str] | None:
    """``{store id: build status}`` of ``project``'s ``recent`` latest builds
    (newest first: an unfinished build is among them, the project's timeout is
    90 min); None when the calls fail (recorded)."""
    try:
        ids = codebuild.list_builds_for_project(projectName=project, sortOrder="DESCENDING").get("ids", [])[:recent]
        builds = codebuild.batch_get_builds(ids=ids).get("builds", []) if ids else []
    except Exception as exc:  # noqa: BLE001 - recorded: the caller decides what an unknown means
        _error(errors, "codebuild:BatchGetBuilds", exc, project)
        return None
    return {store_id_for(b["id"]): b.get("buildStatus", "") for b in builds}


def running_stores(codebuild: Any, project: str, errors: list[dict[str, str]], recent: int = 25) -> set[str] | None:
    """The store ids of ``project``'s builds still ``IN_PROGRESS`` (``build_states``)."""
    states = build_states(codebuild, project, errors, recent)
    return None if states is None else {store for store, status in states.items() if status == "IN_PROGRESS"}


def finished_runs(codebuild: Any, project: str, errors: list[dict[str, str]]) -> Finished:
    """``Finished`` for the stores of ``project``'s builds: a store is finished
    when its build is among the recent ones and no longer ``IN_PROGRESS``, and
    the single store of the runs before 12-18 (``LEGACY_STORE_ID``). A store
    of no known build is not: it may be a build started after this call (code
    review of 12-17), or one older than the recent builds (the janitor's).
    Unknown (a failed call): every other store is unfinished, only this run's
    objects are swept."""
    states = build_states(codebuild, project, errors)
    if states is None:
        return lambda store_id: False
    return lambda store_id: store_id == LEGACY_STORE_ID or states.get(store_id, "IN_PROGRESS") != "IN_PROGRESS"


# (command, cwd, timeout in seconds) -> the finished process
Runner = Callable[[list[str], Path, float], subprocess.CompletedProcess]
Clock = Callable[[], float]
# pid -> "deleted" | "gone"; raises when the delete fails
Deleter = Callable[[str], str]
# ARN -> True when the object is already being deleted (or gone)
Deleting = Callable[[str], bool]

# the states of an object already being deleted, per ARN namespace (what the Tagging API still lists)
KMS_DELETING = frozenset({"PendingDeletion", "PendingReplicaDeletion"})


# error codes that say the object is not there (any "…NotFound" too)
GONE_CODES = frozenset({"NotFoundException", "ResourceNotFoundException", "NoSuchEntity", "NoSuchBucket", "404",
                        "NotFound", "AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"})


def _gone(code: str | None) -> bool:
    return bool(code) and (code in GONE_CODES or code.endswith(".NotFound"))


def _missing(clients: Callable[[str], Any], arn: str) -> bool:
    """Whether a direct read says ``arn`` no longer exists (raises when the read
    fails otherwise). The Tagging API's index lags deletes by minutes: what it
    lists after a destroy is checked here before it counts as left over."""
    parts = arn.split(":", 5)
    service, resource = parts[2], parts[5] if len(parts) > 5 else ""
    split = re.match(r"([^/:]*)[/:](.*)", resource)  # vpc/vpc-1, log-group:/name:*, function:name
    kind, name = split.groups() if split else ("", resource)
    if service == "sqs":
        clients("sqs").get_queue_url(QueueName=resource, QueueOwnerAWSAccountId=parts[4])
    elif service == "sns":
        clients("sns").get_topic_attributes(TopicArn=arn)
    elif service == "s3":
        clients("s3").head_bucket(Bucket=resource)
    elif service == "ec2" and kind in ("vpc", "subnet", "security-group"):
        call, key = {"vpc": ("describe_vpcs", "VpcIds"), "subnet": ("describe_subnets", "SubnetIds"),
                     "security-group": ("describe_security_groups", "GroupIds")}[kind]
        getattr(clients("ec2"), call)(**{key: [name]})
    elif service == "logs" and kind == "log-group":
        group = name.removesuffix(":*")
        listed = clients("logs").describe_log_groups(logGroupNamePrefix=group).get("logGroups", [])
        return not any(g.get("logGroupName") == group for g in listed)
    elif service == "lambda" and kind == "function":
        clients("lambda").get_function(FunctionName=arn)
    elif service == "lambda" and kind == "event-source-mapping":
        state = clients("lambda").get_event_source_mapping(UUID=name).get("State")
        return state == "Deleting"
    elif service == "codebuild" and kind == "project":
        return bool(clients("codebuild").batch_get_projects(names=[name]).get("projectsNotFound"))
    elif service == "iam" and kind == "role":
        clients("iam").get_role(RoleName=resource.rsplit("/", 1)[1])
    return False  # read and found, or a type without a direct read here: it counts


def being_deleted(clients: Callable[[str], Any], errors: list[dict[str, str]]) -> Deleting:
    """``Deleting`` from ``clients(service)``: a KMS key pending deletion, a
    secret scheduled for deletion, a mapping being deleted, or an object a
    direct read no longer finds (``_missing``: the Tagging API lists deleted
    objects for minutes, code review of 12-17). A failed call is recorded and
    answers False (the object is then swept, or reported, as any other)."""
    def check(arn: str) -> bool:
        namespace = arn.split(":")[2] if arn.count(":") >= 5 else ""
        try:
            if namespace == "kms":
                return clients("kms").describe_key(KeyId=arn)["KeyMetadata"]["KeyState"] in KMS_DELETING
            if namespace == "secretsmanager":
                return "DeletedDate" in clients("secretsmanager").describe_secret(SecretId=arn)
            return bool(namespace) and _missing(clients, arn)
        except Exception as exc:  # noqa: BLE001 - recorded, the object counts as live
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if _gone(code):
                return True
            _error(errors, f"{namespace}:Describe", exc, arn)
        return False

    return check


def _split(found: Mapping[str, list[str]], deleting: Deleting) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """``found`` as (live, being deleted), stacks without any left out."""
    live: dict[str, list[str]] = {}
    going: dict[str, list[str]] = {}
    for stack, arns in found.items():
        for arn in arns:
            (going if deleting(arn) else live).setdefault(stack, []).append(arn)
    return live, going


def conflicts_of(stdout: str) -> list[dict[str, Any]]:
    """The conflicts of a ``bdz --json state rebuild`` (its report event)."""
    for line in reversed((stdout or "").splitlines()):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("conflicts"), list):
            return event["conflicts"]
    return []


def _run(command: list[str], cwd: Path, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=timeout)


# 12-16: the project said 60 minutes, yet both nightly builds ran with a 45-minute
# timeout (batch-get-builds: timeoutInMinutes 45) and timed out at 2,695 s. Cause
# unknown; until a build shows the project's value, the budget never assumes more.
OBSERVED_TIMEOUT_MINUTES = 45.0


def default_budget(env: Mapping[str, str], now: float, reserve: float = RESERVE) -> float:
    """Seconds a step may spend: until ``reserve`` before the CodeBuild
    build's timeout (the project's, capped at ``OBSERVED_TIMEOUT_MINUTES``)
    when the build says when it started and how long it may run, else
    ``DEFAULT_BUDGET``. Never negative. The sweep keeps ``JANITOR_RESERVE``
    more for janitor.py, which stops at ``RESERVE``."""
    try:
        started = float(env["CODEBUILD_START_TIME"]) / 1000  # epoch milliseconds
        timeout = min(float(env["BULDOZ_NIGHTLY_TIMEOUT_MINUTES"]), OBSERVED_TIMEOUT_MINUTES) * 60
    except (KeyError, ValueError):
        return DEFAULT_BUDGET
    return max(0.0, started + timeout - reserve - now)


def sweep_stack(stack: str, *, store_id: str, account: str, region: str, bundle: str, bdz: list[str],
                workdir: Path, run: Runner = _run, deadline: float | None = None,
                clock: Clock = time.monotonic, delete: Deleter | None = None) -> dict[str, Any]:
    """Rebuild ``stack`` from its markers into a throwaway store, then destroy it,
    then ``delete`` the objects of the rebuild's conflicts (``direct``: pid →
    outcome; a failure fails the stack at ``conflicts``).
    ``deadline`` (on ``clock``): no command runs past it (a cut command fails the stack)."""
    root = workdir / stack
    root.mkdir(parents=True)
    (root / "main.py").write_text(PROGRAM, "utf-8")
    (root / "buldoz.toml").write_text(TOML.format(stack=stack, region=region, account=account, bundle=bundle),
                                      "utf-8")
    steps = [("init", [*bdz, "state", "init", "--store-id", store_id]),
             ("rebuild", [*bdz, "--json", "state", "rebuild"]),
             ("destroy", [*bdz, "--json", "apply", "--destroy", "--yes"])]
    out: dict[str, Any] = {"stack": stack, "steps": {}}
    conflicts: list[dict[str, Any]] = []
    for name, command in steps:
        timeout = STACK_TIMEOUT if deadline is None else min(STACK_TIMEOUT, deadline - clock())
        try:
            if timeout <= 0:
                raise subprocess.TimeoutExpired(command, 0)  # the budget is spent: not even started
            proc = run(command, root, timeout)
        except (OSError, subprocess.SubprocessError) as exc:  # a timeout, no bdz: this stack only
            out["steps"][name] = {"exit": None, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}"[-2000:]}
            out["failed_at"] = name
            if isinstance(exc, subprocess.TimeoutExpired) and timeout < STACK_TIMEOUT:
                out["budget_spent"] = True  # cut by the sweep's budget, not by the stack: pending
            break
        out["steps"][name] = {"exit": proc.returncode, "stdout": (proc.stdout or "")[-2000:],
                              "stderr": (proc.stderr or "")[-2000:]}
        if name == "rebuild":
            conflicts = conflicts_of(proc.stdout)
        if proc.returncode not in (0, 2):  # 2: changes planned/applied (--detailed-exitcode style)
            out["failed_at"] = name
            break
    pids = sorted({pid for c in conflicts for pid in c.get("pids") or []})
    if pids and delete is not None:
        out["direct"] = {}
        for pid in pids:
            try:
                out["direct"][pid] = delete(pid)
            except Exception as exc:  # noqa: BLE001 - this object only: the rest is still deleted
                out["direct"][pid] = f"{getattr(exc, 'error_class', type(exc).__name__)}: {exc}"[:500]
                out.setdefault("failed_at", "conflicts")
    return out


def _label(store: str, stack: str, own: str) -> str:
    """A stack's name in the report: bare for this run's store, else ``<store>/<stack>``."""
    return stack if store == own else f"{store}/{stack}"


def sweep(*, tagging: Any, iam: Any, store_id: str, account: str, region: str, bundle: str, bdz: list[str],
          run: Runner = _run, workdir: Path | None = None, budget: float | None = None,
          clock: Clock = time.monotonic, delete: Deleter | None = None,
          deleting: Callable[[list[dict[str, str]]], Deleting] | None = None,
          finished: Callable[[list[dict[str, str]]], Finished] | None = None, jobs: int = 1) -> dict[str, Any]:
    """Discover, sweep each stack while ``budget`` seconds (None: no limit) are
    not spent, ``jobs`` stacks at a time, list again. ``pending``: what the
    stacks the budget did not reach (or cut) still hold; ``left``: what the
    swept stacks still hold; ``deleting``: objects already being deleted
    (``deleting(errors)`` tells them; default: none), neither swept nor left over.

    The stores swept: ``store_id`` (this run's), and with ``finished`` every
    other nightly store (``RUN_PREFIX``) whose run ``finished(errors)`` says is
    over (``finished_runs``: not an ``IN_PROGRESS`` build); a store whose run
    is still going is left alone (``running`` in the report). This run's stacks
    go first. Report keys: ``_label``."""
    deadline = None if budget is None else clock() + budget
    errors: list[dict[str, str]] = []
    going = deleting(errors) if deleting is not None else (lambda arn: False)
    over = finished(errors) if finished is not None else None
    running: set[str] = set()

    def accept(store: str) -> bool:
        if store == store_id:
            return True
        if over is None or not store.startswith(RUN_PREFIX):
            return False
        if over(store):
            return True
        running.add(store)
        return False

    def listed() -> dict[str, list[str]]:
        values = None if over is not None else [store_id]  # all stores: filtered by accept
        found = _discover(tagging, iam, accept, values, errors)
        stacks[:] = sorted(set(stacks) | set(found), key=lambda k: (k[0] != store_id, k))
        return {_label(store, stack, store_id): arns for (store, stack), arns in found.items()}

    stacks: list[tuple[str, str]] = []
    found, already = _split(listed(), going)
    todo = [(store, stack) for store, stack in stacks if _label(store, stack, store_id) in found]
    report: dict[str, Any] = {"store_id": store_id, "found": found, "stacks": [], "errors": errors,
                              "budget_seconds": budget, "jobs": jobs}
    pending: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bdz-sweep-") as tmp:
        base = workdir or Path(tmp)

        def one(store: str, stack: str) -> dict[str, Any] | None:
            if deadline is not None and clock() >= deadline:
                return None  # not started: pending
            out = sweep_stack(stack, store_id=store, account=account, region=region, bundle=bundle, bdz=bdz,
                              workdir=base if store == store_id else base / store, run=run, deadline=deadline,
                              clock=clock, delete=delete)
            out["stack"] = _label(store, stack, store_id)
            return out

        # one stack per worker; with jobs=1 in order, each started only while the budget lasts
        with ThreadPoolExecutor(max_workers=max(1, jobs), thread_name_prefix="sweep") as pool:
            futures = [(store, stack, pool.submit(one, store, stack)) for store, stack in todo]
            for store, stack, future in futures:
                out = future.result()
                if out is None or out.get("budget_spent"):
                    pending.append(_label(store, stack, store_id))
                if out is not None:
                    report["stacks"].append(out)
    remaining, going_now = _split(listed(), going) if found else ({}, {})
    report["pending"] = {stack: arns for stack, arns in remaining.items() if stack in pending}
    report["left"] = {stack: arns for stack, arns in remaining.items() if stack not in pending}
    report["deleting"] = {stack: sorted(set(already.get(stack, [])) | set(going_now.get(stack, [])))
                          for stack in sorted(set(already) | set(going_now))}
    report["running"] = sorted(running)  # other runs still going: their objects are theirs
    return report


def provider_delete(bundle: str, region: str) -> Deleter:
    """``Deleter`` through the AWS provider's own delete (native driver or Cloud
    Control, polled to the end), with the ambient credentials: what the engine
    would call for that object's row. NotFound (or a KMS key already pending
    deletion) is ``gone``."""
    from buldoz_aws.cloud import AwsCloud, identifier_from_pid
    from buldoz_provider.errors import CloudError
    from buldoz_provider.registry import Registry

    opened: list[tuple[Any, Any]] = []  # the bundle is read at the first delete only

    def delete(pid: str) -> str:
        if not opened:
            registry = Registry(Path(bundle))
            opened.append((registry, AwsCloud(registry)))
        registry, cloud = opened[0]
        _, partition, account, _region, local, _ = pid.split("/", 5)
        type_name = "aws:" + local
        instance = {"partition": partition, "account": account, "region": region}
        try:
            result = cloud.cloud("delete", instance=instance, type=type_name,
                                 identifier=identifier_from_pid(registry.types[type_name], pid))
            deadline = time.monotonic() + STACK_TIMEOUT
            while "pending" in result and time.monotonic() < deadline:  # Cloud Control
                time.sleep(2.0)
                result = cloud.cloud("poll", token=result["pending"]["token"])
        except CloudError as exc:
            if exc.error_class == "NotFound":
                return "gone"
            raise
        if "pending" in result:
            raise TimeoutError(f"{pid}: delete still in progress after {STACK_TIMEOUT:.0f} s")
        return "deleted"

    return delete


def _deleting(region: str) -> Callable[[list[dict[str, str]]], Deleting]:
    import botocore.session

    session = botocore.session.Session()
    made: dict[str, Any] = {}

    def client(service: str) -> Any:
        if service not in made:
            made[service] = session.create_client(service, region_name=region)
        return made[service]

    return lambda errors: being_deleted(client, errors)


def _clients(region: str) -> tuple[Any, Any]:
    import botocore.session

    session = botocore.session.Session()
    return session.create_client("resourcegroupstaggingapi", region_name=region), \
        session.create_client("iam", region_name=region)


def codebuild_client(region: str) -> Any:
    import botocore.session

    return botocore.session.Session().create_client("codebuild", region_name=region)


def _finished(region: str, project: str) -> Callable[[list[dict[str, str]]], Finished]:
    return lambda errors: finished_runs(codebuild_client(region), project, errors)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--account")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION"))
    parser.add_argument("--store-id", default=os.environ.get("BULDOZ_TEST_STORE_ID", LEGACY_STORE_ID),
                        help="this run's store id (default: BULDOZ_TEST_STORE_ID)")
    parser.add_argument("--store-id-for", metavar="BUILD_ID",
                        help="print the store id of this CodeBuild build id (store_id_for) and exit")
    parser.add_argument("--project", default=os.environ.get("CODEBUILD_BUILD_ID", "").partition(":")[0] or None,
                        help="also sweep the stores of this CodeBuild project's finished builds "
                             "(default: the project of CODEBUILD_BUILD_ID; none: this run's store only)")
    parser.add_argument("--jobs", type=int, default=JOBS, help=f"stacks swept at a time (default {JOBS})")
    parser.add_argument("--bdz", default="bdz", help="the bdz command (split on spaces)")
    parser.add_argument("--bundle", help="AWS registry bundle (default: the installed buldoz_aws one)")
    parser.add_argument("--out", help="write the JSON report here (default stdout)")
    parser.add_argument("--budget-seconds", type=float,
                        help=f"stop starting stacks after this long (default: {RESERVE + JANITOR_RESERVE:.0f} s "
                             f"before the CodeBuild build's timeout, else {DEFAULT_BUDGET:.0f} s)")
    args = parser.parse_args(argv)
    if args.store_id_for:
        print(store_id_for(args.store_id_for))
        return 0
    if not args.account or not args.region:
        parser.error("--account and --region (or AWS_REGION) are required")
    budget = args.budget_seconds if args.budget_seconds is not None \
        else default_budget(os.environ, time.time(), reserve=RESERVE + JANITOR_RESERVE)
    bundle = args.bundle
    if not bundle:
        from buldoz_aws.provider import BUNDLE

        bundle = str(BUNDLE)
    tagging, iam = _clients(args.region)
    report = sweep(tagging=tagging, iam=iam, store_id=args.store_id, account=args.account, region=args.region,
                   bundle=bundle, bdz=args.bdz.split(), budget=budget, delete=provider_delete(bundle, args.region),
                   deleting=_deleting(args.region), jobs=args.jobs,
                   finished=_finished(args.region, args.project) if args.project else None)
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", "utf-8")
    else:
        print(text)
    # pending stacks (time budget) are not a failure: the next night sweeps them
    failed = report["errors"] or any("failed_at" in s and not s.get("budget_spent") for s in report["stacks"])
    return 0 if not report["left"] and not failed else 1


if __name__ == "__main__":
    sys.exit(main())
