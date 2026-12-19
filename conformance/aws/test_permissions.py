"""Permissions on the target (engine 18, M7.4; docs/plan/m7-aws-permissions.md):
``CheckPermissions`` through the provider process against
``iam:SimulatePrincipalPolicy``, with the documents ``RenderPermissionDocuments``
gives attached to a role (allowed, not granted, explicitly denied, the marker
guard denying a foreign stack); every hook making only the calls it declares
(``native/hooks.py`` ``CALLS``), recorded on the wire. Offline rules:
packages/buldoz-aws/tests/test_permissions.py."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from buldoz_aws.native import hooks
from buldoz_provider.extension import jv
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from buldoz_provider.permissions import PHASE_ENUMS, requirement_from_pb, requirement_pb

from .conftest import ACCOUNT, INSTANCE, NAME_PREFIX, REGION, botocore_client

STORE, STACK = "kitstore01", "permapp"
KEYS = ("buldoz:managed-by", "buldoz:stack")
TRUST = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"},
                                                 "Action": "sts:AssumeRole"}]}
Result = pb.CheckPermissionsResponse.Result


def _backend() -> pb.BackendConfig:
    return pb.BackendConfig(backend_id="aws.paris", config=jv(INSTANCE))


def _ask(stub: Any, type_name: str, operation: str, **values: Any) -> list[pb.PermissionRequirement]:
    query = pb.PermissionQuery(query_id=1, phase=pb.PHASE_APPLY, type=type_name, operation=operation,
                               ownership_tags={KEYS[0]: STORE, KEYS[1]: STACK},
                               **{k: jv(v) for k, v in values.items()})
    answer = stub.Permissions(pb.PermissionsRequest(backend=_backend(), queries=[query])).answers[0]
    assert not answer.HasField("error") and not answer.unsupported, answer
    return list(answer.requirements)


@pytest.fixture
def role():
    """A role of the test's own, its inline policies removed afterwards."""
    iam = botocore_client("iam")
    name = f"{NAME_PREFIX}-perm-{uuid.uuid4().hex[:6]}"
    arn = iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(TRUST))["Role"]["Arn"]
    yield name, arn
    for policy in iam.list_role_policies(RoleName=name)["PolicyNames"]:
        iam.delete_role_policy(RoleName=name, PolicyName=policy)
    iam.delete_role(RoleName=name)


def test_check_simulates_the_rendered_documents(provider, role):
    """The queue's create and read requirements rendered (with the guard) and
    attached: they are allowed; its delete is not granted; an attribute write an
    extra policy denies is an explicit deny; tagging the queue with another stack
    is denied by the guard. The principal is an assumed-role session: the check
    evaluates its role."""
    name, arn = role
    stub = pb_grpc.ExtensionStub(provider.channel)
    queue = f"{NAME_PREFIX}-perm-q-{uuid.uuid4().hex[:6]}"
    url = f"https://sqs.{REGION}.amazonaws.com/{ACCOUNT}/{queue}"
    granted = _ask(stub, "aws:AWS::SQS::Queue", "create", desired={"QueueName": queue})
    granted += _ask(stub, "aws:AWS::SQS::Queue", "read", identifier={"QueueUrl": url})
    rendered = stub.RenderPermissionDocuments(pb.RenderPermissionDocumentsRequest(
        backend=_backend(), requirements=granted, format="aws-iam-policy", name_prefix=name, scope_tags=True,
        guard_markers=True))
    assert not rendered.HasField("error") and not rendered.not_rendered, rendered
    iam = botocore_client("iam")
    for doc in rendered.documents:
        iam.put_role_policy(RoleName=name, PolicyName=doc.name, PolicyDocument=doc.content.decode())
    iam.put_role_policy(RoleName=name, PolicyName="deny-attributes", PolicyDocument=json.dumps({
        "Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Action": "sqs:SetQueueAttributes",
                                                "Resource": "*"}]}))

    deleted = _ask(stub, "aws:AWS::SQS::Queue", "delete", identifier={"QueueUrl": url})
    updated = [r for r in _ask(stub, "aws:AWS::SQS::Queue", "update:attributes", identifier={"QueueUrl": url},
                               desired={"QueueName": queue, "VisibilityTimeout": 60})
               if r.action == "sqs:SetQueueAttributes"]
    foreign = requirement_from_pb(next(r for r in granted if r.action == "sqs:TagQueue"))
    foreign["conditions"] = [{**c, "values": ["otherstack"]} if c.get("key") == KEYS[1] else c
                             for c in foreign["conditions"]]
    asked = granted + deleted + updated + [requirement_pb(foreign)]
    session = f"arn:aws:sts::{ACCOUNT}:assumed-role/{name}/bdzt-check"
    checked = stub.CheckPermissions(pb.CheckPermissionsRequest(
        phase=pb.PHASE_OBSERVE, backend=_backend(), principal=session, requirements=asked))
    assert not checked.HasField("error"), checked.error
    assert checked.evaluated_principal == arn
    got = {r.requirement_index: r for r in checked.results}
    assert sorted(got) == list(range(len(asked)))
    n = len(granted)
    assert [Result.Decision.Name(got[i].decision) for i in range(n)] == ["ALLOWED"] * n, \
        [(asked[i].action, got[i].reason) for i in range(n) if got[i].decision != Result.ALLOWED]
    assert (got[n].decision, got[n].denied_by) == (Result.DENIED, Result.NOT_GRANTED), got[n]
    assert updated and (got[n + 1].decision, got[n + 1].denied_by) == (Result.DENIED, Result.EXPLICIT_DENY)
    guard = got[len(asked) - 1]
    assert (guard.decision, guard.denied_by) == (Result.DENIED, Result.EXPLICIT_DENY), guard
    assert guard.matched == f"{name}-apply-1"  # the guard sits in the phase's first document


def test_check_refuses_a_principal_the_simulator_cannot_evaluate(provider):
    stub = pb_grpc.ExtensionStub(provider.channel)
    reqs = _ask(stub, "aws:AWS::SQS::Queue", "create", desired={"QueueName": f"{NAME_PREFIX}-perm-root"})
    checked = stub.CheckPermissions(pb.CheckPermissionsRequest(
        phase=PHASE_ENUMS["observe"], backend=_backend(), principal=f"arn:aws:iam::{ACCOUNT}:root",
        requirements=reqs))
    assert checked.HasField("error") and checked.error.raw.code == "NotSimulable", checked


# --------------------------------------------------------------------------- hooks


class _Recorder:
    """``ctx.client(service)``: target clients recording every operation sent."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self._clients: dict[str, Any] = {}

    def client(self, service: str) -> Any:
        if service not in self._clients:
            client = botocore_client(service)
            client.meta.events.register(
                "before-call.*.*", lambda model, **_: self.calls.append((service, model.name)))
            self._clients[service] = client
        return self._clients[service]


def _policy_at_quota() -> tuple[dict[str, Any], Callable[[], None]]:
    """A managed policy holding the five versions IAM allows."""
    iam = botocore_client("iam")
    doc = lambda n: json.dumps({"Version": "2012-10-17", "Statement": [  # noqa: E731
        {"Effect": "Allow", "Action": "sqs:GetQueueUrl", "Resource": f"arn:aws:sqs:*:*:{NAME_PREFIX}-{n}"}]})
    arn = iam.create_policy(PolicyName=f"{NAME_PREFIX}-perm-hook-{uuid.uuid4().hex[:6]}",
                            PolicyDocument=doc(0))["Policy"]["Arn"]
    for n in range(1, 5):
        iam.create_policy_version(PolicyArn=arn, PolicyDocument=doc(n), SetAsDefault=True)

    def cleanup() -> None:
        for v in iam.list_policy_versions(PolicyArn=arn)["Versions"]:
            if not v["IsDefaultVersion"]:
                iam.delete_policy_version(PolicyArn=arn, VersionId=v["VersionId"])
        iam.delete_policy(PolicyArn=arn)

    return {"id": {"PolicyArn": arn}}, cleanup


# One scenario per hook, reaching each of its branches (a new hook needs one).
SCENARIOS: dict[str, Callable[[], tuple[dict[str, Any], Callable[[], None]]]] = {
    "iam_policy_version_room": _policy_at_quota,
}


def test_every_hook_has_a_scenario():
    assert set(SCENARIOS) == set(hooks.HOOKS)


@pytest.mark.parametrize("hook", sorted(SCENARIOS))
def test_hook_makes_only_its_declared_calls(hook):
    env, cleanup = SCENARIOS[hook]()
    recorder = _Recorder()
    try:
        hooks.HOOKS[hook](None, recorder, env, {})
    finally:
        cleanup()
    declared = set(hooks.CALLS[hook])
    assert set(recorder.calls) <= declared, f"{hook} called {sorted(set(recorder.calls) - declared)}: declare it"
    assert set(recorder.calls) == declared  # the scenario reaches every declared call
