"""Values and expressions of native mappings (docs/plan/m2-native-mapping.md § Values).

A mapping value is data, evaluated against a context dict (``props``, ``id``,
``out``, ``instance``, bindings of earlier calls…):

- ``"$<jmespath>"``: a JMESPath expression over the context (``$id.QueueUrl``);
  ``"$$…"`` is a literal string starting with ``$``;
- a string containing ``${<jmespath>}``: a template (``arn:${instance.partition}:…``);
- ``{"$pack": [props…]}``: the wire values of these properties (create: those set;
  update: those changed), keyed by property name;
- a dict or list: evaluated element by element; ``None`` entries are dropped, and
  a dict all of whose entries were dropped evaluates to ``None`` (so an optional
  structure disappears instead of being sent empty);
- anything else: itself.

JMESPath is botocore's own query language: declarative, side-effect free, no
code execution. The functions below are the only extensions; codecs (wire forms
of a property, both directions) are a closed list too. Anything odder is a
named Python hook (hooks.py), never code in a mapping.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import io
import json
import re
import zipfile
from collections.abc import Callable, Mapping
from functools import lru_cache
from typing import Any
from urllib.parse import unquote

import jmespath
from jmespath import functions

_TEMPLATE = re.compile(r"\$\{([^}]+)\}")


def tag_pairs(value: Any, key: str = "Key", val: str = "Value") -> dict[str, str]:
    """Tags as a map, from a map or a list of ``{key, val}`` objects (missing value: "")."""
    if not value:
        return {}
    if isinstance(value, Mapping):
        return {str(k): "" if v is None else str(v) for k, v in value.items()}
    return {t[key]: t.get(val, "") or "" for t in value}


def kv_list(tags: Mapping[str, str] | None, key: str = "Key", val: str = "Value") -> list[dict[str, str]]:
    return [{key: k, val: v} for k, v in sorted((tags or {}).items())]


def _epoch(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, _dt.datetime):
        return value.timestamp()
    return float(value)


def compact(value: Any) -> Any:
    """``value`` without ``None`` entries in its objects (recursively)."""
    if isinstance(value, Mapping):
        return {k: compact(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [compact(v) for v in value]
    return value


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def get_ci(value: Mapping[str, Any] | None, name: str) -> Any:
    """``value[name]``, the name compared ignoring ASCII case: an exact match wins,
    else the first member (in order) whose name matches ignoring case; ``None``
    when none does or ``value`` is ``None``."""
    if value is None:
        return None
    if name in value:
        return value[name]
    folded = name.translate(_ASCII_LOWER)
    return next((v for k, v in value.items() if k.translate(_ASCII_LOWER) == folded), None)


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


class _Functions(functions.Functions):
    """Extensions to JMESPath's built-ins (all tolerate ``null`` arguments)."""

    @functions.signature({"types": []})
    def _func_tag_list(self, value):
        """Map or ``[{Key, Value}]`` → ``[{Key, Value}]`` sorted by key (the registry's ``list_kv``)."""
        return kv_list(tag_pairs(value))

    @functions.signature({"types": []})
    def _func_tag_map(self, value):
        return tag_pairs(value)

    @functions.signature({"types": []}, {"types": ["string"]}, {"types": ["string"]})
    def _func_kv_list(self, value, key, val):
        """Map or ``[{Key, Value}]`` → ``[{<key>, <val>}]`` sorted (KMS ``TagKey``/``TagValue``…)."""
        return kv_list(tag_pairs(value), key, val)

    @functions.signature({"types": []}, {"types": ["string"]}, {"types": ["string"]})
    def _func_kv_map(self, value, key, val):
        """``[{<key>, <val>}]`` → map."""
        return tag_pairs(value, key, val)

    @functions.signature({"types": []})
    def _func_json_encode(self, value):
        return None if value is None else json.dumps(value)

    @functions.signature({"types": []})
    def _func_json_decode(self, value):
        return _json_or_none(value)

    @functions.signature({"types": []})
    def _func_iam_json(self, value):
        """An IAM policy document as IAM answers it (URL-encoded JSON text) → the object."""
        return _iam_doc_from(value)

    @functions.signature({"types": ["object", "null"]}, {"types": ["string"]})
    def _func_get_ci(self, value, name):
        """The member ``name`` of an object, its name compared case-insensitively
        (IAM condition keys: ``AWS:SourceAccount`` is ``aws:SourceAccount``)."""
        return get_ci(value, name)

    @functions.signature({"types": []})
    def _func_epoch(self, value):
        """datetime, number or numeric string → seconds since the epoch."""
        return _epoch(value)

    @functions.signature({"types": []})
    def _func_epoch_ms(self, value):
        return None if value is None else value / 1000

    @functions.signature({"types": []})
    def _func_iso8601(self, value):
        """datetime, epoch seconds or numeric string → an ISO-8601 UTC string, the form
        CloudFormation reads timestamps back in (VPC endpoint CreationTimestamp)."""
        seconds = _epoch(value)
        if seconds is None:
            return None
        text = _dt.datetime.fromtimestamp(seconds, _dt.UTC).isoformat()
        return text.replace("+00:00", "Z")

    @functions.signature({"types": []}, {"types": []})
    def _func_when(self, condition, value):
        """``value`` when ``condition`` is truthy (JMESPath truthiness), else ``null``."""
        return value if not _empty(condition) and condition is not False else None

    @functions.signature({"types": []})
    def _func_nonempty(self, value):
        """``null`` for "", [], {} (APIs that answer an empty string for "unset")."""
        return None if _empty(value) else value

    @functions.signature({"types": []})
    def _func_to_bool(self, value):
        return bool(value)

    @functions.signature({"types": ["string", "null"]}, {"types": ["string"]})
    def _func_last_segment(self, value, sep):
        return None if value is None else value.rstrip(sep).rsplit(sep, 1)[-1]

    @functions.signature({"types": ["string", "null"]}, {"types": ["string"]})
    def _func_split(self, value, sep):
        """The pieces of ``value`` between each ``sep`` (a non-empty separator), as Python's
        ``str.split(sep)``: ``"a,b"`` → ``["a", "b"]``, ``""`` → ``[""]``. For identifiers
        a mapping builds from several values (an SQS policy's queue URLs)."""
        if not sep:
            raise ValueError("split: empty separator")
        return None if value is None else value.split(sep)

    @functions.signature({"types": ["string", "null"]}, {"types": ["string"]})
    def _func_remove_suffix(self, value, suffix):
        return None if value is None else value.removesuffix(suffix)

    @functions.signature({"types": ["string", "null"]}, {"types": ["string"]})
    def _func_remove_prefix(self, value, prefix):
        return None if value is None else value.removeprefix(prefix)

    @functions.signature({"types": []})
    def _func_number(self, value):
        """A number from a number or a numeric string, whole ones as integers
        (Budgets answers ``"20.0"`` for 20); ``null`` stays ``null``."""
        if value is None or value == "":
            return None
        number = float(value)
        return int(number) if number.is_integer() else number

    @functions.signature({"types": ["string", "null"]}, {"types": ["number"]})
    def _func_truncate(self, value, length):
        """The first ``length`` characters (an API's maximum, e.g. a 64-character client token)."""
        return None if value is None else value[:int(length)]

    @functions.signature({"types": []})
    def _func_compact(self, value):
        return compact(value)

    @functions.signature({"types": ["string", "null"]}, {"types": ["string", "null"]})
    def _func_inline_zip(self, runtime, source):
        """CloudFormation's inline ``Code.ZipFile`` packaging: ``source`` as ``index.py``
        (Python runtimes) or ``index.js`` (anything else: Node.js), in a deterministic
        zip (bytes); ``null`` without source."""
        if source is None:
            return None
        return zip_file("index.py" if (runtime or "").startswith("python") else "index.js", source)

    @functions.signature({"types": []})
    def _func_sha256_base64(self, value):
        """base64 of the SHA-256 of bytes or a string (Lambda's ``CodeSha256``)."""
        if value is None:
            return None
        data = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        return base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")


_ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)  # the earliest zip timestamp: fixed, so the same text gives the same bytes


def zip_file(name: str, text: str) -> bytes:
    """``text`` stored (not deflated: zlib versions differ) as ``name``, mode 0644,
    a fixed timestamp: the same source always gives the same archive, so the same
    ``CodeSha256`` (an unchanged inline function is never redeployed)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        info = zipfile.ZipInfo(name, date_time=_ZIP_EPOCH)
        info.external_attr = 0o100644 << 16
        info.create_system = 3  # unix: the mode bits above are read
        archive.writestr(info, text.encode("utf-8"))
    return buffer.getvalue()


def _json_or_none(value: Any) -> Any:
    if value is None or value == "":
        return None
    return json.loads(value) if isinstance(value, str) else value


_OPTIONS = jmespath.Options(custom_functions=_Functions())


@lru_cache(maxsize=2048)
def compile_expr(expression: str) -> Any:
    return jmespath.compile(expression)


def search(expression: str, context: Mapping[str, Any]) -> Any:
    return compile_expr(expression).search(context, options=_OPTIONS)


# --------------------------------------------------------------------------- codecs


def _int_from(value: Any) -> int | None:
    return None if value in (None, "") else int(value)


def _bool_to(value: Any) -> str:
    return "true" if value else "false"


def _bool_from(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    return value if isinstance(value, bool) else str(value).lower() == "true"


def _iam_doc_from(value: Any) -> Any:
    if isinstance(value, str):  # IAM answers URL-encoded JSON; botocore usually decodes it already
        return json.loads(unquote(value)) if value else None
    return value


# name → (to wire, from wire). The wire form is what the API carries; the
# property form is the registry's (CloudFormation-shaped) value.
CODECS: dict[str, tuple[Callable[[Any], Any], Callable[[Any], Any]]] = {
    "int_string": (lambda v: str(v), _int_from),
    "bool_string": (_bool_to, _bool_from),
    "json_string": (lambda v: json.dumps(v, separators=(",", ":"), sort_keys=True), _json_or_none),
    "json": (lambda v: json.dumps(v), _json_or_none),
    "iam_json": (lambda v: json.dumps(v), _iam_doc_from),
}


def encode(codecs: Mapping[str, str], prop: str, value: Any) -> Any:
    if value is None or prop not in codecs:
        return value
    return CODECS[codecs[prop]][0](value)


def decode(codecs: Mapping[str, str], prop: str, value: Any) -> Any:
    if value is None or prop not in codecs:
        return value
    return CODECS[codecs[prop]][1](value)


# --------------------------------------------------------------------------- evaluation


class Packer:
    """``$pack`` source: the wire values of the operation (create: set
    properties; update: changed ones, a cleared one as its ``cleared`` value)."""

    def __init__(self, wire: Mapping[str, Any]):
        self.wire = wire

    def pack(self, props: list[str]) -> dict[str, Any]:
        return {p: self.wire[p] for p in props if p in self.wire and self.wire[p] is not None}


def evaluate(spec: Any, context: Mapping[str, Any]) -> Any:
    if isinstance(spec, str):
        if spec.startswith("$$"):
            return spec[1:]
        if spec.startswith("$"):
            return search(spec[1:], context)
        if "${" in spec:
            parts = []
            for i, piece in enumerate(_TEMPLATE.split(spec)):
                if i % 2:
                    value = search(piece, context)
                    if value is None:
                        return None
                    parts.append(str(value))
                else:
                    parts.append(piece)
            return "".join(parts)
        return spec
    if isinstance(spec, Mapping):
        if len(spec) == 1 and "$pack" in spec:
            packer = context.get("__packer__")
            return packer.pack(list(spec["$pack"])) if packer else {}
        out = {}
        for key, value in spec.items():
            value = evaluate(value, context)
            if value is not None:
                out[key] = value
        return out if out or not spec else None
    if isinstance(spec, list):
        return [v for v in (evaluate(item, context) for item in spec) if v is not None]
    return spec


def expressions_in(spec: Any) -> list[str]:
    """Every JMESPath expression of a mapping value (load-time compile check)."""
    found: list[str] = []
    if isinstance(spec, str):
        if spec.startswith("$") and not spec.startswith("$$"):
            found.append(spec[1:])
        elif "${" in spec:
            found.extend(_TEMPLATE.findall(spec))
    elif isinstance(spec, Mapping):
        for value in spec.values():
            found.extend(expressions_in(value))
    elif isinstance(spec, list):
        for value in spec:
            found.extend(expressions_in(value))
    return found
