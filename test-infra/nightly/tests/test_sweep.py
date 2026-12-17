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


def test_markers_that_are_no_stack_name_are_an_error_not_a_path():
    """A stack name becomes a directory and a command argument; the tag it comes
    from is anyone's who may tag (security review of 12-17)."""
    tagging = FakeTagging({"": {"ResourceTagMappingList": [_item("arn:q1", "../../etc"), _item("arn:q2", "-rf"),
                                                           _item("arn:q3", "net-a")]}})
    iam = FakeIam([{"RoleName": "w1", "Arn": "arn:role/w1"}],
                  {"w1": {"buldoz:managed-by": STORE, "buldoz:stack": "a/b"}})
    errors = []
    assert sweep.discover(tagging, iam, STORE, errors) == {"net-a": ["arn:q3"]}
    assert [(e["call"], e["resource"]) for e in errors] == [
        ("invalid markers", "arn:q1"), ("invalid markers", "arn:q2"), ("invalid markers", "arn:role/w1")]
    assert sweep.valid_owner(STORE, "net-bdzt1.a_b") and not sweep.valid_owner("../x", "net-a")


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
    monkeypatch.delenv("CODEBUILD_BUILD_ID", raising=False)
    code = sweep.main(["--account", "000000000000", "--region", "eu-west-3", "--bundle", "/b",
                       "--budget-seconds", "0", "--out", str(out), "--store-id", STORE])
    data = json.loads(out.read_text())
    assert data["stacks"] == [] and sorted(data["pending"]) == ["net-0", "net-1"]
    assert code == 0  # pending is the next night's sweep, not a failure


# --------------------------------------------------------------------------- one store per run, in parallel


def test_each_build_has_its_own_store_id(capsys):
    a = sweep.store_id_for("buldoz-nightly-aws:8e1078ee-4af2-43b7-9b83-c46429474a79")
    b = sweep.store_id_for("buldoz-nightly-aws:00000000-4af2-43b7-9b83-c46429474a79")
    for store in (a, b):  # the engine's `state init --store-id`: 26 of a-z, 2-7
        assert len(store) == 26 and set(store) <= set("abcdefghijklmnopqrstuvwxyz234567"), store
        assert store.startswith(sweep.RUN_PREFIX)
    assert a != b and a == sweep.store_id_for("buldoz-nightly-aws:8e1078ee-4af2-43b7-9b83-c46429474a79")
    assert sweep.LEGACY_STORE_ID.startswith(sweep.RUN_PREFIX)  # the runs before 12-18: swept as finished
    assert sweep.main(["--store-id-for", "buldoz-nightly-aws:8e1078ee-4af2-43b7-9b83-c46429474a79"]) == 0
    assert capsys.readouterr().out.strip() == a


class FakeCodeBuild:
    def __init__(self, builds, fail=False):
        self.builds, self.fail = builds, fail

    def list_builds_for_project(self, projectName, sortOrder):  # noqa: N803 - botocore names
        assert (projectName, sortOrder) == ("buldoz-nightly-aws", "DESCENDING")
        if self.fail:
            from botocore.exceptions import ClientError

            raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "ListBuildsForProject")
        return {"ids": [b["id"] for b in self.builds]}

    def batch_get_builds(self, ids):
        return {"builds": [b for b in self.builds if b["id"] in ids]}


RUNNING = "buldoz-nightly-aws:running"
OTHER = sweep.store_id_for(RUNNING)
DONE = sweep.store_id_for("buldoz-nightly-aws:done")
OWN = sweep.store_id_for("buldoz-nightly-aws:own")


def test_finished_runs_are_those_not_in_progress():
    codebuild = FakeCodeBuild([{"id": RUNNING, "buildStatus": "IN_PROGRESS"},
                               {"id": "buldoz-nightly-aws:done", "buildStatus": "FAILED"}])
    errors = []
    over = sweep.finished_runs(codebuild, "buldoz-nightly-aws", errors)
    assert over(DONE) and over(sweep.LEGACY_STORE_ID) and not over(OTHER) and errors == []
    # a store of no recent build: one started after the call, or one the janitor will have
    assert not over(sweep.store_id_for("buldoz-nightly-aws:started-later"))
    # unknown: no other run's store is swept, the error is reported
    over = sweep.finished_runs(FakeCodeBuild([], fail=True), "buldoz-nightly-aws", errors)
    assert not over(DONE) and [e["code"] for e in errors] == ["AccessDeniedException"]


def _tagged(arn, store, stack):
    return {"ResourceARN": arn, "Tags": [{"Key": "buldoz:managed-by", "Value": store},
                                         {"Key": "buldoz:stack", "Value": stack}]}


def test_the_sweep_takes_its_own_store_and_finished_runs_never_a_running_one(tmp_path):
    """Runs overlap (per-run store ids): this run's stacks, then those of runs
    that are over (a run cut by its timeout, the single store of the runs before
    12-18); never a run still going, nor a store that is not a nightly's."""
    tagging = FakeTagging({"": {"ResourceTagMappingList": [
        _tagged("arn:mine", OWN, "net-a"), _tagged("arn:old", sweep.LEGACY_STORE_ID, "kit-import"),
        _tagged("arn:done", DONE, "net-a"), _tagged("arn:running", OTHER, "net-b"),
        _tagged("arn:infra", "m2gza2chktjdn7z6vmuvdztsad", "test-infra")]}})
    iam = FakeIam([{"RoleName": "w1", "Arn": "arn:role/w1"}], {"w1": {"buldoz:managed-by": DONE,
                                                                       "buldoz:stack": "net-a"}})
    clock = Clock(per_command=1)
    codebuild = FakeCodeBuild([{"id": RUNNING, "buildStatus": "IN_PROGRESS"},
                               {"id": "buldoz-nightly-aws:done", "buildStatus": "TIMED_OUT"}])
    report = sweep.sweep(tagging=tagging, iam=iam, store_id=OWN, account="000000000000", region="eu-north-1",
                         bundle="/b", bdz=["bdz"], run=clock.run, workdir=tmp_path, clock=clock,
                         finished=lambda errors: sweep.finished_runs(codebuild, "buldoz-nightly-aws", errors))
    assert tagging.calls[0]["TagFilters"] == [{"Key": "buldoz:managed-by"}]  # every store, filtered here
    assert [s["stack"] for s in report["stacks"]] == [
        "net-a", f"{DONE}/net-a", f"{sweep.LEGACY_STORE_ID}/kit-import"]
    assert report["found"][f"{DONE}/net-a"] == ["arn:done", "arn:role/w1"]
    assert report["running"] == [OTHER] and "arn:running" not in json.dumps(report["found"])
    # each store's stack is rebuilt under its own store id, in its own directory
    assert {(c, s) for c, s, _ in clock.timeouts} >= {("net-a", "state")}
    assert (tmp_path / DONE / "net-a" / "buldoz.toml").is_file() and (tmp_path / "net-a" / "buldoz.toml").is_file()


def test_stacks_are_swept_in_parallel(tmp_path):
    """12-17: 6 stacks left to the next night by the budget, ~3 min each one
    after the other. ``jobs`` stacks at a time; the budget still holds."""
    import threading
    import time

    lock, now, peak = threading.Lock(), [0], [0]

    class Proc:
        returncode, stdout, stderr = 0, "", ""

    def run(command, cwd, timeout):
        with lock:
            now[0] += 1
            peak[0] = max(peak[0], now[0])
        time.sleep(0.05)
        with lock:
            now[0] -= 1
        return Proc()

    tagging, iam = _stacks(8)
    started = time.monotonic()
    report = sweep.sweep(tagging=tagging, iam=iam, store_id=STORE, account="000000000000", region="eu-west-3",
                         bundle="/b", bdz=["bdz"], run=run, workdir=tmp_path, jobs=4)
    took = time.monotonic() - started
    assert [s["stack"] for s in report["stacks"]] == [f"net-{i}" for i in range(8)]  # in order, whatever finished first
    assert peak[0] == 4 and took < 8 * 3 * 0.05 / 2, (peak, took)
    assert report["jobs"] == 4 and report["running"] == []


# --------------------------------------------------------------------------- conflicts, objects being deleted

KEY = "arn:aws:kms:eu-north-1:000000000000:key/"
PID = "aws/aws/000000000000/eu-north-1/AWS::KMS::Key/"


def test_conflicts_are_deleted_through_the_provider_after_the_destroy(tmp_path):
    """12-17 night: the kit's two-objects-one-address stacks (identify_recover,
    kit-import, kit-plan) were rebuilt into conflicts, no row, and the destroy
    deleted nothing. Their pids are deleted directly once the destroy ran; a
    failed delete fails the stack and the others are still deleted."""
    report = {"event": "rebuild", "status": "rebuilt", "rows": [], "conflicts": [
        {"address": "imp", "type": "aws:AWS::KMS::Key", "pids": [PID + "k1", PID + "k2"]},
        {"address": "rec-a", "type": "aws:AWS::KMS::Key", "pids": [PID + "k3"]}]}
    seen = []

    class Proc:
        def __init__(self, stdout=""):
            self.returncode, self.stdout, self.stderr = 0, stdout, ""

    def run(command, cwd, timeout):
        seen.append(command[2] if command[1] == "--json" else command[1])
        if "rebuild" in command:
            return Proc(json.dumps(report) + "\n" + json.dumps({"event": "exit", "code": 0}) + "\n")
        return Proc()

    def delete(pid):
        seen.append(pid.rsplit("/", 1)[1])
        if pid.endswith("k2"):
            raise RuntimeError("denied")
        return "gone" if pid.endswith("k3") else "deleted"

    out = sweep.sweep_stack("kit-import", store_id=STORE, account="000000000000", region="eu-north-1",
                            bundle="/b", bdz=["bdz"], workdir=tmp_path, run=run, delete=delete)
    assert seen == ["state", "state", "apply", "k1", "k2", "k3"]  # init, rebuild, destroy, then the conflicts
    assert out["direct"] == {PID + "k1": "deleted", PID + "k2": "RuntimeError: denied", PID + "k3": "gone"}
    assert out["failed_at"] == "conflicts"


def test_objects_being_deleted_are_neither_swept_nor_left_over(tmp_path):
    """12-17 night: 18 KMS keys pending deletion (tags kept for 7 days) were
    reported left over. A stack holding only such objects is not swept; what
    is being deleted after the sweep is `deleting`, not `left`."""
    pending, live = KEY + "pending", KEY + "live"
    tagging = FakeTagging({"": {"ResourceTagMappingList": [
        _item(pending, "kit-upd"), _item(KEY + "pending2", "kit-a"), _item(live, "kit-a")]}})
    clock = Clock(per_command=1)
    asked = []

    def deleting(errors):
        return lambda arn: asked.append(arn) or "pending" in arn

    report = sweep.sweep(tagging=tagging, iam=FakeIam([], {}), store_id=STORE, account="000000000000",
                         region="eu-north-1", bundle="/b", bdz=["bdz"], run=clock.run, workdir=tmp_path,
                         clock=clock, deleting=deleting)
    assert [s["stack"] for s in report["stacks"]] == ["kit-a"]
    assert report["found"] == {"kit-a": [live]}
    assert report["deleting"] == {"kit-a": [KEY + "pending2"], "kit-upd": [pending]}
    assert report["left"] == {"kit-a": [live]}  # the fake tagging API still lists it: a real leftover
    assert asked.count(pending) == 2  # asked again after the sweep


class FakeKms:
    def __init__(self, states):
        self.states = states

    def describe_key(self, KeyId):  # noqa: N803 - botocore names
        from botocore.exceptions import ClientError

        state = self.states[KeyId]
        if state in ("NotFoundException", "AccessDeniedException"):
            raise ClientError({"Error": {"Code": state, "Message": state}}, "DescribeKey")
        return {"KeyMetadata": {"KeyState": state}}


class FakeSecrets:
    def describe_secret(self, SecretId):  # noqa: N803
        return {"DeletedDate": "2026-12-17"} if SecretId.endswith("old") else {}


def test_being_deleted_reads_the_kms_key_state_and_the_secret_deletion_date():
    kms = FakeKms({KEY + "a": "PendingDeletion", KEY + "b": "Enabled", KEY + "c": "NotFoundException",
                   KEY + "d": "AccessDeniedException", KEY + "e": "PendingReplicaDeletion"})
    clients = {"kms": kms, "secretsmanager": FakeSecrets()}
    errors = []
    check = sweep.being_deleted(clients.__getitem__, errors)
    secret = "arn:aws:secretsmanager:eu-north-1:000000000000:secret:"
    assert [check(KEY + k) for k in "abcde"] == [True, False, True, False, True]
    assert check(secret + "old") and not check(secret + "new")
    assert [(e["call"], e["code"]) for e in errors] == [("kms:Describe", "AccessDeniedException")]


class Reads:
    """Any botocore client: each call answers from ``answers[method]`` (an
    exception code raises it), else {}."""

    def __init__(self, **answers):
        self.answers, self.calls = answers, []

    def __getattr__(self, method):
        def call(**kwargs):
            from botocore.exceptions import ClientError

            self.calls.append((method, kwargs))
            answer = self.answers.get(method, {})
            if isinstance(answer, str):
                raise ClientError({"Error": {"Code": answer, "Message": answer}}, method)
            return answer
        return call


def test_what_the_tagging_index_still_lists_is_read_directly():
    """Code review of 12-17: the Tagging API lists deleted objects for minutes; a
    direct read that no longer finds one makes it gone, not left over."""
    acct = "000000000000"
    region = f"eu-north-1:{acct}"
    gone = {"sqs": Reads(get_queue_url="AWS.SimpleQueueService.NonExistentQueue"),
            "sns": Reads(get_topic_attributes="NotFound"), "s3": Reads(head_bucket="404"),
            "ec2": Reads(describe_vpcs="InvalidVpcID.NotFound", describe_security_groups="InvalidGroup.NotFound"),
            "logs": Reads(describe_log_groups={"logGroups": [{"logGroupName": "/bdzt/x-other"}]}),
            "lambda": Reads(get_function="ResourceNotFoundException", get_event_source_mapping={"State": "Deleting"}),
            "codebuild": Reads(batch_get_projects={"projectsNotFound": ["bdzt-p"]}),
            "iam": Reads(get_role="NoSuchEntity")}
    arns = [f"arn:aws:sqs:{region}:bdzt-q", f"arn:aws:sns:{region}:bdzt-t", "arn:aws:s3:::bdzt-b",
            f"arn:aws:ec2:{region}:vpc/vpc-1", f"arn:aws:ec2:{region}:security-group/sg-1",
            f"arn:aws:logs:{region}:log-group:/bdzt/x:*", f"arn:aws:lambda:{region}:function:bdzt-f",
            f"arn:aws:lambda:{region}:event-source-mapping:u-1", f"arn:aws:codebuild:{region}:project/bdzt-p",
            f"arn:aws:iam::{acct}:role/buldoz-test/bdzt-r"]
    errors = []
    check = sweep.being_deleted(gone.__getitem__, errors)
    assert [check(arn) for arn in arns] == [True] * len(arns) and errors == []
    assert gone["sqs"].calls == [("get_queue_url", {"QueueName": "bdzt-q", "QueueOwnerAWSAccountId": acct})]
    assert gone["iam"].calls == [("get_role", {"RoleName": "bdzt-r"})]
    assert gone["logs"].calls == [("describe_log_groups", {"logGroupNamePrefix": "/bdzt/x"})]

    there = {"sqs": Reads(), "s3": Reads(), "ec2": Reads(describe_subnets="UnauthorizedOperation"),
             "lambda": Reads(get_event_source_mapping={"State": "Enabled"}),
             "codebuild": Reads(batch_get_projects={"projects": [{}]})}
    errors = []
    check = sweep.being_deleted(there.__getitem__, errors)
    assert not any(check(arn) for arn in [f"arn:aws:sqs:{region}:bdzt-q", "arn:aws:s3:::bdzt-b",
                                          f"arn:aws:lambda:{region}:event-source-mapping:u-1",
                                          f"arn:aws:codebuild:{region}:project/bdzt-p",
                                          f"arn:aws:budgets::{acct}:budget/bdzt-x",  # no direct read: counts
                                          f"arn:aws:ec2:{region}:subnet/subnet-1"])  # denied: counts, recorded
    assert [(e["call"], e["code"]) for e in errors] == [("ec2:Describe", "UnauthorizedOperation")]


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
    # an impostor queue with the markers of `jobs`: two objects, one address (the kit's
    # identify_recover does that on purpose): a conflict, no row, deleted directly
    sqs = session.create_client("sqs", region_name="eu-west-3")
    jobs = sqs.get_queue_url(QueueName=f"jobs-{run_id}")["QueueUrl"]
    impostor = sqs.create_queue(QueueName=f"jobs2-{run_id}",
                                tags=sqs.list_queue_tags(QueueUrl=jobs)["Tags"])["QueueUrl"]
    tagging = session.create_client("resourcegroupstaggingapi", region_name="eu-west-3")
    iam = session.create_client("iam", region_name="eu-west-3")
    bdz = str(Path(sys.executable).with_name("bdz"))
    report = sweep.sweep(tagging=tagging, iam=iam, store_id=store_id, account="000000000000", region="eu-west-3",
                         bundle=str(BUNDLE), bdz=[bdz], workdir=tmp_path / "sweep",
                         delete=sweep.provider_delete(str(BUNDLE), "eu-west-3"))
    assert list(report["found"]) == [stack], report
    assert len(report["found"][stack]) >= 7  # vpc, subnet, sg, 2 queues, role, bucket (the rule rides on the group)
    assert not any("failed_at" in s for s in report["stacks"]), report["stacks"]
    [swept] = report["stacks"]
    assert sorted(swept["direct"].values()) == ["deleted", "deleted"], swept
    assert {pid.rsplit("%2F", 1)[1] for pid in swept["direct"]} == {f"jobs-{run_id}", f"jobs2-{run_id}"}
    assert report["left"] == {}, report["left"]
    assert impostor not in sqs.list_queues(QueueNamePrefix=f"jobs2-{run_id}").get("QueueUrls", [])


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
