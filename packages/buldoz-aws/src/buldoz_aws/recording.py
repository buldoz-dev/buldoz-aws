"""Recorded exchanges (docs/plan/aws-coverage.md § Recorded real-AWS exchanges).

With ``BULDOZ_AWS_RECORD=<dir>`` the provider writes down every AWS call it
makes for a test: the provider operation (``create``, ``read``…) with its
inputs and outcome, and each AWS call made under it with the parameters sent
and the parsed answer (or the error code and message). The offline replay
(conformance/real-exchanges) answers the mapping from those files and checks
that it sends the same calls and reaches the same outcome.

Who is recording what: ``BULDOZ_AWS_RECORD_CONTEXT`` names a JSON file the test
harness rewrites around each test (conformance/aws/conftest.py)::

    {"key": "<spool key>", "test": "<node id>", "types": ["aws:AWS::SQS::Queue", ...],
     "accounts": ["<12 digits>"]}

An operation on a type outside ``types`` (or with no context) is not recorded:
an engine run's rebuild lists every type of the account.

Writing, in two stages, never with a secret:

1. The provider process (``Recorder``): each operation, once finished, is
   scrubbed (``scrub_call``: botocore's ``sensitive`` trait; ``scrub_tree``:
   the deny list, the account IDs, the endpoint), checked (``problems``) and
   written as one file of ``<dir>/.spool/<key>/``; a refused operation leaves
   only a ``.refused`` file naming what was found, never the value.
2. The test process (``finalize``), after the test passed: the operations of
   every provider process it started, in order, become one file
   ``<dir>/<Service>/<Type>/<test>.jsonl`` with stable placeholders
   (``Normalizer``) and are checked again; any refusal writes nothing and
   raises ``Refused``.

File format (one JSON object per line; ``FORMAT``):

* line 1, ``{"kind": "header", "format": 1, "source": "floci" | "aws", "test",
  "type", "types", "region", "owned_types", "mappings": {type: sha256}}``;
* per provider operation, in order, ``{"kind": "op", "n", "proc", "op",
  "input", "result" | "error": {"class", "code", "message"}}``, then its calls
  in their order of issue: ``{"kind": "call", "n", "service", "operation",
  "params", "output" | "error": {"code", "message", "http_status"} |
  "sdk_error": "<botocore exception>"}``.

Values are in the mapping vectors' JSON form (``{"$timestamp": ISO}``,
``{"$bytes": base64}``); placeholders: ``<sensitive>``, ``<acct>``,
``<endpoint>``, and same-shape stand-ins for timestamps and generated IDs
(``Normalizer``).
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import copy
import datetime as dt
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

RECORD_ENV = "BULDOZ_AWS_RECORD"
CONTEXT_ENV = "BULDOZ_AWS_RECORD_CONTEXT"
FORMAT = 1
SPOOL = ".spool"
SENSITIVE = "<sensitive>"
ACCOUNT = "<acct>"
ENDPOINT = "<endpoint>"
MANAGED_BY = "buldoz:managed-by"  # the ownership marker holding the store id (a placeholder: Normalizer)
EMULATOR_URL = "http://localhost:4566"  # the address Floci puts in the URLs it answers
_CONTEXT_KEY = "buldoz_recorded_call"  # botocore's request context: the call being recorded
_BOOKKEEPING = ("pid", "start_ns", "end_ns", "seq")  # a spool file's own fields, not in the recorded file

# --------------------------------------------------------------------------- values


def iso(value: dt.datetime) -> str:
    """A timestamp in the vectors' form: UTC, ``Z``, microseconds only when not zero."""
    value = value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += f".{value.microsecond:06d}".rstrip("0")
    return text + "Z"


def to_json(value: Any) -> Any:
    """A Python value as botocore and the provider hold it → the vectors' JSON form
    (conformance/mapping-vectors/vectorkit.py ``to_json``)."""
    if isinstance(value, dt.datetime):
        return {"$timestamp": iso(value)}
    if isinstance(value, bytes | bytearray):
        return {"$bytes": base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        return {str(k): to_json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_json(v) for v in value]
    return value


# --------------------------------------------------------------------------- scrubbing (stateless)


def _blank(value: Any) -> Any:
    """A sensitive value's stand-in, of a type botocore still validates: strings and
    blobs ``<sensitive>``, numbers 0, containers blanked member by member."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, dict):
        if set(value) <= {"$bytes", "$timestamp"} and value:
            return SENSITIVE
        return {k: _blank(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_blank(v) for v in value]
    if isinstance(value, int | float):
        return 0
    return SENSITIVE


def scrub_shape(value: Any, shape: Any) -> Any:
    """``value`` with every member whose botocore shape carries the ``sensitive``
    trait blanked, through structures, lists and maps (``shape``: botocore's).
    Maps come out in key order: their order on the wire changes from one answer
    to the next (Floci's SQS attributes), and means nothing."""
    if shape is None or value is None:
        return value
    if shape.metadata.get("sensitive"):
        return _blank(value)
    kind = shape.type_name
    if kind == "structure" and isinstance(value, dict):
        return {k: scrub_shape(v, shape.members.get(k)) for k, v in value.items()}
    if kind == "list" and isinstance(value, list | tuple):
        return [scrub_shape(v, shape.member) for v in value]
    if kind == "map" and isinstance(value, dict):
        return {k: scrub_shape(value[k], shape.value) for k in sorted(value)}
    return value


# Secrets the models leave unmarked, by member name (case, "_" and "-" ignored): STS's
# SessionToken, the engine's per-phase credentials (whoami), passwords of other
# services' shapes, and the CloudFormation-side properties of an operation's inputs.
DENY_NAMES = frozenset({
    "accesskeyid", "awsaccesskeyid", "secretaccesskey", "awssecretaccesskey", "sessiontoken",
    "awssessiontoken", "credentials", "secretstring", "secretbinary", "privatekey", "clientsecret",
    "authtoken", "apikey", "passphrase", "password", "masteruserpassword", "secretkey",
})
_DENY_WORDS = ("password", "passphrase")
# Provider operations whose ``value`` is a secret (secret sinks and secret reads, 15).
SECRET_VALUE_OPS = frozenset({"put_secret", "get_secret"})


def denied(name: str) -> bool:
    folded = name.replace("_", "").replace("-", "").lower()
    return folded in DENY_NAMES or any(w in folded for w in _DENY_WORDS)


def scrub_tree(value: Any, accounts: tuple[str, ...] = (), endpoints: tuple[str, ...] = ()) -> Any:
    """``value`` with the deny list's members blanked, every account ID ``<acct>`` and
    the endpoints ``<endpoint>`` (keys too). In a URL-encoded string (a pid: its
    identifier is a queue URL) both are URL-encoded, as the provider spells the pid
    of an identifier holding the placeholders."""
    patterns = [re.compile(rf"(?<!\d){re.escape(a)}(?!\d)") for a in accounts if a]
    # next to a %XX escape, the account is inside a URL-encoded value
    encoded_patterns = [re.compile(rf"(?<=%[0-9A-F]{{2}}){re.escape(a)}(?!\d)|(?<!\d){re.escape(a)}(?=%[0-9A-F]{{2}})")
                        for a in accounts if a]

    def text(s: str) -> str:
        for endpoint in endpoints:
            if endpoint and endpoint in s:
                s = s.replace(endpoint, ENDPOINT)
            encoded = quote(endpoint, safe="")
            if endpoint and encoded in s:
                s = s.replace(encoded, quote(ENDPOINT, safe=""))
        for pattern in encoded_patterns:
            s = pattern.sub(quote(ACCOUNT, safe=""), s)
        for pattern in patterns:
            s = pattern.sub(ACCOUNT, s)
        return s

    def walk(v: Any) -> Any:
        if isinstance(v, dict):
            return {text(k): (_blank(x) if denied(k) else walk(x)) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, str):
            return text(v)
        return v

    return walk(value)


def scrub_op(record: dict[str, Any], accounts: tuple[str, ...] = (), endpoints: tuple[str, ...] = ()) -> dict[str, Any]:
    """One operation's record (input, outcome, calls already shape-scrubbed) through
    ``scrub_tree``, a secret operation's ``value`` blanked."""
    out = scrub_tree(record, accounts, endpoints)
    if out.get("op") in SECRET_VALUE_OPS:
        for part in ("input", "result"):
            if isinstance(out.get(part), dict) and "value" in out[part]:
                out[part]["value"] = SENSITIVE
    return out


# --------------------------------------------------------------------------- the check


class Refused(Exception):
    """A record still holds something that looks like an account ID or a secret: nothing written."""


_TWELVE = re.compile(r"(?<!\d)\d{12}(?!\d)")
_ACCESS_KEY = re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])")
_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]+-----")
_SECRET_NAME = re.compile(r"(?i)(secret|passw|passphrase|private|credential|session_?token|auth_?token|"
                          r"api_?key|signature)")
_LONG_BASE64 = re.compile(r"^[A-Za-z0-9+/_-]{24,}={0,2}$")


def problems(value: Any, where: str = "") -> list[str]:
    """What in ``value`` looks like an account ID or a secret: a 12-digit number, an
    ``AKIA…``/``ASIA…`` access key id, a PEM block, a long base64 value in a member
    named like a secret. Each problem names its JSON path, never the value."""
    out: list[str] = []

    def scan(text: str, path: str) -> bool:
        before = len(out)
        if _TWELVE.search(text):
            out.append(f"{path}: a 12-digit number (an account ID?)")
        if _ACCESS_KEY.search(text):
            out.append(f"{path}: an access key id (AKIA…/ASIA…)")
        if _PEM.search(text):
            out.append(f"{path}: a PEM block")
        return len(out) > before

    def walk(v: Any, path: str) -> None:
        if isinstance(v, dict):
            for k, x in v.items():
                name = "<a key>" if scan(k, f"{path}/<a key>") else k  # a path never shows what was found
                if isinstance(x, str) and x != SENSITIVE and _SECRET_NAME.search(k) and _LONG_BASE64.match(x):
                    out.append(f"{path}/{name}: a long base64 value ({len(x)} characters) in a member named like "
                               "a secret")
                walk(x, f"{path}/{name}")
        elif isinstance(v, list):
            for i, x in enumerate(v):
                walk(x, f"{path}/{i}")
        elif isinstance(v, str):
            scan(v, path)
        elif isinstance(v, int | float) and not isinstance(v, bool):
            scan(repr(v), path)

    walk(value, where)
    return out


# --------------------------------------------------------------------------- stable placeholders


_EPOCH = 1_000_000_000  # placeholder instants: 2001-09-09T01:46:40Z + rank seconds (10 digits; ms 13)
_EPOCH_RANGE = (946_684_800, 4_102_444_800)  # 2000 … 2100: a number in it, under a time-like name, is an instant
_TIME_NAME = re.compile(r"(?i)(time|timestamp|date|_at|since)$")
_ISO = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")
# Members whose values a run makes up: pagination tokens and markers, entity tags, request IDs.
_KEYED = {"nexttoken": "page", "marker": "page", "nextmarker": "page", "continuationtoken": "page",
          "nextcontinuationtoken": "page", "nextpagetoken": "page", "paginationtoken": "page",
          "etag": "etag", "requestid": "request"}
# Generated IDs inside any string, one alternation so each position matches once:
# UUIDs; IAM unique IDs; 32 hex digits (client tokens, mrk- keys); 17 hex digits (EC2
# IDs); the tests' run ids (bdzt + 6 or 8 hex) and suffixes (-<6 or 8 hex with a digit>);
# store ids (26 base32 characters with a digit: the buldoz:managed-by marker). A
# URL-encoded separator (``%2F`` in a pid) bounds a value as a plain one does.
_L = r"(?:(?<![0-9A-Za-z])|(?<=%[0-9A-F]{2}))"  # left boundary
_R = r"(?![0-9A-Za-z])"  # right boundary
_GENERATED = re.compile(
    rf"(?P<uuid>{_L}[0-9a-fA-F]{{8}}-[0-9a-fA-F]{{4}}-[0-9a-fA-F]{{4}}-[0-9a-fA-F]{{4}}-[0-9a-fA-F]{{12}}{_R})"
    rf"|(?P<iam>(?<![A-Z0-9])(?:AROA|AIDA|AGPA|ANPA|ANVA|APKA|ASCA|ACCA|AIPA)[A-Z0-9]{{16,17}}(?![A-Z0-9]))"
    rf"|(?P<hex32>{_L}[0-9a-f]{{32}}{_R})"
    rf"|(?P<hex17>(?<=-)[0-9a-f]{{17}}{_R})"
    rf"|(?P<run>(?<=bdzt)[0-9a-f]{{8}}{_R}|(?<=bdzt)[0-9a-f]{{6}}{_R})"
    rf"|(?P<suffix>(?<=-)(?=[0-9a-f]*[0-9])(?:[0-9a-f]{{8}}|[0-9a-f]{{6}}){_R})"
    rf"|(?P<missing>(?<=kitmissing)[0-9a-f]{{6}}{_R})"
    rf"|(?P<store>{_L}(?=[a-z2-7]*[2-7])[a-z2-7]{{26}}{_R})")


def _instant(value: Any, key: str | None) -> float | None:
    """The instant (epoch seconds) ``value`` spells, or None: ``{"$timestamp"}``, an ISO
    string, or a number (or digit string) of seconds or milliseconds under a time-like name."""
    if isinstance(value, dict) and set(value) == {"$timestamp"}:
        return dt.datetime.fromisoformat(value["$timestamp"].replace("Z", "+00:00")).timestamp()
    if isinstance(value, str) and _ISO.match(value):
        return _parse_iso(value)
    if key is None or not _TIME_NAME.search(key) or isinstance(value, bool):
        return None
    if isinstance(value, str) and value.isdigit() and len(value) in (10, 13):
        value = int(value)
    if isinstance(value, int | float):
        seconds = value / 1000 if value >= _EPOCH_RANGE[1] else value
        if _EPOCH_RANGE[0] <= seconds < _EPOCH_RANGE[1]:
            return float(seconds)
    return None


def _parse_iso(text: str) -> float:
    date, clock, fraction, zone = _ISO.match(text).groups()  # type: ignore[union-attr]
    zone = zone or "+00:00"
    if zone == "Z":
        zone = "+00:00"
    elif ":" not in zone:
        zone = zone[:3] + ":" + zone[3:]
    return dt.datetime.fromisoformat(f"{date}T{clock}{fraction or ''}{zone}").timestamp()


def _spell(value: Any, seconds: int) -> Any:
    """The placeholder instant ``seconds`` spelled as ``value`` was."""
    when = dt.datetime.fromtimestamp(seconds, dt.UTC)
    if isinstance(value, dict):
        return {"$timestamp": iso(when)}
    if isinstance(value, str) and _ISO.match(value):
        _, _, fraction, zone = _ISO.match(value).groups()  # type: ignore[union-attr]
        sep = "T" if "T" in value else " "
        return when.strftime(f"%Y-%m-%d{sep}%H:%M:%S") + ("." + "0" * (len(fraction) - 1) if fraction else "") + (
            zone or "")
    millis = (int(value) if isinstance(value, str) else value) >= _EPOCH_RANGE[1]
    number = seconds * 1000 if millis else seconds
    if isinstance(value, str):
        return str(number)
    return float(number) if isinstance(value, float) else number


class Normalizer:
    """Stable placeholders for what differs from one run to the next, so that
    recording unchanged behaviour again gives the same file:

    - instants (``{"$timestamp"}``, ISO strings, epoch numbers under time-like
      names) → ``2001-09-09T01:46:40Z`` + their rank among the file's instants
      (order kept, same spelling: seconds, milliseconds, string or number);
    - generated IDs (``_GENERATED``: UUIDs, IAM unique IDs, hex tokens, EC2 IDs,
      the tests' run ids and suffixes) → same-length digits counted in order of
      first appearance, per kind (``bdzt1f3a9c2e`` → ``bdzt00000001``; a UUID
      ``00000000-0000-4000-8000-a00000000001``); the store id of the
      ``buldoz:managed-by`` marker too, whatever its shape;
    - pagination tokens, entity tags, request IDs (``_KEYED``) → ``page-1``,
      ``etag-1``, ``request-1``…

    The same raw value always gets the same placeholder within a file. Walked in
    file order, keys sorted."""

    def __init__(self) -> None:
        self.ranks: dict[float, int] = {}
        self.ids: dict[tuple[str, str], str] = {}
        self.counts: dict[str, int] = {}

    # -- instants ------------------------------------------------------------------

    def collect(self, value: Any, key: str | None = None) -> None:
        instant = _instant(value, key)
        if instant is not None:
            self.ranks.setdefault(instant, 0)
            return
        if isinstance(value, dict):
            for k in sorted(value):
                self.collect(value[k], k)
        elif isinstance(value, list):
            for x in value:
                self.collect(x, key)

    def rank(self) -> None:
        self.ranks = {instant: i + 1 for i, instant in enumerate(sorted(self.ranks))}

    # -- generated values ----------------------------------------------------------

    def _next(self, kind: str, raw: str, make: Callable[[int], str]) -> str:
        key = (kind, raw)
        if key not in self.ids:
            self.counts[kind] = n = self.counts.get(kind, 0) + 1
            self.ids[key] = make(n)
        return self.ids[key]

    def _store(self, raw: str) -> str:
        """A store id (the ``buldoz:managed-by`` marker's value), whatever its shape."""
        return self._next("store26", raw, lambda n: str(n).zfill(26))

    def _text(self, text: str) -> str:
        def one(match: re.Match[str]) -> str:
            kind, raw = match.lastgroup or "", match.group(0)
            if kind == "uuid":
                # "a" keeps the last group from reading as a 12-digit number (the check)
                return self._next(kind, raw.lower(), lambda n: f"00000000-0000-4000-8000-a{n:011d}")
            if kind == "iam":
                return self._next(kind, raw, lambda n: raw[:4] + str(n).zfill(len(raw) - 4))
            return self._next(f"{kind}{len(raw)}", raw, lambda n: str(n).zfill(len(raw)))

        return _GENERATED.sub(one, text)

    def apply(self, value: Any, key: str | None = None) -> Any:
        instant = _instant(value, key)
        if instant is not None:
            return _spell(value, _EPOCH + self.ranks[instant])
        if isinstance(value, dict):
            done = {}  # numbered in sorted key order, written in the original one (a policy
            for k in sorted(value):  # document's members go out in that order)
                folded = k.replace("_", "").lower()
                if k == MANAGED_BY and isinstance(value[k], str):  # a tag map's marker
                    done[k] = (k, self._store(value[k]))
                elif folded in _KEYED and isinstance(value[k], str) and value[k]:
                    kind = _KEYED[folded]
                    done[k] = (self._text(k), self._next(kind, value[k], lambda n, kind=kind: f"{kind}-{n}"))
                else:
                    done[k] = (self._text(k), self.apply(value[k], k))
            if value.get("Key") == MANAGED_BY and isinstance(value.get("Value"), str):  # a tag list's marker
                done["Value"] = ("Value", self._store(value["Value"]))
            return dict(done[k] for k in value)
        if isinstance(value, list):
            return [self.apply(x, key) for x in value]
        if isinstance(value, str):
            return self._text(value)
        return value


def normalize(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``lines`` (one file) with stable placeholders (``Normalizer``)."""
    normalizer = Normalizer()
    for line in lines:
        normalizer.collect(line)
    normalizer.rank()
    return [normalizer.apply(line) for line in lines]


# --------------------------------------------------------------------------- recording (provider process)


class _Op:
    """One provider operation being recorded."""

    def __init__(self, op: str, params: dict[str, Any], key: str, seq: int, accounts: tuple[str, ...]):
        self.op, self.key, self.seq, self.accounts = op, key, seq, accounts
        self.input = _tag_maps_sorted(to_json(copy.deepcopy(params)))
        self.start = time.time_ns()
        self.calls: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.outcome: dict[str, Any] = {}

    def result(self, value: Any) -> None:
        self.outcome = {"result": to_json(copy.deepcopy(value))}

    def error(self, exc: Any) -> None:
        self.outcome = {"error": {"class": getattr(exc, "error_class", "Fatal"),
                                  "code": getattr(exc, "code", type(exc).__name__),
                                  "message": getattr(exc, "message", str(exc))}}


def _tag_maps_sorted(value: Any) -> Any:
    """An operation's input with its tag maps (``tags``, ``late_tags``: a selector's
    markers come from a protobuf map, in no set order) in key order."""
    if isinstance(value, dict):
        return {k: (dict(sorted(v.items())) if k.lower() in ("tags", "late_tags") and isinstance(v, dict)
                    and all(isinstance(x, str) for x in v.values()) else _tag_maps_sorted(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [_tag_maps_sorted(v) for v in value]
    return value


_current: contextvars.ContextVar[_Op | None] = contextvars.ContextVar("buldoz_aws_recording", default=None)


def _type_of(op: str, params: dict[str, Any]) -> str | None:
    if "type" in params:
        return str(params["type"])
    if op == "poll" and params.get("token"):
        try:
            from .cloudcontrol import decode_token

            return str(decode_token(params["token"])["type"])
        except Exception:  # noqa: BLE001 - not a token of ours: not recorded
            return None
    return None


class Recorder:
    """The provider side: hooks botocore clients (``attach``) and the provider
    operations (``operation``); each finished operation becomes a spool file."""

    def __init__(self, directory: str, context_file: str | None):
        self.directory = Path(directory)
        self.context_file = Path(context_file) if context_file else None
        endpoint = os.environ.get("AWS_ENDPOINT_URL", "").rstrip("/")
        # an emulator answers URLs with its own address too (Floci: its default one)
        self.endpoints = (endpoint, EMULATOR_URL) if endpoint else ()
        self._seq = 0
        self._lock = threading.Lock()
        self._cached: tuple[tuple[int, int], dict[str, Any] | None] | None = None

    def context(self) -> dict[str, Any] | None:
        """The harness's current context (``CONTEXT_ENV``), None between tests."""
        if self.context_file is None:
            return None
        try:
            stat = self.context_file.stat()
        except FileNotFoundError:
            return None
        stamp = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if self._cached is not None and self._cached[0] == stamp:
                return self._cached[1]
        try:
            context = json.loads(self.context_file.read_text("utf-8") or "null")
        except (OSError, ValueError):
            context = None
        with self._lock:
            self._cached = (stamp, context)
        return context

    @contextlib.contextmanager
    def operation(self, op: str, params: dict[str, Any]) -> Iterator[_Op | None]:
        context = self.context()
        type_name = _type_of(op, params)
        if not context or not context.get("key") or type_name not in (context.get("types") or []):
            yield None
            return
        accounts = {str(a) for a in context.get("accounts") or []}
        account = str(((params.get("instance") or {}).get("account")) or "")
        if len(account) == 12 and account.isdigit():
            accounts.add(account)
        with self._lock:
            self._seq += 1
            seq = self._seq
        record = _Op(op, params, str(context["key"]), seq, tuple(sorted(accounts)))
        token = _current.set(record)
        try:
            yield record
        finally:
            _current.reset(token)
            self._write(record)

    def _write(self, op: _Op) -> None:
        from . import tagindex

        mode = tagindex.mode()
        data = {"op": op.op, "pid": os.getpid(), "start_ns": op.start, "end_ns": time.time_ns(), "seq": op.seq,
                "owned_types": sorted(mode) if isinstance(mode, frozenset) else mode,
                "input": op.input, **op.outcome, "calls": []}
        for call in op.calls:
            if not ({"output", "error", "sdk_error"} & set(call)):
                call = {**call, "sdk_error": "ParamValidationError"}  # seen, never sent: botocore refused it
            data["calls"].append(call)
        data = scrub_op(data, op.accounts, self.endpoints)
        spool = self.directory / SPOOL / op.key
        spool.mkdir(parents=True, exist_ok=True)
        name = f"{op.start:020d}-{os.getpid()}-{op.seq:06d}"
        # checked as finalize will write it: a random token (a client token's 32 hex
        # digits) may hold 12 digits in a row, its placeholder does not
        found = problems(normalize([{k: v for k, v in data.items() if k not in _BOOKKEEPING}])[0], op.op)
        if found:
            (spool / f"{name}.refused").write_text(json.dumps(found), "utf-8")
            print(f"buldoz-aws recording: {op.op} refused: {'; '.join(found)}", file=sys.stderr)
            return
        tmp = spool / f".{name}.tmp"
        tmp.write_text(json.dumps(data), "utf-8")  # members in their order (a policy document's matter)
        tmp.replace(spool / f"{name}.json")

    # -- botocore ----------------------------------------------------------------------

    def attach(self, client: Any) -> None:
        """Record the calls ``client`` makes under a recorded operation: the parameters
        as the provider passed them (first ``before-parameter-build`` handler, before
        botocore adds idempotency tokens), the answer after botocore's own
        ``after-call`` handlers (IAM's policy documents decoded)."""
        events = client.meta.events
        events.register_first("before-parameter-build.*.*", self._on_params)
        events.register_last("after-call.*.*", self._on_answer)
        events.register_last("after-call-error.*.*", self._on_failure)

    @staticmethod
    def _on_params(params: dict[str, Any], model: Any, context: dict[str, Any], **_: Any) -> None:
        op = _current.get()
        if op is None:
            return
        call = {"service": model.service_model.service_name, "operation": model.name,
                "params": to_json(scrub_shape(copy.deepcopy(params), model.input_shape))}
        with op.lock:
            op.calls.append(call)
        context[_CONTEXT_KEY] = call

    @staticmethod
    def _on_answer(http_response: Any, parsed: dict[str, Any], model: Any, context: dict[str, Any],
                   **_: Any) -> None:
        call = context.get(_CONTEXT_KEY)
        if call is None:
            return
        status = int(getattr(http_response, "status_code", 0) or 0)
        if status >= 300 or "Error" in parsed:
            error = parsed.get("Error") or {}
            call["error"] = {"code": str(error.get("Code") or ""), "message": str(error.get("Message") or ""),
                             "http_status": status}
        else:
            output = {k: v for k, v in parsed.items() if k != "ResponseMetadata"}
            call["output"] = to_json(scrub_shape(output, model.output_shape))

    @staticmethod
    def _on_failure(exception: BaseException, context: dict[str, Any], **_: Any) -> None:
        call = context.get(_CONTEXT_KEY)
        if call is not None:
            call["sdk_error"] = type(exception).__name__


_recorder: Recorder | None = None
_recorder_lock = threading.Lock()


def recorder() -> Recorder | None:
    """The process's recorder when ``BULDOZ_AWS_RECORD`` is set, else None."""
    global _recorder
    directory = os.environ.get(RECORD_ENV)
    if not directory:
        return None
    with _recorder_lock:
        if _recorder is None:
            _recorder = Recorder(directory, os.environ.get(CONTEXT_ENV))
            _sequential_reads()
        return _recorder


def _sequential_reads() -> None:
    """A recorded process reads listed objects one at a time, in item order (the
    replay's order; and a worker thread would not carry the operation)."""
    from . import generic
    from .native import driver

    driver.READ_CONCURRENCY = 1
    generic.READ_CONCURRENCY = 1


# --------------------------------------------------------------------------- finalizing (test process)


def test_file_name(nodeid: str) -> str:
    """``conformance/aws/test_matrix.py::test_kit[SQS.Queue-lifecycle]`` →
    ``test_matrix.test_kit.SQS.Queue-lifecycle`` (no ``:``, brackets or slashes:
    the name travels in artifacts)."""
    path, _, rest = nodeid.partition("::")
    stem = Path(path).stem
    name = rest.replace("::", ".").replace("[", ".").replace("]", "")
    return re.sub(r"[^A-Za-z0-9_.-]", "-", f"{stem}.{name}")


def type_dir(type_name: str) -> Path:
    """``aws:AWS::SQS::Queue`` → ``SQS/Queue``."""
    return Path(*type_name.split(":", 1)[1].split("::")[1:])


def mapping_digests(types: list[str]) -> dict[str, str]:
    """sha256 of each type's mapping (as conformance/mapping-vectors records it), for
    the types served by one."""
    import yaml

    from .native import MAPPINGS
    from .types import MAPPED

    out = {}
    for type_name in types:
        driver = MAPPED.get(type_name)
        source = getattr(driver, "source", None)
        if source:
            doc = yaml.safe_load((MAPPINGS / source).read_text("utf-8"))
            canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            out[type_name] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return out


def _ordered(ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Operations in a stable order: by start, but those running at the same time
    (overlapping) by what they are, so the engine's concurrency does not reorder a
    file recorded again."""
    ops = sorted(ops, key=lambda o: (o["start_ns"], o["seq"]))
    groups: list[list[dict[str, Any]]] = []
    end = -1
    for op in ops:
        if not groups or op["start_ns"] > end:
            groups.append([])
        groups[-1].append(op)
        end = max(end, op["end_ns"])

    def identity(op: dict[str, Any]) -> str:
        normalizer = Normalizer()  # what the operation is, its generated values aside
        normalizer.collect(op["input"])
        normalizer.rank()
        return json.dumps([op["op"], normalizer.apply(op["input"])], sort_keys=True)

    return [op for group in groups for op in sorted(group, key=identity)]


def finalize(directory: str | Path, key: str, header: dict[str, Any]) -> Path | None:
    """The spool of ``key`` → ``<directory>/<Service>/<Type>/<test>.jsonl`` (``header``:
    ``test``, ``type``, ``types``, ``source``, ``region``). Nothing recorded: None.
    Raises ``Refused`` (nothing written) when an operation was refused in the provider
    or the file fails the check. The spool is removed either way."""
    directory = Path(directory)
    spool = directory / SPOOL / key
    try:
        refused = sorted(spool.glob("*.refused")) if spool.is_dir() else []
        if refused:
            found = [p for f in refused for p in json.loads(f.read_text("utf-8"))]
            raise Refused(f"{header['test']}: not recorded, {len(refused)} operation(s) refused by the scrub "
                          f"check: {'; '.join(found)}")
        ops = [json.loads(f.read_text("utf-8")) for f in sorted(spool.glob("*.json"))] if spool.is_dir() else []
        if not ops:
            return None
        ops = _ordered(ops)
        procs: dict[int, int] = {}
        owned = ops[0].get("owned_types")
        lines: list[dict[str, Any]] = [{
            "kind": "header", "format": FORMAT, "source": header["source"], "test": header["test"],
            "type": header["type"], "types": sorted(header.get("types") or [header["type"]]),
            "region": header.get("region"), "owned_types": owned,
            "mappings": header.get("mappings") or {}}]
        for n, op in enumerate(ops, 1):
            proc = procs.setdefault(op["pid"], len(procs) + 1)
            line = {"kind": "op", "n": n, "proc": proc, "op": op["op"], "input": op["input"]}
            if op.get("owned_types") != owned:
                line["owned_types"] = op.get("owned_types")
            line.update({k: op[k] for k in ("result", "error") if k in op})
            lines.append(line)
            lines.extend({"kind": "call", "n": n, **call} for call in op["calls"])
        lines = normalize(lines)
        found = [p for i, line in enumerate(lines, 1) for p in problems(line, f"line {i}")]
        if found:
            raise Refused(f"{header['test']}: not recorded, the scrub check refused the file: {'; '.join(found)}")
        target = directory / type_dir(header["type"]) / f"{test_file_name(header['test'])}.jsonl"
        if header["source"] != "aws" and target.is_file() and _source(target) == "aws":
            raise Refused(f"{header['test']}: not recorded, {target} holds a real-AWS recording, which a "
                          f"{header['source']} one never replaces (record into another directory)")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.tmp")
        tmp.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
                       "utf-8")
        tmp.replace(target)
        return target
    finally:
        if spool.is_dir():
            for f in spool.iterdir():
                f.unlink()
            spool.rmdir()


def _source(path: Path) -> str | None:
    try:
        with path.open(encoding="utf-8") as f:
            return json.loads(f.readline()).get("source")
    except (OSError, ValueError, AttributeError):
        return None


def discard(directory: str | Path, key: str) -> None:
    """Drop the spool of ``key`` (a test that did not pass records nothing)."""
    spool = Path(directory) / SPOOL / key
    if spool.is_dir():
        for f in spool.iterdir():
            f.unlink()
        spool.rmdir()


def load(path: str | Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A recorded file: its header, and its operations, each ``{"op": <op line>,
    "calls": [<call lines>]}``."""
    lines = [json.loads(t) for t in Path(path).read_text("utf-8").splitlines() if t.strip()]
    if not lines or lines[0].get("kind") != "header":
        raise ValueError(f"{path}: the first line is not a header")
    header, ops = lines[0], []
    for line in lines[1:]:
        if line.get("kind") == "op":
            ops.append({"op": line, "calls": []})
        elif line.get("kind") == "call":
            if not ops or line.get("n") != ops[-1]["op"]["n"]:
                raise ValueError(f"{path}: call of operation {line.get('n')} outside it")
            ops[-1]["calls"].append(line)
        else:
            raise ValueError(f"{path}: unknown line kind {line.get('kind')!r}")
    return header, ops
