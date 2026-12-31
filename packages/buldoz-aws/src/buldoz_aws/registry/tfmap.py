"""The AWS Terraform map: drafts of its per-type files (engine 11 § Terraform map,
buldoz docs/plan/tf-convert.md § The tfmap artifact, build step C5).

    uv run python -m buldoz_aws.registry.tfmap aws_iam_role aws_iam_policy   # (re)write these types' generated part
    uv run python -m buldoz_aws.registry.tfmap                               # every file present
    uv run python -m buldoz_aws.registry.tfmap --check                       # exit 1 when a generated part is stale

One YAML file per Terraform type under ``registry/aws/terraform/`` (data
sources under ``data/``), each with a ``generated:`` part this module
rewrites and a ``curated:`` part written by hand, which wins per key (per
attribute inside ``attrs``, ``refs`` and ``drop``; ``null`` removes a
generated key). The registry build compiles them into the bundle's
``tfmap.json``, outside the root hash (``build.py``); only the
``classic_aliases`` the renames generate move the root.

The draft of a Terraform type whose ranking relation is ``same``
(``docs/plan/aws-coverage/ranking.csv``) matches the attribute tree of the
recorded hashicorp/aws schema (``registry/upstream/tfplugin``; names, types
and nesting only, never a description: aws-coverage ◆10) against the native
entry the registry build gives without the map (hand-written
``classic_aliases`` only, so a curated rename never feeds back into a
draft):

- the target: the ranking's CloudFormation type;
- an attribute whose name is the property's Python name (``names``), its
  snake_case spelling or one of its hand-written ``classic_aliases``, with a
  unit suffix (``_seconds``, ``_in_days``…) stripped when the property
  names another unit (``unit``); ``json_string`` where Terraform holds a
  string and the property is an object, ``number_string`` where one side
  is a number and the other a string; a list or single nested block on an
  object or list property, its attributes matched the same way;
- ``tags`` → the tag property (map form), ``name_prefix`` → autoname when
  the attribute it prefixes lands on an autonamed property;
- computed-only attributes, ``id`` and ``tags_all`` → ``ignore``; the
  per-resource ``region`` (provider 6) → ``drop`` (the backend's region);
- ``refs``: every attribute placed on a property without a codec, and the
  computed ones a property matches.

What it cannot place is left out, never guessed: ``id`` refs, ``import``
rules, ``property`` relations (the parent and how it is found), group-3
mechanisms and ``plain`` decisions are curated. ``property`` and ``none``
rows get no generated part.
"""

from __future__ import annotations

import argparse
import csv
import functools
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from . import REPO

TERRAFORM = REPO / "registry" / "aws" / "terraform"
RANKING = REPO / "docs" / "plan" / "aws-coverage" / "ranking.csv"
TFPLUGIN = REPO / "registry" / "upstream" / "tfplugin"
PROVIDER = "hashicorp/aws"

_SINGLE, _LIST, _SET, _MAP, _GROUP = 1, 2, 3, 4, 5
# unit suffixes of attribute and property names → unit (tfmap.schema.json unit_name)
_UNITS = [("_in_milliseconds", "ms"), ("_milliseconds", "ms"), ("_in_ms", "ms"), ("_ms", "ms"),
          ("_in_seconds", "s"), ("_seconds", "s"), ("_in_minutes", "min"), ("_minutes", "min"),
          ("_in_hours", "h"), ("_hours", "h"), ("_in_days", "d"), ("_days", "d"),
          ("_in_mib", "MiB"), ("_mib", "MiB"), ("_in_gib", "GiB"), ("_gib", "GiB"),
          ("_in_mb", "MB"), ("_mb", "MB"), ("_in_gb", "GB"), ("_gb", "GB")]
_REGION_REASON = "per-resource region (provider 6): the backend's region (tf-convert § Providers)"


# --------------------------------------------------------------------------- inputs


@functools.cache
def recording_path() -> Path:
    found = sorted(TFPLUGIN.glob("hashicorp-aws-*.json.gz"))
    if len(found) != 1:
        raise FileNotFoundError(f"expected one hashicorp/aws recording in {TFPLUGIN}, found {len(found)}")
    return found[0]


@functools.cache
def terraform_schema() -> dict[str, Any]:
    """The recorded hashicorp/aws schema answers (``GetProviderSchema``)."""
    from buldoz_registry.tfplugin import load_recording

    return load_recording(recording_path())


def provider_version() -> str:
    return str(terraform_schema().get("version", ""))


def resource_block(tf_type: str) -> dict[str, Any]:
    schemas = terraform_schema()["GetProviderSchema"]["resource_schemas"]
    if tf_type not in schemas:
        raise KeyError(f"{tf_type} is not a resource type of hashicorp/aws {provider_version()}")
    return schemas[tf_type]["block"]


@functools.cache
def ranking() -> dict[str, dict[str, str]]:
    with RANKING.open(newline="", encoding="utf-8") as fh:
        return {row["tf_type"]: row for row in csv.DictReader(fh)}


@functools.cache
def native_entries() -> dict[str, dict[str, Any]]:
    """The bundle's merged entries as the registry build gives them without the
    Terraform map (hand-written classic_aliases only)."""
    from .build import result

    return dict(result(out=None, with_tfmap=False).entries)


# --------------------------------------------------------------------------- matching


def _unit_split(name: str) -> tuple[str, str | None]:
    for suffix, unit in _UNITS:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)], unit
    return name, None


def _kind(node: Mapping[str, Any] | None) -> str | None:
    t = (node or {}).get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), None)
    return t if isinstance(t, str) else None


def _tf_kind(t: Any) -> str | None:
    if t in ("string", "number", "bool"):
        return t
    if isinstance(t, list) and t:
        return {"list": "array", "set": "array", "tuple": "array", "map": "object", "object": "object"}.get(t[0])
    return None


class _Native:
    """The properties of one native type at one level (top level, or inside an
    object or list item), by the names a Terraform attribute may have."""

    def __init__(self, entry: Mapping[str, Any], base: tuple[str, ...]):
        from buldoz_registry.paths import pointer, schema_node, snake_case

        self.entry, self.base = entry, base
        schema = entry["schema"]
        node = schema_node(schema, base) if base else schema
        self.props: dict[str, Mapping[str, Any]] = {}
        self.by_name: dict[str, str] = {}
        names = entry.get("names") or {}
        meta = entry.get("properties") or {}
        for prop in sorted((node or {}).get("properties") or {}):
            path = (*base, prop)
            self.props[prop] = schema_node(schema, path) or {}
            key = pointer(path)
            spellings = [names.get(key), snake_case(prop), *((meta.get(key) or {}).get("classic_aliases") or [])]
            for spelling in spellings:
                if spelling:
                    self.by_name.setdefault(spelling, prop)

    def find(self, attr: str) -> tuple[str, dict[str, Any]] | None:
        """(property, extra spec: unit) for a Terraform attribute name, or None."""
        if attr in self.by_name:
            return self.by_name[attr], {}
        stem, unit = _unit_split(attr)
        if unit is None:
            return None
        for name, prop in self.by_name.items():
            native_stem, native_unit = _unit_split(name)
            if native_stem == stem and (native_unit is None or native_unit == unit):
                return prop, {}
            if native_stem == stem and native_unit is not None:
                from_dim = _dimension(unit)
                if from_dim and from_dim == _dimension(native_unit):
                    return prop, {"unit": {"tf": unit, "native": native_unit}}
        return None

    def autonamed(self, prop: str) -> bool:
        from buldoz_registry.paths import pointer

        return "autoname" in ((self.entry.get("properties") or {}).get(pointer((*self.base, prop))) or {})


def _dimension(unit: str) -> str | None:
    if unit in ("ms", "s", "min", "h", "d"):
        return "time"
    if unit in ("B", "KB", "MB", "GB", "TB", "KiB", "MiB", "GiB", "TiB"):
        return "size"
    return None


def _codec(tf_type: Any, node: Mapping[str, Any]) -> dict[str, Any] | None:
    """The transform a value needs between the two types; None: not compatible."""
    tf, native = _tf_kind(tf_type), _kind(node)
    if native is None or tf is None:
        return {}
    if tf == "bool" and native == "boolean":
        return {}
    if tf == "number" and native in ("number", "integer"):
        return {}
    if tf == native:
        return {}
    if tf == "string" and native == "object":
        return {"codec": "json_string"}
    if (tf == "number" and native == "string") or (tf == "string" and native in ("number", "integer")):
        return {"codec": "number_string"}
    return None


def _computed_only(attr: Mapping[str, Any]) -> bool:
    return bool(attr.get("computed")) and not (attr.get("optional") or attr.get("required"))


def _attributes(block: Mapping[str, Any], native: _Native, prefix: str, path: tuple[str, ...],
                out: dict[str, Any], top: bool) -> None:
    """Match one Terraform block level against one native level (``path``: the
    native path of the level, ``*`` for list items)."""
    attrs = {a["name"]: a for a in block.get("attributes") or []}
    for name in sorted(attrs):
        a = attrs[name]
        key = prefix + name
        if top and name in ("id", "tags_all"):
            out["ignore"].append(key)
            continue
        if top and name == "region":
            out["drop"][key] = _REGION_REASON
            continue
        tag_property = (native.entry.get("ownership") or {}).get("tag_property")
        if top and name == "tags" and _tf_kind(a.get("type")) == "object" and tag_property:
            out["attrs"][key] = {"tags": True}
            continue
        if name.endswith("_prefix") and not _computed_only(a):
            base = name[: -len("_prefix")]
            hit = native.find(base) if base in attrs else None
            if hit is not None and native.autonamed(hit[0]) and top:
                out["attrs"][key] = {"autoname_prefix": True}
                continue
        hit = native.find(name)
        if _computed_only(a):
            out["ignore"].append(key)
            if hit is not None and top and _codec(a.get("type"), native.props[hit[0]]) == {} and not hit[1]:
                out["refs"][key] = [*path, hit[0]]
            continue
        if hit is None:
            continue
        prop, extra = hit
        codec = _codec(a.get("type"), native.props[prop])
        if codec is None or (codec and extra):
            continue
        out["attrs"][key] = {"path": [*path, prop], **codec, **extra}
        if top and not codec and not extra:
            out["refs"][key] = [*path, prop]
    for bt in sorted(block.get("block_types") or [], key=lambda b: b["type_name"]):
        name = bt["type_name"]
        if top and name == "timeouts":
            continue
        hit = native.find(name)
        if hit is None or hit[1]:
            continue
        prop = hit[0]
        node = native.props[prop]
        nesting = bt.get("nesting")
        if _kind(node) == "array" and nesting in (_LIST, _SET):
            inner_path = (*path, prop, "*")
        elif _kind(node) == "object" and nesting in (_SINGLE, _GROUP):
            inner_path = (*path, prop)
        else:
            continue
        inner = _Native(native.entry, (*native.base, prop, "*") if inner_path[-1] == "*" else (*native.base, prop))
        _attributes(bt.get("block") or {}, inner, f"{prefix}{name}.", inner_path, out, top=False)


def draft(tf_type: str) -> dict[str, Any] | None:
    """The generated part of ``tf_type``'s file, or None when the generator
    has nothing to say (no ranking row with relation ``same``, or its native
    type is not in the bundle)."""
    row = ranking().get(tf_type)
    if row is None or row.get("relation") != "same" or not row.get("cfn_type") or row["cfn_type"] == "-":
        return None
    type_ref = f"aws:{row['cfn_type']}"
    entry = native_entries().get(type_ref)
    if entry is None:
        return None
    out: dict[str, Any] = {"attrs": {}, "ignore": [], "drop": {}, "refs": {}}
    _attributes(resource_block(tf_type), _Native(entry, ()), "", (), out, top=True)
    doc: dict[str, Any] = {"target": {"type": type_ref}}
    for key in ("attrs", "ignore", "drop", "refs"):
        if out[key]:
            doc[key] = sorted(out[key]) if isinstance(out[key], list) else dict(sorted(out[key].items()))
    return doc


# --------------------------------------------------------------------------- files

_CURATED = re.compile(r"^curated:", re.MULTILINE)


def _header(tf_type: str, doc: dict[str, Any] | None) -> str:
    target = doc["target"]["type"] if doc else "no generated part (curated only)"
    return (f"# {tf_type} → {target}\n"
            f"# generated: by `python -m buldoz_aws.registry.tfmap` (hashicorp/aws {provider_version()} schema: names\n"
            "# and nesting only; the native entry). curated: by hand, wins per key.\n")


def _dump(doc: dict[str, Any]) -> str:
    return yaml.safe_dump({"generated": doc}, sort_keys=False, default_flow_style=None, width=110,
                          allow_unicode=True)


def render(tf_type: str, existing: str | None) -> str:
    """The file's new text: header and generated part redrawn, the curated part
    (from its ``curated:`` line to the end) kept as written."""
    doc = draft(tf_type)
    curated = ""
    if existing is not None:
        m = _CURATED.search(existing)
        if m:
            curated = existing[m.start():]
    text = _header(tf_type, doc) + (_dump(doc) if doc else "")
    if not doc and not curated:
        raise ValueError(f"{tf_type}: no generated part and no curated part")
    return text + curated


def files(directory: Path = TERRAFORM) -> list[Path]:
    """The resource type files (data sources are curated only; ``_provider.yaml``,
    the provider-level keys, is curated only too)."""
    return sorted(p for p in directory.glob("*.yaml")
                  if not p.stem.startswith("_") and not p.stem.upper().startswith(("README", "SOURCES")))


def write(types: list[str], directory: Path = TERRAFORM) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for tf_type in types:
        path = directory / f"{tf_type}.yaml"
        old = path.read_text("utf-8") if path.is_file() else None
        new = render(tf_type, old)
        if new != old:
            path.write_text(new, "utf-8")
            written.append(path)
    return written


def check(directory: Path = TERRAFORM) -> list[str]:
    """The files whose header or generated part is not what the generator gives."""
    stale = []
    for path in files(directory):
        if render(path.stem, path.read_text("utf-8")) != path.read_text("utf-8"):
            stale.append(path.relative_to(REPO).as_posix())
    return stale


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m buldoz_aws.registry.tfmap",
                                     description="Draft the generated part of the Terraform map's per-type files.")
    parser.add_argument("types", nargs="*", help="Terraform types (default: every file in registry/aws/terraform)")
    parser.add_argument("--check", action="store_true", help="exit 1 when a file's generated part is stale")
    args = parser.parse_args(argv)
    if args.check:
        stale = check()
        for rel in stale:
            print(f"{rel}: generated part is stale (run python -m buldoz_aws.registry.tfmap)", file=sys.stderr)
        return 1 if stale else 0
    types = args.types or [p.stem for p in files()]
    for path in write(types):
        print(path.relative_to(REPO).as_posix())
    return 0


if __name__ == "__main__":
    sys.exit(main())
