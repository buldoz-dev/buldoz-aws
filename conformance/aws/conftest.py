"""M2 conformance (docs/plan/m2-aws.md): the native AWS provider against one of
two targets.

**Floci** (every push): ``BULDOZ_TEST_FLOCI_ENDPOINT`` names a running Floci, e.g.::

    podman run -d --name buldoz-floci -p 127.0.0.1:19566:4566 docker.io/floci/floci:2.6.0
    BULDOZ_TEST_FLOCI_ENDPOINT=http://127.0.0.1:19566 uv run pytest conformance/aws

The provider then never sees the developer's AWS configuration: profiles,
config and credential files are masked, and the credentials are Floci's dummy
ones, so these tests cannot reach a real account.

**Real AWS** (M4 nightly, docs/plan/m4-real-aws.md): only with all of
``BULDOZ_TEST_REAL_AWS=1``, ``BULDOZ_TEST_AWS_ACCOUNT`` (12 digits, must equal
the account of the ambient credentials, checked once with STS before any test)
and ``BULDOZ_TEST_AWS_REGION`` (default ``AWS_REGION``: the account's region). The ambient
credentials are used as they are (the nightly's CodeBuild role). Tests that
only make sense on Floci (fault proxy, Floci's static-key accounts, raw
objects the sweep could not find, permissions the runner may not have) are
skipped there, each with its reason (``FLOCI_ONLY``). Names carry the ``bdzt`` prefix and IAM roles the
``/buldoz-test/`` path, which is all the test role may create. Every role a
test creates there carries ``BULDOZ_TEST_ROLE_BOUNDARY`` (required: the
bootstrap's ceiling, set by the nightly project) as permissions boundary: the
ceiling refuses to create a role without it (buldoz-testinfra aws/bootstrap.cfn.yaml).
"""

from __future__ import annotations

import functools
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import adapter
from buldoz_aws.normalize import normalize_property
from buldoz_provider.contract_kit import Sample
from buldoz_provider.goplugin import launch
from conftest import FIXTURES

ENDPOINT = os.environ.get("BULDOZ_TEST_FLOCI_ENDPOINT", "")
REAL_AWS = os.environ.get("BULDOZ_TEST_REAL_AWS") == "1"
BUNDLE = Path(__file__).resolve().parents[2] / "packages" / "buldoz-aws" / "src" / "buldoz_aws" / "bundle"

if REAL_AWS:
    if ENDPOINT:
        raise RuntimeError("BULDOZ_TEST_REAL_AWS=1 and BULDOZ_TEST_FLOCI_ENDPOINT are exclusive: pick one target")
    ACCOUNT = os.environ.get("BULDOZ_TEST_AWS_ACCOUNT", "")
    if not (len(ACCOUNT) == 12 and ACCOUNT.isdigit()):
        raise RuntimeError(f"BULDOZ_TEST_REAL_AWS=1 needs BULDOZ_TEST_AWS_ACCOUNT (12 digits), got {ACCOUNT!r}")
    REGION = os.environ.get("BULDOZ_TEST_AWS_REGION") or os.environ.get("AWS_REGION", "")
    if not REGION:
        raise RuntimeError("BULDOZ_TEST_REAL_AWS=1 needs BULDOZ_TEST_AWS_REGION (or AWS_REGION): the account's region")
    ROLE_BOUNDARY = os.environ.get("BULDOZ_TEST_ROLE_BOUNDARY", "")
    if not ROLE_BOUNDARY.startswith(f"arn:aws:iam::{ACCOUNT}:policy/"):
        raise RuntimeError("BULDOZ_TEST_REAL_AWS=1 needs BULDOZ_TEST_ROLE_BOUNDARY, the ceiling's ARN in "
                           f"{ACCOUNT} (roles the tests create must carry it), got {ROLE_BOUNDARY!r}")
    TARGET = "aws"
else:
    ACCOUNT = "000000000000"  # Floci's default account for non-IAM access keys
    REGION = "eu-west-3"
    ROLE_BOUNDARY = ""  # Floci: no boundary
    TARGET = "floci" if ENDPOINT else ""
INSTANCE = {"partition": "aws", "account": ACCOUNT, "region": REGION}

# The test role may only create names with this prefix and roles under this path
# (buldoz-testinfra aws/main.py, permissions boundary); Floci runs use them too, so both
# targets exercise the same programs.
NAME_PREFIX = "bdzt"
ROLE_PATH = "/buldoz-test/"
# One store id for every real-AWS test store of a run (the nightly derives it from
# its build id, so overlapping runs never share one): the nightly sweep finds
# leftovers by their `buldoz:managed-by` marker (buldoz-testinfra aws/nightly/sweep.py).
REAL_STORE_ID = os.environ.get("BULDOZ_TEST_STORE_ID", "buldoznightlytests22222222")

# Tests that only make sense on Floci, by node id prefix (module or module::test).
FLOCI_ONLY = {
    "test_faults": "the fault proxy re-signs nothing: it only fronts Floci (M3)",
    "test_rebuild_credentials.py::test_identity_of_another_account_refuses_the_run":
        "Floci maps a 12-digit access key to that account; real AWS has no second account here",
    "test_rebuild_credentials.py::test_one_identity_per_phase": "static Floci keys per phase",
    "test_errors": "creates raw objects (no ownership markers) the nightly sweep could not find",
    "test_secrets_inventory": "creates raw SSM/Secrets Manager objects the nightly sweep could not find",
    "test_role_boundary": "sets, changes and removes role boundaries other than the ceiling, which the nightly "
                          "runner may never do (buldoz-testinfra aws/policies.py: TestRolesBounded, NoEscalation)",
    "test_generic.py::test_queue_lifecycle_through_cloud_control":
        "records the calls through the fault proxy, which only fronts Floci (M3)",
    "test_generic.py::test_vpc_lifecycle_and_rebuild_through_list_resources":
        "records the calls through the fault proxy, which only fronts Floci (M3)",
    "test_generic.py::test_replica_keys_are_listed_from_the_multi_region_keys_only":
        "a replica key's primary is in another region, where the nightly runner may not write",
    "test_lambda": "injects through the fault proxy (M3)",
    "test_served": "a VPC function's network interfaces outlive it for up to ~20 minutes on AWS (its subnets "
                   "and groups cannot go before), and a test role may attach the tests' own policies only",
    "test_codebuild.py::test_source_location_removed_alone":
        "its end state, an S3 source without a location, is one AWS refuses (Floci takes it)",
    "test_permissions": "creates raw IAM roles and policies (no ownership markers) the nightly sweep could not "
                        "find, and simulates a principal the runner may not (iam:SimulatePrincipalPolicy)",
    "test_s3_bucket": "creates raw buckets (no ownership markers) in us-east-1 the nightly sweep could not find",
}

# -- recorded exchanges (buldoz_aws/recording.py, docs/plan/aws-coverage.md § Recorded real-AWS exchanges) ----
#
# BULDOZ_AWS_RECORD=<dir>: every provider this session starts records the AWS calls of
# the test running (its type and its needs' types: a matrix test's `samples`, or a
# `records(type, ...)` marker); a test that passed leaves <dir>/<Service>/<Type>/<test>.jsonl.
# Each xdist worker tells its providers the test through its own context file.
RECORD_DIR = os.environ.get("BULDOZ_AWS_RECORD", "")
if RECORD_DIR and TARGET:
    from buldoz_aws import recording as _rec

    RECORD_DIR = os.path.abspath(RECORD_DIR)
    os.environ[_rec.RECORD_ENV] = RECORD_DIR  # absolute: providers start in other directories
    _CONTEXT_FILE = Path(RECORD_DIR, _rec.SPOOL,
                         f"context-{os.environ.get('PYTEST_XDIST_WORKER', 'main')}-{os.getpid()}.json")
    _CONTEXT_FILE.parent.mkdir(parents=True, exist_ok=True)
    os.environ[_rec.CONTEXT_ENV] = str(_CONTEXT_FILE)
    # the provider SDK iterates sets (an update's changed properties): one order in
    # every provider (and engine) process, so a test recorded again gives the same file
    os.environ["PYTHONHASHSEED"] = "0"
_CALL_REPORT = pytest.StashKey[Any]()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if report.when == "call":
        item.stash[_CALL_REPORT] = report
    return report


def recorded_types(request) -> list[str]:
    """The types whose operations a test records: the matrix's type under test and its
    needs' (its ``samples`` parameter), or those of its ``records`` marker; none otherwise."""
    marker = request.node.get_closest_marker("records")
    if marker is not None:
        return list(marker.args)
    callspec = getattr(request.node, "callspec", None)
    samples = callspec.params.get("samples") if callspec is not None else None
    if samples is None or not hasattr(samples, "type"):
        return []
    from . import matrix

    return [samples.type, *dict.fromkeys(t for _, t, _ in matrix.need_order(samples))]


@pytest.fixture(scope="session", autouse=True)
def _recording_session():
    yield
    if RECORD_DIR and TARGET:
        _CONTEXT_FILE.unlink(missing_ok=True)
        try:
            _CONTEXT_FILE.parent.rmdir()  # the spool, once every worker is done with it
        except OSError:
            pass


@pytest.fixture(autouse=True)
def _recording(request):
    """Around each recorded test: the context file names it; after it passed, its
    operations become one file (``recording.finalize``, which refuses, failing the
    teardown, anything that still looks like an account ID or a secret)."""
    types = recorded_types(request) if RECORD_DIR and TARGET else []
    if not types or request.node.get_closest_marker("offline"):
        yield
        return
    key = uuid.uuid4().hex
    context = {"key": key, "test": request.node.nodeid, "types": types, "accounts": [ACCOUNT]}
    tmp = _CONTEXT_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(context), "utf-8")
    tmp.replace(_CONTEXT_FILE)
    try:
        yield
    finally:
        _CONTEXT_FILE.write_text("", "utf-8")
    report = request.node.stash.get(_CALL_REPORT, None)
    if report is None or not report.passed:
        _rec.discard(RECORD_DIR, key)
        return
    _rec.finalize(RECORD_DIR, key, {
        "source": "aws" if TARGET == "aws" else "floci", "test": request.node.nodeid, "type": types[0],
        "types": types, "region": REGION, "mappings": _rec.mapping_digests(types)})


def _require_local_endpoint() -> None:
    # Without an endpoint, botocore would talk to real AWS: refuse rather than rely on skips.
    if not ENDPOINT.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
        raise RuntimeError(f"BULDOZ_TEST_FLOCI_ENDPOINT must be a local Floci URL, got {ENDPOINT!r}")


def _real_identity_checked() -> None:
    """Real AWS: the ambient credentials must belong to BULDOZ_TEST_AWS_ACCOUNT,
    or nothing runs (a wrong profile must never reach another account)."""
    import botocore.session

    account = botocore.session.Session().create_client("sts", region_name=REGION).get_caller_identity()["Account"]
    if account != ACCOUNT:
        pytest.exit(f"ambient AWS credentials are for account {account}, not BULDOZ_TEST_AWS_ACCOUNT={ACCOUNT}",
                    returncode=4)


@pytest.fixture(scope="session")
def _target_checked():
    if TARGET == "aws":
        _real_identity_checked()
    return TARGET


@pytest.fixture(autouse=True)
def _target_required(request, _target_checked):
    # A module-level ``pytestmark`` in a conftest applies to the conftest only, not to
    # the test modules beside it; an autouse fixture covers every test in this directory.
    if request.node.get_closest_marker("offline"):
        return  # checks files only (test_matrix.py: samples, selection)
    if not TARGET:
        pytest.skip("no AWS target: set BULDOZ_TEST_FLOCI_ENDPOINT (Floci) or BULDOZ_TEST_REAL_AWS=1 (real AWS)")
    if TARGET == "aws":
        node = request.node.nodeid.split("conformance/aws/", 1)[-1]
        for prefix, reason in FLOCI_ONLY.items():
            if node.startswith(prefix):
                pytest.skip(f"Floci only: {reason}")


def pytest_report_header(config):
    from . import matrix

    real = TARGET == "aws"
    chosen = matrix.mode(real)
    base = f" (base {os.environ.get(matrix.BASE_ENV) or 'origin/main'})" if chosen == "changed" else ""
    shard = f", shard {os.environ[matrix.SHARD_ENV]}" if os.environ.get(matrix.SHARD_ENV) else ""
    every = set(matrix.load_all())
    full = matrix.full_types(every, real)
    names = ", ".join(sorted(t.split("::", 1)[1] for t in full)) if len(full) < len(every) else "every type"
    return f"AWS matrix: BULDOZ_MATRIX={chosen}{base}{shard}: whole matrix for {len(full)}/{len(every)}: {names}"


def pytest_collection_modifyitems(config, items):
    """Parallel runs on real AWS (``-n 4 --dist loadgroup``). Every test keeps to
    its own objects (names carry a run id, rebuilds and owner searches filter by
    this run's stack), so tests may run side by side in one account but for:

    - ``quota(name)``: objects the account holds few of (VPC: 5 per region, the
      default VPC one of them): every such test on one worker, ``quota-<name>``;
    - ``account_wide``: tests listing or rebuilding across the whole account
      (every type, the Tagging API, inventories), whose counts other tests'
      objects would move: one worker, ``account-wide`` (a test that is both
      stays in its quota's group, one worker too).

    The group replaces the test's other ``xdist_group`` (a shared tfplugin
    provider is only a saving). On Floci, nothing changes: no quota, one
    emulator per run."""
    if TARGET != "aws":
        return
    for item in items:
        quotas = sorted({m.args[0] for m in item.iter_markers("quota")})
        if quotas:
            group = "quota-" + "-".join(quotas)
        elif item.get_closest_marker("account_wide"):
            group = "account-wide"
        else:
            continue
        item.own_markers[:] = [m for m in item.own_markers if m.name != "xdist_group"]
        item.add_marker(pytest.mark.xdist_group(group))


def aws_env() -> dict[str, str]:
    """Provider environment. Floci: its endpoint and dummy keys, the host's AWS
    setup masked. Real AWS: the ambient credentials as they are, the region set."""
    if TARGET == "aws":
        env = {k: v for k, v in os.environ.items() if k != "AWS_ENDPOINT_URL"}
        env.update(AWS_DEFAULT_REGION=REGION, AWS_REGION=REGION)
        return env
    _require_local_endpoint()
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_ENDPOINT_URL=ENDPOINT, AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test",
               AWS_DEFAULT_REGION=REGION, AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
               AWS_EC2_METADATA_DISABLED="true")
    return env


def botocore_client(service: str, region: str = REGION) -> Any:
    """A botocore client on the target for out-of-band changes (drift) and checks."""
    import botocore.session
    from botocore.config import Config

    config = Config(s3={"addressing_style": "path"}, retries={"total_max_attempts": 2})
    if TARGET == "aws":
        return botocore.session.Session().create_client(service, region_name=region, config=config)
    _require_local_endpoint()
    session = botocore.session.Session()
    session.set_credentials("test", "test")
    return session.create_client(service, region_name=region, endpoint_url=ENDPOINT, config=config)


def eventually(read: Callable[[], Any], want: Any, *, timeout: float = 120.0, agree: int = 3) -> Any:
    """``read()`` until it returns ``want`` ``agree`` times in a row (or ``timeout``
    seconds pass); returns the last value, for the test to assert on.

    AWS reads are eventually consistent and may flap between fresh and stale
    replicas: SQS documents up to 60 s for an attribute change (15 min for
    MessageRetentionPeriod), KMS "typically seconds, sometimes minutes" (12-16
    night: the engine's read-back saw the revert, the test's own read right
    after did not). Several agreeing reads in a row, as Terraform's AWS
    provider waits for SQS attributes. Floci answers at once: no pause there."""
    pause = 1.0 if TARGET == "aws" else 0.0
    deadline = time.monotonic() + timeout
    streak, value = 0, None
    while True:
        value = read()
        streak = streak + 1 if value == want else 0
        if streak >= agree or time.monotonic() > deadline:
            return value
        time.sleep(pause)


def finished(result: dict[str, Any]) -> dict[str, Any]:
    """``result`` of a run that finished; else the assertion says why: the run's
    message, or its outcomes that are not done (a failed apply has no message)."""
    if result["status"] != "finished":
        undone = {a: o for a, o in (result.get("outcomes") or {}).items() if o.get("status") != "done"}
        raise AssertionError(f"run {result['status']}: {result.get('message') or undone or result}")
    return result


def rewritten_bundle(out: Path, version: str, edits: dict[str, Callable[[dict[str, Any]], None]]) -> Path:
    """The AWS bundle with some entries edited in place (``edits``: type name →
    function changing its entry), written under ``out`` for a test that runs
    engine and provider with it (``FaultEngine.use_bundle``). ~1,700 entries
    rewritten: build it once per session."""
    from buldoz_core.registry import write_bundle

    index = json.loads((BUNDLE / "index.json").read_text("utf-8"))
    entries = []
    for type_name, entry_hash in sorted(index.items()):
        entry = json.loads((BUNDLE / "types" / f"{entry_hash.split(':', 1)[1]}.json").read_text("utf-8"))
        if type_name in edits:
            edits[type_name](entry)
        entries.append(entry)
    write_bundle(out, ns="aws", version=version, entries=entries,
                 vectors=json.loads((BUNDLE / "normalizers" / "vectors.json").read_text("utf-8")),
                 provenance=json.loads((BUNDLE / "provenance.json").read_text("utf-8")))
    return out


@functools.cache
def _bundle_registry() -> Any:
    """The provider's registry bundle, as the provider reads it (entries on first use)."""
    from buldoz_aws.provider import BUNDLE, REGISTRY_ENV
    from buldoz_provider.registry import Registry
    return Registry(Path(os.environ.get(REGISTRY_ENV) or BUNDLE))


class AwsDriver:
    """Contract-kit driver for the AWS provider. No fault injection on a real
    endpoint: error classes are checked from real failures (test_errors.py)."""

    backend_id = "aws.paris"
    config = INSTANCE
    # real AWS: the nightly's store id, so the sweep finds what a failed check left behind
    store_id = REAL_STORE_ID if TARGET == "aws" else "kitstore01"
    # How long searches may miss a new object (contract kit, buldoz_provider.contract_kit):
    # on the 12-16 night ListQueues (+ ListQueueTags) still missed a queue right after
    # CreateQueue (recover by tags not_found, ListResource []); undocumented, so the
    # registry's observe.lag of the SQS queue (PT1M) plus margin. Floci lists at once.
    lag_s = 90.0 if TARGET == "aws" else 0.0

    def __init__(self) -> None:
        self.suffix = uuid.uuid4().hex[:6]

    @staticmethod
    def missing_identifier(type_name: str, identifier: dict) -> dict:
        """An identifier of the same shape that names no object (contract kit hook, used
        once buldoz-python's kit calls it): an ARN stays an ARN (SNS rejects anything
        else as InvalidParameter) and a name keeps the test prefix (the nightly runner
        may only read names carrying it; anything else is AccessDenied). Night of 12-18."""
        tag = "-kitmissing" + uuid.uuid4().hex[:6]
        return {k: (v + tag if isinstance(v, str) and (v.startswith("arn:") or NAME_PREFIX in v)
                    else f"{NAME_PREFIX}kit-missing{tag}") for k, v in identifier.items()}

    @staticmethod
    def equivalent(type_name: str, name: str, a: Any, b: Any) -> bool:
        """Do two values of a property mean the same, by its registry normalizers
        (contract kit hook)? An import has no earlier value to keep and spells a
        value AWS's way: IAM answers a trust policy's principals in its own order
        (night of 12-18, IAM.Role plain lifecycle). No normalizer: not equivalent."""
        meta = _bundle_registry().get(type_name).meta(name)
        if not meta.get("normalize"):
            return False
        return normalize_property(a, meta) == normalize_property(b, meta)

    @staticmethod
    def registry_entry(type_name: str) -> dict[str, Any]:
        """The type's registry entry (contract kit hook): its ``ownership`` and
        ``identity`` tell the kit whether a create answered Transient may be sent
        again, as the engine decides it (night of 12-18 (b): an IAM CreateRole whose
        connection timed out)."""
        return _bundle_registry().bundle.entry(type_name)

    def samples(self) -> dict[str, Sample]:
        # Floci keeps its state across tests and runs (like a real account): every name
        # carries a suffix unique to this driver (one per test), or a fixed sample name
        # such as "kit-b" would hit the object an earlier test left behind.
        # The test prefix too: the nightly runner may only create names carrying it.
        run = f"{NAME_PREFIX}kit-{self.suffix}"
        return {
            "tagged": Sample("aws:AWS::SQS::Queue", lambda s: {"QueueName": f"{run}-{s}", "VisibilityTimeout": 30},
                             update={"VisibilityTimeout": 60}, replace={"QueueName": f"{run}-renamed"}),
            "derived": Sample("aws:AWS::S3::Bucket", lambda s: {"BucketName": f"{run}-{s}"}),
            "composite": Sample("aws:AWS::S3::Bucket", lambda s: {
                "BucketName": f"{run}-comp-{s}", "VersioningConfiguration": {"Status": "Enabled"}}),
        }

    def expected_identity(self) -> dict[str, str]:
        return {"partition": "aws", "account": ACCOUNT}

    def injectable_classes(self) -> list[str]:
        return []

    def inject(self, op: str, type_name: str, error_class: str) -> str | None:
        raise AssertionError("no fault injection against a real endpoint (M3 adds the fault proxy)")

    # -- PlainDriver ---------------------------------------------------------------
    def provider_config(self) -> dict:
        return dict(INSTANCE)

    def tf_type(self, type_name: str) -> str:
        from buldoz_aws.provider import tf_name
        return tf_name(type_name)

    def tags_config(self, type_name: str, tags: dict[str, str]) -> dict:
        return {"Tags": [{"Key": k, "Value": v} for k, v in sorted(tags.items())]}

    def identity_data_source(self) -> str:
        return "aws_caller_identity"


class _Launched:
    """The AWS provider launched like the engine does: go-plugin handshake, AutoMTLS."""

    def __init__(self) -> None:
        self.socket_dir = tempfile.mkdtemp(prefix="tap-", dir="/tmp")
        os.chmod(self.socket_dir, 0o700)
        self.client = launch([sys.executable, "-m", "buldoz_aws.provider"], env=aws_env(), auto_mtls=True,
                             socket_dir=self.socket_dir)

    def stop(self) -> None:
        self.client.shutdown()
        shutil.rmtree(self.socket_dir, ignore_errors=True)


@pytest.fixture
def provider():
    """A provider process of its own (extension surface: starts in the time it reads the bundle index)."""
    launched = _Launched()
    yield launched.client
    launched.stop()


# xdist (--dist loadgroup): every test using ``plain_provider(encoding)`` carries this
# group, so one worker runs them all and starts each encoding's provider once.
def tfplugin_group(encoding: str) -> pytest.MarkDecorator:
    return pytest.mark.xdist_group(f"tfplugin-{encoding}")


@pytest.fixture(scope="session")
def plain_provider():
    """``plain_provider(encoding)``: a provider process shared by the tfplugin6
    (plain) tests of one wire encoding. Its first GetMetadata,
    GetProviderSchema or GetResourceIdentitySchemas verifies every entry of the
    bundle (~1,700: digest + entry schema, buldoz_provider.registry), ~9 s of CPU that a
    process per test paid again each time. Sharing keeps the tests apart: every
    check configures the provider itself (same config), names carry a suffix of
    the test's driver; one process per encoding because a provider that has seen
    msgpack answers value-less requests in msgpack. Relaunched if it died."""
    running: dict[str, _Launched] = {}

    def get(encoding: str) -> Any:
        launched = running.get(encoding)
        if launched is None or launched.client.process.poll() is not None:
            if launched is not None:
                launched.stop()
            launched = running[encoding] = _Launched()
        return launched.client

    yield get
    for launched in running.values():
        launched.stop()


@pytest.fixture
def driver() -> AwsDriver:
    return AwsDriver()


class AwsEngine:
    """Runs conformance/fixtures/aws programs against one SQLite store and the target.
    Real AWS: the store carries the nightly's fixed store id and the stack the run
    id, so the sweep finds whatever a failed test left (buldoz-testinfra aws/nightly/sweep.py)."""

    def __init__(self, tmp: Path, run_id: str, stack: str = "net"):
        self.program_dir = tmp / "prog"
        shutil.copytree(FIXTURES / "aws", self.program_dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.store_path = str(tmp / "state.db")
        self.stack = stack
        self.run_id = run_id
        if TARGET == "aws":
            from buldoz_store.sqlite import SQLiteStore

            self.stack = f"{stack}-{run_id}"
            SQLiteStore.init(self.store_path, {"store_id": REAL_STORE_ID}).close()
        self.providers = {"aws": {"command": [sys.executable, "-m", "buldoz_aws.provider"], "env": aws_env()}}
        self.defaults: dict[str, Any] = {}  # config every run and rebuild of this engine gets (network.py with_key)

    def config(self, **config: Any) -> dict[str, Any]:
        return {"aws:region": REGION, "aws:account": ACCOUNT, "run": self.run_id, "role_path": ROLE_PATH,
                **({"role_boundary": ROLE_BOUNDARY} if ROLE_BOUNDARY else {}), **self.defaults, **config}

    def run(self, program: str = "network.py", *, plan_only: bool = False, strict: bool = False,
            refresh: str = "auto", settings: dict[str, Any] | None = None, **config: Any) -> dict[str, Any]:
        return adapter.run(
            str(self.program_dir / program), stack=self.stack, store_path=self.store_path, providers=self.providers,
            registries={"aws": str(BUNDLE)}, project="m2", config=self.config(**config),
            plan_only=plan_only, strict=strict, refresh=refresh, settings=settings)

    def rebuild(self, program: str | None = "network.py", **kwargs: Any) -> dict[str, Any]:
        """13 `state rebuild` (step 13) against Floci, into this engine's store."""
        return adapter.rebuild(
            str(self.program_dir / program) if program else None, stack=self.stack, store_path=self.store_path,
            providers=self.providers, registries={"aws": str(BUNDLE)}, project="m2", config=self.config(), **kwargs)

    def state(self, include_gone: bool = False) -> dict[str, dict[str, Any]]:
        """Row data by address (``observed``, ``identifier``, ``pid``, …)."""
        return {a: r["data"] for a, r in adapter.state(self.store_path, self.stack, include_gone).items()}


@pytest.fixture
def aws_engine(tmp_path) -> AwsEngine:
    return AwsEngine(tmp_path, NAME_PREFIX + uuid.uuid4().hex[:8])


# -- M3: the fault proxy in front of Floci (docs/plan/m3-cloudcontrol-faults.md) -------------


@pytest.fixture
def fault_proxy(tmp_path):
    """``buldoz_faultproxy`` as its own process in front of Floci; yields a
    ``FaultClient`` (``.url`` is the endpoint to give the provider)."""
    import subprocess
    import time

    from buldoz_faultproxy import FaultClient

    _require_local_endpoint()
    port_file = tmp_path / "proxy.url"
    proc = subprocess.Popen([sys.executable, "-I", "-m", "buldoz_faultproxy", "--upstream", ENDPOINT,
                             "--port-file", str(port_file)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 15
    while not port_file.exists():
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            raise RuntimeError(f"fault proxy did not start: {proc.communicate()[1].decode()[-2000:]}")
        time.sleep(0.02)
    client = FaultClient(port_file.read_text())
    yield client
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()


class FaultEngine(AwsEngine):
    """``AwsEngine`` whose provider talks to Floci through the fault proxy."""

    program = "faults.py"

    def __init__(self, tmp: Path, run_id: str, proxy: Any):
        super().__init__(tmp, run_id, stack="faults")
        self.tmp = tmp
        self.proxy = proxy
        self.bundle = BUNDLE
        self.jobs = 0
        self._set_providers()

    def _set_providers(self) -> None:
        env = {**aws_env(), "AWS_ENDPOINT_URL": self.proxy.url, "BULDOZ_AWS_REGISTRY": str(self.bundle)}
        self.providers = {"aws": {"command": [sys.executable, "-m", "buldoz_aws.provider"], "env": env}}

    def use_bundle(self, bundle: Path) -> None:
        """Run with another registry bundle (engine and provider alike)."""
        self.bundle = bundle
        self._set_providers()

    def run(self, program: str = "faults.py", *, plan_only: bool = False, strict: bool = False,  # type: ignore[override]
            refresh: str = "auto", settings: dict[str, Any] | None = None, **config: Any) -> dict[str, Any]:
        return adapter.run(
            str(self.program_dir / program), stack=self.stack, store_path=self.store_path, providers=self.providers,
            registries={"aws": str(self.bundle)}, project="m2", config=self.config(**config),
            plan_only=plan_only, strict=strict, refresh=refresh, settings=settings)

    def recover(self, **config: Any) -> dict[str, Any]:
        return adapter.run(
            str(self.program_dir / self.program), stack=self.stack, store_path=self.store_path,
            providers=self.providers, registries={"aws": str(self.bundle)}, project="m2",
            config=self.config(**config), recover_only=True)["recovery"]

    def job(self, settings: dict[str, Any] | None = None, **config: Any) -> dict[str, Any]:
        """A job for ``adapter.engine_process`` (the engine as its own process, SIGKILL-able)."""
        return {"program": str(self.program_dir / self.program), "stack": self.stack,
                "store": f"sqlite:{self.store_path}", "providers": self.providers,
                "registries": {"aws": str(self.bundle)}, "project": "m2", "config": self.config(**config),
                "settings": settings or {}}

    def open_entries(self) -> list[dict[str, Any]]:
        return adapter.store_info(self.store_path, self.stack)["open_journal"]


@pytest.fixture
def fault_engine(tmp_path, fault_proxy) -> FaultEngine:
    return FaultEngine(tmp_path, uuid.uuid4().hex[:8], fault_proxy)
