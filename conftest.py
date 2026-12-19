"""Test session setup: the registry bundle is built, not checked in
(docs/plan/m2-cloudcontrol-generic.md § Scale). Build it once, before any
test, when it is missing or is not the build the report records.

With pytest-xdist the controller builds it before the workers start. When the
session built it, ``BULDOZ_AWS_SESSION_BUILD_REPORT`` (inherited by the
workers) names the report of that build, which test_aws_scale.py checks
against the checked-in one instead of building a second time.

A session asking only for tfaws tests (``conformance/tfaws``,
``packages/buldoz-tfaws``: the tfaws CI job) builds nothing here: they never
use the native bundle (their own is built by ``buldoz_tfaws.build.ensure``)."""

import os
import shutil
import tempfile
from pathlib import Path

import pytest

SESSION_REPORT_ENV = "BULDOZ_AWS_SESSION_BUILD_REPORT"
_TMP = pytest.StashKey[Path]()


TFAWS_ONLY = ("conformance/tfaws", "packages/buldoz-tfaws")  # never use the native bundle


def _tfaws_only(config) -> bool:
    """Only tfaws tests asked for (the tfaws CI job): no native bundle to build."""
    root = Path(__file__).resolve().parent
    paths = [Path(config.invocation_params.dir, a.split("::")[0]).resolve() for a in config.args]
    return bool(paths) and all(any(p.is_relative_to(root / t) for t in TFAWS_ONLY) for p in paths)


def pytest_configure(config):
    if hasattr(config, "workerinput"):  # xdist worker: the controller has built the bundle
        return
    if _tfaws_only(config):
        return
    from buldoz_aws.registry.build import ensure

    tmp = config.stash[_TMP] = Path(tempfile.mkdtemp(prefix="buldoz-aws-session-"))
    report = tmp / "report.json"
    ensure(report=report)
    if report.is_file():
        os.environ[SESSION_REPORT_ENV] = str(report)


def pytest_unconfigure(config):
    tmp = config.stash.get(_TMP, None)
    if tmp is not None:
        os.environ.pop(SESSION_REPORT_ENV, None)
        shutil.rmtree(tmp, ignore_errors=True)
