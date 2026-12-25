"""Replay harness of the mapping test vectors (docs/specs/mapping-format.md § Conformance).

A vector (``<Service>/<Type>/<name>.json``, schema ``vector.schema.json``) is one
operation of the interpreter on one mapping: its inputs, every AWS call it must
make in order (service, operation, parameters) with the answer to give, and the
expected outcome. This module runs a vector through the Python interpreter
(``MappedDriver``; ``apply_update`` and ``list_by_owner_indexed`` through
``AwsCloud``) and reports what
happened, so ``test_mapping_vectors.py`` can compare and
``scripts/record_vectors.py`` can record.

The AWS side is a real botocore client whose requests never leave the process:
two event handlers stand in for the network, as botocore's ``Stubber`` does.
``before-parameter-build`` (registered first, so it sees the parameters exactly
as the interpreter passed them, before botocore adds idempotency tokens or S3's
``EncodingType``) checks or records the call; ``before-call`` answers it from
the vector. Everything between and after is botocore's own: parameter
validation, paginators, the ``after-call`` handlers. Time is a fake clock: the
sleeps of retries, waits and settle are recorded, never slept.

An implementation in another language mirrors this file: same vectors, same
dispatch of ``operation``, its own stub client answering in the same order.
"""

from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import botocore.session
import yaml
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from botocore.exceptions import (
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ParamValidationError,
    ReadTimeoutError,
)
from botocore.validate import validate_parameters

from buldoz_aws import cloud as cloud_module
from buldoz_aws.cloud import AwsCloud, _Guarded
from buldoz_aws.native import MAPPINGS
from buldoz_aws.native import driver as driver_module
from buldoz_aws.native.driver import MappedDriver, call_deadline
from buldoz_aws.provider import BUNDLE
from buldoz_aws.types import MAPPED
from buldoz_aws.types.base import Ctx, Found
from buldoz_provider.errors import CloudError
from buldoz_provider.registry import Registry, TypeSpec

ROOT = Path(__file__).resolve().parent
SCHEMA = ROOT / "vector.schema.json"
FORMAT = 1
CLOCK_START = 1000.0  # the fake monotonic clock at the start of each vector

OPERATIONS = ("create", "plan_identifier", "read", "update", "update_step", "delete", "delete_step", "tag", "untag",
              "list", "list_by_owner", "list_by_owner_indexed", "read_many", "children", "find_by_natural_key",
              "apply_update",
              "create_generated")


# --------------------------------------------------------------------------- value model


def iso(value: dt.datetime) -> str:
    """A timestamp in the vectors' form: UTC, ``Z``, microseconds only when not zero."""
    value = value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += f".{value.microsecond:06d}".rstrip("0")
    return text + "Z"


def to_json(value: Any) -> Any:
    """Python value (as botocore and the interpreter hold it) → the vectors' JSON form:
    timestamps ``{"$timestamp": ISO}``, blobs ``{"$bytes": base64}``."""
    if isinstance(value, dt.datetime):
        return {"$timestamp": iso(value)}
    if isinstance(value, bytes | bytearray):
        return {"$bytes": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        return {str(k): to_json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_json(v) for v in value]
    return value


def from_json(value: Any) -> Any:
    """Inverse of ``to_json``: timestamps become timezone-aware UTC datetimes (as botocore parses them)."""
    if isinstance(value, dict):
        if set(value) == {"$timestamp"}:
            return dt.datetime.fromisoformat(value["$timestamp"].replace("Z", "+00:00")).astimezone(dt.UTC)
        if set(value) == {"$bytes"}:
            return base64.b64decode(value["$bytes"])
        return {k: from_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_json(v) for v in value]
    return value


def same(a: Any, b: Any) -> bool:
    """JSON equality as the vectors mean it: numbers by value (``20`` = ``20.0``), but a
    boolean is never a number; objects by members, arrays in order."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, int | float) and isinstance(b, int | float):
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b, strict=True))
    return type(a) is type(b) and a == b


# --------------------------------------------------------------------------- mappings and registry


@cache
def registry() -> Registry:
    return Registry(BUNDLE)


def mapping_digest(path: str) -> str:
    """sha256 of the mapping's data model (YAML loaded: anchors and merge keys resolved) as
    canonical JSON: sorted keys, no spaces, UTF-8. Another implementation checks its own
    YAML loading against it."""
    doc = yaml.safe_load((MAPPINGS / path).read_text("utf-8"))
    canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def registry_facts(spec: TypeSpec) -> dict[str, Any]:
    """What the interpreter (and ``apply_update``) take from the registry entry, as the
    vector states it: a vector is replayed against these facts only."""
    observe = spec.entry.get("observe") or {}
    return {
        "tag_property": spec.tag_property,
        "steps": {s["name"]: sorted(p[0] for p in s.get("covers") or []) for s in spec.steps},
        "defaults": {p: spec.meta(p)["default"] for p in sorted(spec.properties)
                     if spec.meta(p).get("default") is not None},
        "create_only": sorted(spec.create_only),
        "write_only": sorted({p[0] for p in spec.entry.get("write_only") or [] if p}),
        "observe_lag": observe.get("lag"),
    }


def driver_for(type_name: str) -> MappedDriver:
    driver = MAPPED[type_name]
    assert isinstance(driver, MappedDriver), f"{type_name} is not served by a mapping"
    return driver


# --------------------------------------------------------------------------- the AWS side


class VectorError(AssertionError):
    """The interpreter's calls differ from the vector's."""


_SDK_ERRORS = {
    "KeyError": lambda: KeyError("vector"),  # a response botocore could not parse (Floci, IAM UpdateRole)
    "EndpointConnectionError": lambda: EndpointConnectionError(endpoint_url="https://vector.invalid"),
    "ConnectTimeoutError": lambda: ConnectTimeoutError(endpoint_url="https://vector.invalid"),
    "ReadTimeoutError": lambda: ReadTimeoutError(endpoint_url="https://vector.invalid"),
    # a connection AWS closed (recorded exchanges, conformance/real-exchanges)
    "ConnectionClosedError": lambda: ConnectionClosedError(endpoint_url="https://vector.invalid"),
}


def _wire_form(value: Any, shape: Any) -> Any:
    """A vector's answer back in the form botocore's parser produces: IAM policy documents
    (``policyDocumentType``), which the SDK hands over decoded (its ``json_decode_policies``
    after-call handler), as the URL-encoded JSON text the service sends."""
    if shape is None:
        return value
    if shape.type_name == "string" and shape.name == "policyDocumentType" and isinstance(value, dict | list):
        return quote(json.dumps(value))
    if shape.type_name == "structure" and isinstance(value, dict):
        return {k: _wire_form(v, shape.members.get(k)) for k, v in value.items()}
    if shape.type_name == "list" and isinstance(value, list):
        return [_wire_form(v, shape.member) for v in value]
    if shape.type_name == "map" and isinstance(value, dict):
        return {k: _wire_form(v, shape.value) for k, v in value.items()}
    return value


class Script:
    """The AWS side of one vector: the calls expected in order, each with its answer.

    ``record``: the parameters are not known yet: each call's are stored in the
    script (service and operation are still checked, they are the scenario's).
    ``normalize(params, model)``: the parameters as compared (the recorded
    exchanges' scrubbing, conformance/real-exchanges)."""

    def __init__(self, calls: list[dict[str, Any]], record: bool = False,
                 normalize: Callable[[Any, Any], Any] | None = None):
        self.calls = calls
        self.record = record
        self.normalize = normalize
        self.position = 0
        self.pending: dict[str, Any] | None = None  # parameters seen, answer not served yet
        self.problems: list[str] = []

    def _fail(self, message: str) -> VectorError:
        self.problems.append(message)
        return VectorError(message)

    def _settle_pending(self) -> None:
        """A call whose parameters were seen but which was never sent: botocore refused
        its parameters (ParamValidationError), which the vector must say."""
        if self.pending is None:
            return
        call, self.pending = self.pending, None
        if call["response"].get("sdk_error") != "ParamValidationError":
            raise self._fail(f"call #{self.calls.index(call) + 1} {call['service']}.{call['op']} was never sent "
                             "(botocore refused its parameters?) but the vector answers it")

    def on_params(self, params: dict[str, Any], model: Any, **_: Any) -> None:
        self._settle_pending()
        service, op = model.service_model.service_name, model.name
        if self.position >= len(self.calls):
            raise self._fail(f"unexpected call {service}.{op} {json.dumps(to_json(params), sort_keys=True)}")
        call = self.calls[self.position]
        where = f"call #{self.position + 1}"
        if (call["service"], call["op"]) != (service, op):
            raise self._fail(f"{where}: expected {call['service']}.{call['op']}, got {service}.{op} "
                             f"{json.dumps(to_json(params), sort_keys=True)}")
        actual = to_json(copy.deepcopy(params))
        if self.normalize is not None:
            actual = self.normalize(actual, model)
        if self.record:
            call["params"] = actual
        elif not same(actual, call["params"]):
            raise self._fail(f"{where} {service}.{op}: parameters differ\n  expected "
                             f"{json.dumps(call['params'], sort_keys=True)}\n  actual   "
                             f"{json.dumps(actual, sort_keys=True)}")
        self.position += 1
        self.pending = call

    def on_call(self, model: Any, **_: Any) -> tuple[AWSResponse, dict[str, Any]]:
        if self.pending is None:
            raise self._fail(f"{model.name}: sent without its parameters being seen")
        call, self.pending = self.pending, None
        response = call["response"]
        if "sdk_error" in response:
            name = response["sdk_error"]
            if name == "ParamValidationError":
                raise self._fail(f"{call['service']}.{call['op']}: the vector says botocore refuses the "
                                 "parameters, but they passed its validation")
            raise _SDK_ERRORS[name]()
        if "error" in response:
            error = response["error"]
            status = int(error.get("http_status", 400))
            parsed = {"Error": {"Code": error["code"], "Message": error.get("message", "")},
                      "ResponseMetadata": {"HTTPStatusCode": status, "RequestId": "vector"}}
            return AWSResponse(None, status, {}, None), parsed
        # the answer as botocore's parser would leave it: its after-call handlers (IAM's
        # policy decoding) then turn it into the form the vector states
        output = _wire_form(from_json(response["output"]), model.output_shape)
        if model.output_shape is not None:
            try:
                validate_parameters(output, model.output_shape)
            except ParamValidationError as exc:
                raise self._fail(f"{call['service']}.{call['op']}: the answer does not fit botocore's output "
                                 f"shape: {exc}") from None
        return AWSResponse(None, 200, {}, None), {**output, "ResponseMetadata": {"HTTPStatusCode": 200,
                                                                                 "RequestId": "vector"}}

    def finish(self) -> None:
        self._settle_pending()
        if self.position < len(self.calls):
            missing = [f"{c['service']}.{c['op']}" for c in self.calls[self.position:]]
            raise self._fail(f"calls expected but not made: {missing}")


class VectorClients:
    """``cloud.Clients`` stand-in: one botocore client per service, guarded as in
    production (``CloudError`` instead of botocore exceptions), answering from the script."""

    def __init__(self, script: Script, region: str):
        self.script = script
        self.region = region
        self._session = _offline_session()
        self._clients: dict[str, Any] = {}

    def get(self, service: str) -> Any:
        if service not in self._clients:
            raw = self._session.create_client(
                service, region_name=self.region, aws_access_key_id="vector", aws_secret_access_key="vector",
                config=Config(retries={"total_max_attempts": 1}))  # as cloud.Clients: the SDK never retries
            raw.meta.events.register_first("before-parameter-build.*.*", self.script.on_params)
            raw.meta.events.register("before-call.*.*", self.script.on_call)
            self._clients[service] = _Guarded(raw)
        return self._clients[service]


@cache
def _offline_session() -> botocore.session.Session:
    """A botocore session blind to the environment's AWS configuration: no profile, no
    config or credentials file (the vectors never depend on who runs them). Shared, so
    the service models load once; each vector gets its own clients."""
    session = botocore.session.Session()
    for name, value in (("config_file", os.devnull), ("credentials_file", os.devnull), ("profile", None),
                        ("region", None)):
        session.set_config_variable(name, value)
    return session


class Clock:
    """The fake ``time`` of the interpreter and the provider shell: ``sleep`` advances
    ``monotonic`` and is recorded."""

    def __init__(self) -> None:
        self.now = CLOCK_START
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@contextmanager
def _fake_time(clock: Clock) -> Iterator[None]:
    """The fake clock, and the reads of listed objects one at a time: a listing may
    read its objects concurrently (§ 10.8), the vector gives the calls in item order."""
    fake = SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep)
    saved = driver_module.time, cloud_module.time, driver_module.READ_CONCURRENCY
    driver_module.time = cloud_module.time = fake
    driver_module.READ_CONCURRENCY = 1
    try:
        yield
    finally:
        driver_module.time, cloud_module.time, driver_module.READ_CONCURRENCY = saved


# --------------------------------------------------------------------------- operations


def found_json(found: Found) -> dict[str, Any]:
    return to_json({"identifier": found.identifier, "properties": found.properties, "created_at": found.created_at})


def _operation(vector: dict[str, Any], clients: VectorClients) -> Any:
    """Run the vector's operation; its JSON result."""
    type_name, op = vector["mapping"]["type"], vector["operation"]
    inp = from_json(vector.get("input") or {})
    instance = dict(vector["instance"])
    spec = registry().get(type_name)
    driver = driver_for(type_name)
    ctx = Ctx(clients, instance, spec)
    identifier = inp.get("identifier")
    current = Found(dict(identifier or {}), dict(inp.get("current") or {}))
    if op == "create":
        return driver.create(ctx, dict(inp.get("properties") or {}), inp.get("tags"), inp.get("client_token"))
    if op == "create_generated":  # the identifier and the generated sensitive values (create.generated)
        identifier, generated = driver.create_generated(ctx, dict(inp.get("properties") or {}), inp.get("tags"),
                                                        inp.get("client_token"))
        return {"identifier": identifier, "generated": generated}
    if op == "plan_identifier":
        return driver.plan_identifier(instance, dict(inp.get("properties") or {}))
    if op == "read":
        return found_json(driver.read(ctx, identifier))
    if op == "update":
        return driver.update(ctx, identifier, dict(inp["patch"]), current)
    if op == "update_step":
        return driver.update_step(ctx, identifier, inp["step"], dict(inp.get("properties") or {}), current)
    if op == "delete":
        return driver.delete(ctx, identifier)
    if op == "delete_step":
        return driver.delete_step(ctx, identifier, inp["step"])
    if op == "tag":
        return driver.tag(ctx, identifier, dict(inp["tags"]))
    if op == "untag":
        return driver.untag(ctx, identifier, list(inp["keys"]))
    if op == "list":
        return [found_json(f) for f in driver.list_all(ctx)]
    if op == "list_by_owner":
        return [found_json(f) for f in driver.list_tagged(ctx, dict(inp["tags"]))]
    if op == "read_many":
        found, absent = driver.read_many(ctx, [dict(i) for i in inp["identifiers"]])
        return {"found": [found_json(f) for f in found], "absent": absent}
    if op == "children":
        return [found_json(f) for f in driver.children(ctx, inp["parent_id"])]
    if op == "find_by_natural_key":
        return [found_json(f) for f in driver.find_by_natural_key(ctx, [dict(k) for k in inp["keys"]])]
    if op == "list_by_owner_indexed":
        # the provider shell's by_owner (cloud.py op_list) with the Tagging API's index
        # trusted as against AWS (BULDOZ_AWS_OWNED_TYPES=aws): GetResources then each
        # owned object read (list.owned), or the listing where the shell does not use it
        cloud = AwsCloud(registry())
        cloud.owned_types_mode = "aws"
        cloud.clients = lambda instance, credentials=None: clients  # type: ignore[method-assign]
        items = cloud.op_list(instance, type_name, {"by_owner": {"tags": dict(inp["tags"])}})["items"]
        return [to_json({"identifier": v["identifier"], "properties": v["properties"], "created_at": v["created_at"]})
                for v in items]
    if op == "apply_update":
        # the provider shell's update (cloud.py op_update): read, change detection and
        # create-only refusal, the driver's update, then the read-back (settle)
        cloud = AwsCloud(registry())
        cloud.clients = lambda instance, credentials=None: clients  # type: ignore[method-assign]
        view = cloud.op_update(instance, type_name, identifier, dict(inp["properties"]), step=inp.get("step"))["done"]
        return to_json({"identifier": view["identifier"], "properties": view["properties"],
                        "created_at": view["created_at"]})
    raise ValueError(f"unknown operation {op!r}")


def run(vector: dict[str, Any], record: bool = False) -> dict[str, Any]:
    """Run one vector: ``{"result" | "error", "sleeps", "problems"}``. ``record``: the
    script's parameters are filled in from the interpreter's calls (``vector["calls"]``
    is updated in place)."""
    script = Script(vector["calls"], record=record)
    clients = VectorClients(script, vector["instance"].get("region") or "us-east-1")
    clock = Clock()
    outcome: dict[str, Any] = {}
    deadline = (vector.get("input") or {}).get("deadline")
    with _fake_time(clock), call_deadline(None if deadline is None else CLOCK_START + float(deadline)):
        try:
            outcome["result"] = to_json(_operation(vector, clients))
        except VectorError:
            pass  # in script.problems
        except CloudError as exc:
            if not script.problems:
                outcome["error"] = {"class": exc.error_class, "code": exc.code, "message": exc.message}
        try:
            script.finish()
        except VectorError:
            pass
    outcome["sleeps"] = clock.sleeps
    outcome["problems"] = script.problems
    return outcome


def check(vector: dict[str, Any]) -> list[str]:
    """Replay ``vector``; the differences from what it expects (empty: it passes)."""
    problems: list[str] = []
    type_name = vector["mapping"]["type"]
    driver = driver_for(type_name)
    if driver.source != vector["mapping"]["path"]:
        problems.append(f"mapping path: vector {vector['mapping']['path']}, served by {driver.source}")
    digest = mapping_digest(driver.source)
    if digest != vector["mapping"]["sha256"]:
        problems.append(f"{driver.source} changed since the vector was recorded (sha256 {digest}): review the "
                        "change, then re-record (scripts/record_vectors.py)")
    facts = registry_facts(registry().get(type_name))
    if not same(to_json(facts), vector["registry"]):
        problems.append(f"registry facts changed: now {json.dumps(to_json(facts), sort_keys=True)}")
    outcome = run(copy.deepcopy(vector))
    problems.extend(outcome["problems"])
    expect = vector["expect"]
    if "error" in expect:
        got = outcome.get("error")
        if got is None:
            problems.append(f"expected error {expect['error']}, got result {json.dumps(outcome.get('result'))}")
        elif (got["class"], got["code"]) != (expect["error"]["class"], expect["error"]["code"]) or (
                "message" in expect["error"] and got["message"] != expect["error"]["message"]):
            problems.append(f"expected error {expect['error']}, got {got}")
    elif "error" in outcome:
        problems.append(f"expected result, got error {outcome['error']}")
    elif not same(outcome.get("result"), expect.get("result")):
        problems.append(f"result differs\n  expected {json.dumps(expect.get('result'), sort_keys=True)}\n  "
                        f"actual   {json.dumps(outcome.get('result'), sort_keys=True)}")
    if not same(outcome["sleeps"], expect.get("sleeps", [])):
        problems.append(f"sleeps differ: expected {expect.get('sleeps', [])}, actual {outcome['sleeps']}")
    return problems


def vector_files() -> list[Path]:
    return sorted(p for p in ROOT.glob("*/*/*.json"))
