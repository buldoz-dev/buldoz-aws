"""Nightly janitor (docs/plan/m4-real-aws.md § Cleanup layers): aws-nuke
removes what the real-AWS tests left in the test account, whatever Buldoz
knows of it.

Three layers clean the account, each independent of the one before:

1. each test's own teardown (``bdz apply --destroy``);
2. sweep.py: rebuild from the ownership tags, then destroy (Buldoz's own
   model, so it also tests ``state rebuild``);
3. this janitor: aws-nuke (pinned in aws-nuke.toml) deletes every object of
   the types the runner may create (``TYPES``, in the test region and global
   IAM) but what the filters keep. It needs no tag and no Buldoz, so leftovers
   go even when the engine is broken or a create never got its tags.

The filters (``nuke_config``) keep an object when either holds:

- **scope**: the runner may not delete it anyway (policies.py: names without
  the test prefix, IAM outside the test path); aws-nuke would only fail on it;
- **allowlist** (``PROTECTED``): the bootstrap (name prefix
  ``buldoz-bootstrap``, CloudFormation's stack tag), test-infra (its exact
  names, ``policies.INFRA_NAMES``, and its Buldoz tags), the account's own roles (Organizations,
  SSO, AWS-managed paths, the console's CloudFormation role manager), the
  console's ``cf-templates-`` bucket, the default VPC, AWS-managed and
  already-deleted keys.

The scope alone would keep the bootstrap and the account's roles, the
allowlist alone all of them: either can be wrong without losing anything.
Before deleting, ``guard`` checks the dry run's list once more in plain
Python, independently of aws-nuke's filter engine, and refuses the run if it
names anything protected, or more than ``MAX_REMOVALS`` objects.

Runs: a dry run (the list, in the log and in the report), then the real run.
The account must be the only one in the config (aws-nuke refuses any other);
it has no alias, so the alias check is bypassed for that account only
(``--no-alias-check`` + ``bypass-alias-check-accounts``).

Time budget: as sweep.py (``sweep.default_budget``: until ``sweep.RESERVE``
before the build's timeout; the sweep keeps ``sweep.JANITOR_RESERVE`` for this
run). Too little left: not run, reported as pending, not red; a run cut at
the budget: what it did not finish is reported, not red.

Output: a JSON report (``--out``) read by report.py: what was removed, what
failed (red), errors aws-nuke logged (red, but the ``BENIGN`` ones, listed as
warnings: the ceiling's denials on the bootstrap, a queue just deleted).

Usage::

    python janitor.py --account 123456789012 --region eu-north-1 --out janitor.json \\
        [--work DIR] [--nuke PATH] [--budget-seconds N] [--dry-run-only]

Uses the ambient AWS credentials (the CodeBuild role). ``--endpoint`` (a local
Floci URL only) points aws-nuke at an emulator, for the tests.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import sweep

try:
    import policies
except ModuleNotFoundError:  # run as a script: test-infra/ is not on the path (the tests put it there)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import policies

PIN = Path(__file__).with_name("aws-nuke.toml")
RELEASES = "https://github.com/ekristen/aws-nuke/releases/download"

BOOTSTRAP = "buldoz-bootstrap"  # name prefix of every bootstrap resource, and its stack (bootstrap.cfn.yaml)
TEST_INFRA_STACK = "test-infra"  # the Buldoz stack (main.py), tag buldoz:stack
MANAGED_BY = "buldoz:managed-by"
TEST_INFRA_STORE = "m2gza2chktjdn7z6vmuvdztsad"  # its store id, tag buldoz:managed-by (deploy/deploy.py STORE_ID)
# aws-nuke refuses a config without a blocklist. No real account has this id; the guard
# that matters is that ``accounts`` names the test account alone.
BLOCKLIST = ["000000000000"]
MAX_REMOVALS = 300  # more in one night means a filter is wrong, not that the tests leaked that much
MIN_BUDGET = 120.0  # below this, the janitor does not start (two scans and a few deletion passes)
MAX_WAIT_RETRIES = 60  # passes (5 s apart) without progress before aws-nuke gives up on a waiting object

# aws-nuke resource types, by the runner statement (policies.py) whose objects they
# remove: what the runner may create is what the tests can leave. Cloud Control goes
# through the same service permissions, so it adds no type. A new type under test
# needs its line here (test_janitor.py checks every write statement has one).
TYPES_BY_STATEMENT = {
    "Ec2UnderTest": ["EC2VPC", "EC2Subnet", "EC2SecurityGroup"],
    "KeysUnderTest": ["KMSKey"],
    "TopicsUnderTest": ["SNSTopic"],
    "QueuesUnderTest": ["SQSQueue"],
    "BucketsUnderTest": ["S3Bucket"],
    "RolesUnderTest": ["IAMRole"],
    "TestIamRolePolicies": ["IAMRolePolicyAttachment", "IAMRolePolicy"],
    "TestIamPolicies": ["IAMPolicy"],
    "LogGroupsUnderTest": ["CloudWatchLogsLogGroup"],
    "SecretsUnderTest": ["SecretsManagerSecret"],
    "ProjectsUnderTest": ["CodeBuildProject"],
    "SchedulesUnderTest": ["SchedulerSchedule"],
    "BudgetsUnderTest": ["BudgetsBudget"],
    "FunctionsUnderTest": ["LambdaFunction"],  # a function's permissions go with it
    "MappingsUnderTest": ["LambdaEventSourceMapping"],
}
TYPES = [t for types in TYPES_BY_STATEMENT.values() for t in types]

# aws-nuke's property holding the object's name, for the types the runner may only
# touch on names carrying the test prefix (policies.py: *bdzt* resources).
NAME = {"SQSQueue": "QueueURL", "SNSTopic": "TopicARN", "S3Bucket": "Name", "CloudWatchLogsLogGroup": "Name",
        "SecretsManagerSecret": "Name", "CodeBuildProject": "ProjectName", "SchedulerSchedule": "Name",
        "BudgetsBudget": "Name", "LambdaFunction": "Name",
        "LambdaEventSourceMapping": "FunctionArn"}  # a mapping has no name: the function it feeds
# IAM: the object's path (the runner writes under ROLE_PATH only) and its role's name.
PATH = {"IAMRole": "Path", "IAMPolicy": "Path", "IAMRolePolicyAttachment": "RolePath", "IAMRolePolicy": "role:Path"}
ROLE_NAME = {"IAMRole": "Name", "IAMRolePolicyAttachment": "RoleName", "IAMRolePolicy": "role:RoleName"}

# The account's own roles (project account in an Organization, console sign-in,
# AWS services): kept by path and by name.
ACCOUNT_ROLE_PATHS = ["/aws-service-role/", "/aws-reserved/", "/managed/", "/service-role/"]
ACCOUNT_ROLES = ["AccountFullAccessRole", "OrganizationAccountAccessRole", "AWSManagedAccountManagementAccessRole",
                 "AWSManagedAdvancedFeaturesActivationRole"]
ACCOUNT_ROLE_PREFIXES = ["AWSReservedSSO_", "AWSReservedSSM_", "AWSServiceRoleFor",
                         "CloudFormationRoleManager-"]  # the console's prefilled role (bootstrap stack creation)
# Tags of what must stay: CloudFormation's on the bootstrap's objects, Buldoz's on test-infra's.
PROTECTED_TAGS = {"aws:cloudformation:stack-name": BOOTSTRAP, "buldoz:stack": TEST_INFRA_STACK,
                  "buldoz:managed-by": TEST_INFRA_STORE}


def _keep(prop: str, value: str, kind: str = "exact", invert: bool = False) -> dict[str, Any]:
    """One aws-nuke filter: the object is kept when it matches (or, inverted, when it does not)."""
    return {"property": prop, "type": kind, "value": value, **({"invert": True} if invert else {})}


def scope_filters() -> dict[str, list[dict[str, Any]]]:
    """Keep what the runner may not delete (policies.py): the janitor's reach is the tests'."""
    out: dict[str, list[dict[str, Any]]] = {t: [_keep(p, policies.PREFIX, "contains", invert=True)]
                                            for t, p in NAME.items()}
    out["SchedulerSchedule"].append(_keep("GroupName", "default", invert=True))  # schedule/default/*bdzt*
    for t, p in PATH.items():
        out.setdefault(t, []).append(_keep(p, policies.ROLE_PATH, "prefix", invert=True))
    return out


def protected_filters() -> dict[str, list[dict[str, Any]]]:
    """The allowlist: the bootstrap, test-infra, the account's own objects."""
    tags = [_keep(f"tag:{key}", value) for key, value in PROTECTED_TAGS.items()]
    tags += [_keep(f"tag:role:{key}", value) for key, value in PROTECTED_TAGS.items()]  # attachments, inline
    out: dict[str, list[dict[str, Any]]] = {"__global__": tags}
    # the bootstrap's names start with its prefix (no bounded role may create one: the
    # ceiling's HandsOffTheBootstrap); test-infra's are exact (policies.INFRA_NAMES): a
    # test object merely containing "buldoz-nightly" is the tests' and goes
    for t, p in {**NAME, **ROLE_NAME, "IAMPolicy": "Name"}.items():
        out.setdefault(t, []).extend([_keep(p, BOOTSTRAP, "prefix"), _keep(p, f"/buldoz/{BOOTSTRAP}", "prefix"),
                                      *(_keep(p, name) for name in sorted(policies.INFRA_NAMES))])
    for t, p in ROLE_NAME.items():
        out[t] += [_keep(p, name) for name in ACCOUNT_ROLES]
        out[t] += [_keep(p, prefix, "prefix") for prefix in ACCOUNT_ROLE_PREFIXES]
    for t, p in PATH.items():
        out[t] += [_keep(p, path, "prefix") for path in ACCOUNT_ROLE_PATHS]
    out["S3Bucket"].append(_keep("Name", "cf-templates-", "prefix"))  # the console's template uploads
    out["EC2VPC"] = [_keep("IsDefault", "true")]
    out["EC2Subnet"] = [_keep("DefaultVPC", "true"), _keep("DefaultForAz", "true")]
    out["EC2SecurityGroup"] = [_keep("Name", "default")]  # every VPC's own (aws-nuke keeps them too)
    out["KMSKey"] = [_keep("Manager", "AWS"), _keep("State", "PendingDeletion"),  # aws-nuke's own filter, again
                     _keep("State", "PendingReplicaDeletion")]
    return out


def running_filters(stores: Iterable[str]) -> list[dict[str, Any]]:
    """Keep the objects of the nightly runs still going (``stores``: their store
    ids, sweep.running_stores): two runs may overlap, and the janitor of one
    must not delete what the other is testing."""
    return [_keep(f"tag:{prefix}{MANAGED_BY}", store) for store in sorted(stores) for prefix in ("", "role:")]


_RE2_SPECIAL = re.compile(r"([\\.+*?()|\[\]{}^$])")


def only_filters(approved: Mapping[str, Iterable[str]]) -> dict[str, list[dict[str, Any]]]:
    """For the real run: per type, keep every object but those ``approved``
    (the dry run's would-remove list, as the guard passed it), by name. aws-nuke
    lists again before deleting; without these, what appeared since the dry
    run (another build's objects, code review of 12-17) would go unguarded."""
    out: dict[str, list[dict[str, Any]]] = {}
    for t in TYPES:
        names = sorted(approved.get(t, []))
        pattern = "^(?:" + "|".join(_RE2_SPECIAL.sub(r"\\\1", n) for n in names) + ")$" if names else "^$"
        out[t] = [{"type": "regex", "value": pattern, "invert": True}]  # no property: the object's name
    return out


def nuke_config(account: str, region: str, endpoint: str | None = None,
                running: Iterable[str] = (), approved: Mapping[str, Iterable[str]] | None = None) -> dict[str, Any]:
    """aws-nuke's configuration (JSON, which its YAML parser reads): this account
    only, the test region and global IAM, ``TYPES``, the scope and the allowlist
    (and the objects of the ``running`` stores: ``running_filters``; with
    ``approved``, only those objects may go: ``only_filters``).
    ``endpoint``: every service on one local emulator (Floci), region only."""
    filters = protected_filters()
    filters["__global__"] += running_filters(running)
    for t, more in scope_filters().items():
        filters.setdefault(t, []).extend(more)
    for t, more in (only_filters(approved) if approved is not None else {}).items():
        filters.setdefault(t, []).extend(more)
    config: dict[str, Any] = {
        "regions": ["global", region],
        "blocklist": BLOCKLIST,
        "bypass-alias-check-accounts": [account],
        "accounts": {account: {"filters": filters}},
        "resource-types": {"includes": TYPES},
    }
    if endpoint:
        _require_local(endpoint)
        # aws-nuke maps a type to the first service its lower-cased name starts with;
        # "" (every type, and the account's session) comes last.
        services = ["sts", "iam", "ec2", "sqs", "sns", "s3", "kms", "cloudwatchlogs", "secretsmanager",
                    "codebuild", "scheduler", "budgets", "lambda", ""]
        config["regions"] = [region]  # an emulator has no global partition: IAM answers in the region
        config["endpoints"] = [{"region": region, "services": [{"service": s, "url": endpoint} for s in services]}]
    return config


def _require_local(endpoint: str) -> None:
    host = urlparse(endpoint).hostname
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise JanitorError(f"--endpoint must be a local emulator (Floci), got {endpoint!r}")


class JanitorError(RuntimeError):
    pass


# ---- the binary


def pinned(pin: Path = PIN) -> dict[str, Any]:
    return tomllib.loads(pin.read_text("utf-8"))


def arch(machine: str | None = None) -> str:
    machine = (machine or platform.machine()).lower()
    names = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
    if machine not in names:
        raise JanitorError(f"no pinned aws-nuke for machine {machine!r}")
    return names[machine]


Opener = Callable[[str], Any]  # url -> a readable, closable response


def _open(url: str) -> Any:
    return urllib.request.urlopen(url, timeout=300)  # noqa: S310 - a fixed https URL


def fetch(dest: Path, *, pin: Path = PIN, machine: str | None = None, opener: Opener = _open) -> Path:
    """Download the pinned release archive for this machine, refuse it unless its
    SHA-256 is the pinned one, and extract the ``aws-nuke`` binary (only it) into ``dest``."""
    spec = pinned(pin)
    version, name = spec["version"], arch(machine)
    url = f"{RELEASES}/{version}/aws-nuke-{version}-linux-{name}.tar.gz"
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest / "aws-nuke.tar.gz"
    digest = hashlib.sha256()
    with opener(url) as response, archive.open("wb") as out:
        while chunk := response.read(1 << 20):
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != spec["sha256"][name]:
        archive.unlink()
        raise JanitorError(f"{url}: SHA-256 {digest.hexdigest()}, pinned {spec['sha256'][name]}: refused")
    binary = dest / "aws-nuke"
    with tarfile.open(archive, "r:gz") as tar:
        member = next((m for m in tar.getmembers() if m.name.lstrip("./") == "aws-nuke"), None)
        if member is None or not member.isfile():
            raise JanitorError(f"{url}: no aws-nuke file in the archive")
        with tar.extractfile(member) as src, binary.open("wb") as out:  # type: ignore[union-attr]
            shutil.copyfileobj(src, out)
    archive.unlink()
    binary.chmod(0o755)
    return binary


# ---- running and reading aws-nuke

# (command, timeout in seconds) -> (exit code, None when cut by the timeout; stdout + stderr)
Runner = Callable[[list[str], float], tuple[int | None, str]]
Clock = Callable[[], float]


def _run(command: list[str], timeout: float) -> tuple[int | None, str]:
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        out = b"".join(x if isinstance(x, bytes) else (x or "").encode() for x in (exc.stdout, exc.stderr))
        return None, out.decode("utf-8", "replace")
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def command(nuke: str, config: Path, region: str, *, real: bool) -> list[str]:
    cmd = [nuke, "run", "--config", str(config), "--no-alias-check", "--no-prompt", "--prompt-delay", "3",
           "--log-format", "json", "--default-region", region]
    if real:
        cmd += ["--no-dry-run", "--quiet", "--max-wait-retries", str(MAX_WAIT_RETRIES)]
    return cmd


REMOVE = {"new", "new-dependency"}  # a dry run's "would remove"
DONE = {"finished"}
LOG_ERRORS = {"error", "fatal", "panic"}


def _one_line(text: str, limit: int = 400) -> str:
    return re.sub(r"\s+", " ", text).strip()[:limit]


def parse(output: str) -> dict[str, Any]:
    """aws-nuke's JSON log: the last state of every object it listed (by region,
    type and name), the scan's counts, the errors and warnings it logged. A
    failed object's reason is the error line that follows it in the final list."""
    items: dict[tuple[str, str, str], dict[str, Any]] = {}
    errors: list[str] = []
    warnings: list[str] = []
    scan: dict[str, int] = {}
    last_failed: tuple[str, str, str] | None = None
    for line in output.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            if line.strip():
                warnings.append(_one_line(line))
            continue
        if not isinstance(record, dict):
            continue
        level, msg = record.get("level", ""), str(record.get("msg", ""))
        if "type" in record and "state" in record:
            props = {k.removeprefix("prop:"): v for k, v in record.items() if k.startswith("prop:")}
            name = str(record.get("name") or json.dumps(props, sort_keys=True))
            key = (str(record.get("owner", "")), str(record["type"]), name)
            items[key] = {"region": key[0], "type": key[1], "name": name, "state": record["state"],
                          "msg": msg, "props": props}
            last_failed = key if record["state"] == "failed" else None
            continue
        if msg.startswith("Scan complete"):
            scan = {k: int(record[k]) for k in ("total", "nukeable", "filtered") if k in record}
        detail = " ".join(f"{k}={record[k]}" for k in ("resource_type", "roleName", "arn", "key", "error")
                          if k in record)
        text = _one_line(f"{msg} {detail}")
        if level in LOG_ERRORS and last_failed is not None and "reason" not in items[last_failed]:
            items[last_failed]["reason"] = text  # printed right after the failed object (libnuke)
        elif level in LOG_ERRORS:
            errors.append(text)
        elif level == "warning":
            warnings.append(text)
        last_failed = None
    return {"items": list(items.values()), "scan": scan, "errors": errors, "warnings": warnings}


def _by_type(items: Iterable[dict[str, Any]], states: set[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for item in items:
        if item["state"] in states:
            out.setdefault(item["type"], []).append(item["name"])
    return {t: sorted(names) for t, names in sorted(out.items())}


# What may never be deleted, checked on the dry run's list in plain Python (not
# through aws-nuke's filters): a protected name anywhere in the object's name or
# properties, or an object outside the runner's scope.
GUARD_WORDS = [BOOTSTRAP, TEST_INFRA_STORE, "cf-templates-", *ACCOUNT_ROLE_PATHS, *ACCOUNT_ROLES,
               *ACCOUNT_ROLE_PREFIXES]


def _infra_name(text: str) -> str | None:
    """The test-infra name ``text`` is, or ends an ARN or URL with, if any."""
    for name in policies.INFRA_NAMES:
        if text == name or text.endswith(("/" + name, ":" + name)):
            return name
    return None


def guard(item: Mapping[str, Any], running: Iterable[str] = ()) -> str | None:
    """Why ``item`` (a would-remove object of ``parse``) must not be deleted, or
    None. ``running``: the store ids of the nightly runs still going."""
    props: Mapping[str, str] = item.get("props") or {}
    for prefix in ("tag:", "tag:role:"):
        if props.get(prefix + MANAGED_BY) in set(running):
            return f"an object of a run still going (store {props[prefix + MANAGED_BY]})"
    for text in [item["name"], *props.values()]:
        for word in GUARD_WORDS:
            if word in str(text):
                return f"names {word!r}"
        if name := _infra_name(str(text)):
            return f"test-infra's {name!r}"
    for key, value in props.items():
        tag = key.removeprefix("tag:").removeprefix("role:")
        if key.startswith("tag:") and PROTECTED_TAGS.get(tag) == value:
            return f"tagged {tag}={value}"
    if "true" in (props.get("IsDefault"), props.get("DefaultVPC"), props.get("DefaultForAz")):
        return "part of the default VPC"
    if props.get("Manager") == "AWS":
        return "an AWS-managed key"
    if props.get("State") in ("PendingDeletion", "PendingReplicaDeletion"):
        return "a key already scheduled for deletion"
    if item["type"] == "EC2SecurityGroup" and props.get("Name") == "default":
        return "a VPC's default security group (goes with its VPC)"
    if item["type"] in NAME and policies.PREFIX not in props.get(NAME[item["type"]], ""):
        return f"out of the runner's scope (no {policies.PREFIX!r} in its name)"
    if item["type"] in PATH and not props.get(PATH[item["type"]], "").startswith(policies.ROLE_PATH):
        return f"out of the runner's scope (not under {policies.ROLE_PATH})"
    if item["type"] not in TYPES:
        return "a type the janitor does not handle"
    return None


def janitor(*, account: str, region: str, work: Path, nuke: Callable[[Path], Path], run: Runner | None = None,
            budget: float | None = None, clock: Clock = time.monotonic, endpoint: str | None = None,
            dry_run_only: bool = False, running: Iterable[str] = (),
            still_running: Callable[[], Iterable[str]] | None = None) -> dict[str, Any]:
    """Dry run, guard, real run. ``nuke(work)`` returns the binary (``fetch``, or a
    given one). ``running``: store ids of other nightly runs still going, whose
    objects are kept. Never raises: a failure is in the report (``errors``)."""
    run = run or _run
    running = sorted(running)
    report: dict[str, Any] = {"version": pinned()["version"], "budget_seconds": budget, "removed": {},
                              "failed": [], "unfinished": {}, "errors": [], "warnings": [], "running": running}
    start = clock()
    if budget is not None and budget < MIN_BUDGET:
        report["skipped"] = f"time budget spent ({max(budget, 0):.0f} s left)"
        return report

    def left() -> float:
        return 3600.0 if budget is None else budget - (clock() - start)

    try:
        work.mkdir(parents=True, exist_ok=True)
        binary = str(nuke(work))
        config = work / "nuke-config.json"
        config.write_text(json.dumps(nuke_config(account, region, endpoint, running), indent=1) + "\n", "utf-8")

        code, output = run(command(binary, config, region, real=False), left())
        listing = parse(output)
        _log("dry run", listing)
        report["listing"] = {"would_remove": _by_type(listing["items"], REMOVE), "scan": listing["scan"],
                             "exit": code}
        _sort_errors(report, listing)
        if code is None:
            report["budget_spent"] = True
            return report
        if code != 0:
            report["errors"].append(f"aws-nuke dry run: exit {code}")
            return report
        doomed = [i for i in listing["items"] if i["state"] in REMOVE]
        refused = [f"{i['type']} {i['name']}: {why}" for i in doomed if (why := guard(i, running))]
        if refused:
            report["errors"] += [f"guard: refusing the run, the dry run would remove {r}" for r in refused]
            return report
        if len(doomed) > MAX_REMOVALS:
            report["errors"].append(f"guard: refusing the run, the dry run would remove {len(doomed)} objects "
                                    f"(more than {MAX_REMOVALS}: a filter is wrong)")
            return report
        if not doomed or dry_run_only:
            return report
        if left() < MIN_BUDGET / 2:
            report["budget_spent"] = True  # listed, nothing deleted: the next night's
            report["unfinished"] = report["listing"]["would_remove"]
            return report

        if still_running is not None:  # a build started since the dry run: its objects are its own
            now_running = sorted(set(running) | set(still_running()))
            refused = [f"{i['type']} {i['name']}: {why}" for i in doomed if (why := guard(i, now_running))]
            if refused:
                report["errors"] += [f"guard: refusing the run, it would remove {r}" for r in refused]
                return report
            running = report["running"] = now_running
        approved = _by_type(doomed, REMOVE)
        config = work / "nuke-config-run.json"
        config.write_text(json.dumps(nuke_config(account, region, endpoint, running, approved), indent=1) + "\n",
                          "utf-8")
        code, output = run(command(binary, config, region, real=True), left())
        result = parse(output)
        _log("run", result)
        report["exit"] = code
        _sort_errors(report, result)
        report["removed"] = _by_type(result["items"], DONE)
        report["failed"] = [{"type": i["type"], "name": i["name"], "reason": i.get("reason", "")}
                            for i in result["items"] if i["state"] == "failed"]
        report["unfinished"] = _by_type(result["items"], {"new", "new-dependency", "pending",
                                                          "pending-dependency", "waiting", "hold"})
        if code is None:
            report["budget_spent"] = True  # what is unfinished is the next night's
        elif code != 0 and not report["failed"]:
            report["errors"].append(f"aws-nuke run: exit {code}")
    except Exception as exc:  # noqa: BLE001 - reported (red), the build goes on to report.py
        report["errors"].append(f"{type(exc).__name__}: {exc}")
    return report


# aws-nuke error lines that are no failure (warnings in the report, not red):
# (pattern, why). Night of 12-17: 35 of the first, 4 of the second, all harmless.
BENIGN = [
    # ListQueues still lists a queue for up to a minute after DeleteQueue (the same lag
    # as after CreateQueue, buldoz-aws mapping SQS `lookup`); aws-nuke re-lists between
    # its deletion passes, and ListQueueTags on such a queue answers NonExistentQueue
    (re.compile(r"NonExistentQueue"), "a queue just deleted, still listed by ListQueues"),
    # the ceiling's HandsOffTheBootstrap denies listing the bootstrap roles' policies
    # (kept anyway); README § Ceiling: the optional change that lifts it
    (re.compile(re.escape(BOOTSTRAP)), "a list call the ceiling denies on the bootstrap (kept anyway)"),
]


def benign(error: str) -> str | None:
    """Why an aws-nuke error line is no failure, or None (it is red)."""
    return next((why for pattern, why in BENIGN if pattern.search(error)), None)


def _sort_errors(report: dict[str, Any], parsed: Mapping[str, Any]) -> None:
    """aws-nuke's error lines are red, but the ``BENIGN`` ones (warnings)."""
    for error in parsed["errors"]:
        (report["warnings"] if benign(error) else report["errors"]).append(error)
    report["warnings"] += parsed["warnings"]


def _log(phase: str, parsed: Mapping[str, Any]) -> None:
    """A readable line per object on stderr (the CodeBuild log); a benign error
    line as a warning with its reason, once per reason and text."""
    for item in parsed["items"]:
        print(f"janitor {phase}: {item['region']} - {item['type']} - {item['name']} - {item['msg']}"
              + (f" - {item['reason']}" if item.get("reason") else ""), file=sys.stderr)
    seen: dict[str, int] = {}
    for error in parsed["errors"]:
        seen[error] = seen.get(error, 0) + 1
    for error, count in seen.items():
        why = benign(error)
        times = f" (x{count})" if count > 1 else ""
        print(f"janitor {phase}: " + (f"warning: {error}{times} - {why}" if why else f"error: {error}{times}"),
              file=sys.stderr)


def failed(report: Mapping[str, Any]) -> bool:
    return bool(report.get("errors") or report.get("failed"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", default=os.environ.get("AWS_REGION"), required=not os.environ.get("AWS_REGION"))
    parser.add_argument("--out", help="write the JSON report here (default stdout)")
    parser.add_argument("--work", type=Path, help="config and binary (default: a temporary directory)")
    parser.add_argument("--nuke", help="an aws-nuke binary to use instead of the pinned download")
    parser.add_argument("--budget-seconds", type=float,
                        help=f"stop after this long (default: {sweep.RESERVE:.0f} s before the CodeBuild build's "
                             f"timeout, else {sweep.DEFAULT_BUDGET:.0f} s)")
    parser.add_argument("--dry-run-only", action="store_true", help="list, delete nothing")
    parser.add_argument("--endpoint", help="a local emulator (Floci) for every service: tests only")
    parser.add_argument("--store-id", default=os.environ.get("BULDOZ_TEST_STORE_ID", sweep.LEGACY_STORE_ID),
                        help="this run's store id (default: BULDOZ_TEST_STORE_ID): its objects go")
    parser.add_argument("--project", default=os.environ.get("CODEBUILD_BUILD_ID", "").partition(":")[0] or None,
                        help="keep the objects of this CodeBuild project's other builds still running "
                             "(default: the project of CODEBUILD_BUILD_ID)")
    args = parser.parse_args(argv)
    errors: list[dict[str, str]] = []
    running: set[str] = set()
    if args.project:
        # unknown (a failed call): red, and the run goes on as if no other run were going
        running = (sweep.running_stores(sweep.codebuild_client(args.region), args.project, errors) or set()) \
            - {args.store_id}
    budget = args.budget_seconds if args.budget_seconds is not None else sweep.default_budget(os.environ, time.time())

    def nuke(work: Path) -> Path:
        return Path(args.nuke) if args.nuke else fetch(work)

    def still_running() -> set[str]:  # asked again before the real run; unknown: red, as above
        if not args.project:
            return set()
        return (sweep.running_stores(sweep.codebuild_client(args.region), args.project, errors) or set()) \
            - {args.store_id}

    with tempfile.TemporaryDirectory(prefix="bdz-janitor-") as tmp:
        report = janitor(account=args.account, region=args.region, work=args.work or Path(tmp), nuke=nuke,
                         budget=budget, endpoint=args.endpoint, dry_run_only=args.dry_run_only, running=running,
                         still_running=still_running)
    report["errors"] += [f"{e['call']} {e['resource']}: {e['code']}: {e['message']}" for e in errors]
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", "utf-8")
    else:
        print(text)
    return 1 if failed(report) else 0


if __name__ == "__main__":
    sys.exit(main())
