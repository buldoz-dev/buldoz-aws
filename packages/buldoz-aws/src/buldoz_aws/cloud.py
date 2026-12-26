"""``AwsCloud``: the provider SDK's cloud operation API (buldoz-python's
``buldoz_provider.extension``; the engine's fake cloud daemon serves the
same ``cloud.*`` operations, its PROTOCOL.md), served by botocore against
AWS (or Floci).

The registry-driven provider surfaces of the SDK (``Extension``,
plain ``Provider``) call a narrow set of operations — ``create``, ``read``,
``update``, ``delete``, ``tag``, ``untag``, ``list``, ``whoami``, ``config``,
``put_secret``, ``secret_meta`` — and act on *views*::

    {pid, type, identifier, properties, etag, created_at, status}

This module implements exactly those operations on top of per-type drivers
(types/) or, for every type without one (or forced by the backend's ``api``),
the generic Cloud Control tier (generic.py, cloudcontrol.py), so the AWS
provider reuses the whole extension and tfplugin6 logic (tags on create vs
after, foreign-tag preservation, composite steps, recover candidates,
plain-mode plans). See docs/plan/m2-aws.md, m2-cloudcontrol-generic.md.

Endpoint and credentials are botocore's usual ones: ``AWS_ENDPOINT_URL``
(Floci), ``AWS_ACCESS_KEY_ID``/profiles/SSO/web identity… Per-phase
credentials handed by the engine (``UpdateCredentials``) take precedence when
they carry access keys.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote

from buldoz_provider import progress
from buldoz_provider.errors import CloudError
from buldoz_provider.registry import Registry, TypeSpec, strip_paths

from . import cloudcontrol, generic, normalize, tagindex
from . import types as drivers
from .errors import cloud_error, from_botocore
from .generic import READ_CONCURRENCY, CloudControlDriver
from .native.driver import _engine_deadline
from .types.base import Ctx, Driver, Found

if TYPE_CHECKING:
    import botocore.session

# botocore (~0.1-0.3 s to import botocore.session and botocore.config) and the native
# mappings load on first use, or in the background from the provider's start
# (AwsCloud.warm_up): the go-plugin handshake does not wait for them (DX audit A6).

MARKER_PREFIXES = ("buldoz:", "buldoz-")
# The marker naming one address: a by_owner search carrying it looks for one object
# (identify RECOVER: a create whose answer was lost, an AlreadyExists check), made
# moments ago; the Tagging API's index may not hold it yet (_indexed).
ADDRESS_MARKERS = tuple(prefix + "address" for prefix in MARKER_PREFIXES)


@functools.cache
def _complete_for(coverage: frozenset[str] | str) -> frozenset[str]:
    """The types a Tagging API answer is complete for under ``coverage`` (tagindex.py)."""
    return frozenset(tagindex.load().complete_for(coverage))
_READ_AFTER_WRITE_TRIES = 6  # eventual consistency right after a create (≈3 s in total)
_READ_AFTER_UPDATE_TRIES = 8  # an update's read-back still answering the old value (≈10 s in total)
_ISO_DURATION = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$")
_READ_BACK_RETRIED = frozenset({"NotFound", "Throttled", "Transient", "OperationInProgress"})
# HTTP connections per client: the engine runs up to `max_inflight` listings at once
# (provider.py Describe), a Cloud Control listing up to READ_CONCURRENCY reads; with
# botocore's default (10) the extra calls wait for, then discard, connections.
MAX_INFLIGHT = 16
POOL_CONNECTIONS = MAX_INFLIGHT * READ_CONCURRENCY
_TAG_INDEX_RETRY_AFTER = 1.0  # the Tagging API's ThrottledException carries no wait
_CC_REQUESTS_KEPT = 4096  # Cloud Control requests remembered for a resubmission
_CC_RESUBMIT_DELAY = 0.5  # seconds before the first resubmission, doubled each time (max 4 s)
_RECORD_ENV = "BULDOZ_AWS_RECORD"  # recording.RECORD_ENV (recording.py loads only when it is set)


def _recorder() -> Any:
    """recording.py's ``Recorder`` when ``BULDOZ_AWS_RECORD`` is set (the test
    harness records the exchanges, docs/plan/aws-coverage.md), else None."""
    if not os.environ.get(_RECORD_ENV):
        return None
    from . import recording

    return recording.recorder()


def _seconds(duration: Any) -> float:
    """An ISO 8601 duration of the registry (``PT1M``) in seconds; 0 when absent."""
    match = _ISO_DURATION.match(duration) if isinstance(duration, str) else None
    if match is None:
        return 0.0
    days, hours, minutes, secs = (float(g or 0) for g in match.groups())
    return ((days * 24 + hours) * 60 + minutes) * 60 + secs


def local_type(type_name: str) -> str:
    """``aws:AWS::SQS::Queue`` → ``AWS::SQS::Queue`` (the pid's ``<type>``, 03)."""
    return type_name.split(":", 1)[1]


def pid_for(spec: TypeSpec, instance: dict[str, Any], identifier: dict[str, Any]) -> str:
    """03 § pid, ``aws`` row: ``aws/<partition>/<account>/<region|->/<type>/<primary>``.
    The primary values are URL-encoded and joined by ``|`` in sorted key order."""
    region = "-" if spec.global_location else instance["region"]
    ident = "|".join(quote(str(identifier[k]), safe="") for k in sorted(identifier))
    return f"aws/{instance.get('partition', 'aws')}/{instance['account']}/{region}/{local_type(spec.name)}/{ident}"


def identifier_from_pid(spec: TypeSpec, pid: str) -> dict[str, Any]:
    """Inverse of ``pid_for``: the primary identifier from a pid's last segment."""
    values = [unquote(v) for v in pid.rsplit("/", 1)[1].split("|")]
    return dict(zip(sorted(spec.primary), values, strict=True))


# SSM tag values: letters, numbers, spaces and _.:/=+-@ only, 256 characters at most.
# A pid has "%" (URL-encoded identifiers) and "|" (compound ones): such a value is
# written as "b64:" + URL-safe base64 (an alphabet SSM takes) and read back decoded.
_SSM_TAG_VALUE = re.compile(r"^[\w .:/=+\-@]*$")
_SSM_ENCODED = "b64:"


def _ssm_tag_value(value: str) -> str:
    if _SSM_TAG_VALUE.match(value) and not value.startswith(_SSM_ENCODED):
        return value
    return _SSM_ENCODED + base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


def _ssm_tag_value_of(value: str) -> str:
    if not value.startswith(_SSM_ENCODED):
        return value
    data = value[len(_SSM_ENCODED):]
    try:
        return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode()
    except ValueError:
        return value


class _Guarded:
    """A botocore client whose calls raise ``CloudError`` (05 class) instead of
    botocore exceptions, paginators included: drivers test ``error_class``.
    Each call that answered, each page, is a step of the running
    ``ObserveBatch`` request (``progress.step()``; 05 § observe, silence
    timeout: a long listing keeps its stream alive)."""

    def __init__(self, client: Any):
        self._client = client

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if name == "get_paginator":
            return lambda op: _GuardedPaginator(attr(op))
        if not callable(attr) or name.startswith("_") or name in ("can_paginate",):
            return attr

        def call(*args: Any, **kwargs: Any) -> Any:
            try:
                result = attr(*args, **kwargs)
            except CloudError:
                raise
            except Exception as exc:
                raise from_botocore(exc) from exc
            progress.step()
            return result

        return call


class _GuardedPaginator:
    def __init__(self, paginator: Any):
        self._paginator = paginator

    def paginate(self, **params: Any) -> Any:
        pages = None
        while True:
            try:
                if pages is None:
                    pages = iter(self._paginator.paginate(**params))
                page = next(pages)
            except StopIteration:
                return
            except CloudError:
                raise
            except Exception as exc:
                raise from_botocore(exc) from exc
            progress.step()  # outside the try: progress.Stopped is not a botocore failure
            yield page


class Clients:
    """botocore clients for one instance (region) and one credential set, created lazily."""

    def __init__(self, session: botocore.session.Session, region: str, credentials: dict[str, Any] | None,
                 session_lock: threading.Lock | None = None):
        self._session = session
        self._region = region
        self._credentials = credentials or {}
        self._clients: dict[str, Any] = {}
        self._lock = threading.Lock()
        # botocore sessions are not thread-safe (clients are): every Clients of one
        # AwsCloud shares its session, so client creation is serialized across them
        self._session_lock = session_lock or threading.Lock()

    def get(self, service: str) -> Any:
        with self._lock:
            client = self._clients.get(service)
            if client is None:
                from botocore.config import Config

                endpoint = os.environ.get("AWS_ENDPOINT_URL")
                config = Config(
                    retries={"total_max_attempts": 1},  # the engine retries (05 § error taxonomy, AIMD)
                    connect_timeout=10, read_timeout=60, max_pool_connections=POOL_CONNECTIONS,
                    s3={"addressing_style": "path"} if endpoint else None,
                )
                keys = {}
                if self._credentials.get("access_key_id"):
                    keys = {"aws_access_key_id": self._credentials["access_key_id"],
                            "aws_secret_access_key": self._credentials.get("secret_access_key"),
                            "aws_session_token": self._credentials.get("session_token")}
                # global APIs (IAM, Budgets) too: botocore resolves the partition's global
                # endpoint from any of its regions (aws-cn, aws-us-gov have their own)
                with self._session_lock:
                    raw = self._session.create_client(service, region_name=self._region, config=config, **keys)
                recorder = _recorder()
                if recorder is not None:
                    recorder.attach(raw)
                client = self._clients[service] = _Guarded(raw)
            return client


class AwsCloud:
    """Implements the fake daemon's ``cloud.*`` operations against AWS."""

    def __init__(self, registry: Registry):
        self._registry = registry
        self._botocore: botocore.session.Session | None = None  # created on first use (session())
        self._clients: dict[tuple[str, str], Clients] = {}
        self._credentials: dict[str, dict[str, Any]] = {}  # credential set name → material
        self._lock = threading.Lock()
        self._local = threading.local()  # credential set of the operation running on this thread
        self._generic: dict[str, CloudControlDriver] = {}  # generic drivers, built per type on first use
        # Cloud Control requests sent by this process, by request token: what a retryable
        # FAILED resubmits (_cc_resubmit). Bounded; lost on a restart (the error then stands).
        self._cc_requests: OrderedDict[str, tuple[str, dict[str, Any], str | None]] = OrderedDict()
        self._session_lock = threading.Lock()  # botocore sessions are not thread-safe (Clients.get)
        # owned_types (tagindex.py): "aws", trusted namespaces, or None (capability off)
        self.owned_types_mode = tagindex.mode()

    # -- plumbing ------------------------------------------------------------------

    def session(self) -> botocore.session.Session:
        """The botocore session every client of this process comes from (created on first use)."""
        with self._session_lock:
            if self._botocore is None:
                import botocore.session

                self._botocore = botocore.session.Session()
            return self._botocore

    def warm_up(self) -> None:
        """Load the native mappings (Describe needs them), import botocore and create the
        session (the first AWS call does): done in the background while the engine connects."""
        drivers.DRIVERS  # noqa: B018 - loads the mappings
        self.session()

    def set_credentials(self, name: str, credentials: dict[str, Any] | None) -> None:
        with self._lock:
            self._credentials[name] = credentials or {}
            self._clients = {k: v for k, v in self._clients.items() if k[1] != name}

    def _use_auth(self, auth: dict[str, Any] | None) -> None:
        """10 § Phases, step 12: the credentials the engine handed for this
        call's (backend, phase) via UpdateCredentials. Key material selects a
        credential set (named by a digest, never logged); none = ambient."""
        material = (auth or {}).get("credentials") or {}
        self._local.credentials = self._credential_set(material) if material.get("access_key_id") else ""

    def _credential_set(self, material: dict[str, Any]) -> str:
        """The credential set holding ``material``, named by a digest of it (never
        logged): calls with other keys, at the same time, never share its clients."""
        name = "set-" + hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()[:16]
        with self._lock:
            known = self._credentials.get(name) == material
        if not known:
            self.set_credentials(name, material)
        return name

    def clients(self, instance: dict[str, Any], credentials: str | None = None) -> Clients:
        if credentials is None:
            credentials = getattr(self._local, "credentials", "")
        key = (instance.get("region", ""), credentials)
        with self._lock:
            clients = self._clients.get(key)
            if clients is None:
                clients = self._clients[key] = Clients(self.session(), instance.get("region") or "us-east-1",
                                                       self._credentials.get(credentials), self._session_lock)
            return clients

    def _spec(self, type_name: str) -> TypeSpec:
        try:
            return self._registry.get(type_name)
        except KeyError:
            raise cloud_error("Invalid", "UnknownType", f"unknown type {type_name!r}") from None

    def tier(self, instance: dict[str, Any], spec: TypeSpec) -> str:
        """``native`` or ``cloudcontrol`` for ``spec`` in this backend instance (cloudcontrol.mode)."""
        return cloudcontrol.mode(instance, spec.name, native=spec.name in drivers.DRIVERS, composite=bool(spec.steps))

    def generic_driver(self, spec: TypeSpec) -> CloudControlDriver:
        with self._lock:
            driver = self._generic.get(spec.name)
            if driver is None:
                driver = self._generic[spec.name] = CloudControlDriver(spec)
            return driver

    def _ctx(self, instance: dict[str, Any], type_name: str, tier: str | None = None) -> tuple[Ctx, Driver]:
        """The call context and the driver of the type's tier (``tier`` forces one: a poll)."""
        spec = self._spec(type_name)
        tier = tier or self.tier(instance, spec)
        driver = self.generic_driver(spec) if tier == "cloudcontrol" else drivers.DRIVERS[type_name]
        return Ctx(self.clients(instance), instance, spec), driver

    def view(self, ctx: Ctx, found: Found) -> dict[str, Any]:
        return {
            "pid": pid_for(ctx.spec, ctx.instance, found.identifier),
            "type": ctx.spec.name,
            "identifier": dict(found.identifier),
            "properties": found.properties,
            "etag": "",  # AWS control planes have no entity tags for these types
            "created_at": found.created_at,
            "status": "ready",
        }

    def cloud(self, op: str, /, **params: Any) -> Any:
        """Same calling convention as ``FakeCloudClient.cloud``; failures are ``CloudError``."""
        handler = getattr(self, "op_" + op, None)
        if handler is None:
            raise cloud_error("Invalid", "UnsupportedOperation", f"operation {op!r} is not served by the AWS provider")
        self._use_auth(params.pop("auth", None))
        recorder = _recorder()
        if recorder is None:
            return self._call(handler, params)
        with recorder.operation(op, params) as recorded:
            return self._call(handler, params, recorded)

    @staticmethod
    def _call(handler: Any, params: dict[str, Any], recorded: Any = None) -> Any:
        """``handler(**params)``, failures as ``CloudError``; ``recorded``: the
        operation being recorded (recording.py), told the outcome."""
        try:
            result = handler(**params)
        except CloudError as exc:
            if recorded is not None:
                recorded.error(exc)
            raise
        except Exception as exc:  # botocore → 05 taxonomy
            error = from_botocore(exc)
            if recorded is not None:
                recorded.error(error)
            raise error from exc
        if recorded is not None:
            recorded.result(result)
        return result

    # -- operations ----------------------------------------------------------------

    def op_config(self, instance: dict[str, Any] | None = None) -> dict[str, Any]:
        # update_applied: op_update takes the prior applied inputs (_changes, O-20)
        return {"extension": True, "profile": "aws", "owned_types": self.owned_types_mode is not None,
                "update_applied": True}

    def op_whoami(self, credentials: dict[str, Any] | None = None) -> dict[str, Any]:
        credentials = credentials or {}
        # one set per key material (two backends checked at once never swap clients)
        name = self._credential_set(credentials) if credentials.get("access_key_id") else ""
        # the regional STS endpoint of where the run is (real AWS 12-19: the global
        # us-east-1 one timed out from eu-north-1 and failed a run)
        region = (credentials.get("region") or os.environ.get("AWS_REGION")
                  or self.session().get_config_variable("region") or "us-east-1")
        sts = self.clients({"region": region}, name).get("sts")
        who = sts.get_caller_identity()
        arn = who["Arn"]
        return {"principal": arn, "identity": {"partition": arn.split(":")[1], "account": who["Account"]}}

    def op_read(self, instance: dict[str, Any], type: str, identifier: dict[str, Any]) -> dict[str, Any]:  # noqa: A002
        ctx, driver = self._ctx(instance, type)
        return self.view(ctx, driver.read(ctx, identifier))

    def _read_back(self, ctx: Ctx, driver: Driver, identifier: dict[str, Any],
                   sent: dict[str, Any] | None = None) -> Found:
        """Read right after a write: AWS reads are eventually consistent (NotFound) and
        may fail for a moment (a retryable class): tried again a few times.

        ``sent``: the properties of a create that succeeded. A read-back that still
        fails then answers them with the identifier instead of an error: the object
        exists, and an error would make the engine send the create again, which for
        a tagless type (Lambda permission, ingress rule) finds AlreadyExists it cannot
        prove ours and stops. The engine's own read (post-apply check, next plan) sees
        the real object."""
        delay = 0.1
        for attempt in range(_READ_AFTER_WRITE_TRIES):
            try:
                return driver.read(ctx, identifier)
            except CloudError as exc:
                if exc.error_class not in _READ_BACK_RETRIED:
                    raise
                if attempt == _READ_AFTER_WRITE_TRIES - 1:
                    if sent is None:
                        raise
                    return Found(dict(identifier), {**{k: v for k, v in sent.items() if v is not None}, **identifier})
                time.sleep(min(max(delay, float(exc.retry_after or 0)), 2.0))
            delay *= 2
        raise AssertionError("unreachable")

    def op_create(self, instance: dict[str, Any], type: str, properties: dict[str, Any],  # noqa: A002
                  client_token: str | None = None, late_tags: dict[str, str] | None = None) -> dict[str, Any]:
        """``late_tags``: tags to write once the create succeeded (Cloud Control
        types without tag-on-create; the provider's ``_apply`` passes them)."""
        ctx, driver = self._ctx(instance, type)
        props = dict(properties)
        tag_prop = ctx.spec.tag_property
        tags = generic.tags_from(props.pop(tag_prop)) if tag_prop and tag_prop in props else None
        unknown = set(props) - ctx.spec.properties
        if unknown:
            raise cloud_error("Invalid", "UnknownProperty", f"{type}: unknown properties {sorted(unknown)}")
        if isinstance(driver, CloudControlDriver):
            return self._cc_create(ctx, props, tags, client_token, late_tags)
        if late_tags:
            raise cloud_error("Invalid", "LateTags", f"{type}: late tags are a Cloud Control create option")
        # generated: sensitive attributes only the create answers (IAM SecretAccessKey); the SDK
        # adds them to the Done and marks them, the engine seals them (15 § Storage classes)
        identifier, generated = driver.create_generated(ctx, props, tags, client_token)
        sent = {**props, **({tag_prop: generic.tags_value(ctx.spec, tags)} if tag_prop and tags else {})}
        return {"done": {**self.view(ctx, self._read_back(ctx, driver, identifier, sent)), "generated": generated}}

    @staticmethod
    def _tags(spec: TypeSpec, props: dict[str, Any]) -> dict[str, str]:
        """Tags of an object read back, from the type's tag property (list or map); none for tagless types."""
        return generic.tags_from(props.get(spec.tag_property)) if spec.tag_property else {}

    # -- Cloud Control tier (generic.py, cloudcontrol.py) ---------------------------------

    def _cc_create(self, ctx: Ctx, props: dict[str, Any], tags: dict[str, str] | None,
                   client_token: str | None, late_tags: dict[str, str] | None) -> dict[str, Any]:
        native = drivers.DRIVERS.get(ctx.spec.name)  # a native type forced to Cloud Control keeps its create quirks
        desired = native.cc_desired(ctx, props, tags) if native else generic.desired_state(ctx.spec, props, tags)
        params: dict[str, Any] = {"TypeName": local_type(ctx.spec.name),
                                  "DesiredState": json.dumps(desired, sort_keys=True)}
        if client_token:
            params["ClientToken"] = client_token
        event = self._cc_send(ctx, "create_resource", params)
        markers = {k: v for k, v in (tags or {}).items() if k.startswith(MARKER_PREFIXES)}
        return self._cc_progress(ctx, event, "create", None, markers=markers, late_tags=late_tags)

    def _cc_send(self, ctx: Ctx, method: str, params: dict[str, Any], base_token: str | None = None) -> dict[str, Any]:
        """One Cloud Control mutation; the request is remembered by its request token
        (``base_token``: the client token its resubmissions derive theirs from)."""
        event = getattr(ctx.client("cloudcontrol"), method)(**params)["ProgressEvent"]
        if event.get("RequestToken"):
            with self._lock:
                self._cc_requests[event["RequestToken"]] = (method, params, base_token or params.get("ClientToken"))
                self._cc_requests.move_to_end(event["RequestToken"])
                while len(self._cc_requests) > _CC_REQUESTS_KEPT:
                    self._cc_requests.popitem(last=False)
        return event

    def _cc_resubmit(self, ctx: Ctx, event: dict[str, Any], op: str, attempt: int) -> dict[str, Any] | None:
        """A request FAILED with a retryable class (Throttling, NotStabilized,
        ServiceInternalError…) stays FAILED: polling its token again never helps,
        and the same client token answers the same failed request. Send it again
        under a new client token (``<token>-r<n>``); the event of the new request,
        or ``None`` when this process never sent it (a restart) or the
        resubmissions are spent. A create that failed with an identifier got as far
        as making the object: never sent again (the engine looks for it instead)."""
        if op == "create" and event.get("Identifier"):
            return None
        with self._lock:
            request = self._cc_requests.get(event.get("RequestToken") or "")
        if request is None or attempt >= cloudcontrol.MAX_RESUBMITS:
            return None
        method, params, base = request
        params = dict(params)
        if base:
            params["ClientToken"] = f"{base}-r{attempt + 1}"
        time.sleep(min(_CC_RESUBMIT_DELAY * 2 ** attempt, 4.0))
        return self._cc_send(ctx, method, params, base)

    def _cc_progress(self, ctx: Ctx, event: dict[str, Any], op: str, identifier: dict[str, Any] | None, *,
                     markers: dict[str, str] | None = None,
                     late_tags: dict[str, str] | None = None, attempt: int = 0) -> dict[str, Any]:
        """One ProgressEvent → ``pending`` (still running) or ``done``; FAILED raises,
        unless retryable and resubmitted (``attempt``: resubmissions so far).
        ``markers``: ownership markers a create sent (its read-back must carry
        them); ``late_tags``: tags still to write after a create."""
        status = event.get("OperationStatus")
        if status in cloudcontrol.IN_PROGRESS:
            known = identifier
            if known is None and event.get("Identifier"):
                known = cloudcontrol.identifier_of(ctx.spec.primary, event["Identifier"])
            token = cloudcontrol.encode_token(ctx.instance, op, ctx.spec.name, event["RequestToken"], identifier,
                                              markers=markers, late_tags=late_tags, attempt=attempt)
            return {"pending": {"token": token, "identifier": known}}
        if status == "FAILED":
            error = cloudcontrol.failure(event)
            again = self._cc_resubmit(ctx, event, op, attempt) if error.error_class in cloudcontrol.RESUBMIT else None
            if again is None:
                raise error
            return self._cc_progress(ctx, again, op, identifier, markers=markers, late_tags=late_tags,
                                     attempt=attempt + 1)
        if status != "SUCCESS":
            raise cloud_error("Fatal", "CloudControlStatus", f"unexpected Cloud Control status {status!r}")
        if op == "delete":
            return {"done": {"pid": pid_for(ctx.spec, ctx.instance, identifier or {}), "deleted": True}}
        if event.get("Identifier"):
            identifier = cloudcontrol.identifier_of(ctx.spec.primary, event["Identifier"])
        if identifier is None:
            raise cloud_error("Fatal", "NoIdentifier", f"Cloud Control {op} succeeded without an identifier")
        found = self._read_back(ctx, self.generic_driver(ctx.spec), identifier)
        have = self._tags(ctx.spec, found.properties)
        # A create that "succeeds" on an existing object (SQS: same name, same
        # attributes) must not claim a foreign one: our own create carries our markers.
        if markers and any(have.get(k) != v for k, v in markers.items()):
            raise cloud_error("AlreadyExists", "AlreadyExists",
                              f"{local_type(ctx.spec.name)} {cloudcontrol.cc_identifier(ctx.spec.primary, identifier)}"
                              " already exists and is not owned by this address")
        if op == "create" and late_tags and any(have.get(k) != v for k, v in late_tags.items()):
            return self._cc_late_tags(ctx, identifier, found, late_tags, event)
        return {"done": {**self.view(ctx, found), "generated": {}}}

    def _cc_late_tags(self, ctx: Ctx, identifier: dict[str, Any], found: Found, late_tags: dict[str, str],
                      create: dict[str, Any]) -> dict[str, Any]:
        """The tags of a create without tag-on-create, written by ``UpdateResource``
        once the create succeeded. Idempotent: a later poll of the create
        token finds them there (done) or sends them again."""
        prop = ctx.spec.tag_property or ""
        merged = {**self._tags(ctx.spec, found.properties), **late_tags}
        patch = generic.json_patch(ctx.spec, found.properties, {prop: generic.tags_value(ctx.spec, merged)})
        try:
            event = self._cc_send(ctx, "update_resource", {
                "TypeName": local_type(ctx.spec.name),
                "Identifier": cloudcontrol.cc_identifier(ctx.spec.primary, identifier),
                "PatchDocument": json.dumps(patch)})
        except CloudError as exc:
            if exc.error_class != "OperationInProgress":
                raise
            # another operation on the object (a tag update sent by an earlier poll): poll the create again
            token = cloudcontrol.encode_token(ctx.instance, "create", ctx.spec.name, create["RequestToken"], None,
                                              late_tags=late_tags)
            return {"pending": {"token": token, "identifier": identifier}}
        return self._cc_progress(ctx, event, "update", identifier)

    def _cc_update(self, ctx: Ctx, driver: Driver, identifier: dict[str, Any],
                   properties: dict[str, Any], applied: dict[str, Any] | None = None) -> dict[str, Any]:
        """``UpdateResource`` with the JSON Patch from the current model to the
        desired one (generic.json_patch); nothing sent when nothing changed.
        ``applied``: the prior applied inputs (``_changes``)."""
        spec = ctx.spec
        current = driver.read(ctx, identifier)
        # read-only paths are never patched; a write-only property is never read back:
        # re-sent when updatable, left alone when create-only (the planner replaces on a change)
        props = {k: v for k, v in properties.items() if k not in spec.read_only
                 and not (k in spec.write_only and k in spec.create_only and k not in current.properties)}
        patch = generic.json_patch(spec, current.properties, self._changes(ctx, props, current, applied))
        if not patch:
            return {"done": self.view(ctx, current)}
        event = self._cc_send(ctx, "update_resource", {
            "TypeName": local_type(spec.name), "Identifier": cloudcontrol.cc_identifier(spec.primary, identifier),
            "PatchDocument": json.dumps(patch)})
        return self._cc_progress(ctx, event, "update", identifier)

    def _cc_retag(self, ctx: Ctx, driver: Driver, identifier: dict[str, Any], add: dict[str, str],
                  drop: list[str]) -> dict[str, Any]:
        """tag / untag of a Cloud Control type: ``UpdateResource`` patching the tag property."""
        prop = ctx.spec.tag_property
        if not prop:
            raise cloud_error("Invalid", "TagsUnsupported", f"{ctx.spec.name} has no tags")
        current = driver.read(ctx, identifier)
        merged = {k: v for k, v in self._tags(ctx.spec, current.properties).items() if k not in drop}
        return self._cc_update(ctx, driver, identifier, {prop: generic.tags_value(ctx.spec, {**merged, **add})})

    def _cc_delete(self, ctx: Ctx, identifier: dict[str, Any]) -> dict[str, Any]:
        event = self._cc_send(ctx, "delete_resource", {
            "TypeName": local_type(ctx.spec.name),
            "Identifier": cloudcontrol.cc_identifier(ctx.spec.primary, identifier)})
        return self._cc_progress(ctx, event, "delete", identifier)

    def _changes(self, ctx: Ctx, patch: dict[str, Any], current: Found,
                 applied: dict[str, Any] | None = None) -> dict[str, Any]:
        """Keys of ``patch`` whose value differs from the current object, compared
        as the engine's diff compares them (``_same``: registry normalizers and
        nested defaults; ``None`` is the registry default; tags compare as maps; a
        nested member the program leaves out is not a change). The engine sends the
        whole program on every update, so a property AWS spells differently is
        neither refused nor sent again. A create-only change is refused: the
        planner replaces instead (03 § replace). A nested create-only path
        (``/Budget/BudgetName``) refuses only when that path changed. A create-only
        property whose normalizer the provider cannot apply (a ``cel`` one) is
        left to the engine's diff: never refused, never sent.

        ``None`` for a provider-computed property without a registry default is
        the provider's own value: left alone, never reset. The engine never
        sends it (a property removed without a default stops being managed, 03
        § three-way diff); a plain-mode plan marks such properties unknown on
        every update, and the kit passes what it observed as "applied". Resetting
        there sent a needless ``PutKeyPolicy`` with KMS's default policy (12-16
        night: the runner may not change key policies, policies.py).

        ``applied``: the prior applied inputs (``Prior.applied``; None when the
        engine knows none, after a rebuild or an import). A nested member there
        that the program leaves out was removed by it (03 § three-way diff,
        ``D=· A≠·``): a change, sent without it, so the mapping drops it or sets
        the API's default (O-20: removing only ``Source.Location`` sent nothing
        before). A member never applied is another's: kept, and sent back as the
        object has it, so an update of a sibling never wipes it. Without
        ``applied`` every member the program leaves out is kept from the object
        for the comparison and the program's value is sent, as before."""
        spec = ctx.spec
        out = {}
        for key, value in patch.items():
            meta = spec.meta(key)
            if value is None and key in spec.provider_computed and meta.get("default") is None:
                continue
            want = value if value is not None else meta.get("default")
            have = current.properties.get(key)
            prior = (applied or {}).get(key)
            if self._same(ctx, key, want, have, prior):
                continue
            paths = [p for p in spec.entry.get("create_only") or [] if p and p[0] == key]
            if paths and not normalize.exact(meta):
                continue  # the engine's diff (CEL normalizers) planned an update: not a create-only change
            full = normalize.overlay(want, have, prior)
            for path in paths:
                if len(path) == 1 or normalize.values_at(self._normal(ctx, key, full), path[1:]) \
                        != normalize.values_at(self._normal(ctx, key, have), path[1:]):
                    raise cloud_error("Invalid", "CreateOnly",
                                      f"{spec.name}.{'.'.join(map(str, path))} cannot change after create")
            # the members kept from the object, never a provider-assigned one (read-only)
            out[key] = value if applied is None or value is None else \
                strip_paths({key: full}, spec.nested_read_only)[key]
        return out

    @staticmethod
    def _normal(ctx: Ctx, key: str, value: Any) -> Any:
        """``value`` of ``key`` as the engine's diff sees it: nested defaults filled, normalized."""
        norm_ctx = {"partition": ctx.instance.get("partition", "aws"), "account": ctx.instance.get("account", ""),
                    "region": ctx.instance.get("region", "")}
        filled = normalize.nested_defaults(key, value, ctx.spec.entry.get("properties") or {})
        return normalize.normalize_property(filled, ctx.spec.meta(key), norm_ctx)

    def _same(self, ctx: Ctx, key: str, want: Any, have: Any, applied: Any = None) -> bool:
        """``applied``: ``key``'s prior applied value (``normalize.overlay``)."""
        if want == have or (want is None and have in (None, [], {})):
            return True
        if key == ctx.spec.tag_property:
            return generic.tags_from(want) == generic.tags_from(have)
        if want is None:
            return False
        return self._normal(ctx, key, normalize.overlay(want, have, applied)) == self._normal(ctx, key, have)

    def op_update(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],  # noqa: A002
                  properties: dict[str, Any], step: str | None = None, etag: str | None = None,
                  applied: dict[str, Any] | None = None) -> dict[str, Any]:
        """``applied``: the engine's prior applied inputs when it knows them (the
        SDK's ``update``; engine 05 § apply, Nested members): ``_changes``. A
        composite step sends its covered properties whole and needs none."""
        ctx, driver = self._ctx(instance, type)
        if isinstance(driver, CloudControlDriver):
            if step:
                raise cloud_error("Invalid", "NoSteps", f"{type} is not composite through Cloud Control")
            return self._cc_update(ctx, driver, identifier, properties, applied)
        current = driver.read(ctx, identifier)
        if ctx.spec.steps:
            if not step:
                raise cloud_error("Invalid", "StepRequired", f"{type} is composite: an update names its step")
            driver.update_step(ctx, identifier, step, properties, current)
            return {"done": self.view(ctx, self._read_step(ctx, driver, identifier, step, properties))}
        else:
            # a write-only create-only property is never read back: left alone, as through
            # Cloud Control (_cc_update; the planner replaces on a change: an AccessKey's Serial)
            spec = ctx.spec
            patch = {k: v for k, v in properties.items() if k != spec.tag_property
                     and not (k in spec.write_only and k in spec.create_only and k not in current.properties)}
            changes = self._changes(ctx, patch, current, applied)
            if changes:
                driver.update(ctx, identifier, changes, current)
                return {"done": self.view(ctx, self._read_updated(ctx, driver, identifier, changes, applied))}
        return {"done": self.view(ctx, self._read_back(ctx, driver, identifier))}

    def _read_step(self, ctx: Ctx, driver: Driver, identifier: dict[str, Any], step: str,
                   properties: dict[str, Any]) -> Found:
        """The read-back of a composite step (``_read_updated``): it waits for the
        step's covered properties as sent (the tag property aside: tags have their
        own reads), a property left out of the step for its registry default, or,
        without one, for it to read gone (the step's reset: S3 DeleteBucketLifecycle).
        A mapping entry covering the step may declare its own ``settle``, longer
        than the type's (S3 lifecycle rules propagate for a while: real AWS read
        the old rules back right after PutBucketLifecycleConfiguration, run of
        12-19); else the type's applies."""
        covered = [p[0] for s in ctx.spec.steps if s["name"] == step for p in s.get("covers") or [] if p]
        covered = [k for k in covered if k != ctx.spec.tag_property]
        waited = self._waited(ctx, {k: properties.get(k) for k in covered})
        waited.update({k: None for k in covered if k not in waited and properties.get(k) is None
                       and ctx.spec.meta(k).get("default") is None})
        settles = [e["settle"] for e in getattr(driver, "entries", []) or []
                   if e.get("settle") and set(e.get("covers") or []) & set(covered)]
        return self._read_updated(ctx, driver, identifier, {}, waited=waited,
                                  settle=settles[0] if settles else None)

    def _read_updated(self, ctx: Ctx, driver: Driver, identifier: dict[str, Any], changes: dict[str, Any],
                      applied: dict[str, Any] | None = None, *, waited: dict[str, Any] | None = None,
                      settle: Mapping[str, Any] | None = None) -> Found:
        """The read-back of an update, read again (≈10 s at most) while it still
        answers another value for a property just set: reads are eventually
        consistent after an update too (Secrets Manager's DescribeSecret answered
        the old description right after UpdateSecret, night of 12-18), and the
        update's answer is what the engine records as observed. Only values sent
        (a property removed: its registry default; not one cleared without
        default) and compared exactly (no normalizer the provider cannot apply)
        are waited for, never a write-only one; still different at
        the end, the last read is answered (the engine's next read sees the object).
        A type whose mapping declares ``settle`` waits longer (``_read_settled``).
        A nested member removed (in ``applied``, not sent) is waited for gone.
        ``waited`` and ``settle``: given by a composite step (``_read_step``)."""
        if waited is None:
            waited = self._waited(ctx, changes)
        settle = settle or getattr(driver, "settle", None)
        if settle and waited:
            return self._read_settled(ctx, driver, identifier, waited, settle, applied)
        delay = 0.25
        for attempt in range(_READ_AFTER_UPDATE_TRIES):
            found = self._read_back(ctx, driver, identifier)
            if attempt == _READ_AFTER_UPDATE_TRIES - 1 or self._shows(ctx, waited, found, applied):
                return found
            time.sleep(delay)
            delay = min(delay * 2, 2.0)
        raise AssertionError("unreachable")

    def _shows(self, ctx: Ctx, waited: dict[str, Any], found: Found, applied: dict[str, Any] | None) -> bool:
        """``found`` holds every value ``waited`` for (``_same``)."""
        return all(self._same(ctx, k, v, found.properties.get(k), (applied or {}).get(k)) for k, v in waited.items())

    def _read_settled(self, ctx: Ctx, driver: Driver, identifier: dict[str, Any], waited: dict[str, Any],
                      settle: Mapping[str, Any], applied: dict[str, Any] | None = None) -> Found:
        """The read-back of an update on a type whose writes propagate for a while
        (mapping ``settle``, registry ``observe.lag``): meanwhile its reads answer
        the old and the new value in turn, so one read showing the values just set
        proves nothing (SQS, M4 run of 12-18 (c): past the update's read-back
        waiting for VisibilityTimeout 60 and the engine's own lag wait, the next
        plan read 30 and planned the update again; its apply read 60 and sent
        nothing: CloudTrail has one SetQueueAttributes).
        Answered once ``reads`` reads in a row, ``every`` s apart, show them (as
        Terraform's SQS waiter: 6 in a row, 5 s apart), or one does once the lag
        has passed since the update; at the latest after the lag plus that many
        reads, or at the engine's deadline: the last read (the engine's own
        lag wait, EN-45, takes over)."""
        reads, every = int(settle["reads"]), float(settle["every"])
        lag = _seconds((ctx.spec.entry.get("observe") or {}).get("lag"))
        start = time.monotonic()
        give_up = start + lag + reads * every
        engine = _engine_deadline()
        if engine is not None:
            give_up = min(give_up, engine)
        in_row = 0
        while True:
            found = self._read_back(ctx, driver, identifier)
            if self._shows(ctx, waited, found, applied):
                in_row += 1
                if in_row >= reads or time.monotonic() - start >= lag:
                    return found
            else:
                in_row = 0
            if time.monotonic() + every > give_up:
                return found
            time.sleep(every)

    @staticmethod
    def _waited(ctx: Ctx, changes: dict[str, Any]) -> dict[str, Any]:
        """What an update's read-back waits for (``_read_updated``). A property
        removed (``None``) goes back to its registry default (driver
        ``_apply_entry``), a value set like any other: that default is waited for
        (KMS ``EnableKeyRotation`` back to false, M4 run of 12-18 (d)). Without a
        default (a ``cleared`` value, whose read form the shell does not know) it
        is not."""
        write_only = {p[0] for p in ctx.spec.entry.get("write_only") or [] if p}
        out: dict[str, Any] = {}
        for key, value in changes.items():
            meta = ctx.spec.meta(key)
            want = meta.get("default") if value is None else value
            if want is not None and key not in write_only and normalize.exact(meta):
                out[key] = want
        return out

    def read_after_update(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],  # noqa: A002
                          sent: dict[str, Any], have: dict[str, Any]) -> dict[str, Any] | None:
        """The plain surface's read after an update (provider.py ``Plain._update``): the
        provider SDK reads the object once more after its update calls, a read that may
        still answer the old values the update's own read-back waited past (Secrets
        Manager, run of 12-18 (b): "update: Description = 'app key'" in the plain
        lifecycle only). ``have``, that read's properties, still showing another value
        for one ``sent``: the object read again as ``_read_updated`` does, its view
        answered; None when ``have`` shows them all."""
        recorder = _recorder()
        if recorder is not None:
            params = {"instance": instance, "type": type, "identifier": identifier, "sent": sent, "have": have}
            with recorder.operation("read_after_update", params) as recorded:
                return self._call(lambda **p: self._read_after_update(**p), params, recorded)
        return self._read_after_update(instance, type, identifier, sent, have)

    def _read_after_update(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],  # noqa: A002
                           sent: dict[str, Any], have: dict[str, Any]) -> dict[str, Any] | None:
        ctx, driver = self._ctx(instance, type)
        if all(self._same(ctx, k, v, have.get(k)) for k, v in self._waited(ctx, sent).items()):
            return None
        return self.view(ctx, self._read_updated(ctx, driver, identifier, sent))

    def op_delete(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],  # noqa: A002
                  step: str | None = None) -> dict[str, Any]:
        ctx, driver = self._ctx(instance, type)
        pid = pid_for(ctx.spec, instance, identifier)
        if isinstance(driver, CloudControlDriver):
            if step:
                raise cloud_error("Invalid", "NoSteps", f"{type} has no delete step {step!r} through Cloud Control")
            return self._cc_delete(ctx, identifier)
        if step:
            driver.delete_step(ctx, identifier, step)
            return {"done": {"pid": pid, "emptied": True}}
        driver.delete(ctx, identifier)
        return {"done": {"pid": pid, "deleted": True}}

    def op_tag(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],  # noqa: A002
               tags: list[dict[str, str]] | dict[str, str]) -> dict[str, Any]:
        ctx, driver = self._ctx(instance, type)
        if isinstance(driver, CloudControlDriver):
            return self._cc_retag(ctx, driver, identifier, generic.tags_from(tags), [])
        driver.tag(ctx, identifier, generic.tags_from(tags))
        return {"done": self.view(ctx, self._read_back(ctx, driver, identifier))}

    def op_untag(self, instance: dict[str, Any], type: str, identifier: dict[str, Any],  # noqa: A002
                 keys: list[str]) -> dict[str, Any]:
        ctx, driver = self._ctx(instance, type)
        if isinstance(driver, CloudControlDriver):
            return self._cc_retag(ctx, driver, identifier, {}, list(keys))
        driver.untag(ctx, identifier, list(keys))
        return {"done": self.view(ctx, self._read_back(ctx, driver, identifier))}

    def op_list(self, instance: dict[str, Any], type: str, selector: dict[str, Any]) -> dict[str, Any]:  # noqa: A002
        ctx, driver = self._ctx(instance, type)
        if len(selector) != 1:
            raise cloud_error("Invalid", "BadSelector", f"exactly one selector, got {sorted(selector)}")
        (kind, value), = selector.items()
        if kind not in ctx.spec.selectors and kind != "inventory":
            raise cloud_error("Invalid", "UnsupportedSelector", f"{type} does not support {kind}")
        absent: list[dict[str, Any]] = []
        if kind == "by_ids":
            found, absent = driver.read_many(ctx, list(value))
        elif kind == "by_owner":
            tags = dict(value["tags"])
            arns = self._indexed(ctx, driver, tags)
            found = list(driver.list_tagged(ctx, tags)) if arns is None else driver.read_owned(ctx, arns, tags)
        elif kind == "by_natural_key":
            found = driver.find_by_natural_key(ctx, [dict(k) for k in value])
        elif kind == "children_of":
            found = list(driver.children(ctx, str(value["parent_id"])))
        elif kind == "inventory":
            # 06 `inventory` (step 12): existing resources managed by no stack,
            # optionally narrowed by identifiers or tags; served under resolve credentials.
            value = value or {}
            wanted = [dict(i) for i in value.get("by_ids", [])]
            want_tags = dict(value.get("tags", {}))
            pool = driver.read_many(ctx, wanted)[0] if wanted else list(driver.list_all(ctx))
            found = [f for f in pool
                     if not any(k.startswith(MARKER_PREFIXES) for k in self._tags(ctx.spec, f.properties))
                     and all(self._tags(ctx.spec, f.properties).get(k) == v for k, v in want_tags.items())]
        elif kind == "unowned_since":
            since = float(value.get("since") or 0)
            prefixes = tuple(value.get("marker_prefixes") or MARKER_PREFIXES)
            found = [f for f in driver.list_all(ctx)
                     if not any(k.startswith(prefixes) for k in self._tags(ctx.spec, f.properties))
                     and (f.created_at is None or f.created_at >= since)]
        else:
            raise cloud_error("Invalid", "UnsupportedSelector", f"selector {kind} is not served by the AWS provider")
        return {"items": [self.view(ctx, f) for f in found], "absent": absent, "done": True}

    def op_poll(self, token: str) -> dict[str, Any]:
        """05 `poll`: a Cloud Control LRO token (cloudcontrol.encode_token). An
        unknown request token is NotFound (``recover`` then identifies instead)."""
        lro = cloudcontrol.decode_token(token)
        ctx, _ = self._ctx(lro["instance"], lro["type"], tier="cloudcontrol")
        try:
            event = ctx.client("cloudcontrol").get_resource_request_status(
                RequestToken=lro["request_token"])["ProgressEvent"]
        except CloudError as exc:
            if exc.code == "RequestTokenNotFoundException":
                raise cloud_error("NotFound", exc.code, f"Cloud Control request {lro['request_token']} is unknown") \
                    from None
            raise
        return self._cc_progress(ctx, event, lro["op"], lro["identifier"], markers=lro["markers"],
                                 late_tags=lro["late_tags"], attempt=lro["attempt"])

    def _indexed(self, ctx: Ctx, driver: Driver, tags: dict[str, str]) -> list[str] | None:
        """``by_owner`` from the Tagging API's index (DX audit A5): the ARNs of the
        type's objects carrying ``tags``, from ``GetResources`` filtered on them and
        the mapping's resource type, instead of listing every object of the account
        and reading each. Only where the index is trusted for the type
        (``tagindex``: ``complete_for`` under ``BULDOZ_AWS_OWNED_TYPES``, the
        verified types against AWS, none on an emulator unless named) and the
        mapping says how an ARN becomes an identifier (``list.owned``); None
        otherwise, or when ``tag:GetResources`` is denied: the type is listed.

        Not for a search naming one address (``ADDRESS_MARKERS``: recovering a
        create whose answer was lost): the index lags fresh tag writes, and the
        object looked for was made moments ago; a type without another way to
        find it (no natural key: KMS keys) would be created twice. A stack's
        searches (observe, rebuild: store and stack only) use the index; the
        engine reads the rows they miss by identifier (observe.py), so a
        just-created object the index does not hold yet is still observed."""
        resource_type = getattr(driver, "owned_resource_type", lambda: None)()
        if resource_type is None or self.owned_types_mode is None or not tags:
            return None
        if any(k in ADDRESS_MARKERS for k in tags):
            return None
        if ctx.spec.name not in _complete_for(self.owned_types_mode):
            return None
        tagging = ctx.client("resourcegroupstaggingapi")
        arns: list[str] = []
        try:
            for page in tagging.get_paginator("get_resources").paginate(
                    TagFilters=[{"Key": k, "Values": [v]} for k, v in sorted(tags.items())],
                    ResourceTypeFilters=[resource_type], ResourcesPerPage=100):
                for item in page.get("ResourceTagMappingList") or []:
                    have = {t["Key"]: t["Value"] for t in item.get("Tags") or []}
                    if "Tags" in item and any(have.get(k) != v for k, v in tags.items()):
                        continue  # filters are ANDed by AWS; an emulator answering more is filtered here
                    arns.append(item["ResourceARN"])
        except CloudError as exc:
            if exc.error_class == "Forbidden":
                return None
            raise
        return arns

    def op_owned_types(self, instance: dict[str, Any], tags: dict[str, str]) -> dict[str, Any]:
        """05 § owned_types (proposal): the types holding objects that carry every
        ``tags`` pair (the encoded ownership markers), from one paged Tagging API
        ``GetResources`` in the backend's region, and the types that answer is
        complete for (tagindex.py). ``Invalid``/``NoTagIndex`` when switched off."""
        coverage = self.owned_types_mode
        if coverage is None:
            raise cloud_error("Invalid", "NoTagIndex", f"the tag index is off here ({tagindex.MODE_ENV})")
        index = tagindex.load()
        tagging = self.clients(instance).get("resourcegroupstaggingapi")
        found: set[str] = set()
        unmapped: list[str] = []
        try:
            for page in tagging.get_paginator("get_resources").paginate(
                    TagFilters=[{"Key": k, "Values": [v]} for k, v in sorted(tags.items())], ResourcesPerPage=100):
                for item in page.get("ResourceTagMappingList") or []:
                    have = {t["Key"]: t["Value"] for t in item.get("Tags") or []}
                    if "Tags" in item and any(have.get(k) != v for k, v in tags.items()):
                        continue  # filters are ANDed by AWS; an emulator answering more is filtered here
                    types = index.types_of(item["ResourceARN"])
                    if types is None:
                        unmapped.append(item["ResourceARN"])
                    else:
                        found |= types
        except CloudError as exc:
            if exc.error_class == "Throttled" and not exc.retry_after:
                raise cloud_error("Throttled", exc.code or "Throttled", exc.message or "",
                                  retry_after=_TAG_INDEX_RETRY_AFTER) from exc
            raise
        if unmapped:
            # an object of some type the table maps wrongly: no answer is complete
            raise cloud_error("Fatal", "UnmappedArn", f"no registry type for {len(unmapped)} tagged ARN(s), e.g. "
                              f"{', '.join(sorted(unmapped)[:3])} (buldoz_aws/tagindex.py)")
        return {"types": sorted(found), "complete_for": index.complete_for(coverage)}

    def op_find_by_token(self, instance: dict[str, Any], type: str, client_token: str) -> dict[str, Any]:  # noqa: A002
        return {"items": []}  # no client-token type in this slice

    # -- permission check (engine 18 § Checking; permissions/check.py) ----------------------

    def op_check_permissions(self, instance: dict[str, Any], principal: str,
                             batches: list[dict[str, Any]]) -> dict[str, Any]:
        """``iam:SimulatePrincipalPolicy`` for ``principal`` (an assumed-role session:
        its role, through ``iam:GetRole``), one call per planned batch, pages
        followed. A batch the simulator refuses answers ``{"error": …}``; a
        principal it cannot simulate (the root) fails the whole check."""
        from .permissions import check

        iam = self.clients(instance).get("iam")
        evaluated = principal
        session = check.session_role(principal)
        if session is not None:
            evaluated = iam.get_role(RoleName=session[2])["Role"]["Arn"]
        if not check.simulable(evaluated):
            raise cloud_error("Invalid", "NotSimulable", f"{principal}: iam:SimulatePrincipalPolicy evaluates a role, "
                              "user or group only")
        answers: list[dict[str, Any]] = []
        for batch in batches:
            params: dict[str, Any] = {"PolicySourceArn": evaluated, "ActionNames": list(batch["actions"]),
                                      "MaxItems": 1000}
            if batch["context"]:
                params["ContextEntries"] = batch["context"]
            if batch["resource"] != "*":
                params["ResourceArns"] = [batch["resource"]]
            found: list[dict[str, Any]] = []
            try:
                while True:
                    page = self._simulate(iam, params)
                    found += page.get("EvaluationResults") or []
                    if not page.get("IsTruncated"):
                        break
                    params["Marker"] = page["Marker"]
            except CloudError as exc:
                answers.append({"error": f"{exc.code}: {exc.message}"})
                continue
            answers.append({"results": found})
        return {"principal": evaluated, "answers": answers}

    @staticmethod
    def _simulate(iam: Any, params: dict[str, Any]) -> dict[str, Any]:
        """One simulator page, a throttled call tried again (the engine does not
        retry a check)."""
        delay = 0.5
        for attempt in range(4):
            try:
                return iam.simulate_principal_policy(**params)
            except CloudError as exc:
                if exc.error_class not in ("Throttled", "Transient") or attempt == 3:
                    raise
                time.sleep(max(delay, float(exc.retry_after or 0)))
                delay *= 2
        raise AssertionError("unreachable")

    # -- secret sinks (15 § Sinks): SSM SecureString ------------------------------------

    @staticmethod
    def _ssm_name(uri: str) -> str:
        scheme, _, name = uri.partition(":")
        if scheme != "ssm" or not name:
            raise cloud_error("Invalid", "UnsupportedSink", f"sink {uri!r}: only ssm:<parameter name> is supported")
        return name

    def op_put_secret(self, uri: str, value: str, tags: dict[str, str] | None = None,
                      instance: dict[str, Any] | None = None) -> dict[str, Any]:
        ssm = self.clients(instance or {}).get("ssm")
        name = self._ssm_name(uri)
        out = ssm.put_parameter(Name=name, Value=value, Type="SecureString", Overwrite=True)
        if tags:
            ssm.add_tags_to_resource(ResourceType="Parameter", ResourceId=name,
                                     Tags=[{"Key": k, "Value": _ssm_tag_value(v)} for k, v in sorted(tags.items())])
        return {"version": out["Version"]}

    def op_secret_meta(self, uri: str, instance: dict[str, Any] | None = None) -> dict[str, Any]:
        ssm = self.clients(instance or {}).get("ssm")
        name = self._ssm_name(uri)
        try:
            param = ssm.get_parameter(Name=name, WithDecryption=False)["Parameter"]  # never the value
        except Exception as exc:
            if from_botocore(exc).error_class == "NotFound":
                return {"exists": False}
            raise
        tags = ssm.list_tags_for_resource(ResourceType="Parameter", ResourceId=name).get("TagList") or []
        return {"exists": True, "version": param.get("Version"),
                "tags": {t["Key"]: _ssm_tag_value_of(t["Value"]) for t in tags}}

    def op_get_secret(self, uri: str, instance: dict[str, Any] | None = None) -> dict[str, Any]:
        """10 § Phases (`secrets`), step 12: ``ssm:<parameter>`` (SecureString,
        decrypted) or ``secretsmanager:<secret id>`` (SecretString)."""
        scheme, _, name = uri.partition(":")
        if scheme == "ssm" and name:
            param = self.clients(instance or {}).get("ssm").get_parameter(Name=name, WithDecryption=True)["Parameter"]
            return {"value": param["Value"], "version": str(param.get("Version", ""))}
        if scheme == "secretsmanager" and name:
            out = self.clients(instance or {}).get("secretsmanager").get_secret_value(SecretId=name)
            if "SecretString" not in out:
                raise cloud_error("Invalid", "BinarySecret", f"{uri}: binary secrets are not supported")
            return {"value": out["SecretString"], "version": out.get("VersionId", "")}
        raise cloud_error("Invalid", "UnsupportedSecretRef", f"secret ref {uri!r}: ssm:<name> or secretsmanager:<id>")
