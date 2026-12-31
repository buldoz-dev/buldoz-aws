"""tfaws on Floci (engine docs/plan/tf-aws.md step 6, docs/plan/tfaws.md): the
unmodified hashicorp/aws 6.75.0 driven by the engine's plain-provider layer,
with this repository's tfaws bundle and overlay (``buldoz_tfaws``).

Opt-in: ``BULDOZ_TEST_TFAWS=1`` and ``BULDOZ_TEST_FLOCI_ENDPOINT`` (a local
Floci). The provider (777 MB unpacked) is installed on first use into
``~/.cache/buldoz/providers/<zip sha256>/`` against ``registry/tfaws/buldoz.lock``
(signed ``SHA256SUMS``, no registry call once cached); the bundle and overlay
are built when missing or stale. Real AWS is step 7 (the nightly): refused
here.

Floci routing comes from the environment, not the overlay (which stays the
real-AWS one): ``AWS_ENDPOINT_URL`` for every service, and ``localhost`` for
S3 and S3 Control, whose virtual-host names (``<bucket>.localhost``,
``<account>.localhost``) resolve to the loopback where ``<x>.127.0.0.1``
does not (the S3 Control ``ListTagsForResource`` every bucket read sends,
tf-aws.md § stray calls)."""

from __future__ import annotations

import os
import shutil
import uuid
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest

import adapter
from buldoz_tfaws import BUNDLE, KIND, OVERLAY, SOURCE, VERSION, provider_pin, zip_hash

ENABLED = os.environ.get("BULDOZ_TEST_TFAWS") == "1"
ENDPOINT = os.environ.get("BULDOZ_TEST_FLOCI_ENDPOINT", "")
ACCOUNT = "000000000000"
REGION = "eu-west-3"
INSTANCE = {"account": ACCOUNT, "region": REGION}
NAME_PREFIX = "bdzt"
PROGRAMS = Path(__file__).resolve().parent / "fixtures"


def _require_local_endpoint() -> None:
    if not ENDPOINT.startswith(("http://127.0.0.1:", "http://localhost:", "http://[::1]:")):
        raise RuntimeError(f"BULDOZ_TEST_FLOCI_ENDPOINT must be a local Floci URL, got {ENDPOINT!r}")


def _skip_unless_enabled() -> None:
    if not ENABLED:
        pytest.skip("tfaws: set BULDOZ_TEST_TFAWS=1 (installs hashicorp/aws, 174 MB download once) "
                    "and BULDOZ_TEST_FLOCI_ENDPOINT")
    if os.environ.get("BULDOZ_TEST_REAL_AWS") == "1":
        pytest.skip("tfaws on real AWS is tf-aws step 7 (the nightly), not here")
    if not ENDPOINT:
        pytest.skip("tfaws: no Floci (BULDOZ_TEST_FLOCI_ENDPOINT)")


@pytest.fixture(autouse=True)
def _enabled(request):
    if request.node.get_closest_marker("offline"):
        return
    _skip_unless_enabled()
    _require_local_endpoint()


def tfaws_env() -> dict[str, str]:
    """The provider's environment on Floci: endpoints and dummy keys, the host's AWS setup masked."""
    _require_local_endpoint()
    parts = urlsplit(ENDPOINT)
    local = urlunsplit(parts._replace(netloc=f"localhost:{parts.port}"))
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update(AWS_ENDPOINT_URL=ENDPOINT, AWS_ENDPOINT_URL_S3=local, AWS_ENDPOINT_URL_S3_CONTROL=local,
               AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test", AWS_DEFAULT_REGION=REGION,
               AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull, AWS_EC2_METADATA_DISABLED="true")
    return env


@cache
def installed() -> Path:
    """The provider executable, installed against the lock's pin (cached copy: no registry call)."""
    from buldoz_provider.install import install

    path, _ = install(SOURCE, VERSION, expected=provider_pin())
    return path


@cache
def built() -> None:
    from buldoz_tfaws.build import ensure

    ensure()


@pytest.fixture(scope="session")
def tfaws() -> Path:
    """The installed provider; the bundle and overlay built. Skipped as ``_enabled``
    skips: a session fixture is set up before a function's autouse one, so without
    this check a run without ``BULDOZ_TEST_TFAWS`` (ci.yml's test job) still asked
    the registry and github.com for hashicorp/aws before skipping, and failed on a
    github.com timeout (buldoz-aws#61, 12-29)."""
    _skip_unless_enabled()
    built()
    return installed()


def provider_spec(path: Path, env: dict[str, str] | None = None) -> dict[str, Any]:
    """``run(providers=…)`` entry, as the engine's config.providers() makes it for an installed provider."""
    key = zip_hash()
    return {"command": [str(path)], "env": env or tfaws_env(), "binary": str(path), "schema_key": key, "pin": key,
            "plain_overlay": str(OVERLAY)}


def botocore_client(service: str) -> Any:
    """A botocore client on Floci for out-of-band changes (drift) and checks."""
    import botocore.session
    from botocore.config import Config

    _require_local_endpoint()
    session = botocore.session.Session()
    session.set_credentials("test", "test")
    return session.create_client(service, region_name=REGION, endpoint_url=ENDPOINT,
                                 config=Config(s3={"addressing_style": "path"}, retries={"total_max_attempts": 2}))


def finished(result: dict[str, Any]) -> dict[str, Any]:
    if result["status"] != "finished":
        undone = {a: o for a, o in (result.get("outcomes") or {}).items() if o.get("status") != "done"}
        raise AssertionError(f"run {result['status']}: {result.get('message') or undone or result}")
    return result


def kinds(result: dict[str, Any]) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


class TfawsEngine:
    """Runs conformance/tfaws/fixtures programs through the engine (synth, observe,
    planner, executor) against one SQLite store, hashicorp/aws and Floci."""

    def __init__(self, tmp: Path, run_id: str, provider: Path, stack: str = "net"):
        self.program_dir = tmp / "prog"
        shutil.copytree(PROGRAMS, self.program_dir, ignore=shutil.ignore_patterns("__pycache__"))
        self.store_path = str(tmp / "state.db")
        self.stack = stack
        self.run_id = run_id
        self.providers = {KIND: provider_spec(provider)}

    def config(self, **config: Any) -> dict[str, Any]:
        return {"tfaws:region": REGION, "tfaws:account": ACCOUNT, "run": self.run_id, **config}

    def run(self, program: str = "network.py", *, plan_only: bool = False, strict: bool = False,
            refresh: str = "auto", **config: Any) -> dict[str, Any]:
        return adapter.run(str(self.program_dir / program), stack=self.stack, store_path=self.store_path,
                           providers=self.providers, registries={KIND: str(BUNDLE)}, project="tfaws",
                           config=self.config(**config), plan_only=plan_only, strict=strict, refresh=refresh)

    def rebuild(self, program: str | None = "network.py", **kwargs: Any) -> dict[str, Any]:
        return adapter.rebuild(str(self.program_dir / program) if program else None, stack=self.stack,
                               store_path=self.store_path, providers=self.providers, registries={KIND: str(BUNDLE)},
                               project="tfaws", config=self.config(**kwargs.pop("config", {})), **kwargs)

    def state(self) -> dict[str, dict[str, Any]]:
        return {a: r["data"] for a, r in adapter.state(self.store_path, self.stack, False).items()}


@pytest.fixture
def tfaws_engine(tmp_path, tfaws) -> TfawsEngine:
    return TfawsEngine(tmp_path, NAME_PREFIX + uuid.uuid4().hex[:8], tfaws)

