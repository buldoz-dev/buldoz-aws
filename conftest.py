"""Test session setup: the registry bundle is built, not checked in
(docs/plan/m2-cloudcontrol-generic.md § Scale). Build it once, before any
test, when it is missing or is not the build the report records.

With pytest-xdist the controller builds it before the workers start. When the
session built it, ``BULDOZ_AWS_SESSION_BUILD_REPORT`` (inherited by the
workers) names the report of that build, which test_aws_scale.py checks
against the checked-in one instead of building a second time.

A session asking only for tfaws tests (``conformance/tfaws``,
``packages/buldoz-tfaws``: the tfaws CI job) builds nothing here: they never
use the native bundle (their own is built by ``buldoz_tfaws.build.ensure``).

The controller also names the directory of the run's shared needs
(conformance/aws/run_needs.py: one KMS key per run for the matrix's kit tests,
whichever worker makes it), inherited by the workers through
``BULDOZ_TEST_RUN_NEEDS``, and deletes what they recorded there once the
session is over."""

import importlib.util
import os
import shutil
import tempfile
from pathlib import Path

import pytest

SESSION_REPORT_ENV = "BULDOZ_AWS_SESSION_BUILD_REPORT"
_TMP = pytest.StashKey[Path]()
_NEEDS = pytest.StashKey[Path]()
RUN_NEEDS = Path(__file__).resolve().parent / "conformance" / "aws" / "run_needs.py"


def _run_needs():
    """conformance/aws/run_needs.py, loaded by path (stdlib and botocore only)."""
    spec = importlib.util.spec_from_file_location("buldoz_aws_run_needs", RUN_NEEDS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TFAWS_ONLY = ("conformance/tfaws", "packages/buldoz-tfaws")  # never use the native bundle


def _tfaws_only(config) -> bool:
    """Only tfaws tests asked for (the tfaws CI job): no native bundle to build."""
    root = Path(__file__).resolve().parent
    paths = [Path(config.invocation_params.dir, a.split("::")[0]).resolve() for a in config.args]
    return bool(paths) and all(any(p.is_relative_to(root / t) for t in TFAWS_ONLY) for p in paths)


def pytest_configure(config):
    if hasattr(config, "workerinput"):  # xdist worker: the controller has built the bundle
        return
    env = _run_needs().ENV
    if not os.environ.get(env):  # an outer session's wins (a pytest run inside a test)
        needs = config.stash[_NEEDS] = Path(tempfile.mkdtemp(prefix="buldoz-aws-run-needs-"))
        os.environ[env] = str(needs)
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


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    """The controller (or the only process), every worker done: the run's
    shared needs are deleted once (run_needs.finish)."""
    needs = session.config.stash.get(_NEEDS, None)
    if needs is None or hasattr(session.config, "workerinput"):
        return
    module = _run_needs()
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    for failure in module.finish(needs, module.delete):
        if reporter is not None:
            reporter.write_line(f"run needs: could not delete {failure} (the sweep finds it by its markers)",
                                yellow=True)
    os.environ.pop(module.ENV, None)
    shutil.rmtree(needs, ignore_errors=True)
