"""The registry's normalizers, provider side: what the engine's diff calls equal
(engine ``buldoz_engine/normalize.py``, 11 § Normalization) is equal here too.

The engine plans an update when the normalized program differs from what it
observed, then sends the whole program (SDK ``_apply``). The provider compares
the same way before it refuses a create-only "change" or sends a property: a
create-only property spelled differently from AWS's answer (``IpProtocol: "6"``
for ``tcp``, a budget notification without ``ThresholdType: PERCENTAGE``) is
not a change, and an unchanged property is never sent again.

Same catalog and the same conservative rule (a value a normalizer does not
recognise is returned unchanged). The provider has no CEL runtime: a ``cel``
normalizer leaves the value as it is, and ``exact`` tells the caller its
comparison may miss an equivalence the engine sees. ``arn_or_name@1``
templates (string literals and names joined by ``+``) are evaluated here.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from buldoz_core import canonicalize

Ctx = Mapping[str, Any]
Args = Mapping[str, Any]


def _jcs_key(value: Any) -> bytes:
    return canonicalize(value)


def _json_semantic(value: Any, args: Args, ctx: Ctx) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _as_list(value: Any) -> Any:
    return value if isinstance(value, list) else [value]


def _sorted_unique(items: list[Any]) -> list[Any]:
    out: dict[bytes, Any] = {}
    for item in items:
        out.setdefault(_jcs_key(item), item)
    return [out[k] for k in sorted(out)]


_LISTY_STATEMENT_KEYS = ("Action", "NotAction", "Resource", "NotResource")


def _iam_policy(value: Any, args: Args, ctx: Ctx) -> Any:
    doc = _json_semantic(value, args, ctx)
    if not isinstance(doc, dict):
        return doc
    doc = dict(doc)
    doc.setdefault("Version", "2008-10-17")
    statements = doc.get("Statement")
    if statements is None:
        return doc
    normalized = []
    for statement in _as_list(statements):
        if not isinstance(statement, dict):
            normalized.append(statement)
            continue
        statement = dict(statement)
        for key in _LISTY_STATEMENT_KEYS:
            if key in statement:
                statement[key] = _sorted_unique(_as_list(statement[key]))
        for key in ("Principal", "NotPrincipal"):
            principal = statement.get(key)
            if isinstance(principal, dict):
                statement[key] = {k: _sorted_unique(_as_list(v)) for k, v in principal.items()}
        condition = statement.get("Condition")
        if isinstance(condition, dict):
            statement["Condition"] = {
                op: ({k: _sorted_unique(_as_list(v)) for k, v in keys.items()} if isinstance(keys, dict) else keys)
                for op, keys in condition.items()
            }
        normalized.append(statement)
    doc["Statement"] = normalized
    return doc


def _iam_policy_v2(value: Any, args: Args, ctx: Ctx) -> Any:
    """iam_policy@1 + a statement's empty ``Sid`` is no Sid, as IAM treats it
    (hashicorp/aws < 5.0 wrote ``"Sid": ""``; 6.x and converted programs omit it)."""
    doc = _iam_policy(value, args, ctx)
    if not isinstance(doc, dict) or not isinstance(doc.get("Statement"), list):
        return doc
    doc["Statement"] = [
        {k: v for k, v in s.items() if not (k == "Sid" and v == "")} if isinstance(s, dict) else s
        for s in doc["Statement"]
    ]
    return doc


_ACCOUNT_ID = re.compile(r"^\d{12}$")


def _iam_principal(value: Any, args: Args, ctx: Ctx) -> Any:
    if isinstance(value, list):
        return [_iam_principal(v, args, ctx) for v in value]
    if isinstance(value, str) and _ACCOUNT_ID.match(value) and ctx.get("partition"):
        return f"arn:{ctx['partition']}:iam::{value}:root"
    return value


def _case_insensitive(value: Any, args: Args, ctx: Ctx) -> Any:
    return value.lower() if isinstance(value, str) else value


def _set(value: Any, args: Args, ctx: Ctx) -> Any:
    if not isinstance(value, list):
        return value
    key_path = args.get("set_key", [])
    unique: dict[bytes, Any] = {}
    for item in value:
        unique.setdefault(_jcs_key(item), item)

    def sort_key(item: Any) -> tuple[bytes, bytes]:
        node = item
        for segment in key_path:
            if isinstance(node, Mapping) and segment in node:
                node = node[segment]
            elif isinstance(node, list) and isinstance(segment, int) and segment < len(node):
                node = node[segment]
            else:
                node = None
                break
        return _jcs_key(node), _jcs_key(item)

    return sorted(unique.values(), key=sort_key)


def _cidr(value: Any, args: Args, ctx: Ctx) -> Any:
    if not isinstance(value, str) or "/" not in value:
        return value
    try:
        return str(ipaddress.ip_network(value, strict=False))
    except ValueError:
        return value


def _dns_name(value: Any, args: Args, ctx: Ctx) -> Any:
    if not isinstance(value, str):
        return value
    return value.lower().removesuffix(".") if value not in ("", ".") else value


# CEL concatenations of string literals and names (``'arn:' + partition + ':iam::' + name``)
_CONCAT = re.compile(r"\s*(?:'((?:[^'\\]|\\.)*)'|([A-Za-z_][A-Za-z0-9_]*)|(\+))")


def _concat(template: str, env: Mapping[str, Any]) -> str | None:
    """A template of literals and names joined by ``+``; ``None`` for anything else
    (the engine evaluates it with CEL; a template outside this subset is left alone)."""
    parts: list[str] = []
    pos, expect_term = 0, True
    while pos < len(template):
        match = _CONCAT.match(template, pos)
        if match is None:
            if template[pos:].strip():
                return None
            break
        literal, name, plus = match.groups()
        if plus:
            if expect_term:
                return None
            expect_term = True
        else:
            if not expect_term:
                return None
            if literal is not None:
                parts.append(re.sub(r"\\(.)", r"\1", literal))
            elif isinstance(env.get(name), str):
                parts.append(env[name])
            else:
                return None
            expect_term = False
        pos = match.end()
    return None if expect_term else "".join(parts)


def _arn_or_name(value: Any, args: Args, ctx: Ctx) -> Any:
    template = args.get("template")
    if not isinstance(value, str) or value.startswith("arn:") or not template:
        return value
    built = _concat(template, {"name": value, **{k: ctx.get(k, "") for k in ("partition", "account", "region")}})
    return value if built is None else built


_INT = re.compile(r"^-?(0|[1-9][0-9]*)$")
_FLOAT = re.compile(r"^-?(0|[1-9][0-9]*)\.[0-9]+$")


def _number_string(value: Any, args: Args, ctx: Ctx) -> Any:
    if isinstance(value, str):
        if _INT.match(value):
            return int(value)
        if _FLOAT.match(value):
            return float(value)
    return value


_ISO = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$")


def _duration(value: Any, args: Args, ctx: Ctx) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        if _INT.match(value):
            return int(value)
        match = _ISO.match(value)
        if match and value not in ("P", "PT") and not value.endswith("T"):
            d, h, m, s = (int(x) if x else 0 for x in match.groups())
            return ((d * 24 + h) * 60 + m) * 60 + s
    return value


def _trim(value: Any, args: Args, ctx: Ctx) -> Any:
    return value.strip() if isinstance(value, str) else value


CATALOG: dict[str, Callable[[Any, Args, Ctx], Any]] = {
    "json_semantic@1": _json_semantic,
    "iam_policy@1": _iam_policy,
    "iam_policy@2": _iam_policy_v2,
    "iam_principal@1": _iam_principal,
    "case_insensitive@1": _case_insensitive,
    "set@1": _set,
    "cidr@1": _cidr,
    "dns_name@1": _dns_name,
    "arn_or_name@1": _arn_or_name,
    "number_string@1": _number_string,
    "duration@1": _duration,
    "trim@1": _trim,
}


def exact(meta: Mapping[str, Any]) -> bool:
    """Does the provider apply every normalizer of this property (no ``cel`` one, none unknown)?"""
    return all(isinstance(ref, str) and ref in CATALOG for ref in meta.get("normalize") or [])


def normalize_property(value: Any, meta: Mapping[str, Any], ctx: Ctx | None = None) -> Any:
    """``value`` normalized per its registry metadata (``normalize``, ``set_key``,
    ``normalize_args``); a normalizer the provider cannot apply leaves it as it is."""
    refs = meta.get("normalize") or []
    if not refs:
        return value
    args: dict[str, Any] = dict(meta.get("normalize_args") or {})
    if "set_key" in meta:
        args.setdefault("set_key", meta["set_key"])
    for ref in refs:
        fn = CATALOG.get(ref) if isinstance(ref, str) else None
        if fn is not None:
            value = fn(value, args, ctx or {})
    return value


def _unescape(segment: str) -> str:
    return segment.replace("~1", "/").replace("~0", "~")


def nested_defaults(prop: str, value: Any, meta_of: Mapping[str, Mapping[str, Any]]) -> Any:
    """``value`` of top-level ``prop`` with the registry's nested defaults filled in
    (``/NotificationsWithSubscribers/*/Notification/ThresholdType``): a key missing
    from an object that is there gets its default; a missing parent is never created."""
    prefix = f"/{prop}/"
    rules = [([_unescape(seg) for seg in pointer[len(prefix):].split("/")], meta["default"])
             for pointer, meta in meta_of.items()
             if pointer.startswith(prefix) and isinstance(meta, Mapping) and "default" in meta]
    if not rules or not isinstance(value, (Mapping, list)):
        return value
    out = copy.deepcopy(value)

    def fill(node: Any, path: list[str], default: Any) -> None:
        head, rest = path[0], path[1:]
        if head == "*":
            if rest and isinstance(node, list):
                for item in node:
                    fill(item, rest, default)
            return
        if not isinstance(node, dict):
            return
        if not rest:
            if head not in node:
                node[head] = copy.deepcopy(default)
            return
        if head in node:
            fill(node[head], rest, default)

    for path, default in sorted(rules, key=lambda r: len(r[0])):
        fill(out, path, default)
    return out


def overlay(want: Any, have: Any, applied: Any = None) -> Any:
    """``want`` with the members of ``have`` it leaves out, recursively through
    objects (lists are whole): a nested member the program does not name is not
    managed (engine diff: missing on both the desired and the applied side), so
    it is never a change.

    ``applied``: the same value as the engine applied it last (``Prior.applied``),
    when known. A member there that ``want`` leaves out was removed by the program
    (engine 03 § three-way diff, ``D=· A≠·``): it is not kept from ``have``. Only
    its presence counts (a sensitive one is an HMAC). Where ``applied`` is not an
    object (unknown, never applied, a value of another shape, an HMAC marker),
    every member of ``have`` is kept, as without it."""
    if isinstance(want, Mapping) and isinstance(have, Mapping):
        named = applied if isinstance(applied, Mapping) and "$t" not in applied else {}
        out = {k: v for k, v in have.items() if k in want or named.get(k) is None}
        out.update({k: overlay(v, have.get(k), named.get(k)) for k, v in want.items()})
        return out
    return want


def values_at(value: Any, path: list[Any] | tuple[Any, ...]) -> list[Any]:
    """The values at ``path`` in ``value`` (``*`` expands every list element)."""
    if not path:
        return [value]
    head, rest = path[0], path[1:]
    if head == "*":
        return [v for item in value for v in values_at(item, rest)] if isinstance(value, list) else []
    if isinstance(value, Mapping) and head in value:
        return values_at(value[head], rest)
    if isinstance(value, list) and isinstance(head, int) and 0 <= head < len(value):
        return values_at(value[head], rest)
    return []
