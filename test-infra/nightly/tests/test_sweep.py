"""sweep.py: discovery from markers (fake clients), and a real sweep on Floci
of a stack a test left behind."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import sys
import uuid
from pathlib import Path

import pytest
import sweep

STORE = "buldozsweeptests2222222222"  # a store id: 26 of a-z, 2-7


class FakeTagging:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get_resources(self, **kwargs):
        self.calls.append(kwargs)
        return self.pages[kwargs.get("PaginationToken", "")]


class FakeIam:
    def __init__(self, roles, tags):
        self.roles, self.tags = roles, tags

    def list_roles(self, **kwargs):
        assert kwargs["PathPrefix"] == "/buldoz-test/"
        return {"Roles": self.roles, "IsTruncated": False}

    def list_role_tags(self, RoleName):  # noqa: N803 - botocore names
        return {"Tags": [{"Key": k, "Value": v} for k, v in self.tags[RoleName].items()]}


def _item(arn, stack):
    return {"ResourceARN": arn, "Tags": [{"Key": "buldoz:managed-by", "Value": STORE},
                                         {"Key": "buldoz:stack", "Value": stack}]}


def test_discover_groups_by_stack_across_pages_and_iam():
    tagging = FakeTagging({"": {"ResourceTagMappingList": [_item("arn:q1", "net-a")], "PaginationToken": "p2"},
                           "p2": {"ResourceTagMappingList": [_item("arn:b1", "net-b"), _item("arn:q0", "net-a")]}})
    iam = FakeIam([{"RoleName": "w1", "Arn": "arn:role/w1"}, {"RoleName": "w2", "Arn": "arn:role/w2"}],
                  {"w1": {"buldoz:managed-by": STORE, "buldoz:stack": "net-b"},
                   "w2": {"buldoz:managed-by": "someone-else", "buldoz:stack": "net-b"}})
    found = sweep.discover(tagging, iam, STORE)
    assert found == {"net-a": ["arn:q0", "arn:q1"], "net-b": ["arn:b1", "arn:role/w1"]}
    assert tagging.calls[0]["TagFilters"] == [{"Key": "buldoz:managed-by", "Values": [STORE]}]


def test_discover_records_a_denied_call_and_goes_on():
    """12-15 night: one AccessDenied (the runner's own role) crashed the sweep.
    test-infra's roles are skipped; any other failed call is recorded, the rest found."""
    from botocore.exceptions import ClientError

    class DenyingIam(FakeIam):
        def list_role_tags(self, RoleName):  # noqa: N803
            assert not RoleName.startswith("buldoz-nightly-"), "test-infra's roles are not read"
            if RoleName == "w2":
                raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "ListRoleTags")
            return super().list_role_tags(RoleName)

    class FailingTagging:
        def get_resources(self, **kwargs):
            raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow"}}, "GetResources")

    iam = DenyingIam([{"RoleName": "buldoz-nightly-runner", "Arn": "arn:role/r"},
                      {"RoleName": "w1", "Arn": "arn:role/w1"}, {"RoleName": "w2", "Arn": "arn:role/w2"}],
                     {"w1": {"buldoz:managed-by": STORE, "buldoz:stack": "net-b"}})
    errors = []
    assert sweep.discover(FailingTagging(), iam, STORE, errors) == {"net-b": ["arn:role/w1"]}
    assert [(e["call"], e["resource"], e["code"]) for e in errors] == [
        ("tag:GetResources", "", "ThrottlingException"), ("iam:ListRoleTags", "w2", "AccessDenied")]


def test_a_stack_whose_command_cannot_run_fails_alone(tmp_path):
    def run(command, cwd, timeout):
        raise sweep.subprocess.TimeoutExpired(command, 1800)

    out = sweep.sweep_stack("net-x", store_id=STORE, account="000000000000", region="eu-west-3", bundle="/b",
                            bdz=["bdz"], workdir=tmp_path, run=run)
    assert out["failed_at"] == "init" and "TimeoutExpired" in out["steps"]["init"]["stderr"]


def test_sweep_stops_a_stack_at_the_first_failed_step(tmp_path):
    class Proc:
        def __init__(self, code):
            self.returncode, self.stdout, self.stderr = code, "", "boom" if code else ""

    seen = []

    def run(command, cwd, timeout):
        seen.append(command[1:4])
        return Proc(1 if "rebuild" in command else 0)

    out = sweep.sweep_stack("net-x", store_id=STORE, account="000000000000", region="eu-west-3", bundle="/b",
                            bdz=["bdz"], workdir=tmp_path, run=run)
    assert out["failed_at"] == "rebuild" and "destroy" not in out["steps"]
    toml = (tmp_path / "net-x" / "buldoz.toml").read_text()
    assert 'stack = "net-x"' in toml and '"aws:account" = "000000000000"' in toml


class Clock:
    """A fake monotonic clock: each bdz command takes ``per_command`` seconds."""

    def __init__(self, per_command: float):
        self.now, self.per_command = 1000.0, per_command
        self.timeouts: list[tuple[str, str, float]] = []

    def __call__(self) -> float:
        return self.now

    def run(self, command, cwd, timeout):
        step = command[2] if command[1] == "--json" else command[1]
        self.timeouts.append((cwd.name, step, timeout))
        if self.per_command > timeout:
            self.now += timeout
            raise sweep.subprocess.TimeoutExpired(command, timeout)
        self.now += self.per_command

        class Proc:
            returncode, stdout, stderr = 0, "", ""
        return Proc()


def _stacks(n):
    tagging = FakeTagging({"": {"ResourceTagMappingList": [_item(f"arn:k{i}", f"net-{i}") for i in range(n)]}})
    return tagging, FakeIam([], {})


def test_the_budget_stops_starting_stacks_and_lists_them_pending(tmp_path):
    """12-16 night: ~3 min per stack ran the sweep into CodeBuild's timeout and
    report.py never ran. Spent budget: no new stack, the rest is `pending`."""
    clock = Clock(per_command=60)  # a stack = 3 commands = 180 s
    tagging, iam = _stacks(4)
    report = sweep.sweep(tagging=tagging, iam=iam, store_id=STORE, account="000000000000", region="eu-west-3",
                         bundle="/b", bdz=["bdz"], run=clock.run, workdir=tmp_path, budget=400, clock=clock)
    # net-0 and net-1 done (360 s); net-2 starts with 40 s left and its first command is cut there
    assert [s["stack"] for s in report["stacks"]] == ["net-0", "net-1", "net-2"]
    assert not any("failed_at" in s for s in report["stacks"][:2])
    assert report["stacks"][2]["failed_at"] == "init" and report["stacks"][2]["budget_spent"]
    assert clock.timeouts[-1] == ("net-2", "state", 40.0)
    assert clock.now == 1400.0  # the budget, to the second: nothing runs past it
    # the fake tagging API still lists everything: what the swept stacks hold is "left", the rest pending
    assert report["pending"] == {"net-2": ["arn:k2"], "net-3": ["arn:k3"]}
    assert report["left"] == {"net-0": ["arn:k0"], "net-1": ["arn:k1"]}
    assert report["budget_seconds"] == 400


def test_a_stack_started_late_never_runs_a_command_past_the_budget(tmp_path):
    clock = Clock(per_command=10)
    tagging, iam = _stacks(1)
    report = sweep.sweep(tagging=tagging, iam=iam, store_id=STORE, account="000000000000", region="eu-west-3",
                         bundle="/b", bdz=["bdz"], run=clock.run, workdir=tmp_path, budget=15, clock=clock)
    [stack] = report["stacks"]
    assert stack["failed_at"] == "rebuild" and stack["budget_spent"]
    assert [t[2] for t in clock.timeouts] == [15.0, 5.0]
    assert list(report["pending"]) == ["net-0"]


def test_without_a_budget_every_stack_is_swept(tmp_path):
    clock = Clock(per_command=600)
    tagging, iam = _stacks(3)
    report = sweep.sweep(tagging=tagging, iam=iam, store_id=STORE, account="000000000000", region="eu-west-3",
                         bundle="/b", bdz=["bdz"], run=clock.run, workdir=tmp_path, clock=clock)
    assert len(report["stacks"]) == 3 and report["pending"] == {}
    assert {t[2] for t in clock.timeouts} == {sweep.STACK_TIMEOUT}


def test_default_budget_ends_a_reserve_before_the_build_timeout():
    started = 1_000_000.0
    env = {"CODEBUILD_START_TIME": str(int(started * 1000)), "BULDOZ_NIGHTLY_TIMEOUT_MINUTES": "90"}
    # tests took 25 min: min(90, 45) - 25 - 5 (reserve) = 15 min left for the sweep
    assert sweep.default_budget(env, started + 25 * 60) == 15 * 60
    assert sweep.default_budget(env, started + 41 * 60) == 0  # past the reserve: sweep nothing
    assert sweep.default_budget({}, started) == sweep.DEFAULT_BUDGET  # outside CodeBuild
    assert sweep.default_budget({"CODEBUILD_START_TIME": "x", "BULDOZ_NIGHTLY_TIMEOUT_MINUTES": "90"}, 0) \
        == sweep.DEFAULT_BUDGET


def test_main_reports_pending_stacks_without_failing(tmp_path, monkeypatch):
    clock = Clock(per_command=60)
    tagging, iam = _stacks(2)
    monkeypatch.setattr(sweep, "_clients", lambda region: (tagging, iam))
    monkeypatch.setattr(sweep, "_run", clock.run)
    out = tmp_path / "sweep.json"
    code = sweep.main(["--account", "000000000000", "--region", "eu-west-3", "--bundle", "/b",
                       "--budget-seconds", "0", "--out", str(out)])
    data = json.loads(out.read_text())
    assert data["stacks"] == [] and sorted(data["pending"]) == ["net-0", "net-1"]
    assert code == 0  # pending is the next night's sweep, not a failure


FLOCI = os.environ.get("BULDOZ_TEST_FLOCI_ENDPOINT", "")


@pytest.mark.skipif(not FLOCI, reason="BULDOZ_TEST_FLOCI_ENDPOINT not set (Floci not running)")
def test_sweep_destroys_a_left_over_stack_on_floci(tmp_path, monkeypatch):
    import botocore.session

    # the engine's conformance helpers, from the sibling checkout (as conformance/conftest.py)
    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(Path(os.environ.get("BULDOZ_REPO", root.parent / "buldoz")) / "conformance"))
    import adapter
    from buldoz_aws.provider import BUNDLE
    from buldoz_store.sqlite import SQLiteStore

    for key in [k for k in os.environ if k.startswith("AWS_")]:
        monkeypatch.delenv(key)
    env = dict(AWS_ENDPOINT_URL=FLOCI, AWS_ACCESS_KEY_ID="test", AWS_SECRET_ACCESS_KEY="test",
               AWS_DEFAULT_REGION="eu-west-3", AWS_CONFIG_FILE=os.devnull, AWS_SHARED_CREDENTIALS_FILE=os.devnull,
               AWS_EC2_METADATA_DISABLED="true")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    store_id = STORE[:20] + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz234567") for _ in range(6))
    run_id = "bdzt" + uuid.uuid4().hex[:8]
    stack = f"net-{run_id}"
    store = str(tmp_path / "state.db")
    SQLiteStore.init(store, {"store_id": store_id}).close()
    fixtures = Path(__file__).resolve().parents[3] / "conformance" / "fixtures" / "aws"
    shutil.copytree(fixtures, tmp_path / "program", ignore=shutil.ignore_patterns("__pycache__"))
    program = tmp_path / "program" / "network.py"  # the run writes a lock file next to it
    created = adapter.run(str(program), stack=stack, store_path=store,
                          providers={"aws": {"command": [sys.executable, "-m", "buldoz_aws.provider"], "env": env}},
                          registries={"aws": str(BUNDLE)}, project="m2",
                          config={"aws:region": "eu-west-3", "aws:account": "000000000000", "run": run_id,
                                  "role_path": "/buldoz-test/"})
    assert created["status"] == "finished", created["message"]  # a test that never cleaned up

    session = botocore.session.Session()
    tagging = session.create_client("resourcegroupstaggingapi", region_name="eu-west-3")
    iam = session.create_client("iam", region_name="eu-west-3")
    bdz = str(Path(sys.executable).with_name("bdz"))
    report = sweep.sweep(tagging=tagging, iam=iam, store_id=store_id, account="000000000000", region="eu-west-3",
                         bundle=str(BUNDLE), bdz=[bdz], workdir=tmp_path / "sweep")
    assert list(report["found"]) == [stack], report
    assert len(report["found"][stack]) >= 6  # vpc, subnet, sg, queue, role, bucket (the rule rides on the group)
    assert not any("failed_at" in s for s in report["stacks"]), report["stacks"]
    assert report["left"] == {}, report["left"]


def test_the_sweep_leaves_time_for_the_janitor(tmp_path, monkeypatch):
    """janitor.py runs after the sweep, until RESERVE before the timeout: the
    sweep stops JANITOR_RESERVE earlier."""
    started = 1_000_000.0
    monkeypatch.setenv("CODEBUILD_START_TIME", str(int(started * 1000)))
    monkeypatch.setenv("BULDOZ_NIGHTLY_TIMEOUT_MINUTES", "90")
    monkeypatch.setattr(sweep.time, "time", lambda: started + 25 * 60)
    seen = []
    monkeypatch.setattr(sweep, "sweep", lambda **kwargs: seen.append(kwargs["budget"]) or {
        "found": {}, "stacks": [], "errors": [], "left": {}, "pending": {}})
    monkeypatch.setattr(sweep, "_clients", lambda region: (None, None))
    assert sweep.main(["--account", "000000000000", "--region", "eu-west-3", "--bundle", "/b",
                       "--out", str(tmp_path / "s.json")]) == 0
    # min(90, 45) - 25 - 5 (report) - 10 (janitor) = 5 min
    assert seen == [5 * 60] and sweep.JANITOR_RESERVE == 600
