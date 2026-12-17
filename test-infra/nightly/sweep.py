"""Nightly sweep (docs/plan/m4-real-aws.md § Sweep): destroy whatever the
real-AWS tests left behind, found through Buldoz's own ownership markers.

Every real-AWS test store carries one store id (``BULDOZ_TEST_STORE_ID``,
default ``buldoznightlytests22222222``), so every object a test created is tagged
``buldoz:managed-by=<that id>`` and ``buldoz:stack=<the test's stack>``.
For each stack found:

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
        [--budget-seconds N]

Uses the ambient AWS credentials (and ``AWS_ENDPOINT_URL`` when set: Floci).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

MANAGED_BY = "buldoz:managed-by"
STACK = "buldoz:stack"
ROLE_PATH = "/buldoz-test/"
# test-infra's own roles share the path; they are never a test stack (and the
# runner may only read them: policies.py, HandsOffTheInfrastructure)
INFRA_ROLES = "buldoz-nightly-"
STACK_TIMEOUT = 1800.0  # one bdz command of one stack, at most
RESERVE = 300.0  # left for report.py (and the build's own teardown) before the build's timeout
JANITOR_RESERVE = 600.0  # left for janitor.py, which runs after the sweep (and spends up to RESERVE)
DEFAULT_BUDGET = 1800.0  # outside CodeBuild, or without its timeout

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
aws = {{ command = ["python", "-m", "buldoz_aws.provider"] }}
'''


def _tags(raw: Iterable[dict[str, str]]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in raw}


def _error(errors: list[dict[str, str]], call: str, exc: Exception, resource: str = "") -> None:
    code = getattr(exc, "response", {}).get("Error", {}).get("Code") or type(exc).__name__
    errors.append({"call": call, "resource": resource, "code": code, "message": str(exc)[:500]})


def discover(tagging: Any, iam: Any, store_id: str,
             errors: list[dict[str, str]] | None = None) -> dict[str, list[str]]:
    """``{stack: [arn, …]}`` of every object marked as managed by ``store_id``:
    regional objects through the Resource Groups Tagging API, IAM roles (global,
    not in the regional API) under the test role path. A failed call is
    appended to ``errors`` (a list that ends early, a role skipped), never raised."""
    errors = [] if errors is None else errors
    found: dict[str, list[str]] = {}
    token = ""
    while True:
        kwargs: dict[str, Any] = {"TagFilters": [{"Key": MANAGED_BY, "Values": [store_id]}]}
        if token:
            kwargs["PaginationToken"] = token
        try:
            page = tagging.get_resources(**kwargs)
        except Exception as exc:  # noqa: BLE001 - recorded, the rest still swept
            _error(errors, "tag:GetResources", exc)
            break
        for item in page.get("ResourceTagMappingList", []):
            stack = _tags(item.get("Tags", [])).get(STACK)
            if stack:
                found.setdefault(stack, []).append(item["ResourceARN"])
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
            if tags.get(MANAGED_BY) == store_id and tags.get(STACK):
                found.setdefault(tags[STACK], []).append(role["Arn"])
        marker = page.get("Marker") or ""
        if not page.get("IsTruncated"):
            break
    return {stack: sorted(arns) for stack, arns in sorted(found.items())}


# (command, cwd, timeout in seconds) -> the finished process
Runner = Callable[[list[str], Path, float], subprocess.CompletedProcess]
Clock = Callable[[], float]
# pid -> "deleted" | "gone"; raises when the delete fails
Deleter = Callable[[str], str]
# ARN -> True when the object is already being deleted (or gone)
Deleting = Callable[[str], bool]

# the states of an object already being deleted, per ARN namespace (what the Tagging API still lists)
KMS_DELETING = frozenset({"PendingDeletion", "PendingReplicaDeletion"})


def being_deleted(clients: Callable[[str], Any], errors: list[dict[str, str]]) -> Deleting:
    """``Deleting`` from ``clients(service)``: a KMS key pending deletion, a
    secret scheduled for deletion, or either already gone. Other namespaces
    delete at once: never. A failed call is recorded and answers False (the
    object is then swept, or reported, as any other)."""
    def check(arn: str) -> bool:
        namespace = arn.split(":")[2] if arn.count(":") >= 5 else ""
        try:
            if namespace == "kms":
                return clients("kms").describe_key(KeyId=arn)["KeyMetadata"]["KeyState"] in KMS_DELETING
            if namespace == "secretsmanager":
                return "DeletedDate" in clients("secretsmanager").describe_secret(SecretId=arn)
        except Exception as exc:  # noqa: BLE001 - recorded, the object counts as live
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code in ("NotFoundException", "ResourceNotFoundException"):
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


def sweep(*, tagging: Any, iam: Any, store_id: str, account: str, region: str, bundle: str, bdz: list[str],
          run: Runner = _run, workdir: Path | None = None, budget: float | None = None,
          clock: Clock = time.monotonic, delete: Deleter | None = None,
          deleting: Callable[[list[dict[str, str]]], Deleting] | None = None) -> dict[str, Any]:
    """Discover, sweep each stack while ``budget`` seconds (None: no limit) are
    not spent, list again. ``pending``: what the stacks the budget did not
    reach (or cut) still hold; ``left``: what the swept stacks still hold;
    ``deleting``: objects already being deleted (``deleting(errors)`` tells
    them; default: none), neither swept nor left over."""
    deadline = None if budget is None else clock() + budget
    errors: list[dict[str, str]] = []
    going = deleting(errors) if deleting is not None else (lambda arn: False)
    found, already = _split(discover(tagging, iam, store_id, errors), going)
    report: dict[str, Any] = {"store_id": store_id, "found": found, "stacks": [], "errors": errors,
                              "budget_seconds": budget}
    pending: list[str] = []
    with tempfile.TemporaryDirectory(prefix="bdz-sweep-") as tmp:
        base = workdir or Path(tmp)
        for stack in found:
            if deadline is not None and clock() >= deadline:
                pending.append(stack)
                continue
            report["stacks"].append(sweep_stack(stack, store_id=store_id, account=account, region=region,
                                                bundle=bundle, bdz=bdz, workdir=base, run=run, deadline=deadline,
                                                clock=clock, delete=delete))
            if report["stacks"][-1].get("budget_spent"):
                pending.append(stack)
    remaining, going_now = _split(discover(tagging, iam, store_id, errors), going) if found else ({}, {})
    report["pending"] = {stack: arns for stack, arns in remaining.items() if stack in pending}
    report["left"] = {stack: arns for stack, arns in remaining.items() if stack not in pending}
    report["deleting"] = {stack: sorted(set(already.get(stack, [])) | set(going_now.get(stack, [])))
                          for stack in sorted(set(already) | set(going_now))}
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", default=os.environ.get("AWS_REGION"), required=not os.environ.get("AWS_REGION"))
    parser.add_argument("--store-id", default=os.environ.get("BULDOZ_TEST_STORE_ID", "buldoznightlytests22222222"))
    parser.add_argument("--bdz", default="bdz", help="the bdz command (split on spaces)")
    parser.add_argument("--bundle", help="AWS registry bundle (default: the installed buldoz_aws one)")
    parser.add_argument("--out", help="write the JSON report here (default stdout)")
    parser.add_argument("--budget-seconds", type=float,
                        help=f"stop starting stacks after this long (default: {RESERVE + JANITOR_RESERVE:.0f} s "
                             f"before the CodeBuild build's timeout, else {DEFAULT_BUDGET:.0f} s)")
    args = parser.parse_args(argv)
    budget = args.budget_seconds if args.budget_seconds is not None \
        else default_budget(os.environ, time.time(), reserve=RESERVE + JANITOR_RESERVE)
    bundle = args.bundle
    if not bundle:
        from buldoz_aws.provider import BUNDLE

        bundle = str(BUNDLE)
    tagging, iam = _clients(args.region)
    report = sweep(tagging=tagging, iam=iam, store_id=args.store_id, account=args.account, region=args.region,
                   bundle=bundle, bdz=args.bdz.split(), budget=budget, delete=provider_delete(bundle, args.region),
                   deleting=_deleting(args.region))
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
