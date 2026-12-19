"""The per-type matrix (Floci and real AWS): every type with a samples file
(conformance/aws/samples/AWS/<Service>/<Type>.yaml, format in matrix.py) runs

- the contract kit, extension and plain (msgpack) modes, for each check one of
  the type's roles selects (the other roles keep the default samples:
  AwsDriver);
- the engine through a generated program (fixtures/aws/matrix.py): create →
  empty plan → update → empty plan → back to the sample → empty plan → replace
  → empty plan → each drift reverted → rebuild after losing the store →
  destroy, the object read as absent afterwards.

``BULDOZ_MATRIX`` picks how much (matrix.py § Selection): types not selected
for the whole matrix get a smoke run (create → empty plan → destroy).
Everything a test creates is removed in ``finally``: the engine destroys,
then the provider deletes what is left.

The engine part runs with a registry bundle of the natively served types only
(the same entries): a rebuild then lists ~20 types instead of ~1,700 (60 s on
Floci). The full bundle keeps its rebuild tests (test_rebuild_credentials.py,
test_owned_types.py).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import time
import types
import uuid
from collections.abc import Callable
from functools import cache
from pathlib import Path
from typing import Any

import pytest

import adapter
from buldoz_provider import contract_kit
from buldoz_provider.contract_kit import Kit, PlainKit, Sample
from buldoz_provider.extension import ERROR_CLASSES
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf

from . import matrix
from .conftest import (
    ACCOUNT,
    BUNDLE,
    NAME_PREFIX,
    REAL_AWS,
    REGION,
    ROLE_BOUNDARY,
    ROLE_PATH,
    TARGET,
    AwsDriver,
    AwsEngine,
    aws_env,
    botocore_client,
    finished,
    tfplugin_group,
)
from .matrix import NeedRef, Samples, overlay, resolve

SAMPLES = matrix.load_all()

# Natively served types (a mapping or a hand-written driver) without a samples
# file, each with its reason. Cloud Control types need none (samples are opt-in).
UNTESTED: dict[str, str] = {}

FULL = matrix.full_types(set(SAMPLES), REAL_AWS)
SUBJECT = "subject"  # the address of the type under test in its program
PATIENCE = 120.0 if TARGET == "aws" else 0.0  # how long real AWS may take to show a write


def _kit_checks(samples: Samples, table: dict[str, str]) -> list[str]:
    roles = set(samples.roles)
    out = []
    for check, wanted in table.items():
        if not roles & set(wanted.split("|")):
            continue
        if check == "sensitive_marks" and not samples.doc.get("generated"):
            continue  # needs a generated attribute; a write-only one plays the plain check
        out.append(check)
    return out


def _marks(samples: Samples) -> list[pytest.MarkDecorator]:
    """Real AWS: a test creating quota-bound objects runs on that quota's worker (conftest.py)."""
    return [pytest.mark.quota(matrix.QUOTA[t]) for t in sorted(matrix.quota_types(samples, SAMPLES))]


def _params(table: dict[str, str]) -> list[Any]:
    return [pytest.param(s, c, id=f"{s.short}-{c}", marks=_marks(s))
            for s in SAMPLES.values() if s.type in FULL for c in _kit_checks(s, table)]


def _skip(samples: Samples, check: str | None = None) -> None:
    reason = samples.target_skip(TARGET)
    if reason:
        pytest.skip(f"{samples.short} on {TARGET}: {reason}")
    reason = check and samples.skipped(check)
    if reason:
        pytest.skip(f"{samples.short} {check}: {reason}")


def scope(name: str) -> dict[str, Any]:
    """Placeholder values every sample may use (matrix.py)."""
    return {"name": name, "account": ACCOUNT, "region": REGION, "partition": "aws",
            "role_path": ROLE_PATH, "boundary": ROLE_BOUNDARY or None}


def tag_property(type_name: str) -> str:
    from buldoz_core.registry import Bundle

    prop = (Bundle.open(BUNDLE).entry(type_name).get("ownership") or {}).get("tag_property")
    return prop[0] if prop else "Tags"


def write_only(type_name: str) -> set[str]:
    from buldoz_core.registry import Bundle

    return {p[0] for p in Bundle.open(BUNDLE).entry(type_name).get("write_only") or []}


# =========================================================================== offline


@pytest.mark.offline
def test_samples_files_are_valid():
    """Schema, path ↔ type, known check names, needs resolvable without cycles
    (load_all raises otherwise); and every placeholder resolves."""
    assert SAMPLES
    for samples in SAMPLES.values():
        program_spec(samples, f"{NAME_PREFIX}check")


@pytest.mark.offline
def test_every_native_type_has_samples():
    """A type served natively (mapping or hand-written driver) is tested by the
    matrix, or says in UNTESTED why not."""
    from buldoz_aws.types import DRIVERS

    missing = sorted(set(DRIVERS) - set(SAMPLES) - set(UNTESTED))
    assert not missing, f"native types without conformance/aws/samples (or an UNTESTED reason): {missing}"
    stale = sorted(set(UNTESTED) & set(SAMPLES))
    assert not stale, f"in UNTESTED but with samples: {stale}"


@pytest.mark.offline
def test_selection_maps_changed_files_to_types(monkeypatch):
    every = set(SAMPLES)
    assert matrix.touched_types({"conformance/aws/samples/AWS/SQS/Queue.yaml"}, every) == {"aws:AWS::SQS::Queue"}
    assert matrix.touched_types({"packages/buldoz-aws/src/buldoz_aws/mappings/AWS/KMS/Key.yaml",
                                 "registry/aws/curated/AWS/SNS/Topic.yaml",
                                 "registry/upstream/cloudformation/aws-logs-loggroup.json"}, every) == {
        "aws:AWS::KMS::Key", "aws:AWS::SNS::Topic", "aws:AWS::Logs::LogGroup"}
    assert matrix.touched_types({"packages/buldoz-aws/src/buldoz_aws/native/driver.py"}, every) == every
    assert matrix.touched_types({"README.md", "test-infra/main.py"}, every) == set()
    from buldoz_aws.types import HAND_WRITTEN

    if HAND_WRITTEN:  # a hand-written driver's module selects its types
        import inspect

        type_name, driver = sorted(HAND_WRITTEN.items())[0]
        module = Path(inspect.getsourcefile(type(driver))).resolve().relative_to(matrix.ROOT).as_posix()
        assert type_name in matrix.touched_types({module}, every)
    for value, want in (("full", every), ("smoke", set())):
        monkeypatch.setenv(matrix.MODE_ENV, value)
        assert matrix.full_types(every, False) == want
    monkeypatch.setenv(matrix.MODE_ENV, "changed")
    monkeypatch.setenv(matrix.BASE_ENV, "no-such-ref-" + uuid.uuid4().hex)
    assert matrix.full_types(every, False) == every  # git cannot say: everything
    monkeypatch.delenv(matrix.MODE_ENV)
    assert matrix.mode(True) == "full" and matrix.mode(False) == "changed"


@pytest.mark.offline
def test_placeholders():
    s = {"name": "n1", "boundary": None, "role": NeedRef("fn-role"), "props": {"Target": {"Arn": "a"}}}
    assert resolve({"A": "{name}-x", "B": "{boundary}", "C": ["{boundary}", "{props.Target.Arn}"], "D": "{}"},
                   s) == {"A": "n1-x", "C": ["a"], "D": "{}"}
    assert resolve("{role.Arn}", s) == matrix.Ref("fn-role", "Arn")
    with pytest.raises(matrix.SamplesError):
        resolve("x-{role.Arn}", s)
    with pytest.raises(matrix.SamplesError):
        resolve("{nope}", s)
    assert overlay({"a": 1, "b": 2}, {"b": None, "c": 3}) == {"a": 1, "c": 3}


@pytest.mark.offline
def test_the_mapping_function_role_reads_its_queue():
    """Run of 12-18 (b): every Lambda.EventSourceMapping create failed on real AWS with
    "The function execution role does not have permissions to call ReceiveMessage on
    SQS" (retried for the pair's two minutes: CloudTrail), the sample's role having no
    policy at all. Its function now shares a role with a policy granting the SQS
    source's calls, which the mapping comes after."""
    esm = SAMPLES["aws:AWS::Lambda::EventSourceMapping"]
    base = {r["address"]: r for r in program_spec(esm, f"{NAME_PREFIX}check")["cases"]["base"]}
    assert set(base) == {"role", "access", "function", "queue", "other", SUBJECT}  # one role, made once
    assert base["function"]["properties"]["Role"] == {"$ref": ["role", "Arn"]}
    assert base["access"]["properties"]["Roles"] == [{"$ref": ["role", "RoleName"]}]
    [statement] = base["access"]["properties"]["PolicyDocument"]["Statement"]
    assert {"sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"} <= set(statement["Action"])
    assert base[SUBJECT]["depends_on"] == ["access", "function", "other", "queue", "role"]
    assert base["function"]["depends_on"] == ["role"] and base["access"]["depends_on"] == ["role"]

    made: list[tuple[str, str, dict[str, Any]]] = []  # the kit's order: the same role, attached first
    objects = Objects.__new__(Objects)
    objects.base, objects.values = f"{NAME_PREFIX}x", {}

    def make(type_name: str, props: dict[str, Any], address: str) -> dict[str, Any]:
        made.append((address, type_name, props))
        return {**props, "Arn": f"arn:{address}", "RoleName": props.get("RoleName")}

    objects._make = make
    objects.scope(esm, f"{NAME_PREFIX}x-a")
    assert [a for a, _, _ in made] == ["role", "access", "function", "queue", "other"]
    role = made[0][2]["RoleName"]
    assert made[1][2]["Roles"] == [role] and made[2][2]["Role"] == "arn:role"


@pytest.mark.offline
def test_a_share_names_needs_of_the_same_type_declared_before():
    found = dict(SAMPLES)

    def bad(needs: dict[str, Any]) -> str:
        doc = {"type": "aws:AWS::Lambda::EventSourceMapping", "sample": {}, "needs": needs}
        samples = Samples(doc["type"], Path("x.yaml"), doc)
        with pytest.raises(matrix.SamplesError) as raised:
            for key, need in needs.items():
                matrix._check_share(samples, key, need, found)
        return str(raised.value)

    function = "aws:AWS::Lambda::Function"
    assert "does not need" in bad({"role": {"sample": "aws:AWS::IAM::Role"},
                                   "function": {"sample": function, "share": {"key": "role"}}})
    assert "declared before" in bad({"function": {"sample": function, "share": {"role": "role"}},
                                     "role": {"sample": "aws:AWS::IAM::Role"}})
    assert "as its 'role'" in bad({"queue": {"sample": "aws:AWS::SQS::Queue"},
                                   "function": {"sample": function, "share": {"role": "queue"}}})


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.offline
def test_kit_tests_play_the_consistency_pairs_of_what_they_created():
    """Night of 12-18: a function, project or schedule created by a kit test right
    after its role need was refused (IAM not propagated); the engine's pairs retry
    that, the kit tests now too, within the pair's window and for its classes only."""
    clock = _Clock()
    pairs = Pairs(clock, clock.sleep)
    function, project = "aws:AWS::Lambda::Function", "aws:AWS::CodeBuild::Project"
    assert pairs.window(function, "Invalid") == 0  # no role created by this test
    pairs.created("aws:AWS::IAM::Role")
    assert pairs.window(function, "Invalid") == 120 and pairs.window(project, "Invalid") == 60
    assert pairs.window(function, "Forbidden") == 0 and pairs.window("aws:AWS::SQS::Queue", "Invalid") == 0
    answers = iter(["Invalid", "Invalid", None])
    sent: list[float] = []

    def send() -> str | None:
        sent.append(clock.now)
        return next(answers)

    assert pairs.retried(function, send, lambda a: a) is None
    assert sent == [1000.0, 1001.0, 1003.0]  # retried, backing off
    clock.now += 200  # past the window: the same error is reported at once
    sent.clear()
    assert pairs.retried(function, lambda: sent.append(clock.now) or "Invalid", lambda a: a) == "Invalid"
    assert len(sent) == 1
    assert _seconds("PT2M") == 120 and _seconds("PT30S") == 30 and _seconds("PT1H") == 3600


@pytest.mark.offline
def test_kit_updates_play_the_pairs_too(monkeypatch):
    """Night of 12-18 (b): the kit's UPDATE of a CodeBuild project, in the second
    its create was accepted, refused with "CodeBuild is not authorized to perform:
    sts:AssumeRole on service role" (UpdateProject sent only the timeouts and the
    description: CodeBuild checks the role on every update). The engine's pairs
    retry any op; the kit's update now too, with its arguments unchanged."""
    invalid = pb.OperationResult(error=pb.Error(**{"class": pb.Error.INVALID, "message": "sts:AssumeRole"}))
    done = pb.OperationResult(done=pb.OperationResult.Done(pid="p"))
    answers = iter([invalid, done, invalid])
    calls: list[tuple[int, dict[str, Any]]] = []

    def apply(self: Kit, op: int, type_name: str, **kwargs: Any) -> Any:
        calls.append((op, kwargs))
        return next(answers)

    monkeypatch.setattr(Kit, "apply", apply)
    clock = _Clock()
    kit = RecordingKit.__new__(RecordingKit)  # no provider: Kit.apply is the stand-in above
    kit._objects, kit._op = types.SimpleNamespace(pairs=Pairs(clock, clock.sleep)), None
    kit._objects.pairs.created("aws:AWS::IAM::Role")
    project = "aws:AWS::CodeBuild::Project"
    assert kit.apply(pb.ApplyRequest.UPDATE, project, desired={"TimeoutInMinutes": 45}) is done
    assert calls == [(pb.ApplyRequest.UPDATE, {"desired": {"TimeoutInMinutes": 45}})] * 2
    with kit.as_is():  # the checks of injected classes: every answer as it comes
        assert kit.apply(pb.ApplyRequest.UPDATE, project) is invalid
    assert len(calls) == 3


@pytest.mark.offline
def test_plain_kit_updates_play_the_pairs_too(monkeypatch):
    """Real AWS 12-19: the plain kit's UPDATE of a CodeBuild project, right after
    its create, refused with "CodeBuild is not authorized to perform:
    sts:AssumeRole on service role" (IAM not propagated); RecordingPlainKit
    retried creates only. Updates play the pairs too; a destroy does not."""
    invalid = types.SimpleNamespace(new_state=None, diagnostics=[
        tf.Diagnostic(severity=tf.Diagnostic.ERROR, summary="Invalid: InvalidInputException")])
    done = types.SimpleNamespace(new_state=None, diagnostics=[])
    answers = iter([invalid, done, invalid])
    calls: list[tuple[str, dict | None]] = []

    def apply(self: PlainKit, tf_type: str, prior: dict | None, plan: Any, config: dict | None) -> Any:
        calls.append((tf_type, config))
        return next(answers)

    monkeypatch.setattr(PlainKit, "apply", apply)
    clock = _Clock()
    kit = RecordingPlainKit.__new__(RecordingPlainKit)  # no provider: PlainKit.apply is the stand-in above
    kit._objects = types.SimpleNamespace(pairs=Pairs(clock, clock.sleep), plain=[])
    kit._types = {"aws_codebuild_project": "aws:AWS::CodeBuild::Project"}
    kit.value = lambda value, *_: value
    kit._objects.pairs.created("aws:AWS::IAM::Role")
    prior, config = {"name": "p"}, {"name": "p", "timeout_in_minutes": 45}
    assert kit.apply("aws_codebuild_project", prior, None, config) is done
    assert calls == [("aws_codebuild_project", config)] * 2
    assert kit._objects.plain == []  # an update records no new object
    assert kit.apply("aws_codebuild_project", prior, None, None) is invalid  # a destroy: sent once
    assert len(calls) == 3


# =========================================================================== consistency pairs


def _seconds(duration: str) -> float:
    """``PT2M``, ``PT30S``, ``PT1H``: the registry's windows."""
    match = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", duration or "")
    if not match:
        raise ValueError(f"not a PT duration: {duration!r}")
    hours, minutes, seconds = (float(g or 0) for g in match.groups())
    return hours * 3600 + minutes * 60 + seconds


@cache
def consistency_pairs(type_name: str) -> tuple[dict[str, Any], ...]:
    """The type's registry consistency pairs (11, EN-32): ``{after, retry, for}``."""
    from buldoz_core.registry import Bundle

    properties = Bundle.open(BUNDLE).entry(type_name).get("properties") or {}
    return tuple(meta["consistency"] for meta in properties.values() if (meta or {}).get("consistency"))


_CLASS_NAMES = {value: name for name, value in ERROR_CLASSES.items()}


def result_class(result: Any) -> str | None:
    """The error class (registry spelling) of an extension ``OperationResult``, None when it is no error."""
    if result.WhichOneof("result") != "error":
        return None
    return _CLASS_NAMES.get(getattr(result.error, "class"), "Fatal")


def diagnostics_class(applied: Any) -> str | None:
    """The error class of a plain ``ApplyResourceChange`` (its first error's summary: ``Invalid: <code>``)."""
    errors = [d for d in applied.diagnostics if d.severity == tf.Diagnostic.ERROR]
    return errors[0].summary.split(":", 1)[0] if errors else None


class Pairs:
    """The engine's consistency pairs (EN-32) for the objects a kit test creates.

    The engine retries an action failing with a pair's class (any op: its
    ``_consistency_retry`` looks at the action's refs only) while the object the
    pair names (``after``) was created in the same run, within the pair's window:
    on real AWS a function, project or schedule created right after its role is
    refused ("The role defined for the function cannot be assumed by Lambda",
    "CodeBuild is not authorized to perform: sts:AssumeRole on service role",
    "The execution role you provide must allow AWS EventBridge Scheduler to assume
    the role": IAM has not propagated the role yet; night of 12-18). So may an
    update be, right after such a create: CodeBuild checks the project's role on
    every ``UpdateProject``, even one sending only timeouts, and an endpoint may
    still not see the role another one just took (night of 12-18 (b): the create
    accepted 8 s after the role, after three refusals; the update refused in the
    same second). A kit test has no engine: it creates the needs itself, so it
    plays the pairs itself, the same way (the type's pairs, any ``after`` object
    this test created), for every op.

    A ``Transient`` answer is not sent again here: the SDK's kit does it under
    each send, as the engine does (buldoz_provider.contract_kit § Transient; a
    create by ``AwsDriver.registry_entry``)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.clock, self.sleep = clock, sleep
        self.made: list[tuple[str, float]] = []  # (type, when) of every object this test created

    def created(self, type_name: str) -> None:
        self.made.append((type_name, self.clock()))

    def window(self, type_name: str, error_class: str | None) -> float:
        """Seconds a create of ``type_name`` failing with ``error_class`` may still be retried."""
        left, now = 0.0, self.clock()
        if not type_name or not error_class:
            return left
        for pair in consistency_pairs(type_name):
            if error_class in pair.get("retry", []):
                for made, when in self.made:
                    if made == pair.get("after"):
                        left = max(left, when + _seconds(pair.get("for", "PT1M")) - now)
        return left

    def retried(self, type_name: str, send: Callable[[], Any], error_class: Callable[[Any], str | None]) -> Any:
        """``send()`` again while its answer fails within a pair's window (backing off, 1 s to 8 s)."""
        delay = 1.0
        while True:
            answer = send()
            left = self.window(type_name, error_class(answer))
            if left <= 0:
                return answer
            self.sleep(min(delay, left))
            delay = min(delay * 2, 8.0)


# =========================================================================== contract kit


class Objects:
    """What a kit test creates through the provider: the samples' needs (shared
    per test, or one per kit object with ``per_sample``) and the kit's own
    objects; all deleted at ``close``, newest first."""

    def __init__(self, channel: Any, samples: Samples) -> None:
        self.kit = Kit(channel, AwsDriver())
        self.samples = samples
        self.base = f"{NAME_PREFIX}{uuid.uuid4().hex[:6]}"
        self.values: dict[str, dict[str, Any]] = {}
        self.created: list[tuple[str, Any]] = []  # (type, identifier JsonValue | plain state)
        self.plain: list[tuple[Any, str, dict[str, Any]]] = []
        self.pairs = Pairs()

    def track(self, type_name: str, identifier: Any) -> None:
        self.created.append((type_name, identifier))
        self.pairs.created(type_name)

    def _make(self, type_name: str, props: dict[str, Any], address: str) -> dict[str, Any]:
        token = uuid.uuid4().hex  # one per object: a retry sends it again, as the engine does
        result = self.pairs.retried(type_name, lambda: self.kit.apply(
            pb.ApplyRequest.CREATE, type_name, desired=props, tags=self.kit.markers("matrix-needs", address),
            token=token), result_class)
        if result.WhichOneof("result") == "error":
            raise AssertionError(f"need {address} ({type_name}): {result.error}")
        done = self.kit.settle(type_name, result)
        self.track(type_name, done.identifier)
        return json.loads(done.properties.value.json or b"{}")

    def scope(self, samples: Samples, name: str, prefix: str = "",
              shared: dict[str, Any] | None = None) -> dict[str, Any]:
        """Placeholders of ``samples`` named ``name``, its needs created first
        (``shared``: those its needer gives it, matrix.py ``share``)."""
        out = scope(name)
        for key, need in samples.needs.items():
            if key in (shared or {}):
                out[key] = shared[key]
                continue
            address = f"{prefix}{key}"
            cache_key = f"{address}@{name}" if need.get("per_sample") else address
            if cache_key not in self.values:
                sub = SAMPLES[need["sample"]]
                sub_name = f"{name}-{key}" if need.get("per_sample") else f"{self.base}-{address}"
                given = {k: out[v] for k, v in (need.get("share") or {}).items()}
                props = resolve(overlay(sub.doc["sample"], need.get("with")),
                                self.scope(sub, sub_name, f"{address}-", given))
                self.values[cache_key] = self._make(sub.type, props, address)
            out[key] = self.values[cache_key]
        return out

    def sample(self, role: str) -> Sample:
        """The kit's sample for ``role``. The kit merges ``update``/``replace`` over the
        object it created last, top-level: their values are filled in (deep-merged,
        that object's name) each time ``desired`` gives a new object."""
        s = self.samples
        base = overlay(s.doc["sample"], s.roles.get(role))
        # never read back (write-only), or left out by the role: not in the kit's update/replace
        hidden = write_only(s.type) | {k for k, v in (s.roles.get(role) or {}).items() if v is None}
        update: dict[str, Any] = {}
        replace: dict[str, Any] = {}

        def fill(name: str) -> dict[str, Any]:
            values = self.scope(s, name)
            for target, layer, skip in ((update, s.doc.get("update") or {}, hidden), (replace, s.doc.get("replace") or {}, hidden)):
                merged = resolve(overlay(base, layer), values)
                target.clear()
                target.update({k: merged[k] for k in layer if k in merged and k not in skip})
            return resolve(base, values)

        fill(f"{self.base}-x")  # checks that plan without creating
        return Sample(s.type, lambda suffix: fill(f"{self.base}-{suffix}"), update=update, replace=replace,
                      write_only=s.doc.get("write_only") if role == "secret" else None,
                      generated=s.doc.get("generated") if role == "secret" else None)

    def close(self) -> None:
        for kit, tf_type, state in reversed(self.plain):
            try:
                kit.delete(tf_type, state)
            except Exception:  # noqa: BLE001 - already gone (the check deleted it), or best effort
                pass
        for type_name, identifier in reversed(self.created):
            try:
                self.kit.settle(type_name, self.kit.apply(pb.ApplyRequest.DELETE, type_name, identifier=identifier))
            except Exception:  # noqa: BLE001
                pass


class MatrixDriver(AwsDriver):
    """The default samples (AwsDriver), with the type under test in each role it
    plays. ``identify_plan`` needs ``tagged`` to be unknown until create: a type
    playing ``derived`` leaves ``tagged`` to the default queue there."""

    def __init__(self, objects: Objects, check: str) -> None:
        super().__init__()
        self.objects = objects
        self.check = check

    def samples(self) -> dict[str, Sample]:
        out = super().samples()
        roles = self.objects.samples.roles
        for role in roles:
            if self.check == "identify_plan" and role == "tagged" and "derived" in roles:
                continue
            out[role] = self.objects.sample(role)
        return out

    def tags_config(self, type_name: str, tags: dict[str, str]) -> dict:
        return {tag_property(type_name): [{"Key": k, "Value": v} for k, v in sorted(tags.items())]}


class RecordingKit(Kit):
    """``Kit`` remembering every object a check creates, for the cleanup."""

    def __init__(self, channel: Any, driver: MatrixDriver) -> None:
        super().__init__(channel, driver)
        self._objects = driver.objects
        self._op: int | None = None

    def apply(self, op: int, type_name: str, **kwargs: Any):  # type: ignore[override]
        """Every op plays the pairs (``Pairs``), with the same client token, as the engine
        does; not within ``as_is()`` (the checks of injected classes see every answer as
        it comes)."""
        self._op = op
        if not self.retrying:
            return super().apply(op, type_name, **kwargs)
        return self._objects.pairs.retried(type_name, lambda: super(RecordingKit, self).apply(op, type_name, **kwargs),
                                           result_class)

    def settle(self, type_name: str, result: Any, max_polls: int = 50):  # type: ignore[override]
        op, self._op = self._op, None
        done = super().settle(type_name, result, max_polls)
        if op == pb.ApplyRequest.CREATE:
            self._objects.track(type_name, done.identifier)
        return done


class RecordingPlainKit(PlainKit):
    def __init__(self, channel: Any, driver: MatrixDriver) -> None:
        super().__init__(channel, driver, encoding="msgpack")
        self._objects = driver.objects
        self._types = {driver.tf_type(t): t for t in SAMPLES}

    def apply(self, tf_type: str, prior: dict | None, plan: Any, config: dict | None) -> Any:
        if config is None:  # a destroy: no pair applies
            return super().apply(tf_type, prior, plan, config)
        # creates and updates play the pairs alike (RecordingKit.apply, night of
        # 12-18 (b)): CodeBuild checks the project's role on every UpdateProject,
        # and the plain kit's update, right after the create, met the same
        # "not authorized to perform: sts:AssumeRole on service role" (12-19)
        type_name = self._types.get(tf_type, "")
        applied = self._objects.pairs.retried(
            type_name, lambda: super(RecordingPlainKit, self).apply(tf_type, prior, plan, config), diagnostics_class)
        state = self.value(applied.new_state, "resource", tf_type)
        if prior is None and isinstance(state, dict):
            self._objects.plain.append((self, tf_type, state))
            self._objects.pairs.created(type_name)
        return applied


def _check(name: str) -> Any:
    return getattr(contract_kit, f"check_{name}" if not name.startswith("plain_") else f"plain_check_{name[6:]}")


@pytest.mark.parametrize(("samples", "check"), _params(matrix.KIT_CHECKS))
def test_kit(samples, check, provider):
    _skip(samples, check)
    objects = Objects(provider.channel, samples)
    try:
        _check(check)(RecordingKit(provider.channel, MatrixDriver(objects, check)))
    finally:
        objects.close()


@tfplugin_group("msgpack")
@pytest.mark.parametrize(("samples", "check"), _params(matrix.PLAIN_CHECKS))
def test_kit_plain(samples, check, plain_provider):
    _skip(samples, check)
    channel = plain_provider("msgpack").channel
    objects = Objects(channel, samples)
    try:
        _check(check)(RecordingPlainKit(channel, MatrixDriver(objects, check)))
    finally:
        objects.close()


# =========================================================================== engine


def _binding(type_name: str) -> dict[str, str]:
    from buldoz_core.naming import binding

    service, cls = binding(type_name)
    return {"service": service or "", "class": cls}


def program_spec(samples: Samples, base: str) -> dict[str, Any]:
    """matrix.json: the resources of each case (fixtures/aws/matrix.py), each
    depending on its needs, referenced or not (matrix.py)."""
    needs = []
    for address, type_name, need in matrix.need_order(samples):
        sub = SAMPLES[type_name]
        addresses = matrix.need_addresses(sub, address, need)
        refs = {k: NeedRef(a) for k, a in addresses.items()}
        props = resolve(overlay(sub.doc["sample"], need.get("with")), {**scope(f"{base}-{address}"), **refs})
        needs.append({"address": address, "type": type_name, **_binding(type_name), "properties": props,
                      "depends_on": sorted(set(addresses.values()))})
    refs = {k: NeedRef(k) for k in samples.needs}

    def subject(*layers: dict[str, Any] | None) -> list[dict[str, Any]]:
        props = resolve(overlay(samples.doc["sample"], *layers), {**scope(base), **refs})
        return [*needs, {"address": SUBJECT, "type": samples.type, **_binding(samples.type), "properties": props,
                         "depends_on": sorted(samples.needs)}]

    cases = {"base": subject(), "empty": []}
    if samples.doc.get("update"):
        cases["update"] = subject(samples.doc["update"])
    if samples.doc.get("replace"):
        cases["replace"] = subject(samples.doc["replace"])
    return {"cases": matrix.to_ir(cases)}


@pytest.fixture(scope="session")
def native_bundle(tmp_path_factory) -> Path:
    """The AWS bundle cut to the natively served types and the sampled ones
    (same entries): what the matrix's programs and rebuilds use."""
    from buldoz_aws.types import DRIVERS
    from buldoz_core.registry import write_bundle

    keep = set(DRIVERS) | set(SAMPLES)
    index = json.loads((BUNDLE / "index.json").read_text("utf-8"))
    entries = [json.loads((BUNDLE / "types" / f"{h.split(':', 1)[1]}.json").read_text("utf-8"))
               for t, h in sorted(index.items()) if t in keep]
    provenance = json.loads((BUNDLE / "provenance.json").read_text("utf-8"))
    provenance["entries"] = {t: v for t, v in provenance.get("entries", {}).items() if t in keep}
    out = tmp_path_factory.mktemp("native") / "bundle"
    write_bundle(out, ns="aws", version="matrix-native", entries=entries,
                 vectors=json.loads((BUNDLE / "normalizers" / "vectors.json").read_text("utf-8")),
                 provenance=provenance)
    return out


class MatrixEngine(AwsEngine):
    """``AwsEngine`` on the native bundle, running matrix.py at a chosen case."""

    def __init__(self, tmp: Path, run_id: str, bundle: Path, spec: dict[str, Any]) -> None:
        super().__init__(tmp, run_id, stack="matrix")
        self.bundle = bundle
        self.providers["aws"]["env"] = {**aws_env(), "BULDOZ_AWS_REGISTRY": str(bundle)}
        (self.program_dir / "matrix.json").write_text(json.dumps(spec), "utf-8")
        self.case = "base"
        # pid -> (type, identifier) of every object a run left in the state: the fallback
        self.seen: dict[str, tuple[str, dict[str, Any]]] = {}
        self.types = {r["address"]: r["type"] for case in spec["cases"].values() for r in case}
        self._launched: Any = None

    def run(self, program: str = "matrix.py", *, plan_only: bool = False, strict: bool = False,  # type: ignore[override]
            refresh: str = "auto", settings: dict[str, Any] | None = None, **config: Any) -> dict[str, Any]:
        config.setdefault("case", self.case)
        result = adapter.run(
            str(self.program_dir / program), stack=self.stack, store_path=self.store_path, providers=self.providers,
            registries={"aws": str(self.bundle)}, project="m2", config=self.config(**config),
            plan_only=plan_only, strict=strict, refresh=refresh, settings=settings)
        self.remember()
        return result

    def rebuild(self, program: str | None = "matrix.py", **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
        return adapter.rebuild(
            str(self.program_dir / program) if program else None, stack=self.stack, store_path=self.store_path,
            providers=self.providers, registries={"aws": str(self.bundle)}, project="m2",
            config=self.config(case=self.case), **kwargs)

    def remember(self) -> None:
        if os.path.exists(self.store_path):
            for address, row in self.state().items():
                if row.get("pid") and row.get("identifier") and address in self.types:
                    self.seen.setdefault(row["pid"], (self.types[address], row["identifier"]))

    # -- the provider itself, for what the engine does not do ------------------------------

    @property
    def kit(self) -> Kit:
        if self._launched is None:
            from buldoz_provider.goplugin import launch

            socket_dir = tempfile.mkdtemp(prefix="tap-", dir="/tmp")
            os.chmod(socket_dir, 0o700)
            client = launch([sys.executable, "-m", "buldoz_aws.provider"], env=self.providers["aws"]["env"],
                            auto_mtls=True, socket_dir=socket_dir)
            self._launched = (client, socket_dir)
        return Kit(self._launched[0].channel, AwsDriver())

    def absent(self, type_name: str, identifier: dict[str, Any]) -> bool:
        ident = pb.JsonValue(json=json.dumps(identifier).encode())
        [response] = [r for r in self.kit.observe(pb.ObserveRequest(
            request_id=1, type=type_name, by_ids=pb.ByIds(identifiers=[ident])))[1]
            if r.WhichOneof("result") in ("observation", "absent")] or [None]
        return response is not None and response.WhichOneof("result") == "absent"

    def delete_left(self) -> list[str]:
        """Provider-level deletes of every object the engine left (newest first)."""
        left = []
        for type_name, identifier in reversed(list(self.seen.values())):
            if self.absent(type_name, identifier):
                continue
            left.append(f"{type_name} {identifier}")
            kit = self.kit
            try:
                kit.settle(type_name, kit.apply(pb.ApplyRequest.DELETE, type_name,
                                                identifier=pb.JsonValue(json=json.dumps(identifier).encode())))
            except Exception:  # noqa: BLE001 - best effort; reported by the caller
                pass
        return left

    def close(self) -> None:
        if self._launched is not None:
            client, socket_dir = self._launched
            client.shutdown()
            shutil.rmtree(socket_dir, ignore_errors=True)


def kinds(result: dict[str, Any]) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def incomplete(result: dict[str, Any]) -> bool:
    """A ``--strict`` run refused because a read of the observation failed (engine
    09 § refresh: a ``Partial`` concludes nothing, and ``--strict`` cannot assert
    drift without it). The engine sends no observe request again (an apply's
    Transient is retried, an observe page's is not) and the provider leaves
    retries to the engine, so one failed read refuses the run: real AWS, night of
    12-18 (b), the Lambda.EventSourceMapping drift run, refused in ~2 s after its
    reads CloudTrail logs (Lambda, IAM, Tagging) all succeeded: the failed one was
    an SQS read or a connection that never reached AWS. Asked again, as ``until``
    asks a plan again; the message is shown when it stays refused."""
    return result["status"] == "refused" and "incomplete observation" in (result.get("message") or "")


def unseen(result: dict[str, Any]) -> bool:
    """A run that finished without any action after a plan had already seen the
    drift: the read answered the value from before the out-of-band write, as SQS's
    replicas do for attributes (real AWS, 12-19, SQS.Queue drift 0: the plan saw
    VisibilityTimeout changed, the ``--strict`` run seconds later read it unchanged
    and finished). It changed nothing, so it is asked again like a plan."""
    return result["status"] == "finished" and not result["actions"]


def until(ask: Any, good: Any, timeout: float = PATIENCE) -> Any:
    """``ask()`` until ``good(answer)``: real AWS shows writes late (SQS attributes
    up to 60 s, KMS "seconds to minutes"); Floci at once (asked once)."""
    deadline = time.monotonic() + timeout
    while True:
        answer = ask()
        if good(answer) or time.monotonic() > deadline:
            return answer
        time.sleep(3)


def call(spec: dict[str, Any], values: dict[str, Any]) -> Any:
    from botocore import xform_name

    client = botocore_client(spec["service"], spec.get("region") or REGION)
    return getattr(client, xform_name(spec["op"]))(**resolve(spec.get("params") or {}, values))


def _not_found(err: Exception) -> str | None:
    """The code of an AWS not-found answer (``NoSuch…``, ``…NotFound…``, HTTP 404), else None."""
    response = getattr(err, "response", None) or {}
    code = (response.get("Error") or {}).get("Code") or ""
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return code or "404" if code.startswith("NoSuch") or "NotFound" in code or status == 404 else None


def verified(checks: list[dict[str, Any]], values: dict[str, Any]) -> list[str]:
    """The ``verify`` expectations that do not hold (empty: all hold). A call
    answering not-found is one that does not hold yet, not an error: real S3
    answers NoSuchLifecycleConfiguration for a while after the rules are put
    (run of 12-19), and ``until`` asks again; only the answer at the end of its
    window counts."""
    from botocore.exceptions import ClientError

    from buldoz_aws.native.expr import search  # the mappings' JMESPath: json_decode, tag_map…

    wrong = []
    values = dict(values)
    for item in checks:
        try:
            out = call(item["call"], values)
        except ClientError as err:
            if not _not_found(err):
                raise
            wrong.append(f"{item['call']['op']}: {_not_found(err)}")
            if "as" in item:
                break  # the checks after it read its answer
            continue
        if "as" in item:
            values[item["as"]] = out
        for expression, want in resolve(item["expect"], values).items():
            got = search(expression, out)
            if got != want:
                wrong.append(f"{item['call']['op']}: {expression} = {got!r}, want {want!r}")
    return wrong


@pytest.mark.parametrize("samples", [pytest.param(s, id=s.short, marks=_marks(s)) for s in SAMPLES.values()])
def test_engine(samples, tmp_path, native_bundle):
    _skip(samples)
    full = samples.type in FULL
    run_id = NAME_PREFIX + uuid.uuid4().hex[:8]
    spec = program_spec(samples, run_id)
    engine = MatrixEngine(tmp_path, run_id, native_bundle, spec)
    addresses = {r["address"] for r in spec["cases"]["base"]}
    run = engine.run
    checks = samples.doc.get("verify") or {}

    def noop(refresh: str = "auto") -> None:
        left = until(lambda: run(plan_only=True, refresh=refresh), lambda r: r["actions"] == [])
        assert left["actions"] == [], f"{engine.case}: not an empty plan: {left['actions']}"
        assert run(refresh=refresh)["actions"] == []

    def values() -> dict[str, Any]:
        state = engine.state()
        out = {**scope(run_id), "stack": engine.stack, **{a: state[a]["observed"] for a in state if a != SUBJECT}}
        return {**out, "id": state[SUBJECT]["identifier"], "props": state[SUBJECT]["observed"]}

    def check(when: str, extra: dict[str, Any] | None = None) -> None:
        if when in checks and stage("verify"):
            wrong = until(lambda: verified(checks[when], {**values(), **(extra or {})}), lambda w: not w)
            assert not wrong, f"verify {when}: {wrong}"

    def stage(name: str) -> bool:
        if not full:
            return False
        reason = samples.skipped(name)
        if reason:
            print(f"{samples.short}: stage {name} skipped: {reason}")
        return not reason

    def drifted(i: int, drift: dict[str, Any]) -> None:
        """One drift entry: the out-of-band calls, then the plan, the strict run, the revert."""
        before = values()
        for spec_call in drift["calls"]:
            call(spec_call, before)
        want = drift.get("expect", "revert")
        want = want if isinstance(want, dict) else {SUBJECT: want}
        want = {SUBJECT if a == "subject" else a: k for a, k in want.items()}
        refresh = drift.get("refresh", "auto")
        seen = until(lambda: run(plan_only=True, refresh=refresh), lambda r: kinds(r) == want)
        assert kinds(seen) == want, f"drift {i}: {seen['actions']}"
        strict = until(lambda: run(strict=True, refresh=refresh), lambda r: not incomplete(r) and not unseen(r))
        assert strict["status"] == "strict", f"drift {i}: {strict['status']}: {strict.get('message')}"
        reverted = finished(until(lambda: run(refresh=refresh), lambda r: not unseen(r)))
        assert kinds(reverted) == want, f"drift {i}: {reverted['actions']}"
        if drift.get("verify"):
            wrong = until(lambda: verified(drift["verify"], {**values(), "before": before}), lambda w: not w)
            assert not wrong, f"drift {i}: {wrong}"
        noop(refresh=refresh)

    try:
        created = finished(run())
        assert kinds(created) == dict.fromkeys(addresses, "create"), created["actions"]
        noop()
        check("create")

        if "update" in spec["cases"] and stage("update"):
            engine.case = "update"
            updated = finished(run())
            assert kinds(updated) == {SUBJECT: "update"}, updated["actions"]
            noop()
            check("update")
            if stage("back"):  # the update's properties removed again: defaults, unset calls
                engine.case = "base"
                back = finished(run())
                assert kinds(back) in ({SUBJECT: "update"}, {SUBJECT: "record"}), back["actions"]
                noop()
                check("back")

        if "replace" in spec["cases"] and stage("replace"):
            engine.case = "replace"
            replaced = finished(run())
            assert set(kinds(replaced)) == {SUBJECT} and kinds(replaced)[SUBJECT].startswith("replace"), \
                replaced["actions"]
            noop()
            check("replace")

        for i, drift in enumerate(samples.doc.get("drift") or [] if stage("drift") else []):
            drifted(i, drift)

        if stage("rebuild"):
            before = {a: row["pid"] for a, row in engine.state().items()}
            store_id = adapter.store_meta(engine.store_path)["store_id"]
            os.remove(engine.store_path)
            # by owner: this store's id (real AWS: the nightly's, shared) and this run's stack
            report = engine.rebuild(store_id=store_id)
            assert report["status"] == "rebuilt", report
            assert {row["address"] for row in report["rows"]} == set(before), report
            assert not report["conflicts"] and not report["vanished"], report
            assert {a: row["pid"] for a, row in engine.state().items()} == before
            finished(run(strict=True))
            noop()

        last = {a: (engine.types[a], row["identifier"]) for a, row in engine.state().items()}
        engine.case = "empty"
        destroyed = finished(run())
        assert kinds(destroyed) == dict.fromkeys(last, "delete"), destroyed["actions"]
        assert run()["actions"] == []
        assert engine.state() == {}
        left = until(lambda: [a for a, (t, i) in last.items() if not engine.absent(t, i)], lambda w: not w)
        assert not left, f"destroyed but still read: {left}"
    finally:
        try:
            engine.case = "empty"
            finished(engine.run())
        finally:
            left = engine.delete_left()
            engine.close()
        assert not left, f"the engine left these behind (deleted through the provider): {left}"



@pytest.mark.offline
def test_driver_equivalence_follows_the_registry_normalizers():
    """IAM answers a trust policy's principals in its own order (night of 12-18):
    the kit's import check takes them as the same through the driver hook, and
    only where the registry declares a normalizer."""
    def trust(*services: str) -> dict:
        return {"Version": "2012-10-17", "Statement": [
            {"Action": "sts:AssumeRole", "Effect": "Allow", "Principal": {"Service": list(services)}}]}

    ours = trust("lambda.amazonaws.com", "codebuild.amazonaws.com", "scheduler.amazonaws.com")
    iams = trust("codebuild.amazonaws.com", "scheduler.amazonaws.com", "lambda.amazonaws.com")
    same = AwsDriver.equivalent
    assert same("aws:AWS::IAM::Role", "AssumeRolePolicyDocument", iams, ours)
    assert not same("aws:AWS::IAM::Role", "AssumeRolePolicyDocument", trust("ec2.amazonaws.com"), ours)
    assert not same("aws:AWS::SQS::Queue", "QueueName", "a", "b")  # no normalizer: exact only
