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
3. ``bdz apply --destroy --yes``: everything rebuilt is deleted.

Then the markers are listed again: what is still there is reported as left
over (a provider bug worth an issue). A call that fails while listing (an
AccessDenied) is recorded in ``errors`` and the sweep goes on with what it
found. Output: a JSON report on stdout or ``--out``, read by report.py.

Usage::

    python sweep.py --account 123456789012 --region eu-north-1 [--bdz bdz] [--out sweep.json]

Uses the ambient AWS credentials (and ``AWS_ENDPOINT_URL`` when set: Floci).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

MANAGED_BY = "buldoz:managed-by"
STACK = "buldoz:stack"
ROLE_PATH = "/buldoz-test/"
# test-infra's own roles share the path; they are never a test stack (and the
# runner may only read them: policies.py, HandsOffTheInfrastructure)
INFRA_ROLES = "buldoz-nightly-"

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


Runner = Callable[[list[str], Path], subprocess.CompletedProcess]


def _run(command: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=1800)


def sweep_stack(stack: str, *, store_id: str, account: str, region: str, bundle: str, bdz: list[str],
                workdir: Path, run: Runner = _run) -> dict[str, Any]:
    """Rebuild ``stack`` from its markers into a throwaway store, then destroy it."""
    root = workdir / stack
    root.mkdir(parents=True)
    (root / "main.py").write_text(PROGRAM, "utf-8")
    (root / "buldoz.toml").write_text(TOML.format(stack=stack, region=region, account=account, bundle=bundle),
                                      "utf-8")
    steps = [("init", [*bdz, "state", "init", "--store-id", store_id]),
             ("rebuild", [*bdz, "--json", "state", "rebuild"]),
             ("destroy", [*bdz, "--json", "apply", "--destroy", "--yes"])]
    out: dict[str, Any] = {"stack": stack, "steps": {}}
    for name, command in steps:
        try:
            proc = run(command, root)
        except (OSError, subprocess.SubprocessError) as exc:  # a timeout, no bdz: this stack only
            out["steps"][name] = {"exit": None, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}"[-2000:]}
            out["failed_at"] = name
            break
        out["steps"][name] = {"exit": proc.returncode, "stdout": (proc.stdout or "")[-2000:],
                              "stderr": (proc.stderr or "")[-2000:]}
        if proc.returncode not in (0, 2):  # 2: changes planned/applied (--detailed-exitcode style)
            out["failed_at"] = name
            break
    return out


def sweep(*, tagging: Any, iam: Any, store_id: str, account: str, region: str, bundle: str, bdz: list[str],
          run: Runner = _run, workdir: Path | None = None) -> dict[str, Any]:
    errors: list[dict[str, str]] = []
    found = discover(tagging, iam, store_id, errors)
    report: dict[str, Any] = {"store_id": store_id, "found": found, "stacks": [], "errors": errors}
    with tempfile.TemporaryDirectory(prefix="bdz-sweep-") as tmp:
        base = workdir or Path(tmp)
        for stack in found:
            report["stacks"].append(sweep_stack(stack, store_id=store_id, account=account, region=region,
                                                bundle=bundle, bdz=bdz, workdir=base, run=run))
    report["left"] = discover(tagging, iam, store_id, errors) if found else {}
    return report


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
    args = parser.parse_args(argv)
    bundle = args.bundle
    if not bundle:
        from buldoz_aws.provider import BUNDLE

        bundle = str(BUNDLE)
    tagging, iam = _clients(args.region)
    report = sweep(tagging=tagging, iam=iam, store_id=args.store_id, account=args.account, region=args.region,
                   bundle=bundle, bdz=args.bdz.split())
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", "utf-8")
    else:
        print(text)
    failed = report["errors"] or any("failed_at" in s for s in report["stacks"])
    return 0 if not report["left"] and not failed else 1


if __name__ == "__main__":
    sys.exit(main())
