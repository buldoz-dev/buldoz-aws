"""``MappedDriver``: one generic native driver interpreting a mapping file
(docs/plan/m2-native-mapping.md).

It implements the same ``Driver`` interface as the hand-written drivers
(types/base.py), so ``AwsCloud`` (cloud.py) dispatches to it unchanged: views,
read-after-write, create-only refusal, composite steps, selectors, tags on
create or after and Cloud Control all stay where they are. The driver only
turns the mapping's calls into botocore calls and the responses back into
registry-shaped properties.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from botocore import xform_name

from buldoz_provider.errors import CloudError

from .. import fanout
from ..errors import classify, cloud_error
from ..types.base import Ctx, Driver, Found, Identifier, Props, owned_tags
from . import hooks
from .expr import Packer, _empty, decode, encode, evaluate, kv_list, search, tag_pairs

OWNER_PREFIX = "buldoz:"

# The engine's deadline for the Apply this thread serves (engine 05 § apply,
# Deadline): waits and busy retries stop before it rather than outlive the
# call. Monotonic seconds; the margin leaves the answer time to arrive.
_engine = threading.local()
DEADLINE_MARGIN = 1.0
# A wait's poll answered with one of these got no answer: it is polled again (_wait).
_POLL_AGAIN = frozenset({"Throttled", "Transient"})


@contextmanager
def call_deadline(at: float | None) -> Iterator[None]:
    """Run the calls of this thread under the engine's deadline ``at``
    (``time.monotonic()`` seconds; None: no deadline)."""
    previous = getattr(_engine, "at", None)
    _engine.at = at
    try:
        yield
    finally:
        _engine.at = previous


def _engine_deadline() -> float | None:
    at = getattr(_engine, "at", None)
    return None if at is None else at - DEADLINE_MARGIN


# Reads of the listed objects in flight per listing (generic.py's READ_CONCURRENCY for
# Cloud Control): an account's 300 queues read one after the other took 2.7 s of a
# 4.3 s plan (DX audit A5).
READ_CONCURRENCY = 8


def _each[T, R](items: Sequence[T], fn: Callable[[T], R]) -> list[R]:
    """``fn`` over ``items``, ``READ_CONCURRENCY`` at a time, results in order; the
    first failure stops the reads not started and raises (fanout.py). The workers
    run under this thread's engine deadline, in copies of its context (progress)."""
    at = getattr(_engine, "at", None)

    def run(item: T) -> R:
        with call_deadline(at):
            return fn(item)

    return fanout.each(items, run, READ_CONCURRENCY)


def _calls(spec: Any) -> list[dict[str, Any]]:
    if spec is None:
        return []
    return list(spec) if isinstance(spec, list) else [spec]


def _truthy(value: Any) -> bool:
    return not _empty(value) and value is not False


def _whole_set(current: Mapping[str, str], wanted: Mapping[str, str]) -> dict[str, str]:
    """The full tag set to put through a whole-set tag API: the current tags (a
    foreign one survives, 03) with ``wanted`` over them. AWS's own ``aws:`` tags
    are never sent: no caller may write them (S3 refuses the whole set)."""
    return {k: v for k, v in {**current, **wanted}.items() if not k.startswith("aws:")}


def _key(value: Any) -> Any:
    """Hashable form of a collection item (strings stay strings)."""
    return value if isinstance(value, str | int | float | bool) else json.dumps(value, sort_keys=True)


class MappedDriver(Driver):
    def __init__(self, doc: Mapping[str, Any], source: str = ""):
        self.doc = doc
        self.source = source
        self.type_name = doc["type"]
        self.service = doc["service"]
        self.codecs: dict[str, str] = dict(doc.get("codecs") or {})
        self.errors: dict[str, str] = dict(doc.get("errors") or {})
        self.gone = set(doc.get("gone") or [])
        self.entries: list[dict[str, Any]] = list(doc.get("update") or [])
        self.settle = doc.get("settle")

    def __repr__(self) -> str:
        return f"MappedDriver({self.type_name}, {self.source})"

    # -- contexts ------------------------------------------------------------------------

    def _env(self, ctx: Ctx, **values: Any) -> dict[str, Any]:
        return {"instance": {"partition": "aws", **ctx.instance}, **values}

    def _lets(self, env: dict[str, Any]) -> dict[str, Any]:
        for name, spec in (self.doc.get("let") or {}).items():
            env[name] = evaluate(spec, env)
        return env

    def _id_env(self, ctx: Ctx, identifier: Identifier, **values: Any) -> dict[str, Any]:
        return self._lets(self._env(ctx, id=dict(identifier), **values))

    # -- calls -----------------------------------------------------------------------------

    def _remap(self, exc: CloudError, spec: Mapping[str, Any]) -> CloudError:
        """Per-call, then per-type, error-code meaning (05 classes) over errors.py's table."""
        error_class = (spec.get("errors") or {}).get(exc.code) or self.errors.get(exc.code)
        if error_class and error_class != exc.error_class:
            return CloudError({**(exc.raw or {}), "class": error_class})
        return exc

    def _invoke(self, ctx: Ctx, spec: Mapping[str, Any], params: dict[str, Any]) -> Any:
        client = ctx.client(spec.get("service") or self.service)
        method = xform_name(spec["op"])
        items = spec.get("items")
        try:
            if items is None:
                out = getattr(client, method)(**params)
                out.pop("ResponseMetadata", None)
                return out
            if not client.can_paginate(method):
                return search(items, getattr(client, method)(**params)) or []
            if spec.get("page_size"):
                params = {**params, "PaginationConfig": {"PageSize": spec["page_size"]}}
            found: list[Any] = []
            for page in client.get_paginator(method).paginate(**params):
                found.extend(search(items, page) or [])
            return found
        except CloudError as exc:
            optional = spec.get("optional")
            if optional is not None and (exc.code in optional or (
                    exc.error_class == "NotFound" and exc.code not in self.gone)):
                return None  # the sub-resource is not configured: "unset", not "gone"
            raise self._remap(exc, spec) from None

    def _pages(self, ctx: Ctx, spec: Mapping[str, Any], env: Mapping[str, Any]) -> Iterator[list[Any]]:
        """``for_each`` source: the items of each page of a list call, or the evaluated
        ``values`` (one page, no call: the targets a mapping already knows, an SQS
        policy's queues)."""
        if "values" in spec:
            values = evaluate(spec["values"], env)
            if values is not None and not isinstance(values, list):
                raise cloud_error("Fatal", "TypeError", f"{self.type_name}: for_each.values is not a list: {values!r}")
            yield values or []
            return
        client = ctx.client(spec.get("service") or self.service)
        method = xform_name(spec["op"])
        params = evaluate(spec.get("params") or {}, env) or {}
        try:
            if client.can_paginate(method):
                for page in client.get_paginator(method).paginate(**params):
                    yield search(spec["items"], page) or []
            else:
                yield search(spec["items"], getattr(client, method)(**params)) or []
        except CloudError as exc:
            raise self._remap(exc, spec) from None

    def call(self, ctx: Ctx, spec: Mapping[str, Any], env: dict[str, Any]) -> Any:
        """One mapping call: a hook, a for-each, or one API call (retried as declared)."""
        if "when" in spec and not _truthy(evaluate(spec["when"], env)):
            return None
        if "hook" in spec:
            return hooks.HOOKS[spec["hook"]](self, ctx, env, spec.get("args") or {})
        if "for_each" in spec:  # the results, each beside its item: [{item, out}] (bound by `as`)
            results: list[dict[str, Any]] = []
            for page in self._pages(ctx, spec["for_each"], env):
                if spec.get("batch"):
                    if page:
                        results.append({"items": page, "out": self._once(ctx, spec, {**env, "items": page})})
                else:
                    for item in page:
                        results.append({"item": item, "out": self._once(ctx, spec, {**env, "item": item})})
            return results
        result = self._once(ctx, spec, env)
        if "wait" in spec:
            scope = {**env, "out": result, **({spec["as"]: result} if "as" in spec else {})}
            try:
                self._wait(ctx, spec["wait"], scope)
            except CloudError as exc:
                if getattr(exc, "wait_failed", False):
                    exc.out = result  # what the call answered: create rolls back from it
                raise
        return result

    def _wait(self, ctx: Ctx, spec: Mapping[str, Any], env: Mapping[str, Any]) -> None:
        """``wait``: poll ``call`` (bound as ``poll``; a NotFound binds ``null``) until
        ``until`` holds — the first poll at once, then backing off from ``delay`` to
        ``max_delay``. With ``in_row``, ``until`` must hold on that many polls in a row,
        ``delay`` apart (an API whose replicas answer the old and the new state in turn:
        one poll showing the change proves nothing); a poll where it does not starts
        the count again. ``fail_if`` holding fails with ``fail_class`` (default Invalid),
        ``code`` and ``message``; no answer within ``timeout`` seconds, or before the
        engine's deadline (``call_deadline``), is ``OperationInProgress`` (05: the
        object may exist, not yet settled; the engine retries or looks for it).

        A poll answered ``Throttled`` or ``Transient`` is no answer: polled again after
        the pause (at least the error's ``retry_after``), never raised. The call it
        follows succeeded, so the object exists: a create raising ``Throttled`` here
        would tell the engine nothing was made, and its re-sent create would meet the
        object (real AWS, run of 12-19: Lambda's shared control-plane quota throttled
        an event source mapping's ``GetEventSourceMapping`` poll; the re-sent create
        answered ResourceConflictException "already exists")."""
        timeout = float(spec.get("timeout", 300))
        deadline = time.monotonic() + timeout
        engine = _engine_deadline()
        cut = engine is not None and engine < deadline
        if cut:
            deadline = engine
        delay, max_delay = float(spec.get("delay", 1)), float(spec.get("max_delay", 5))
        every, in_row, held = delay, int(spec.get("in_row", 1)), 0
        while True:
            try:
                poll = self._once(ctx, spec["call"], env)
            except CloudError as exc:
                if exc.error_class in _POLL_AGAIN:  # no answer: neither until nor fail_if is judged
                    held = 0
                    pause, delay = max(delay, float(exc.retry_after or 0)), min(delay * 2, max_delay)
                    if time.monotonic() + pause > deadline:
                        when = "at the engine's deadline" if cut else f"after {timeout:g} s"
                        raise cloud_error("OperationInProgress", "WaitTimeout",
                                          f"{self.type_name}: {spec['until']} unknown {when} (last poll: "
                                          f"{exc.error_class} {exc.code}: {exc.message})") from None
                    time.sleep(pause)
                    continue
                if exc.error_class != "NotFound":
                    raise
                poll = None
            scope = {**env, "poll": poll}
            if "fail_if" in spec and _truthy(evaluate(spec["fail_if"], scope)):
                failed = cloud_error(spec.get("fail_class") or "Invalid", evaluate(spec.get("code"), scope) or "WaitFailed",
                                     evaluate(spec.get("message"), scope) or f"{self.type_name}: {spec['fail_if']}")
                failed.wait_failed = True  # the object is unusable: a create rolls it back
                raise failed
            if _truthy(evaluate(spec["until"], scope)):
                held += 1
                if held >= in_row:
                    return
                pause = every  # the next poll of the row
            else:
                held = 0
                pause, delay = delay, min(delay * 2, max_delay)
            if time.monotonic() + pause > deadline:
                when = "at the engine's deadline" if cut else f"after {timeout:g} s"
                state = f"held {held} of {in_row} polls in a row" if held else "still false"
                raise cloud_error("OperationInProgress", "WaitTimeout",
                                  f"{self.type_name}: {spec['until']} {state} {when}")
            time.sleep(pause)

    def _once(self, ctx: Ctx, spec: Mapping[str, Any], env: Mapping[str, Any]) -> Any:
        params = evaluate(spec.get("params") or {}, env) or {}
        retry = spec.get("retry")
        if not retry:
            result = self._invoke(ctx, spec, params)
        else:
            attempts, delay = int(retry.get("attempts", 5)), float(retry.get("delay", 0.5))
            for attempt in range(attempts):
                try:
                    result = self._invoke(ctx, spec, params)
                    break
                except CloudError as exc:
                    engine = _engine_deadline()
                    words = retry.get("message")  # only the failures whose message says so
                    if exc.error_class not in retry["classes"] or attempt == attempts - 1 or (
                            words is not None and words.lower() not in (exc.message or "").lower()) or (
                            engine is not None and time.monotonic() + delay > engine):
                        raise
                time.sleep(delay)
                delay = min(delay * 2, float(retry.get("max_delay", 8)))
        return self._checked(spec, result, env)

    def _checked(self, spec: Mapping[str, Any], result: Any, env: Mapping[str, Any]) -> Any:
        """``match`` (pick the item answering to the identifier) and ``absent_if``
        (an object the API still answers for but that is gone: deleted, pending deletion)."""
        code = spec.get("not_found") or "NotFound"
        if "fail" in spec:  # an answer the type cannot take (two rules where it is one)
            fail = spec["fail"]
            scope = {**env, "out": result}
            if _truthy(evaluate(fail["if"], scope)):
                failed = str(evaluate(fail.get("code"), scope) or "Unexpected")
                raise cloud_error(classify(failed) if fail.get("classify") else fail.get("class") or "Invalid", failed,
                                  evaluate(fail.get("message"), scope) or f"{self.type_name}: {fail['if']}")
        if "match" in spec:
            want = evaluate(spec["match"], env) or {}
            result = next((i for i in result or [] if all(i.get(k) == v for k, v in want.items())), None)
            if result is None:
                raise cloud_error("NotFound", code, f"{self.type_name} {want} not found")
        if "absent_if" in spec and result is not None:
            scope = {**env, spec["as"]: result} if "as" in spec else {**env, "out": result}
            if _truthy(evaluate(spec["absent_if"], scope)):
                raise cloud_error("NotFound", code, f"{self.type_name} {dict(env.get('id') or {})} is gone")
        return result

    def run(self, ctx: Ctx, spec: Any, env: dict[str, Any]) -> Any:
        result = None
        for call in _calls(spec):
            result = self.call(ctx, call, env)
            if "as" in call:
                env[call["as"]] = result
        return result

    # -- create ------------------------------------------------------------------------------

    def _omit(self, props: Props) -> Props:
        """``create.omit``: properties the create API refuses in some combinations
        (SQS/SNS reject ``FifoQueue=false`` on standard queues)."""
        props = dict(props)
        for rule in (self.doc.get("create") or {}).get("omit") or []:
            if not _truthy(evaluate(rule["unless"], {"props": props})):
                for prop in rule["props"]:
                    props.pop(prop, None)
        return props

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        return self._create(ctx, props, tags, client_token)[0]

    def create_generated(self, ctx: Ctx, props: Props, tags: dict[str, str] | None,
                         client_token: str | None) -> tuple[Identifier, Props]:
        """``create``, and the ``create.generated`` values (evaluated over ``out``, ``null``
        ones left out): sensitive attributes the create answers once and no read gives
        back (IAM ``SecretAccessKey``). The caller hands them to the engine, which seals
        them (15 § Storage classes, generated); they are never logged here."""
        identifier, env = self._create(ctx, props, tags, client_token)
        values = evaluate(self.doc["create"].get("generated") or {}, env) or {}
        return identifier, {k: v for k, v in values.items() if v is not None}

    def _create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None,
                client_token: str | None) -> tuple[Identifier, dict[str, Any]]:
        spec = self.doc["create"]
        props = {k: v for k, v in self._omit(props).items() if v is not None}
        wire = {k: encode(self.codecs, k, v) for k, v in props.items()}
        env = self._env(ctx, props=props, wire=wire, tags=dict(tags) if tags else None,
                        tags_kv=kv_list(tags) if tags else None, client_token=client_token)
        env["__packer__"] = Packer(wire)
        existing = spec.get("returns_existing")
        if existing and "before" in existing and _truthy(evaluate(existing["before"], env)):
            self._check_not_foreign(ctx, evaluate(spec["identifier"], env), tags, existing, before=True)
        try:
            env["out"] = self.run(ctx, spec["call"], env)
        except CloudError as exc:
            if getattr(exc, "wait_failed", False):
                raise self._rolled_back(ctx, spec, env, exc) from None
            raise
        identifier = evaluate(spec["identifier"], env)
        if existing and "before" not in existing:
            self._check_not_foreign(ctx, identifier, tags, existing)
        if not ctx.spec.steps:  # composites: the engine runs the other steps itself
            current: Props = {}
            for entry in self.entries:
                if entry.get("after_create"):
                    changes = {k: props[k] for k in entry["covers"] if props.get(k) is not None}
                    if changes:
                        self._apply_entry(ctx, entry, identifier, current, changes, "create")
        return identifier, env

    def _rolled_back(self, ctx: Ctx, spec: Mapping[str, Any], env: dict[str, Any], exc: CloudError) -> CloudError:
        """The object was created, then its wait reached a failure state (a
        Lambda function ``State: Failed``). Engine 05 § apply (definite errors):
        a create answering an error leaves no object, else the engine's next
        attempt finds it carrying our markers and records it as created. Delete
        it; a delete that fails is named in the error."""
        env["out"] = getattr(exc, "out", None)
        try:
            identifier = evaluate(spec["identifier"], env)
            self.delete(ctx, identifier)
        except CloudError as gone:
            if gone.error_class == "NotFound":
                return exc
            return cloud_error(exc.error_class, exc.code, f"{exc.message} (the failed {self.type_name} could not be "
                               f"deleted, it is left behind: {gone.code}: {gone.message})")
        return exc

    def plan_identifier(self, instance: dict[str, Any], desired: Props) -> Identifier | None:
        """``create.identifier`` when it needs only the desired properties and the
        instance (no ``out``): the identity is then known at plan (05 identify PLAN)."""
        env = {"instance": {"partition": "aws", **instance}, "props": dict(desired)}
        identifier = evaluate(self.doc["create"]["identifier"], env)
        if not identifier or any(v is None for v in identifier.values()) or \
                set(identifier) != set(self.doc["create"]["identifier"]):
            return None
        return identifier

    def _check_not_foreign(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str] | None,
                           rule: Mapping[str, Any], before: bool = False) -> None:
        """The create API answered with an existing object instead of failing (SQS
        CreateQueue, SNS CreateTopic: same name). Only a retry of our own create may
        land there — its ownership markers then match; anything else is foreign and
        surfaces as AlreadyExists (adoption is explicit), never claimed.

        ``before``: the check runs ahead of the create call, because that call
        answers success on an existing object *and changes it* (S3 CreateBucket in
        us-east-1 rewrites the tags): an object that is not there passes; one that
        is there passes only with our markers (none to compare: never)."""
        wanted = {k: v for k, v in (tags or {}).items() if k.startswith(OWNER_PREFIX)}
        if not wanted and not before:
            return
        env = self._id_env(ctx, identifier)
        wanted_calls = set(rule.get("read") or [])
        try:
            for call in self.doc["read"]["calls"]:
                if call.get("as") in wanted_calls:
                    env[call["as"]] = self.call(ctx, call, env)
        except CloudError as exc:
            # nothing there: the create makes it; not ours to read (another account's
            # bucket): the create answers for it (BucketAlreadyExists)
            if before and exc.error_class in ("NotFound", "Forbidden"):
                return
            raise
        tag_prop = ctx.spec.tag_property
        existing = tag_pairs(evaluate(self.doc["read"]["properties"][tag_prop], env))
        if not wanted or any(existing.get(k) != v for k, v in wanted.items()):
            raise cloud_error("AlreadyExists", rule.get("code") or "AlreadyExists",
                              f"{self.type_name} {identifier} already exists and is not owned by this address")

    # -- read / list ----------------------------------------------------------------------

    def _read_env(self, ctx: Ctx, identifier: Identifier | None, seed: tuple[str, Any] | None = None,
                  known: Mapping[str, Any] | None = None) -> dict:
        """The read's context: its calls' answers by ``as``. ``seed``: the listed
        item standing for one call (``list.as``); ``known``: answers already read
        (a listing's ``tag_reads``), not asked again."""
        spec = self.doc["read"]
        env = self._env(ctx, id=dict(identifier or {}))
        if seed:
            env[seed[0]] = seed[1]
            env["id"] = evaluate(spec["identifier"], env)
        self._lets(env)
        skip = set(known or ()) | ({seed[0]} if seed else set())
        env.update(known or {})
        for call in spec["calls"]:
            if call.get("as") in skip:
                continue
            result = self.call(ctx, call, env)
            if "as" in call:
                env[call["as"]] = result
        return env

    def _found(self, env: Mapping[str, Any]) -> Found:
        spec = self.doc["read"]
        props: Props = {}
        unpack = spec.get("unpack")
        if unpack:
            source = evaluate(unpack["from"], env) or {}
            props.update({p: source[p] for p in unpack["props"] if p in source})
        for prop, value in (spec.get("properties") or {}).items():
            props[prop] = evaluate(value, env)
        props = {k: decode(self.codecs, k, v) for k, v in props.items()}
        props = {k: v for k, v in props.items() if v is not None}
        created = evaluate(spec["created_at"], env) if "created_at" in spec else None
        return Found(evaluate(spec["identifier"], env), props, created)

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        return self._found(self._read_env(ctx, identifier))

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        if not self.doc.get("list"):
            yield from super().list_all(ctx)
            return
        yield from self._list(ctx)

    def _selector(self, name: str) -> Mapping[str, Any] | None:
        """``list.params.<selector>``: params the list call takes to serve that selector
        server-side (EC2 filters), with ``ids`` / ``tags`` / ``parent_id`` in context."""
        return ((self.doc.get("list") or {}).get("params") or {}).get(name)

    def read_many(self, ctx: Ctx, identifiers: list[Identifier]) -> tuple[list[Found], list[Identifier]]:
        params = self._selector("by_ids")
        if params is None:
            return super().read_many(ctx, identifiers)
        if not identifiers:
            return [], []
        found = list(self._list(ctx, params, ids=[dict(i) for i in identifiers]))  # absent ids don't come back
        seen = [f.identifier for f in found]
        return found, [i for i in identifiers if dict(i) not in seen]

    def list_tagged(self, ctx: Ctx, tags: dict[str, str]) -> Iterator[Found]:
        params = self._selector("by_owner")
        if params is not None:
            yield from self._list(ctx, params, tags=dict(tags))  # observe.tag_filter: server
            return
        spec = self.doc.get("list") or {}
        if not spec.get("tag_reads"):
            yield from super().list_tagged(ctx, tags)
            return

        # observe.tag_filter: client, the tags first (DX audit A5): an account's other
        # objects cost their tag reads only, not a full read each; the owner's
        # objects are read in full without asking for their tags again
        def carries(scope: dict[str, Any]) -> dict[str, Any] | None:
            try:
                env = self._listed_env(ctx, spec, scope, spec["tag_reads"])
            except CloudError as exc:
                if exc.error_class == "NotFound":
                    return None  # gone between list and read
                if exc.error_class == "Forbidden":
                    return {}  # the full read decides (``unreadable``)
                raise
            if not all(self._tags_in(ctx, env).get(k) == v for k, v in tags.items()):
                return None
            return {name: env[name] for name in spec["tag_reads"] if name in env}

        for found in self._list(ctx, keep=carries):
            current = owned_tags(ctx.spec, found.properties)
            if all(current.get(k) == v for k, v in tags.items()):
                yield found

    def owned_resource_type(self) -> str | None:
        """``list.owned.resource_type``: the type can serve ``by_owner`` from the
        Tagging API's index (``read_owned``); None when it cannot."""
        return ((self.doc.get("list") or {}).get("owned") or {}).get("resource_type")

    def read_owned(self, ctx: Ctx, arns: list[str], tags: dict[str, str]) -> list[Found]:
        """``by_owner`` from the ARNs the Tagging API answered for ``tags``
        (``list.owned``): each ARN to its identifier, then a full read; an object
        gone, or no longer carrying the tags (the index lags), is left out."""
        spec = self.doc["list"]["owned"]

        def one(arn: str) -> Found | None:
            env = self._env(ctx, arn=arn)
            try:
                if "call" in spec:
                    env["out"] = self.run(ctx, spec["call"], env)
                found = self.read(ctx, evaluate(spec["identifier"], env))
            except CloudError as exc:
                if exc.error_class == "NotFound":
                    return None
                raise
            current = owned_tags(ctx.spec, found.properties)
            return found if all(current.get(k) == v for k, v in tags.items()) else None

        return [f for f in _each(arns, one) if f is not None]

    def children(self, ctx: Ctx, parent_id: str) -> Iterator[Found]:
        params = self._selector("children_of")
        if params is None:
            yield from super().children(ctx, parent_id)
            return
        yield from self._list(ctx, params, parent_id=parent_id)

    def _list(self, ctx: Ctx, params: Mapping[str, Any] | None = None,
              keep: Callable[[dict[str, Any]], Mapping[str, Any] | None] | None = None,
              **values: Any) -> Iterator[Found]:
        """The list call, then a read of each listed object, ``READ_CONCURRENCY`` at a
        time, in order; ``keep`` (a listed object's scope) skips objects before their
        read (None), or answers the read calls it already made (by ``as``)."""
        spec = self.doc["list"]
        env = self._env(ctx, **values)
        call = spec["call"]
        if params:
            call = {**call, "params": {**(call.get("params") or {}), **params}}
        result = self.call(ctx, call, env)
        if "items" in spec:  # the items inside the call's result (a batched for_each: "[].out[]")
            result = search(spec["items"], result)
        scopes = [{**env, "item": item} for item in result or []]
        if "where" in spec:
            scopes = [s for s in scopes if _truthy(evaluate(spec["where"], s))]

        def one(scope: dict[str, Any]) -> Found | None:
            known = keep(scope) if keep is not None else None
            if keep is not None and known is None:
                return None
            try:
                if "as" in spec:
                    found = self._found(self._read_env(ctx, None, seed=(spec["as"], scope["item"]), known=known))
                else:
                    found = self._found(self._read_env(ctx, evaluate(spec["identifier"], scope), known=known))
            except CloudError as exc:
                if exc.error_class == "NotFound":
                    return None  # gone between list and read
                if exc.error_class == "Forbidden" and "unreadable" in spec and not self._marked(ctx, spec, scope):
                    return None  # a foreign object we may not read (a key or resource policy)
                raise
            if "created_at" in spec:
                found.created_at = evaluate(spec["created_at"], scope)
            return found

        for found in _each(scopes, one):
            if found is not None:
                yield found

    def _listed_tags(self, ctx: Ctx, spec: Mapping[str, Any], scope: dict[str, Any], calls: list[str]) -> dict[str, str]:
        """A listed object's tags, through the read calls ``calls`` alone."""
        return self._tags_in(ctx, self._listed_env(ctx, spec, scope, calls))

    def _tags_in(self, ctx: Ctx, env: Mapping[str, Any]) -> dict[str, str]:
        """The tag property evaluated in a read's context."""
        return tag_pairs(evaluate(self.doc["read"]["properties"].get(ctx.spec.tag_property or ""), env))

    def _listed_env(self, ctx: Ctx, spec: Mapping[str, Any], scope: dict[str, Any], calls: list[str]) -> dict[str, Any]:
        """A listed object's read context with the read calls ``calls`` alone made."""
        if "as" in spec:
            env = {**scope, spec["as"]: scope["item"]}
            env["id"] = evaluate(self.doc["read"]["identifier"], env)
        else:
            env = self._env(ctx, id=evaluate(spec["identifier"], scope))
        self._lets(env)
        wanted = set(calls)
        for call in self.doc["read"]["calls"]:
            if call.get("as") in wanted:
                env[call["as"]] = self.call(ctx, call, env)
        return env

    def _marked(self, ctx: Ctx, spec: Mapping[str, Any], scope: dict[str, Any]) -> bool:
        """Might a listed object whose full read is Forbidden be ours? Read through
        the ``unreadable`` calls alone (its tags): ours when they carry ownership
        markers. Tags that cannot be read either count as ours (the listing then
        fails as before): skipping them would hide every object of the type from
        an owner search when the caller lacks a permission, and the engine would
        create them again."""
        try:
            tags = self._listed_tags(ctx, spec, scope, spec["unreadable"])
        except CloudError as exc:
            if exc.error_class == "NotFound":
                return False  # gone meanwhile
            if exc.error_class == "Forbidden":
                return True
            raise
        return any(k.startswith((OWNER_PREFIX, "buldoz-")) for k in tags)



    def find_by_natural_key(self, ctx: Ctx, keys: list[Props]) -> list[Found]:
        """``lookup``: one call per key gives the identifier, then a full read
        (a key no object answers to is skipped). Without it, the default listing."""
        spec = self.doc.get("lookup")
        if not spec:
            return super().find_by_natural_key(ctx, keys)
        out: dict[str, Found] = {}
        listing = self.doc.get("list") or {}
        for key in keys:
            env = self._env(ctx, key=dict(key))
            try:
                env["out"] = self.run(ctx, spec["call"], env)
                identifier = evaluate(spec["identifier"], env)
                try:
                    found = self.read(ctx, identifier)
                except CloudError as exc:
                    # an object of that name whose full read is denied (``list.unreadable``):
                    # its tags alone; not ours, it is answered as such (the engine says
                    # AlreadyExists), ours or tags unreadable, the read's error stands
                    if exc.error_class != "Forbidden" or not listing.get("unreadable"):
                        raise
                    found = self._foreign(ctx, identifier, dict(key), listing["unreadable"], exc)
            except CloudError as exc:
                if exc.error_class != "NotFound":
                    raise
                continue
            if self.matches(found, key):
                out.setdefault(json.dumps(found.identifier, sort_keys=True), found)
        return list(out.values())

    def _foreign(self, ctx: Ctx, identifier: Identifier, key: Props, calls: list[str], denied: CloudError) -> Found:
        """An object found by its natural key whose full read is Forbidden: its tags
        through ``calls`` alone. Without ownership markers it is answered with its key
        and tags (another's object); else ``denied`` is raised."""
        env = self._id_env(ctx, identifier)
        try:
            for call in self.doc["read"]["calls"]:
                if call.get("as") in calls:
                    env[call["as"]] = self.call(ctx, call, env)
        except CloudError:
            raise denied from None
        prop = ctx.spec.tag_property
        value = evaluate(self.doc["read"]["properties"].get(prop or ""), env) if prop else None
        if any(k.startswith((OWNER_PREFIX, "buldoz-")) for k in tag_pairs(value)):
            raise denied
        return Found(dict(identifier), {**key, **({prop: value} if prop and value is not None else {})})

    # -- update -------------------------------------------------------------------------------

    def _apply_entry(self, ctx: Ctx, entry: Mapping[str, Any], identifier: Identifier, current: Props,
                     changes: Props, mode: str) -> None:
        """Run one update entry for its covered properties that change.

        ``mode``: ``update`` (a patch: ``None`` = back to the registry default),
        ``step`` (a composite step: the full covered values, absent = reset) or
        ``create`` (``after_create``: the values set at create)."""
        props = dict(current)
        effective: Props = {}
        wire: dict[str, Any] = {}
        base = self._id_env(ctx, identifier, current=current)
        cleared = entry.get("cleared")
        for key, value in changes.items():
            if value is None and mode == "update":
                value = ctx.spec.meta(key).get("default")
            props[key] = value
            if value is None and cleared is not None:
                raw = cleared.get(key) if isinstance(cleared, Mapping) else cleared
                raw = evaluate(raw, base)
                effective[key] = wire[key] = raw
            else:
                effective[key] = value
                wire[key] = encode(self.codecs, key, value)
        env = {**base, "props": props, "patch": effective, "wire": wire, "__packer__": Packer(wire)}

        if "add" in entry or "remove" in entry:
            (key,) = entry["covers"]

            def keyed(items: Any) -> dict[Any, Any]:
                if "key" not in entry:
                    return {_key(v): v for v in items or []}
                return {_key(evaluate(entry["key"], {**env, "item": v})): v for v in items or []}

            want, have = keyed(props.get(key)), keyed(current.get(key))
            for k in sorted(set(have) - set(want)):
                self.run(ctx, entry.get("remove"), {**env, "item": have[k]})
            for k in sorted(want):  # new, or (keyed) changed: `add` upserts
                if k not in have or _key(want[k]) != _key(have[k]):
                    self.run(ctx, entry.get("add"), {**env, "item": want[k]})
            return
        if entry.get("per_property"):
            for key in changes:
                self.run(ctx, entry["call"], {**env, "name": key, "value": wire[key]})
            return
        # Nothing left to send: the unset call when there is something to unset (a
        # patch back to "no value", a composite step whose property was removed). An
        # entry that declares its own `settle` covers a sub-resource whose reads trail
        # its writes: in a step, `current` cannot tell it is already gone, so its unset
        # always runs (S3 lifecycle rules: reads flap between the rules and
        # NoSuchLifecycleConfiguration for minutes; the read before the removal's step
        # answered none 30 s to 2 min after the put, so DeleteBucketLifecycle was never
        # sent: CloudTrail, the three failed runs of 12-23).
        if all(_empty(v) for v in effective.values()) and ("unset" in entry or mode != "update"):
            lagging = mode == "step" and bool(entry.get("settle"))
            if "unset" in entry and (lagging or any(not _empty(current.get(k)) for k in changes)):
                self.run(ctx, entry["unset"], env)
            return
        self.run(ctx, entry["call"], env)

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        covered = {p for entry in self.entries for p in entry["covers"]}
        refused = sorted(set(patch) - covered)
        if refused:
            raise cloud_error("Invalid", "NotUpdatable", f"{self.type_name}: no update call for {refused}")
        for entry in self.entries:
            changes = {k: patch[k] for k in entry["covers"] if k in patch}
            if changes:
                self._apply_entry(ctx, entry, identifier, current.properties, changes, "update")

    def update_step(self, ctx: Ctx, identifier: Identifier, step: str, props: Props, current: Found) -> None:
        steps = {s["name"]: {p[0] for p in s.get("covers") or []} for s in ctx.spec.steps}
        if step not in steps:
            raise cloud_error("Invalid", "UnknownStep", f"{self.type_name} has no step {step!r}")
        tag_prop = ctx.spec.tag_property
        if tag_prop in props and "tag" not in (self.doc.get("tags") or {"tag": None}):
            # a whole-set tag API (S3 PutBucketTagging) as a step: foreign tags survive (03)
            props = {**props, tag_prop: kv_list(_whole_set(self._tags_of(ctx, current), tag_pairs(props[tag_prop])))}
        for entry in self.entries:
            keys = [k for k in entry["covers"] if k in steps[step]]
            if keys:
                self._apply_entry(ctx, entry, identifier, current.properties, {k: props.get(k) for k in keys}, "step")

    # -- delete -------------------------------------------------------------------------------

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        self.run(ctx, self.doc["delete"], self._id_env(ctx, identifier))

    def delete_step(self, ctx: Ctx, identifier: Identifier, step: str) -> None:
        steps = self.doc.get("delete_steps") or {}
        if step not in steps:
            raise cloud_error("Invalid", "UnknownStep", f"{self.type_name} has no delete step {step!r}")
        self.run(ctx, steps[step], self._id_env(ctx, identifier))

    # -- tags -----------------------------------------------------------------------------------

    def _tags_spec(self) -> Mapping[str, Any]:
        spec = self.doc.get("tags")
        if not spec:
            raise cloud_error("Invalid", "TagsUnsupported", f"{self.type_name} has no tags")
        return spec

    @staticmethod
    def _tags_of(ctx: Ctx, found: Found) -> dict[str, str]:
        return tag_pairs(found.properties.get(ctx.spec.tag_property))

    def _current_tags(self, ctx: Ctx, identifier: Identifier) -> dict[str, str]:
        return self._tags_of(ctx, self.read(ctx, identifier))

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        spec = self._tags_spec()
        if "tag" not in spec:  # whole-set API: merge into the current set (S3 PutBucketTagging)
            tags = _whole_set(self._current_tags(ctx, identifier), tags)
        env = self._id_env(ctx, identifier, tags=dict(tags), tags_kv=kv_list(tags))
        self.run(ctx, spec.get("tag") or spec["replace"], env)

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        spec = self._tags_spec()
        if "untag" in spec:
            self.run(ctx, spec["untag"], self._id_env(ctx, identifier, keys=list(keys)))
            return
        kept = {k: v for k, v in _whole_set(self._current_tags(ctx, identifier), {}).items() if k not in keys}
        env = self._id_env(ctx, identifier, tags=kept, tags_kv=kv_list(kept))
        self.run(ctx, spec["replace"] if kept else spec["clear"], env)

    def matches(self, found: Found, key: Props) -> bool:
        """``by_natural_key``: the engine sends the key's top-level properties whole;
        ``natural_key`` (expressions over properties) compares inside them (a budget's
        ``Budget.BudgetName``, not its limit)."""
        paths = self.doc.get("natural_key")
        if not paths:
            return super().matches(found, key)
        wanted = [evaluate(p, key) for p in paths]
        return all(w is not None for w in wanted) and wanted == [evaluate(p, found.properties) for p in paths]

    # -- Cloud Control (M3) ---------------------------------------------------------------------

    def cc_desired(self, ctx: Ctx, props: Props, tags: dict[str, str] | None) -> Props:
        return super().cc_desired(ctx, self._omit(props), tags)
