"""Lambda as native mappings (docs/plan/m2-lambda.md), on Floci and real AWS: the
contract kit with the Lambda types in the kit's roles (event source mapping:
provider-assigned identity, tags on create; function: derived identity and a
write-only package), then the engine through conformance/fixtures/aws/functions.py
— create role → function → permission and mapping; update the configuration and
the code; drift; rebuild; destroy — and the IAM consistency pair with an injected
"role cannot be assumed" (fault proxy, Floci only)."""

from __future__ import annotations

import json
import os
import time
import uuid

import pytest

import adapter
from buldoz_aws.native.expr import zip_file
from buldoz_provider.contract_kit import CHECKS, PLAIN_CHECKS, Kit, PlainKit, Sample, check_identify_plan

from .conftest import (
    ACCOUNT,
    NAME_PREFIX,
    REGION,
    ROLE_BOUNDARY,
    ROLE_PATH,
    TARGET,
    AwsDriver,
    botocore_client,
    finished,
    tfplugin_group,
)
from .test_contract_kit import NO_TYPE_IN_SLICE, _name

PROGRAM = "functions.py"
ADDRESSES = {"fn-role", "jobs", "fn-policy", "fn", "fn-invoke", "fn-jobs"}
FUNCTION = "aws:AWS::Lambda::Function"
MAPPING = "aws:AWS::Lambda::EventSourceMapping"
SOURCE = "def handler(event, context):\n    return {'ok': True}\n"
SOURCE_V2 = "def handler(event, context):\n    return {'ok': True, 'version': 2}\n"
TRUST = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                  "Principal": {"Service": "lambda.amazonaws.com"}}]}


def code_sha256(source: str) -> str:
    """Lambda's CodeSha256 of an inline Python source, packaged as the mapping does."""
    import base64
    import hashlib

    return base64.b64encode(hashlib.sha256(zip_file("index.py", source)).digest()).decode()


# -- contract kit -------------------------------------------------------------------------------


class Target:
    """A role and a function made with botocore for the kit's samples (the mappings
    need a function to point at): roles under ROLE_PATH with the ceiling as
    boundary, names under the test prefix, all removed at the end."""

    def __init__(self) -> None:
        self.name = f"{NAME_PREFIX}kitfn-{uuid.uuid4().hex[:6]}"
        iam, lam = botocore_client("iam"), botocore_client("lambda")
        self.role_arn = iam.create_role(
            RoleName=self.name, Path=ROLE_PATH, AssumeRolePolicyDocument=json.dumps(TRUST),
            **({"PermissionsBoundary": ROLE_BOUNDARY} if ROLE_BOUNDARY else {}))["Role"]["Arn"]
        iam.put_role_policy(RoleName=self.name, PolicyName="queues", PolicyDocument=json.dumps({
            "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Resource": "*", "Action": [
                "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]}]}))
        deadline = time.monotonic() + (60 if TARGET == "aws" else 0)
        while True:  # real AWS: a new role cannot be assumed by Lambda for a few seconds
            try:
                self.function_arn = lam.create_function(
                    FunctionName=self.name, Role=self.role_arn, Runtime="python3.12", Handler="index.handler",
                    Code={"ZipFile": zip_file("index.py", SOURCE)})["FunctionArn"]
                break
            except lam.exceptions.InvalidParameterValueException:
                if time.monotonic() > deadline:
                    raise
                time.sleep(3)
        lam.get_waiter("function_active_v2").wait(FunctionName=self.name)

    def close(self) -> None:
        iam, lam = botocore_client("iam"), botocore_client("lambda")
        for mapping in lam.list_event_source_mappings(FunctionName=self.name)["EventSourceMappings"]:
            lam.delete_event_source_mapping(UUID=mapping["UUID"])  # left by a failed check
        lam.delete_function(FunctionName=self.name)
        iam.delete_role_policy(RoleName=self.name, PolicyName="queues")
        iam.delete_role(RoleName=self.name)


@pytest.fixture(scope="module")
def target():
    made = Target()
    yield made
    made.close()


class LambdaDriver(AwsDriver):
    """The kit's roles played by the Lambda types (composite: still the S3 bucket).
    A mapping is unique per (queue, function): each tagged sample gets a queue."""

    def __init__(self, target: Target) -> None:
        super().__init__()
        self.target = target
        self.queues: list[str] = []

    def _queue_arn(self, suffix: str) -> str:
        sqs = botocore_client("sqs")
        url = sqs.create_queue(QueueName=f"{NAME_PREFIX}kit-{self.suffix}-{suffix}")["QueueUrl"]
        self.queues.append(url)
        return sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]

    def _function(self, name: str) -> dict:
        return {"FunctionName": name, "Role": self.target.role_arn, "Runtime": "python3.12",
                "Handler": "index.handler", "Code": {"ZipFile": SOURCE}}

    def samples(self) -> dict[str, Sample]:
        run = f"{NAME_PREFIX}kit-{self.suffix}"
        return {
            # no BatchSize: provider-computed, which plain mode drops at create (m2-lambda.md § Engine gaps)
            "tagged": Sample(MAPPING, lambda s: {"FunctionName": self.target.function_arn,
                                                 "EventSourceArn": self._queue_arn(s)},
                             update={"Enabled": False},
                             replace={"EventSourceArn": f"arn:aws:sqs:{REGION}:{ACCOUNT}:{run}-other"}),
            "derived": Sample(FUNCTION, lambda s: self._function(f"{run}-{s}")),
            "secret": Sample(FUNCTION, lambda s: self._function(f"{run}-sec-{s}"), write_only="Code"),
            "composite": super().samples()["composite"],
        }

    def close(self) -> None:
        sqs, lam = botocore_client("sqs"), botocore_client("lambda")
        for mapping in lam.list_event_source_mappings(FunctionName=self.target.name)["EventSourceMappings"]:
            if any(mapping["EventSourceArn"].endswith(":" + url.rsplit("/", 1)[1]) for url in self.queues):
                lam.delete_event_source_mapping(UUID=mapping["UUID"])
        for url in self.queues:
            sqs.delete_queue(QueueUrl=url)


@pytest.fixture
def lambda_driver(target):
    made = LambdaDriver(target)
    yield made
    made.close()


class PermissionDriver(LambdaDriver):
    """The tagless permission as the kit's derived identity (statement id given)."""

    def samples(self) -> dict[str, Sample]:
        run = f"{NAME_PREFIX}kit-{self.suffix}"
        return {**super().samples(), "derived": Sample("aws:AWS::Lambda::Permission", lambda s: {
            "FunctionName": self.target.name, "Id": f"{run}-{s}", "Action": "lambda:InvokeFunction",
            "Principal": "events.amazonaws.com", "SourceAccount": ACCOUNT})}


def test_cf02_permission_identity_known_at_plan(provider, target):
    driver = PermissionDriver(target)
    try:
        check_identify_plan(Kit(provider.channel, driver))
    finally:
        driver.close()


# The function's write-only package plays the plain `secrets` check (sensitive_marks
# still needs a generated attribute: none here).
PLAIN_NOT_IN_LAMBDA = {k: v for k, v in NO_TYPE_IN_SLICE.items() if k != "secrets"}


@pytest.mark.parametrize("check", CHECKS, ids=[_name(c) for c in CHECKS])
def test_cf02_extension_mode(check, provider, lambda_driver):
    if _name(check) in NO_TYPE_IN_SLICE:
        pytest.skip(NO_TYPE_IN_SLICE[_name(check)])
    check(Kit(provider.channel, lambda_driver))


@tfplugin_group("msgpack")
@pytest.mark.parametrize("check", PLAIN_CHECKS, ids=[_name(c) for c in PLAIN_CHECKS])
def test_cf02_plain_mode(check, plain_provider, lambda_driver):
    if _name(check) in PLAIN_NOT_IN_LAMBDA:
        pytest.skip(PLAIN_NOT_IN_LAMBDA[_name(check)])
    check(PlainKit(plain_provider("msgpack").channel, lambda_driver, encoding="msgpack"))


# -- engine -------------------------------------------------------------------------------------


def kinds(result) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def run(engine, **kwargs):
    return engine.run(program=PROGRAM, **kwargs)


RESERVED = {"reserved": True} if TARGET != "aws" else {}  # new accounts hold too little concurrency to reserve


def test_lifecycle_create_noop_update_destroy(aws_engine):
    r = aws_engine.run_id
    try:
        created = run(aws_engine)
        finished(created)
        assert kinds(created) == dict.fromkeys(ADDRESSES, "create")
        assert run(aws_engine)["actions"] == []

        updated = run(aws_engine, case="update", **RESERVED)  # memory, environment, code, batch size
        finished(updated)
        assert kinds(updated) == {"fn": "update", "fn-jobs": "update"}, updated["actions"]
        assert run(aws_engine, case="update", **RESERVED)["actions"] == []

        lam = botocore_client("lambda")
        got = lam.get_function(FunctionName=f"fn-{r}")
        cfg = got["Configuration"]
        assert (cfg["MemorySize"], cfg["Description"]) == (256, "worker")
        assert cfg["Environment"]["Variables"] == {"STAGE": "test", "LEVEL": "debug"}
        assert cfg["CodeSha256"] == code_sha256(SOURCE_V2)
        assert cfg["Role"] == aws_engine.state()["fn-role"]["observed"]["Arn"]
        if RESERVED:
            assert got["Concurrency"]["ReservedConcurrentExecutions"] == 2
        assert lam.list_tags(Resource=cfg["FunctionArn"])["Tags"]["team"] == "lambda"
        (statement,) = json.loads(lam.get_policy(FunctionName=f"fn-{r}")["Policy"])["Statement"]
        assert statement["Sid"] == aws_engine.state()["fn-invoke"]["observed"]["Id"]
        assert statement["Principal"] == {"Service": "events.amazonaws.com"}
        assert statement["Condition"]["StringEquals"]["AWS:SourceAccount"] == ACCOUNT
        (mapping,) = lam.list_event_source_mappings(FunctionName=f"fn-{r}")["EventSourceMappings"]
        assert mapping["BatchSize"] == 7 and mapping["EventSourceArn"].endswith(f":jobs-{r}")

        back = run(aws_engine)  # base again: reserved concurrency removed needs DeleteFunctionConcurrency
        finished(back)
        assert kinds(back) == {"fn": "update", "fn-jobs": "update"}, back["actions"]
        got = lam.get_function(FunctionName=f"fn-{r}")
        assert "Concurrency" not in got or not got["Concurrency"].get("ReservedConcurrentExecutions")
        assert got["Configuration"]["CodeSha256"] == code_sha256(SOURCE)
        assert run(aws_engine)["actions"] == []

        destroyed = run(aws_engine, case="empty")
        finished(destroyed)
        assert set(kinds(destroyed).values()) == {"delete"} and set(kinds(destroyed)) == ADDRESSES
        assert aws_engine.state() == {}
    finally:
        finished(run(aws_engine, case="empty"))


def test_drift_reverted(aws_engine):
    """Configuration changed out of band → reverted; the batch size changed →
    reverted; the permission removed → created again. The permission has no list
    API (bulk: false): `auto` refresh reads it only past max_age (09 § refresh,
    10 min), so the removal shows with `full` refresh."""
    r = aws_engine.run_id
    try:
        finished(run(aws_engine))
        lam = botocore_client("lambda")
        lam.update_function_configuration(FunctionName=f"fn-{r}", MemorySize=512,
                                          Environment={"Variables": {"STAGE": "prod"}})
        lam.get_waiter("function_updated_v2").wait(FunctionName=f"fn-{r}")
        lam.remove_permission(FunctionName=f"fn-{r}", StatementId=aws_engine.state()["fn-invoke"]["observed"]["Id"])
        (mapping,) = lam.list_event_source_mappings(FunctionName=f"fn-{r}")["EventSourceMappings"]
        lam.update_event_source_mapping(UUID=mapping["UUID"], BatchSize=9)

        assert kinds(run(aws_engine, plan_only=True)) == {"fn": "revert", "fn-jobs": "revert"}  # auto: cached
        strict = run(aws_engine, strict=True, refresh="full")
        assert strict["status"] == "strict", strict
        reverted = finished(run(aws_engine, refresh="full"))
        actions = kinds(reverted)
        assert actions == {"fn": "revert", "fn-jobs": "revert", "fn-invoke": "create"}, reverted["actions"]
        cfg = lam.get_function_configuration(FunctionName=f"fn-{r}")
        assert cfg["MemorySize"] == 128 and cfg["Environment"]["Variables"] == {"STAGE": "test", "LEVEL": "info"}
        assert len(json.loads(lam.get_policy(FunctionName=f"fn-{r}")["Policy"])["Statement"]) == 1
        assert lam.get_event_source_mapping(UUID=mapping["UUID"])["BatchSize"] == 5
        assert run(aws_engine)["actions"] == []
    finally:
        finished(run(aws_engine, case="empty"))


def test_deleted_function_is_recreated(aws_engine):
    """The function and its mapping gone out of band, the permission with the
    function: all created again. With `auto` refresh the permission (no list API)
    stays cached until max_age, so only the function and the mapping come back:
    an engine gap (docs/plan/m2-lambda.md § Engine gaps); `full` refresh sees it."""
    r = aws_engine.run_id
    try:
        finished(run(aws_engine))
        lam = botocore_client("lambda")
        for mapping in lam.list_event_source_mappings(FunctionName=f"fn-{r}")["EventSourceMappings"]:
            lam.delete_event_source_mapping(UUID=mapping["UUID"])
        lam.delete_function(FunctionName=f"fn-{r}")
        again = finished(run(aws_engine, refresh="full"))
        assert kinds(again) == dict.fromkeys(["fn", "fn-invoke", "fn-jobs"], "create"), again["actions"]
        assert run(aws_engine, refresh="full")["actions"] == []
    finally:
        finished(run(aws_engine, case="empty"))


def test_rebuild_after_losing_the_store(aws_engine):
    """RB-01/02/06: the function and the mapping by their tags, the tagless
    permission by its natural key (the program's IR); the next plan is empty."""
    try:
        finished(run(aws_engine))
        before = {a: row["pid"] for a, row in aws_engine.state().items()}
        store_id = adapter.store_meta(aws_engine.store_path)["store_id"]
        os.remove(aws_engine.store_path)
        report = aws_engine.rebuild(program=PROGRAM, store_id=store_id)
        assert report["status"] == "rebuilt", report
        assert {row["address"] for row in report["rows"]} == ADDRESSES, report
        assert not report["conflicts"] and not report["vanished"], report
        assert {a: row["pid"] for a, row in aws_engine.state().items()} == before
        finished(run(aws_engine, strict=True))
        assert run(aws_engine)["actions"] == []
    finally:
        finished(run(aws_engine, case="empty"))


# -- IAM eventual consistency (registry consistency pair, EN-32): Floci only ---------------------

ROLE_NOT_READY = "The role defined for the function cannot be assumed by Lambda."


def _creates(fe) -> list[int]:
    return [e["status"] for e in fe.proxy.log() if e["action"] == "CreateFunction"]


def test_function_right_after_its_role_is_retried(fault_engine):
    """Real AWS refuses a function whose role was created seconds before
    (InvalidParameterValueException, class Invalid). The Function entry's
    consistency pair on /Role retries it while the role is new from this run;
    Floci does not reproduce the failure, so the proxy injects it."""
    fe = fault_engine
    fe.proxy.error(400, {"service": "lambda", "action": "CreateFunction"}, code="InvalidParameterValueException",
                   message=ROLE_NOT_READY, times=2)
    try:
        finished(fe.run(PROGRAM))
        assert _creates(fe) == [400, 400, 201]
        assert fe.run(PROGRAM)["actions"] == []
    finally:
        fe.proxy.clear()
        finished(fe.run(PROGRAM, case="empty"))


def test_same_error_with_an_old_role_is_not_retried(fault_engine):
    """With a role from an earlier run, the same error is a real one: Invalid,
    reported at once (no retry); the next run creates the function."""
    fe = fault_engine
    try:
        finished(fe.run(PROGRAM, case="role"))
        fe.proxy.error(400, {"service": "lambda", "action": "CreateFunction"},
                       code="InvalidParameterValueException", message=ROLE_NOT_READY)
        failed = fe.run(PROGRAM)
        statuses = {o["address"]: o["status"] for o in failed["outcomes"].values()}
        assert statuses["fn"] == "failed", failed["outcomes"]
        assert _creates(fe) == [400]
        finished(fe.run(PROGRAM))
        assert _creates(fe) == [400, 201]
    finally:
        fe.proxy.clear()
        finished(fe.run(PROGRAM, case="empty"))
