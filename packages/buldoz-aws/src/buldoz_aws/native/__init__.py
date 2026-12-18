"""Declarative native mappings (docs/plan/m2-native-mapping.md): one YAML file
per type under ``buldoz_aws/mappings/AWS/<Service>/<Name>.yaml``, interpreted
by ``MappedDriver``. A type with a mapping file is served natively through it;
types without one keep their hand-written driver (types/).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from typing import Any

import jsonschema
import yaml

from . import hooks
from .driver import MappedDriver
from .expr import CODECS, compile_expr, expressions_in

FORMAT = 1  # mapping format version this interpreter serves
MAPPINGS = Path(__file__).resolve().parent.parent / "mappings"
SCHEMA_PATH = Path(__file__).resolve().parent / "mapping.schema.json"
# libyaml when present: the provider parses every mapping at start, ~7x faster than
# PyYAML's pure-Python loader (same documents: test_native_mapping.py)
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class MappingError(ValueError):
    pass


@cache
def schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text("utf-8"))


def _walk_calls(doc: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Every call spec of a mapping (for load-time checks)."""
    found: list[Mapping[str, Any]] = []

    def add(spec: Any) -> None:
        for call in spec if isinstance(spec, list) else [spec] if spec else []:
            found.append(call)
            if "for_each" in call:
                found.append(call["for_each"])
            if "wait" in call:
                found.append(call["wait"]["call"])

    add((doc.get("create") or {}).get("call"))
    add((doc.get("read") or {}).get("calls"))
    for entry in doc.get("update") or []:
        for key in ("call", "unset", "add", "remove"):
            add(entry.get(key))
    add(doc.get("delete"))
    for calls in (doc.get("delete_steps") or {}).values():
        add(calls)
    for calls in (doc.get("tags") or {}).values():
        add(calls)
    add((doc.get("list") or {}).get("call"))
    add(((doc.get("list") or {}).get("owned") or {}).get("call"))
    add((doc.get("lookup") or {}).get("call"))
    return found


def _list_items(doc: Mapping[str, Any]) -> list[str]:
    items = (doc.get("list") or {}).get("items")
    return [items] if items else []


def check(doc: Mapping[str, Any], source: str = "") -> None:
    """Schema, format version, codecs, hooks and every expression compile."""
    errors = sorted(jsonschema.Draft202012Validator(schema()).iter_errors(doc), key=lambda e: list(e.path))
    if errors:
        raise MappingError(f"{source}: " + "; ".join(f"/{'/'.join(map(str, e.path))}: {e.message}" for e in errors))
    if doc["format"] != FORMAT:
        raise MappingError(f"{source}: format {doc['format']} is not served (this interpreter: {FORMAT})")
    for prop, codec in (doc.get("codecs") or {}).items():
        if codec not in CODECS:
            raise MappingError(f"{source}: unknown codec {codec!r} for {prop}")
    for call in _walk_calls(doc):
        if "hook" in call and call["hook"] not in hooks.HOOKS:
            raise MappingError(f"{source}: unknown hook {call['hook']!r}")
        if "items" in call:
            compile_expr(call["items"])
    for items in _list_items(doc):
        compile_expr(items)
    listing = doc.get("list") or {}
    for selector in (listing.get("params") or {}):
        if selector not in ("by_ids", "by_owner", "children_of"):
            raise MappingError(f"{source}: list.params serves by_ids, by_owner or children_of, not {selector!r}")
    bound = {call.get("as") for call in (doc.get("read") or {}).get("calls") or []}
    for key in ("unreadable", "tag_reads"):
        for name in listing.get(key) or []:
            if name not in bound:
                raise MappingError(f"{source}: list.{key} names {name!r}, no read call binds it")
    if listing.get("tag_reads") and "by_owner" in (listing.get("params") or {}):
        raise MappingError(f"{source}: list.tag_reads is for the client tag filter, by_owner is served server-side")
    for expression in expressions_in({k: v for k, v in doc.items() if k != "codecs"}):
        try:
            compile_expr(expression)
        except Exception as exc:
            raise MappingError(f"{source}: bad expression {expression!r}: {exc}") from None


def load(path: Path) -> MappedDriver:
    doc = yaml.load(path.read_text("utf-8"), Loader=LOADER)
    source = path.relative_to(MAPPINGS).as_posix() if path.is_relative_to(MAPPINGS) else str(path)
    check(doc, source)
    return MappedDriver(doc, source)


def load_all(directory: Path = MAPPINGS) -> dict[str, MappedDriver]:
    drivers: dict[str, MappedDriver] = {}
    for path in sorted(directory.rglob("*.yaml")):
        driver = load(path)
        if driver.type_name in drivers:
            raise MappingError(f"{driver.source}: {driver.type_name} already mapped by {drivers[driver.type_name].source}")
        drivers[driver.type_name] = driver
    return drivers
