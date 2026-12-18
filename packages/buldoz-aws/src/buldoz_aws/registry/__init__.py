"""The AWS registry bundle and the build it must be.

The bundle (``buldoz_aws/bundle``) is built from a checkout's ``registry/``
sources (``build.py``, which needs the dev dependencies) and not checked in;
``registry/aws/generated-report.json`` (checked in) records the root a build
of these sources gives. A bundle whose root is another one is stale: built
before the last registry change (DX audit A3: a checkout's bundle without the
Lambda ``Function`` autoname, so ``Function("worker", ...)`` failed at apply).
The provider refuses to start on one (``stale``) and CI refuses a wheel
carrying one (``build --verify``). Light on purpose: the provider imports it
at start.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[5]  # …/src/buldoz_aws/registry/__init__.py → repository root
REPORT = REPO / "registry" / "aws" / "generated-report.json"
WHEEL_MANIFEST = "buldoz_aws/bundle/manifest.json"


def recorded_root(report: Path = REPORT) -> str | None:
    """The root the checkout's report records; None outside a checkout (an installed wheel)."""
    if not report.is_file():
        return None
    return json.loads(report.read_text("utf-8"))["root"]


def bundle_root(path: Path) -> str | None:
    """The root of a bundle directory, or of the bundle a wheel ships; None when there is none."""
    if path.is_file() and path.suffix == ".whl":
        with zipfile.ZipFile(path) as wheel:
            if WHEEL_MANIFEST not in wheel.namelist():
                return None
            return json.loads(wheel.read(WHEEL_MANIFEST)).get("root")
    manifest = path / "manifest.json"
    if not manifest.is_file():
        return None
    return json.loads(manifest.read_text("utf-8")).get("root")


def stale(bundle: Path, report: Path = REPORT) -> str | None:
    """Why ``bundle`` (a directory or a wheel) is not the build the checkout's
    report records, or None: it is, or there is no checkout to compare with."""
    want = recorded_root(report)
    if want is None:
        return None
    got = bundle_root(bundle)
    if got == want:
        return None
    if got is None:
        return f"no registry bundle in {bundle}: build it with `uv run python -m buldoz_aws.registry.build`"
    shown = report.relative_to(REPO) if report.is_relative_to(REPO) else report
    return (f"the registry bundle in {bundle} is stale: root {got}, {shown} records {want} (built before a "
            "registry change); rebuild it with `uv run python -m buldoz_aws.registry.build`")
