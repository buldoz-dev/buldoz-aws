"""Needs shared by every kit test of a run (test_matrix.py ``Objects``): one KMS
key per run instead of one per test needing it (the 7 SNS kit tests of a night
made 7, each then pending deletion for 7 days: 226 of the account's 518 keys on
12-25).

Across pytest-xdist workers: the controller names a directory every worker
inherits (``ENV``, root conftest.py ``pytest_configure``); a need is created by
the first worker asking for it, under an exclusive lock, and recorded there as
JSON (its properties, its stack, where it lives); the others read the record.
The controller deletes what was recorded once, in ``pytest_sessionfinish``,
after every worker is done (``finish``). Without the variable (a session the
root conftest did not set up) nothing is shared: each test makes its own.

Only needs that are the same in every test may be shared (``shareable``): a
KMS key sample as it is (no ``with``, ``share`` or ``per_sample``), which the
tests only reference. A leftover (a crash before the record, a failed delete)
carries the run's store markers: the nightly sweep finds it.

Stdlib and botocore only: the root conftest loads this file by path.
"""

from __future__ import annotations

import fcntl
import json
import os
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ENV = "BULDOZ_TEST_RUN_NEEDS"
SHARED_TYPES = frozenset({"aws:AWS::KMS::Key"})
STACK = "matrix-needs-run"  # + a suffix per run (``RunNeeds.get``)
NOT_SHARED_IF = ("with", "share", "per_sample")


def shareable(need: Mapping[str, Any], sample_type: str) -> bool:
    """Whether a need (a samples file's ``needs`` entry, its sample of
    ``sample_type``) is the same object for every test of a run."""
    return sample_type in SHARED_TYPES and not any(need.get(k) for k in NOT_SHARED_IF)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    with open(path, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _record(directory: Path, sample_type: str) -> Path:
    return directory / (sample_type.replace(":", "_") + ".json")


class RunNeeds:
    """The shared needs of this run, in ``directory`` (the controller's)."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> RunNeeds | None:
        value = (os.environ if env is None else env).get(ENV)
        return cls(Path(value)) if value and Path(value).is_dir() else None

    def get(self, sample_type: str, make: Callable[[str], dict[str, Any]], *,
            where: Mapping[str, str]) -> dict[str, Any]:
        """The properties of the run's object of ``sample_type``: read from its
        record, or ``make(stack)`` (the first asker: under the lock, recorded
        with ``where`` — region, endpoint — for the controller's delete). A
        failed make records nothing: the next asker tries again."""
        record = _record(self.directory, sample_type)
        with _locked(record.with_suffix(".lock")):
            if record.is_file():
                return json.loads(record.read_text("utf-8"))["properties"]
            stack = f"{STACK}-{uuid.uuid4().hex[:6]}"
            properties = make(stack)
            record.write_text(json.dumps({"type": sample_type, "stack": stack, "properties": properties,
                                          **dict(where)}, sort_keys=True), "utf-8")
            return properties


def finish(directory: Path, delete: Callable[[Mapping[str, Any]], None]) -> list[str]:
    """Delete every recorded need (``delete(record)``), once: the controller,
    after the workers. Returns the failures (``type: error``); the records go."""
    failures = []
    for record in sorted(directory.glob("*.json")):
        try:
            delete(json.loads(record.read_text("utf-8")))
        except Exception as exc:  # noqa: BLE001 - reported; the sweep finds a leftover by its markers
            failures.append(f"{record.stem}: {type(exc).__name__}: {exc}")
        record.unlink()
    return failures


def delete_kms_key(record: Mapping[str, Any]) -> None:
    """``ScheduleKeyDeletion`` with the 7-day window (what the provider's delete
    of a KMS key does), on the target the record names: Floci (``endpoint``,
    its dummy keys) or AWS (ambient credentials). Already pending or gone: done."""
    import botocore.session
    from botocore.exceptions import ClientError

    session = botocore.session.Session()
    endpoint = record.get("endpoint") or None
    if endpoint:
        session.set_credentials("test", "test")
    kms = session.create_client("kms", region_name=record["region"], endpoint_url=endpoint)
    try:
        kms.schedule_key_deletion(KeyId=record["properties"]["KeyId"], PendingWindowInDays=7)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in ("NotFoundException", "KMSInvalidStateException"):
            raise


DELETERS: dict[str, Callable[[Mapping[str, Any]], None]] = {"aws:AWS::KMS::Key": delete_kms_key}


def delete(record: Mapping[str, Any]) -> None:
    DELETERS[record["type"]](record)
