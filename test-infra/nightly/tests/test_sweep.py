"""sweep.py: discovery from markers (fake clients), and a real sweep on Floci
of a stack a test left behind."""

from __future__ import annotations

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
    def run(command, cwd):
        raise sweep.subprocess.TimeoutExpired(command, 1800)

    out = sweep.sweep_stack("net-x", store_id=STORE, account="000000000000", region="eu-west-3", bundle="/b",
                            bdz=["bdz"], workdir=tmp_path, run=run)
    assert out["failed_at"] == "init" and "TimeoutExpired" in out["steps"]["init"]["stderr"]


def test_sweep_stops_a_stack_at_the_first_failed_step(tmp_path):
    class Proc:
        def __init__(self, code):
            self.returncode, self.stdout, self.stderr = code, "", "boom" if code else ""

    seen = []

    def run(command, cwd):
        seen.append(command[1:4])
        return Proc(1 if "rebuild" in command else 0)

    out = sweep.sweep_stack("net-x", store_id=STORE, account="000000000000", region="eu-west-3", bundle="/b",
                            bdz=["bdz"], workdir=tmp_path, run=run)
    assert out["failed_at"] == "rebuild" and "destroy" not in out["steps"]
    toml = (tmp_path / "net-x" / "buldoz.toml").read_text()
    assert 'stack = "net-x"' in toml and '"aws:account" = "000000000000"' in toml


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
