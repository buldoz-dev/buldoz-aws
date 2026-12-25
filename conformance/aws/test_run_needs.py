"""run_needs.py: the matrix's needs shared by a run (one KMS key, not one per SNS
kit test), across xdist workers through a locked record, deleted once by the
controller (root conftest.py)."""

from __future__ import annotations

import importlib.util
import json
import threading
import time
import types
from pathlib import Path
from typing import Any

import botocore.session
import pytest
from botocore.stub import Stubber

from . import run_needs
from .run_needs import RunNeeds

pytestmark = pytest.mark.offline

KEY = "aws:AWS::KMS::Key"
WHERE = {"region": "eu-north-1", "endpoint": ""}


def test_only_a_kms_key_sample_as_it_is_is_shared():
    assert run_needs.shareable({"sample": KEY}, KEY)
    for extra in ({"with": {"Description": "x"}}, {"share": {"role": "role"}}, {"per_sample": True}):
        assert not run_needs.shareable({"sample": KEY, **extra}, KEY), extra
    assert not run_needs.shareable({"sample": "aws:AWS::IAM::Role"}, "aws:AWS::IAM::Role")


def test_two_workers_get_one_create(tmp_path):
    """Two workers (each its own RunNeeds on the controller's directory) ask at
    once: the lock lets one make the key, the other reads its record."""
    made: list[str] = []
    started = threading.Barrier(2)

    def make(stack: str) -> dict[str, Any]:
        made.append(stack)
        time.sleep(0.2)  # the other worker asks meanwhile
        return {"KeyId": "k-1", "Arn": "arn:aws:kms:eu-north-1:123456789012:key/k-1"}

    got: dict[str, dict[str, Any]] = {}

    def worker(name: str) -> None:
        started.wait()
        got[name] = RunNeeds(tmp_path).get(KEY, make, where=WHERE)

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("gw0", "gw1")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(made) == 1 and made[0].startswith(run_needs.STACK + "-")
    assert got["gw0"] == got["gw1"] == {"KeyId": "k-1", "Arn": "arn:aws:kms:eu-north-1:123456789012:key/k-1"}
    record = json.loads(run_needs._record(tmp_path, KEY).read_text())
    assert record == {"type": KEY, "stack": made[0], "properties": got["gw0"], **WHERE}
    assert RunNeeds(tmp_path).get(KEY, make, where=WHERE) == got["gw0"] and len(made) == 1  # a later test


def test_a_failed_create_records_nothing(tmp_path):
    def broken(stack: str) -> dict[str, Any]:
        raise AssertionError("need key: Throttled")

    with pytest.raises(AssertionError):
        RunNeeds(tmp_path).get(KEY, broken, where=WHERE)
    assert RunNeeds(tmp_path).get(KEY, lambda stack: {"KeyId": "k-2"}, where=WHERE) == {"KeyId": "k-2"}


def test_without_the_controllers_directory_nothing_is_shared(tmp_path):
    assert RunNeeds.from_env({}) is None
    assert RunNeeds.from_env({run_needs.ENV: str(tmp_path / "gone")}) is None
    assert RunNeeds.from_env({run_needs.ENV: str(tmp_path)}).directory == tmp_path


def test_the_controller_makes_one_delete(tmp_path):
    RunNeeds(tmp_path).get(KEY, lambda stack: {"KeyId": "k-1"}, where=WHERE)
    RunNeeds(tmp_path).get(KEY, lambda stack: {"KeyId": "never"}, where=WHERE)
    deleted: list[dict[str, Any]] = []
    assert run_needs.finish(tmp_path, deleted.append) == []
    assert [d["properties"]["KeyId"] for d in deleted] == ["k-1"] and not list(tmp_path.glob("*.json"))
    assert run_needs.finish(tmp_path, deleted.append) == [] and len(deleted) == 1  # once


def test_a_failed_delete_is_reported_not_raised(tmp_path):
    RunNeeds(tmp_path).get(KEY, lambda stack: {"KeyId": "k-1"}, where=WHERE)

    def denied(record: dict[str, Any]) -> None:
        raise RuntimeError("AccessDenied")

    assert run_needs.finish(tmp_path, denied) == ["aws_AWS__KMS__Key: RuntimeError: AccessDenied"]


@pytest.mark.parametrize("answer", ["done", "KMSInvalidStateException", "NotFoundException"])
def test_the_key_is_scheduled_for_deletion_on_the_records_target(monkeypatch, answer):
    """The provider's delete of a key: ScheduleKeyDeletion, 7 days; already
    pending or gone is done. Floci: its endpoint and dummy keys."""
    seen: dict[str, Any] = {}
    real = botocore.session.Session.create_client

    def create_client(self, service, region_name=None, endpoint_url=None, **kwargs):
        seen.update(service=service, region=region_name, endpoint=endpoint_url,
                    key=self.get_credentials().access_key)
        client = real(self, service, region_name=region_name, endpoint_url=endpoint_url, **kwargs)
        stub = seen["stub"] = Stubber(client)
        params = {"KeyId": "k-1", "PendingWindowInDays": 7}
        if answer == "done":
            stub.add_response("schedule_key_deletion", {"KeyId": "k-1"}, params)
        else:
            stub.add_client_error("schedule_key_deletion", answer, expected_params=params)
        stub.activate()
        return client

    monkeypatch.setattr(botocore.session.Session, "create_client", create_client)
    run_needs.delete({"type": KEY, "properties": {"KeyId": "k-1"}, "region": "eu-west-1",
                      "endpoint": "http://127.0.0.1:4566"})
    seen["stub"].assert_no_pending_responses()
    assert (seen["service"], seen["region"], seen["endpoint"], seen["key"]) == \
        ("kms", "eu-west-1", "http://127.0.0.1:4566", "test")


def test_the_root_conftest_deletes_once_at_the_end_of_the_session(tmp_path, monkeypatch):
    """The controller's pytest_sessionfinish: what the workers recorded is
    deleted, the directory removed; a worker's own sessionfinish does nothing."""
    path = Path(__file__).resolve().parents[2] / "conftest.py"
    spec = importlib.util.spec_from_file_location("buldoz_aws_root_conftest", path)
    root = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(root)
    needs = tmp_path / "needs"
    needs.mkdir()
    RunNeeds(needs).get(KEY, lambda stack: {"KeyId": "k-1"}, where=WHERE)
    deleted: list[str] = []
    monkeypatch.setitem(run_needs.DELETERS, KEY, lambda record: deleted.append(record["properties"]["KeyId"]))
    monkeypatch.setattr(root, "_run_needs", lambda: run_needs)
    monkeypatch.setenv(run_needs.ENV, str(needs))

    def session(worker: bool) -> Any:
        stash = pytest.Stash()
        stash[root._NEEDS] = needs
        plugins = types.SimpleNamespace(get_plugin=lambda name: None)
        config = types.SimpleNamespace(stash=stash, pluginmanager=plugins, **({"workerinput": {}} if worker else {}))
        return types.SimpleNamespace(config=config)

    root.pytest_sessionfinish(session(worker=True))
    assert deleted == [] and needs.is_dir()
    root.pytest_sessionfinish(session(worker=False))
    assert deleted == ["k-1"] and not needs.exists()
