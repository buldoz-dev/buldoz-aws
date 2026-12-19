"""Per-type coverage: what a native type must carry (docs/plan/aws-coverage.md
§ Definition of done, § Conformance additions), checked from the files alone.

For every natively served type:

| Item | What |
|---|---|
| ``mapping`` | the mapping (``mappings/AWS/<Service>/<Type>.yaml``) or a hand-written driver |
| ``overlay`` | the curated overlay (``registry/aws/curated/AWS/<Service>/<Type>.yaml``) |
| ``schema`` | the pinned CloudFormation schema, its sha256 in ``SOURCES.json`` |
| ``samples`` | the matrix's samples file |
| ``samples.update`` | an ``update`` (when the mapping can update) |
| ``samples.replace`` | a ``replace`` (when the type has create-only properties) |
| ``samples.drift`` | at least one drift |
| ``samples.verify.create``, ``samples.verify.update`` | out-of-band checks after create and after update |
| ``scenarios`` | the vector scenarios (``mapping-vectors/scenarios/<Service>/<Type>.yaml``) |
| ``vectors.<op>`` | spec § 17.5's minimum: create, read, read-not-found, update (when the mapping updates), update-create-only (when create-only properties exist), delete, tag and untag (when the mapping tags), plan_identifier (when the identity is derived), list (when the mapping lists) |
| ``permissions`` | derived (``permissions/derived.json``) and cross-checked with the CloudFormation handlers (``registry/aws/permissions-crosscheck.json``) |
| ``no-draft`` | no ``x-draft`` note left (the draft generator's open questions) |

Not checked here: the janitor type (buldoz-testinfra) and the real-AWS record
(◆ ``verified`` in the samples file, written by a batch run's report).

    uv run python -m conformance.aws.coverage      # the table: one row per type, its gaps
"""

from __future__ import annotations

import json
import re
from functools import cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
MAPPINGS = ROOT / "packages" / "buldoz-aws" / "src" / "buldoz_aws" / "mappings"
CURATED = ROOT / "registry" / "aws" / "curated"
UPSTREAM = ROOT / "registry" / "upstream" / "cloudformation"
SAMPLES = ROOT / "conformance" / "aws" / "samples"
VECTORS = ROOT / "conformance" / "mapping-vectors"
DERIVED = ROOT / "packages" / "buldoz-aws" / "src" / "buldoz_aws" / "permissions" / "derived.json"
CROSSCHECK = ROOT / "registry" / "aws" / "permissions-crosscheck.json"
BUNDLE = ROOT / "packages" / "buldoz-aws" / "src" / "buldoz_aws" / "bundle"

_DRAFT = re.compile(r"^\s*x-draft\s*:", re.MULTILINE)
# vector operations that count as the type's list (selectors: spec § 10.9)
LISTS = ("list", "list_by_owner", "children")


def parts(type_name: str) -> tuple[str, str]:
    """``aws:AWS::SQS::Queue`` → ``("SQS", "Queue")``."""
    _, service, name = type_name.split("::")
    return service, name


@cache
def _json(path: Path) -> Any:
    return json.loads(path.read_text("utf-8"))


def _yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text("utf-8")) if path.is_file() else None


def _entry(type_name: str) -> dict[str, Any]:
    from buldoz_core.registry import Bundle

    return Bundle.open(BUNDLE).entry(type_name)


def _vector_kinds(service: str, name: str) -> set[str]:
    """The § 17.5 kinds the type's vectors cover (an operation, refined by its outcome)."""
    kinds = set()
    for path in (VECTORS / service / name).glob("*.json"):
        vector = _json(path)
        op, error = vector["operation"], vector["expect"].get("error")
        if op == "read" and error and error["class"] == "NotFound":
            op = "read-not-found"
        elif op == "update" and error and error["code"] == "NotUpdatable":
            op = "update-create-only"
        elif op in ("update_step", "apply_update"):
            op = "update"
        elif op in LISTS:
            op = "list"
        kinds.add(op)
    return kinds


def gaps(type_name: str, hand_written: bool = False) -> list[str]:
    """The items ``type_name`` lacks (module docstring), in table order."""
    service, name = parts(type_name)
    out: list[str] = []
    mapping_path = MAPPINGS / "AWS" / service / f"{name}.yaml"
    mapping = _yaml(mapping_path) or {}
    if not mapping and not hand_written:
        out.append("mapping")
    overlay_path = CURATED / "AWS" / service / f"{name}.yaml"
    if not overlay_path.is_file():
        out.append("overlay")
    schema = f"aws-{service.lower()}-{name.lower()}.json"
    if not (UPSTREAM / schema).is_file() or schema not in _json(UPSTREAM / "SOURCES.json")["files"]:
        out.append("schema")

    entry = _entry(type_name)
    create_only = bool(entry.get("create_only"))
    updates = bool(mapping.get("update") or mapping.get("steps")) or hand_written
    tags = bool(mapping.get("tags")) or (hand_written and bool((entry.get("ownership") or {}).get("tag_property")))
    lists = bool(mapping.get("list")) or hand_written
    derived = (entry.get("identity") or {}).get("assigned") == "derived"

    samples_path = SAMPLES / "AWS" / service / f"{name}.yaml"
    samples = _yaml(samples_path)
    if samples is None:
        out.append("samples")
    else:
        verify = samples.get("verify") or {}
        if updates and not samples.get("update"):
            out.append("samples.update")
        if create_only and not samples.get("replace"):
            out.append("samples.replace")
        if not samples.get("drift"):
            out.append("samples.drift")
        if "create" not in verify:
            out.append("samples.verify.create")
        if samples.get("update") and "update" not in verify:
            out.append("samples.verify.update")

    if mapping:  # a hand-written driver has no vectors (the format is for mappings)
        if not (VECTORS / "scenarios" / service / f"{name}.yaml").is_file():
            out.append("scenarios")
        kinds = _vector_kinds(service, name)
        wanted = ["create", "read", "read-not-found"]
        wanted += ["update"] if updates else []
        wanted += ["update-create-only"] if create_only else []
        wanted += ["delete"]
        wanted += ["tag", "untag"] if tags else []
        wanted += ["plan_identifier"] if derived else []
        wanted += ["list"] if lists else []
        out += [f"vectors.{k}" for k in wanted if k not in kinds]

    if type_name not in _json(DERIVED)["types"] or type_name not in _json(CROSSCHECK):
        out.append("permissions")
    files = [mapping_path, overlay_path, samples_path, VECTORS / "scenarios" / service / f"{name}.yaml"]
    if any(p.is_file() and _DRAFT.search(p.read_text("utf-8")) for p in files):
        out.append("no-draft")
    return out


def native_types() -> dict[str, bool]:
    """Every natively served type → whether its driver is hand-written."""
    from buldoz_aws.types import DRIVERS, HAND_WRITTEN

    return {t: t in HAND_WRITTEN for t in sorted(DRIVERS)}


def report() -> dict[str, list[str]]:
    return {t: gaps(t, hand) for t, hand in native_types().items()}


def main() -> int:
    rows = report()
    width = max(map(len, rows))
    for type_name, missing in rows.items():
        print(f"{type_name:{width}}  {', '.join(missing) or 'complete'}")
    print(f"{sum(not m for m in rows.values())}/{len(rows)} complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
