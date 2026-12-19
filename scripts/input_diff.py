"""Compare the provider's vendored AWS inputs with upstream's current ones and
write a review report (docs/plan/aws-coverage.md § Tracking AWS: weekly input
refresh; the weekly workflow .github/workflows/refresh.yml runs it).

    uv run python scripts/input_diff.py STAGE --fetch                 # download upstream's inputs into STAGE, report
    uv run python scripts/input_diff.py STAGE --bundle --out r.md     # report on a stage, with the bundle a refresh builds
    uv run python scripts/input_diff.py STAGE --apply                 # pin the staged CloudFormation archive

Inputs compared (vendored → upstream):

- the CloudFormation schema archive of eu-west-1, the build's input (pinned by
  digest in ``registry/upstream/cloudformation-archive/SOURCES.json``), and the
  per-file schemas pinned for the native types (``registry/upstream/cloudformation``,
  which a refresh does not move: the report says what a re-pin would bring);
- the archive of eu-north-1 (the real-AWS test region): fetched for the report
  only, never stored (types the build serves that the test region lacks);
- the Service Authorization Reference files of ``registry/upstream/service-reference``;
- botocore: the locked version (installed) against PyPI's latest, for the
  services the provider calls;
- hashicorp/aws (tfaws's recording): the pinned version against the registry's
  latest (re-recording stays manual: registry/upstream/tfplugin/NOTICE.md).

The stage (``STAGE``) holds upstream's bytes verbatim plus ``manifest.json``
(URLs, digests, versions): ``--fetch`` fills it, a later run reads it again
without the network, and the tests use recorded stages
(``packages/buldoz-aws/tests/fixtures/input_diff``). The diff itself is pure
and deterministic: same vendored inputs and stage, same report.

``--apply`` replaces only the pinned archive (local copy and SOURCES.json);
the service reference (``sync_service_reference.py --refresh``) and botocore
(``uv lock --upgrade-package botocore``) have their own tools, which the
workflow runs after this script.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import io
import json
import sys
import tomllib
import urllib.request
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
PINNED = REPO / "registry" / "upstream" / "cloudformation"
SERVICE_REFERENCE = REPO / "registry" / "upstream" / "service-reference"
CURATED = REPO / "registry" / "aws" / "curated"
REPORT = REPO / "registry" / "aws" / "generated-report.json"
DERIVED = REPO / "packages" / "buldoz-aws" / "src" / "buldoz_aws" / "permissions" / "derived.json"
LOCK = REPO / "uv.lock"
TFAWS_LOCK = REPO / "registry" / "tfaws" / "buldoz.lock"

PRIMARY = "eu-west-1"  # the build's archive
REGIONS = (PRIMARY, "eu-north-1")  # eu-north-1: the real-AWS test region (report only)
ARCHIVE_URL = "https://schema.cloudformation.{region}.amazonaws.com/CloudformationSchema.zip"
SERVICE_REFERENCE_INDEX = "https://servicereference.us-east-1.amazonaws.com/"
PYPI = "https://pypi.org/pypi/botocore/json"
TOFU = "https://registry.opentofu.org/v1/providers/hashicorp/aws/versions"
BOTOCORE_FILES = ("service-2", "paginators-1", "waiters-2")
USER_AGENT = "buldoz-aws-input-diff/1 (+https://buldoz.dev)"
LIST_CAP = 30  # names listed in one line before "… N more"
MAX_DEPTH = 12  # schema / shape nesting followed


# =========================================================================== snapshots


@dataclass
class Snapshot:
    """One side of the comparison: what is vendored, or what upstream serves."""

    cfn: dict[str, dict[str, Any]]  # typeName → schema (eu-west-1 archive)
    cfn_meta: dict[str, Any]  # sha256, size, last_modified, etag, url
    service_reference: dict[str, dict[str, Any]]  # IAM prefix → document
    service_reference_meta: dict[str, dict[str, Any]]  # prefix → url, modified, sha256
    botocore_version: str
    botocore: dict[str, dict[str, Any]]  # service → {"service-2": …, "paginators-1": …, "waiters-2": …}
    tfaws_version: str | None = None
    regions: dict[str, dict[str, Any]] = field(default_factory=dict)  # other region → {meta, types}


def read_archive(data: bytes) -> dict[str, dict[str, Any]]:
    out = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in sorted(z.namelist()):
            if name.endswith(".json"):
                schema = json.loads(z.read(name))
                out[schema["typeName"]] = schema
    return out


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _botocore_data_dir() -> Path:
    import botocore

    return Path(botocore.__file__).parent / "data"


def _locked_version(lock: Path, package: str) -> str | None:
    for pkg in tomllib.loads(lock.read_text("utf-8")).get("package", []):
        if pkg.get("name") == package:
            return pkg.get("version")
    return None


def _read_model_file(directory: Path, name: str) -> dict[str, Any] | None:
    for candidate in (directory / f"{name}.json", directory / f"{name}.json.gz"):
        if candidate.is_file():
            data = candidate.read_bytes()
            return json.loads(gzip.decompress(data) if candidate.suffix == ".gz" else data)
    return None


def installed_models(services: Iterable[str]) -> dict[str, dict[str, Any]]:
    """The models of ``services`` in the installed botocore (latest API version of each)."""
    root = _botocore_data_dir()
    out: dict[str, dict[str, Any]] = {}
    for service in sorted(set(services)):
        versions = sorted(p for p in (root / service).glob("*") if p.is_dir()) if (root / service).is_dir() else []
        if not versions:
            continue
        out[service] = {name: doc for name in BOTOCORE_FILES
                        if (doc := _read_model_file(versions[-1], name)) is not None}
    return out


def vendored(services: Iterable[str]) -> Snapshot:
    """The inputs the checkout builds from. botocore is the installed one, which
    must be the locked one (``uv sync --locked``)."""
    import botocore

    from buldoz_aws.permissions.reference import read_document
    from buldoz_aws.registry import inputs

    archive = inputs.ensure_archive()
    locked = _locked_version(LOCK, "botocore")
    if locked and botocore.__version__ != locked:
        raise SystemExit(f"installed botocore {botocore.__version__} is not the locked {locked}: uv sync --locked")
    sources = json.loads((SERVICE_REFERENCE / "SOURCES.json").read_text("utf-8"))["files"]
    tfaws = json.loads(TFAWS_LOCK.read_text("utf-8"))["providers"]["tfaws"]["version"] if TFAWS_LOCK.is_file() else None
    return Snapshot(
        cfn=read_archive(archive.read_bytes()),
        cfn_meta={k: v for k, v in inputs.pinned().items() if k in ("sha256", "size", "last_modified", "etag", "url")},
        service_reference={p: json.loads(read_document(SERVICE_REFERENCE, p)) for p in sorted(sources)},
        service_reference_meta={p: {k: m[k] for k in ("url", "modified", "sha256") if k in m}
                                for p, m in sorted(sources.items())},
        botocore_version=botocore.__version__,
        botocore=installed_models(services),
        tfaws_version=tfaws,
    )


def load_stage(stage: Path) -> Snapshot:
    """A stage written by ``fetch`` (or recorded for the tests)."""
    manifest = json.loads((stage / "manifest.json").read_text("utf-8"))
    cfn = manifest["cfn"]
    regions = {}
    for region, meta in sorted(cfn.items()):
        if region != PRIMARY:
            regions[region] = {"meta": meta, "types": sorted(read_archive((stage / "cfn" / f"{region}.zip").read_bytes()))}
    srm = manifest["service_reference"]["files"]
    botocore: dict[str, dict[str, Any]] = {}
    for service in manifest["botocore"]["services"]:
        files = {name: json.loads(p.read_bytes()) for name in BOTOCORE_FILES
                 if (p := stage / "botocore" / service / f"{name}.json").is_file()}
        if files:
            botocore[service] = files
    return Snapshot(
        cfn=read_archive((stage / "cfn" / f"{PRIMARY}.zip").read_bytes()),
        cfn_meta=cfn[PRIMARY],
        service_reference={p: json.loads((stage / "service-reference" / f"{p}.json").read_bytes()) for p in sorted(srm)},
        service_reference_meta=srm,
        botocore_version=manifest["botocore"]["version"],
        botocore=botocore,
        tfaws_version=(manifest.get("tfaws") or {}).get("version"),
        regions=regions,
    )


# =========================================================================== fetching


def _open(url: str, timeout: float = 120):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - fixed public https URLs


def http_get(url: str) -> tuple[bytes, Mapping[str, str]]:
    with _open(url) as answer:
        return answer.read(), dict(answer.headers)


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def fetch(stage: Path, services: Iterable[str], prefixes: Iterable[str],
          get: Callable[[str], tuple[bytes, Mapping[str, str]]] = http_get) -> None:
    """Download upstream's current inputs into ``stage`` (replaced): both regions'
    archives, the service reference files of ``prefixes``, the models of
    ``services`` from PyPI's latest botocore wheel (checked against PyPI's
    digest) and hashicorp/aws's latest version. Public endpoints, no credentials."""
    stage.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {"retrieved": dt.date.today().isoformat(), "cfn": {}}
    (stage / "cfn").mkdir(exist_ok=True)
    for region in REGIONS:
        url = ARCHIVE_URL.format(region=region)
        data, headers = get(url)
        (stage / "cfn" / f"{region}.zip").write_bytes(data)
        manifest["cfn"][region] = {"url": url, "sha256": _sha256(data), "size": len(data),
                                   "last_modified": headers.get("Last-Modified"), "etag": headers.get("ETag"),
                                   "schemas": len(read_archive(data))}
    index = {e["service"]: e for e in json.loads(get(SERVICE_REFERENCE_INDEX)[0])}
    (stage / "service-reference").mkdir(exist_ok=True)
    files = {}
    for prefix in sorted(set(prefixes)):
        if prefix not in index:
            continue  # gone from the index: the diff reports the service as removed
        data, _ = get(index[prefix]["url"])
        (stage / "service-reference" / f"{prefix}.json").write_bytes(data)
        files[prefix] = {"url": index[prefix]["url"], "modified": index[prefix]["modified"], "sha256": _sha256(data)}
    manifest["service_reference"] = {"index": SERVICE_REFERENCE_INDEX, "files": files}
    pypi = json.loads(get(PYPI)[0])
    version = pypi["info"]["version"]
    wheel = next(u for u in pypi["urls"] if u["packagetype"] == "bdist_wheel")
    data, _ = get(wheel["url"])
    if _sha256(data) != wheel["digests"]["sha256"]:
        raise SystemExit(f"{wheel['url']}: SHA-256 differs from PyPI's")
    services = sorted(set(services))
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        for service in services:
            versions = sorted({n.split("/")[3] for n in names if n.startswith(f"botocore/data/{service}/")
                               and n.count("/") == 4})
            if not versions:
                continue
            (stage / "botocore" / service).mkdir(parents=True, exist_ok=True)
            for name in BOTOCORE_FILES:
                for suffix in (".json", ".json.gz"):
                    member = f"botocore/data/{service}/{versions[-1]}/{name}{suffix}"
                    if member in names:
                        raw = z.read(member)
                        (stage / "botocore" / service / f"{name}.json").write_bytes(
                            gzip.decompress(raw) if suffix.endswith(".gz") else raw)
    manifest["botocore"] = {"version": version, "wheel": wheel["filename"], "sha256": wheel["digests"]["sha256"],
                            "services": services}
    try:
        tofu = json.loads(get(TOFU)[0])
        stable = [v["version"] for v in tofu["versions"] if all(p.isdigit() for p in v["version"].split("."))]
        manifest["tfaws"] = {"source": "registry.opentofu.org/hashicorp/aws", "version": max(stable, key=_version_key)}
    except (OSError, ValueError, KeyError) as exc:  # report-only input: its absence must not stop the refresh
        print(f"hashicorp/aws version not fetched: {exc}", file=sys.stderr)
    (stage / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", "utf-8")


# =========================================================================== repository context


@dataclass
class Context:
    """What the checkout makes of the inputs: the native types and their API
    calls, the pinned per-file schemas, the actions the provider derives."""

    native: dict[str, list[str]]  # typeName → ["client:Op", …] its mapping calls
    pinned: dict[str, dict[str, Any]]  # typeName → per-file schema
    shell: list[str] = field(default_factory=list)  # the provider's own calls ("client:Op")
    used_actions: list[str] = field(default_factory=list)  # "prefix:Action" the provider derives
    api_ahead: dict[str, list[str]] = field(default_factory=dict)  # typeName → names CloudFormation should add
    report: dict[str, Any] | None = None  # registry/aws/generated-report.json

    @property
    def services(self) -> list[str]:
        return sorted({c.split(":", 1)[0] for calls in [*self.native.values(), self.shell] for c in calls})

    @classmethod
    def from_json(cls, data: Mapping[str, Any], pinned: dict[str, dict[str, Any]],
                  report: dict[str, Any] | None = None) -> Context:
        return cls(native=dict(data["native"]), pinned=pinned, shell=list(data.get("shell") or []),
                   used_actions=list(data.get("used_actions") or []), api_ahead=dict(data.get("api_ahead") or {}),
                   report=report)


def _actions_in(node: Any) -> Iterable[str]:
    if isinstance(node, dict):
        if isinstance(node.get("action"), str):
            yield node["action"]
        for value in node.values():
            yield from _actions_in(value)
    elif isinstance(node, list):
        for item in node:
            yield from _actions_in(item)


def _api_ahead(node: Any) -> Iterable[str]:
    """Names marked ``api_ahead`` in a curated schema (§ API before CloudFormation)."""
    if isinstance(node, dict):
        for name, child in (node.get("properties") or {}).items():
            if isinstance(child, dict) and isinstance(child.get("api_ahead"), dict):
                yield str(child["api_ahead"].get("name_guess") or name)
            yield from _api_ahead(child)
        for key in ("items", "definitions"):
            value = node.get(key)
            if isinstance(value, dict):
                for child in (value.values() if key == "definitions" else [value]):
                    yield from _api_ahead(child)


def load_pinned(directory: Path = PINNED) -> dict[str, dict[str, Any]]:
    out = {}
    for path in sorted(directory.glob("*.json")):
        schema = json.loads(path.read_text("utf-8"))
        if "typeName" in schema:
            out[schema["typeName"]] = schema
    return out


def repo_context() -> Context:
    import yaml

    from buldoz_aws import types as drivers
    from buldoz_aws.permissions import derive

    native = {name.removeprefix("aws:"): sorted(set(derive._each_call(derive.parts_of(drv.doc))))  # noqa: SLF001
              for name, drv in sorted(drivers.MAPPED.items())}
    for name in drivers.DRIVERS:  # a driver without a mapping: no calls known here
        native.setdefault(name.removeprefix("aws:"), [])
    shell = sorted({f"{client}:{op}" for calls in derive.SHELL.values() for client, op, _ in calls})
    used = sorted(set(_actions_in(json.loads(DERIVED.read_text("utf-8"))))) if DERIVED.is_file() else []
    ahead: dict[str, list[str]] = {}
    for path in sorted(CURATED.glob("AWS/*/*.yaml")):
        doc = yaml.safe_load(path.read_text("utf-8")) or {}
        names = sorted(set(_api_ahead(doc.get("schema") or {})))
        if names:
            ahead[str(doc.get("type", "")).removeprefix("aws:")] = names
    report = json.loads(REPORT.read_text("utf-8")) if REPORT.is_file() else None
    return Context(native=native, pinned=load_pinned(), shell=shell, used_actions=used, api_ahead=ahead,
                   report=report)


# =========================================================================== CloudFormation diff


def _resolve(node: Any, root: Mapping[str, Any]) -> tuple[Any, str | None]:
    ref = node.get("$ref") if isinstance(node, Mapping) else None
    if isinstance(ref, str) and ref.startswith("#/definitions/"):
        name = ref.rsplit("/", 1)[1]
        return (root.get("definitions") or {}).get(name), name
    return node, None


def _type_of(node: Mapping[str, Any]) -> str:
    kind = node.get("type")
    if isinstance(kind, list):
        return "|".join(sorted(str(k) for k in kind))
    if kind:
        return str(kind)
    if "properties" in node:
        return "object"
    if any(k in node for k in ("oneOf", "anyOf", "allOf")):
        return "union"
    return "any"


def flatten_schema(schema: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Every property path of a CloudFormation schema (``A.B[].C``, ``[]``: list
    items, ``{}``: map values), ``$ref`` resolved, with its type and enum."""
    out: dict[str, dict[str, Any]] = {}

    def walk(node: Any, path: str, stack: tuple[str, ...]) -> None:
        if len(stack) > MAX_DEPTH:
            return
        node, ref = _resolve(node, schema)
        if not isinstance(node, Mapping):
            return
        recursive = bool(ref and ref in stack)  # recorded, not followed again
        stack = (*stack, ref) if ref else stack
        if path:
            desc: dict[str, Any] = {"type": _type_of(node)}
            if isinstance(node.get("enum"), list):
                desc["enum"] = sorted(str(v) for v in node["enum"])
            if path in out:  # a union's alternatives may describe one path twice
                old = out[path]
                desc = {"type": "|".join(sorted(set(old["type"].split("|")) | set(desc["type"].split("|")))),
                        **({"enum": sorted(set(old.get("enum", [])) | set(desc.get("enum", [])))}
                           if "enum" in old or "enum" in desc else {})}
            out[path] = desc
        if recursive:
            return
        for name, child in (node.get("properties") or {}).items():
            walk(child, f"{path}.{name}" if path else name, stack)
        if isinstance(node.get("items"), Mapping):
            walk(node["items"], f"{path}[]", stack)
        values = node.get("additionalProperties")
        if not isinstance(values, Mapping):
            values = next(iter((node.get("patternProperties") or {}).values()), None)
        if isinstance(values, Mapping) and path:
            walk(values, f"{path}{{}}", stack)
        for key in ("oneOf", "anyOf", "allOf"):
            for alternative in node.get(key) or []:
                walk(alternative, path, stack)

    walk({"properties": schema.get("properties") or {}}, "", ())
    return out


def _pointer_list(schema: Mapping[str, Any], key: str) -> set[str]:
    return {str(p).removeprefix("/properties/").replace("/", ".") for p in schema.get(key) or []}


POINTER_LISTS = (("createOnlyProperties", "create-only"), ("readOnlyProperties", "read-only"),
                 ("writeOnlyProperties", "write-only"), ("required", "required"),
                 ("primaryIdentifier", "primary identifier"), ("deprecatedProperties", "deprecated"))


def _required(schema: Mapping[str, Any]) -> set[str]:
    return {str(p) for p in schema.get("required") or []}


def _handlers(schema: Mapping[str, Any]) -> dict[str, set[str]]:
    return {h: set((v or {}).get("permissions") or []) for h, v in (schema.get("handlers") or {}).items()}


def provisionable(schema: Mapping[str, Any]) -> bool:
    handlers = schema.get("handlers") or {}
    return "create" in handlers and "read" in handlers


def _added_removed(old: Iterable[str], new: Iterable[str]) -> dict[str, list[str]]:
    old, new = set(old), set(new)
    out = {}
    if new - old:
        out["+"] = sorted(new - old)
    if old - new:
        out["-"] = sorted(old - new)
    return out


def _topmost(paths: Iterable[str]) -> list[str]:
    """``paths`` without those below another of them (``A.B`` goes when ``A`` is there)."""
    kept: list[str] = []
    for path in sorted(paths):
        if not any(path.startswith(k) and path[len(k)] in ".[{" for k in kept):
            kept.append(path)
    return kept


def schema_diff(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """What moved between two schemas of one type (empty: nothing but text)."""
    out: dict[str, Any] = {}
    a, b = flatten_schema(old), flatten_schema(new)
    if props := _added_removed(a, b):  # the topmost: a new object's own members are not listed
        out["properties"] = {k: _topmost(v) for k, v in props.items()}
    retyped = [[p, a[p]["type"], b[p]["type"]] for p in sorted(set(a) & set(b)) if a[p]["type"] != b[p]["type"]]
    if retyped:
        out["retyped"] = retyped
    enums = {}
    for p in sorted(set(a) & set(b)):
        if "enum" in a[p] or "enum" in b[p]:
            moved = _added_removed(a[p].get("enum", []), b[p].get("enum", []))
            if moved:
                enums[p] = moved
    if enums:
        out["enums"] = enums
    lists = {}
    for key, label in POINTER_LISTS:
        moved = (_added_removed(_required(old), _required(new)) if key == "required"
                 else _added_removed(_pointer_list(old, key), _pointer_list(new, key)))
        if moved:
            lists[label] = {k: _topmost(v) for k, v in moved.items()}
    if lists:
        out["lists"] = lists
    ha, hb = _handlers(old), _handlers(new)
    if handlers := _added_removed(ha, hb):
        out["handlers"] = handlers
    permissions = {h: moved for h in sorted(set(ha) & set(hb)) if (moved := _added_removed(ha[h], hb[h]))}
    if permissions:
        out["permissions"] = permissions
    tagging = sorted(k for k in set(old.get("tagging") or {}) | set(new.get("tagging") or {})
                     if (old.get("tagging") or {}).get(k) != (new.get("tagging") or {}).get(k))
    if tagging:
        out["tagging"] = tagging
    if provisionable(old) != provisionable(new):
        out["provisionable"] = [provisionable(old), provisionable(new)]
    return out


def property_names(schema: Mapping[str, Any]) -> set[str]:
    """Every property name at any depth (for the "API before CloudFormation" check)."""
    names = set()
    for path in flatten_schema(schema):
        leaf = path.replace("[]", "").replace("{}", "").rsplit(".", 1)[-1]
        if leaf:
            names.add(leaf)
    return names


# =========================================================================== botocore diff


def _member_paths(model: Mapping[str, Any], shape: str | None, prefix: str) -> dict[str, dict[str, Any]]:
    """Every member path under ``shape`` (``prefix.Member.Sub[].X{}``): its
    botocore type, the shape it is (``shape``), the structure holding it and
    its member name there (``key``: ``Structure.Member``), its enum, whether
    that structure requires it, and the path above it (``up``)."""
    shapes = model.get("shapes") or {}
    out: dict[str, dict[str, Any]] = {}

    def walk(name: str | None, path: str, up: str | None, key: str | None, stack: tuple[str, ...],
             required: bool) -> None:
        node = shapes.get(name) if name else None
        if not isinstance(node, Mapping) or len(stack) > MAX_DEPTH:
            return
        if up is not None:
            desc: dict[str, Any] = {"type": node.get("type", "?"), "shape": name, "key": key, "up": up}
            if isinstance(node.get("enum"), list):
                desc["enum"] = sorted(str(v) for v in node["enum"])
            if required:
                desc["required"] = True
            out[path] = desc
        if name in stack:
            return
        stack = (*stack, name)
        kind = node.get("type")
        if kind == "structure":
            req = set(node.get("required") or [])
            for member, ref in (node.get("members") or {}).items():
                walk(ref.get("shape"), f"{path}.{member}", path, f"{name}.{member}", stack, member in req)
        elif kind == "list":
            walk((node.get("member") or {}).get("shape"), f"{path}[]", path, f"{name}[]", stack, False)
        elif kind == "map":
            walk((node.get("value") or {}).get("shape"), f"{path}{{}}", path, f"{name}{{}}", stack, False)

    walk(shape, prefix, None, None, (), False)
    return out


def operation_paths(model: Mapping[str, Any], op: str) -> dict[str, dict[str, Any]] | None:
    """The member paths of ``op``'s input (``Op.in…``) and output (``Op.out…``); None
    when the model has no such operation."""
    operation = (model.get("operations") or {}).get(op)
    if operation is None:
        return None
    out = {}
    for side, label in (("input", "in"), ("output", "out")):
        shape = (operation.get(side) or {}).get("shape")
        out.update(_member_paths(model, shape, f"{op}.{label}"))
    return out


def api_diff(old: Mapping[str, Mapping[str, Any]], new: Mapping[str, Mapping[str, Any]], calls: Iterable[str],
             cfn_names: set[str]) -> dict[str, Any]:
    """The botocore changes one native type meets through the calls its mapping
    makes (``client:Op``), by shape rather than by path (a shape reached by
    several calls is one change): members added and removed (the topmost
    only: a new structure's own members are not listed), enum values,
    required members, operations gone. ``old``/``new``: botocore service →
    service-2 model. An added member the type **sends** (an input) whose name
    the CloudFormation schema has nowhere (``cfn_names``) is an "API before
    CloudFormation" candidate (``ahead``)."""
    added: dict[str, dict[str, Any]] = {}
    removed: dict[str, dict[str, Any]] = {}
    enums: dict[str, dict[str, Any]] = {}
    required: dict[str, dict[str, Any]] = {}
    gone: list[str] = []
    for call in sorted(set(calls)):
        client, op = call.split(":", 1)
        a = operation_paths(old.get(client) or {}, op)
        b = operation_paths(new.get(client) or {}, op)
        if b is None:
            if a is not None:
                gone.append(call)
            continue
        a = a or {}
        for mine, other, into in ((b, a, added), (a, b, removed)):
            for path in sorted(set(mine) - set(other)):
                desc = mine[path]
                if desc["up"] in mine and desc["up"] not in other:
                    continue  # below a member that is itself new (or gone)
                item = into.setdefault(desc["key"], {"type": desc["type"], "calls": [], "sent": False})
                if call not in item["calls"]:
                    item["calls"].append(call)
                item["sent"] = item["sent"] or path.startswith(f"{op}.in.")
        for path in sorted(set(a) & set(b)):
            moved = _added_removed(a[path].get("enum", []), b[path].get("enum", []))
            if moved:
                item = enums.setdefault(b[path]["shape"], {**moved, "calls": []})
                if call not in item["calls"]:
                    item["calls"].append(call)
            if bool(a[path].get("required")) != bool(b[path].get("required")):
                item = required.setdefault(b[path]["key"], {"now": bool(b[path].get("required")), "calls": []})
                if call not in item["calls"]:
                    item["calls"].append(call)
    for key, item in added.items():
        item["ahead"] = item["sent"] and key.rsplit(".", 1)[-1] not in cfn_names
    out: dict[str, Any] = {}
    for name, value in (("added", added), ("removed", removed), ("enums", enums), ("required", required)):
        if value:
            out[name] = dict(sorted(value.items()))
    if gone:
        out["operations_gone"] = gone
    return out


def service_diff(old: Mapping[str, Any] | None, new: Mapping[str, Any] | None) -> dict[str, Any]:
    old, new = old or {}, new or {}
    out = {}
    for key, inner, label in (("service-2", "operations", "operations"), ("waiters-2", "waiters", "waiters"),
                              ("paginators-1", "pagination", "paginators")):
        moved = _added_removed((old.get(key) or {}).get(inner) or {}, (new.get(key) or {}).get(inner) or {})
        if moved:
            out[label] = moved
    return out


# =========================================================================== service reference diff


def _boto3_ops(doc: Mapping[str, Any]) -> dict[str, list[str]]:
    """``client:Op`` → its authorized actions (``prefix:Action``), sorted."""
    out = {}
    for op in doc.get("Operations") or []:
        actions = sorted(f"{a['Service']}:{a['Name']}" for a in op.get("AuthorizedActions") or [])
        for sdk in op.get("SDK") or []:
            if sdk.get("Package") == "Boto3":
                out[f"{sdk['Name']}:{op['Name']}"] = actions
    return out


def _action_facts(action: Mapping[str, Any]) -> dict[str, Any]:
    return {"resources": sorted(r["Name"] for r in action.get("Resources") or []),
            "condition_keys": sorted(action.get("ActionConditionKeys") or []),
            "labels": sorted(k for k, v in ((action.get("Annotations") or {}).get("Properties") or {}).items() if v)}


def reference_diff(prefix: str, old: Mapping[str, Any] | None, new: Mapping[str, Any] | None,
                   calls: set[str], used: set[str]) -> dict[str, Any]:
    old, new = old or {}, new or {}
    if not new:
        return {"gone": True}
    out: dict[str, Any] = {}
    oa = {a["Name"]: a for a in old.get("Actions") or []}
    na = {a["Name"]: a for a in new.get("Actions") or []}
    if actions := _added_removed(oa, na):
        out["actions"] = actions
    if resources := _added_removed((r["Name"] for r in old.get("Resources") or []),
                                   (r["Name"] for r in new.get("Resources") or [])):
        out["resources"] = resources
    if keys := _added_removed((k["Name"] for k in old.get("ConditionKeys") or []),
                              (k["Name"] for k in new.get("ConditionKeys") or [])):
        out["condition_keys"] = keys
    oo, no = _boto3_ops(old), _boto3_ops(new)
    authorized = {c: _added_removed(oo.get(c, []), no.get(c, [])) for c in sorted(calls) if c in oo or c in no}
    if authorized := {c: v for c, v in authorized.items() if v}:
        out["authorized"] = authorized  # derive.py's input: the derived permissions move
    facts = {}
    for name in sorted(set(oa) & set(na)):
        if f"{prefix}:{name}" not in used:
            continue
        a, b = _action_facts(oa[name]), _action_facts(na[name])
        moved = {k: m for k in a if (m := _added_removed(a[k], b[k]))}
        if moved:
            facts[name] = moved
    if facts:
        out["used_actions"] = facts
    return out


# =========================================================================== the whole diff


def diff(old: Snapshot, new: Snapshot, ctx: Context, bundle: dict[str, Any] | None = None) -> dict[str, Any]:
    """The comparison, JSON-able and deterministic (sorted everywhere)."""
    out: dict[str, Any] = {}
    out["inputs"] = {
        "cloudformation": {"vendored": old.cfn_meta, "upstream": new.cfn_meta,
                           "moved": old.cfn_meta.get("sha256") != new.cfn_meta.get("sha256"),
                           "schemas": [len(old.cfn), len(new.cfn)]},
        "service_reference": {"moved": sorted(p for p in set(old.service_reference_meta) | set(new.service_reference_meta)
                                              if (old.service_reference_meta.get(p) or {}).get("sha256")
                                              != (new.service_reference_meta.get(p) or {}).get("sha256"))},
        "botocore": {"vendored": old.botocore_version, "upstream": new.botocore_version,
                     "moved": old.botocore_version != new.botocore_version},
        "tfaws": {"vendored": old.tfaws_version, "upstream": new.tfaws_version,
                  "moved": bool(new.tfaws_version and old.tfaws_version != new.tfaws_version)},
    }

    # -- native types: the pinned per-file schema against the new archive (a re-pin)
    # (what moved upstream this week, and what a re-pin of the per-file schema would bring)
    native: dict[str, Any] = {}
    standing: dict[str, Any] = {}
    old_models = {s: m.get("service-2") or {} for s, m in old.botocore.items()}
    new_models = {s: m.get("service-2") or {} for s, m in new.botocore.items()}
    for name in sorted(ctx.native):
        item: dict[str, Any] = {}
        base = ctx.pinned.get(name) or old.cfn.get(name)
        upstream = new.cfn.get(name)
        if upstream is None:
            item["absent"] = True
        else:
            if old.cfn.get(name) is not None and old.cfn[name] != upstream:
                if week := schema_diff(old.cfn[name], upstream):
                    item["week"] = week
            if base is not None and (repin := schema_diff(base, upstream)):
                if item.get("week"):
                    item["repin"] = repin
                else:
                    standing[name] = repin  # a difference older than this refresh
        cfn_names = property_names(upstream or base or {})
        if api := api_diff(old_models, new_models, ctx.native[name], cfn_names):
            item["api"] = api
        landed = sorted(n for n in ctx.api_ahead.get(name, []) if n in cfn_names)
        if landed:
            item["api_ahead_landed"] = landed
        if item:
            native[name] = item
    out["native"] = native
    out["native_standing"] = standing

    # -- generic types: the old archive against the new one
    natives = set(ctx.native)
    added = sorted(set(new.cfn) - set(old.cfn))
    generic: dict[str, Any] = {
        "added": [[t, provisionable(new.cfn[t])] for t in added],
        "removed": sorted(set(old.cfn) - set(new.cfn)),
        "changed": {},
        "text_only": 0,
    }
    for name in sorted(set(old.cfn) & set(new.cfn) - natives):
        if old.cfn[name] == new.cfn[name]:
            continue
        moved = schema_diff(old.cfn[name], new.cfn[name])
        if moved:
            generic["changed"][name] = moved
        else:
            generic["text_only"] += 1
    out["generic"] = generic

    # -- the test region: types of the build's archive it lacks, and the reverse
    regions = {}
    for region, data in sorted(new.regions.items()):
        types = set(data["types"])
        regions[region] = {"meta": data["meta"], "missing": sorted(set(new.cfn) - types),
                           "extra": sorted(types - set(new.cfn)),
                           "native_missing": sorted(natives - types)}
    out["regions"] = regions

    # -- botocore, per service the provider calls
    services = {}
    for service in ctx.services:
        if moved := service_diff(old.botocore.get(service), new.botocore.get(service)):
            services[service] = moved
    out["botocore"] = services

    # -- service reference
    calls = {c for cs in ctx.native.values() for c in cs} | set(ctx.shell)
    used = set(ctx.used_actions)
    reference = {}
    for prefix in sorted(set(old.service_reference) | set(new.service_reference)):
        if (old.service_reference_meta.get(prefix) or {}).get("sha256") == \
                (new.service_reference_meta.get(prefix) or {}).get("sha256"):
            continue
        moved = reference_diff(prefix, old.service_reference.get(prefix), new.service_reference.get(prefix), calls, used)
        reference[prefix] = moved or {"text_only": True}
    out["service_reference"] = reference

    if bundle is not None:
        out["bundle"] = bundle
    return out


def changed(result: Mapping[str, Any]) -> bool:
    """Whether a refresh changes a tracked input (hashicorp/aws is report only)."""
    inputs = result["inputs"]
    return bool(inputs["cloudformation"]["moved"] or inputs["service_reference"]["moved"]
                or inputs["botocore"]["moved"])


# =========================================================================== the bundle a refresh builds


def _recorded(report: Mapping[str, Any] | None) -> dict[str, Any]:
    report = report or {}
    counts = report.get("counts") or {}
    return {"root": report.get("root"), "types": counts.get("types"), "skipped": counts.get("skipped")}


def unchanged_bundle(report: Mapping[str, Any] | None) -> dict[str, Any]:
    """The bundle section when the archive does not move (the build is the recorded one)."""
    return {"before": _recorded(report), "after": _recorded(report), "moved": False, "newly_skipped": {},
            "no_longer_skipped": []}


def bundle_diff(archive: Path, report: Mapping[str, Any] | None) -> dict[str, Any]:
    """Build the registry with ``archive`` instead of the pinned one (a temporary
    directory, ~25 s) and compare with the recorded report: root, counts,
    newly skipped types; or why the build fails (``stale_override``…)."""
    import tempfile

    from buldoz_aws.registry import build as aws_build
    from buldoz_registry.build import BuildError

    before = dict(report or {})
    out: dict[str, Any] = {"before": _recorded(report)}
    with tempfile.TemporaryDirectory(prefix="buldoz-input-diff-") as tmp:
        try:
            built = aws_build.result(Path(tmp) / "bundle", archive=archive)
        except BuildError as exc:
            out["error"] = sorted({f"{d.code} {'/'.join(str(p) for p in d.path[:2])}" for d in exc.diagnostics})
            return out
    skipped_before = before.get("skipped") or {}
    out["after"] = {"root": built.root, "types": len(built.entries), "skipped": len(built.skipped)}
    out["moved"] = built.root != before.get("root")
    out["newly_skipped"] = {t: built.skipped[t] for t in sorted(set(built.skipped) - set(skipped_before))}
    out["no_longer_skipped"] = sorted(set(skipped_before) - set(built.skipped))
    return out


# =========================================================================== Markdown


def _names(items: Iterable[str], cap: int = LIST_CAP) -> str:
    items = list(items)
    shown = ", ".join(f"`{i}`" for i in items[:cap])
    return shown + (f", … {len(items) - cap} more" if len(items) > cap else "")


def _pm(moved: Mapping[str, list[str]], cap: int = LIST_CAP) -> str:
    parts = []
    if moved.get("+"):
        parts.append("+ " + _names(moved["+"], cap))
    if moved.get("-"):
        parts.append("− " + _names(moved["-"], cap))
    return "; ".join(parts)


def _short(digest: str | None) -> str:
    return (digest or "?")[:12]


def _schema_lines(moved: Mapping[str, Any]) -> list[str]:
    lines = []
    if moved.get("properties"):
        lines.append(f"properties {_pm(moved['properties'])}")
    for path, a, b in moved.get("retyped", []):
        lines.append(f"`{path}` {a} → {b}")
    for path, m in (moved.get("enums") or {}).items():
        lines.append(f"`{path}` enum {_pm(m)}")
    for label, m in (moved.get("lists") or {}).items():
        lines.append(f"{label} {_pm(m)}")
    if moved.get("handlers"):
        lines.append(f"handlers {_pm(moved['handlers'])}")
    for handler, m in (moved.get("permissions") or {}).items():
        lines.append(f"`{handler}` permissions {_pm(m)}")
    if moved.get("tagging"):
        lines.append(f"tagging: {_names(moved['tagging'])}")
    if moved.get("provisionable"):
        a, b = moved["provisionable"]
        lines.append(f"provisionable {'yes' if a else 'no'} → {'yes' if b else 'no'}")
    return lines


def _calls(item: Mapping[str, Any]) -> str:
    return ", ".join(c.split(":", 1)[1] for c in item["calls"])


def _api_lines(api: Mapping[str, Any]) -> list[str]:
    """A native type's botocore changes, one line per shape member or enum."""
    lines = [f"- **`{call}` gone from botocore**" for call in api.get("operations_gone") or []]
    for key, item in (api.get("added") or {}).items():
        star = " ★" if item.get("ahead") else ""
        lines.append(f"- API + `{key}` ({item['type']}){star}: {'sent by' if item['sent'] else 'read from'} "
                     f"{_calls(item)}")
    for key, item in (api.get("removed") or {}).items():
        lines.append(f"- API − `{key}`: {_calls(item)}")
    for shape, item in (api.get("enums") or {}).items():
        lines.append(f"- API enum `{shape}` {_pm(item)}: {_calls(item)}")
    for key, item in (api.get("required") or {}).items():
        lines.append(f"- API `{key}` {'now required' if item['now'] else 'no longer required'}: {_calls(item)}")
    return lines


def _generic_line(name: str, moved: Mapping[str, Any]) -> str:
    bits = []
    props = moved.get("properties") or {}
    if props.get("+"):
        bits.append("+" + ", +".join(props["+"][:8]) + (f" (+{len(props['+']) - 8})" if len(props["+"]) > 8 else ""))
    if props.get("-"):
        bits.append("−" + ", −".join(props["-"][:8]) + (f" (−{len(props['-']) - 8})" if len(props["-"]) > 8 else ""))
    if moved.get("retyped"):
        bits.append(f"{len(moved['retyped'])} retyped")
    if moved.get("enums"):
        bits.append(f"{len(moved['enums'])} enum(s)")
    for label, m in (moved.get("lists") or {}).items():
        bits.append(f"{label} {_pm(m, 4)}")
    if moved.get("handlers"):
        h = moved["handlers"]
        bits.append("handlers " + " ".join([*(f"+{x}" for x in h.get("+", [])), *(f"−{x}" for x in h.get("-", []))]))
    if moved.get("permissions"):
        bits.append("permissions of " + ", ".join(moved["permissions"]))
    if moved.get("tagging"):
        bits.append("tagging")
    if moved.get("provisionable"):
        bits.append("now provisionable" if moved["provisionable"][1] else "no longer provisionable")
    return f"- `{name}`: " + "; ".join(bits)


def render(result: Mapping[str, Any], *, generic_cap: int | None = None, region_lists: bool = True,
           artifact: str | None = None) -> str:
    """The report (Markdown, GitHub flavour). ``generic_cap``: changed generic
    types listed at most (the rest counted, ``artifact`` named for them);
    ``region_lists``: list the types the test region lacks (else count them)."""
    inputs = result["inputs"]
    cfn, boto, tf = inputs["cloudformation"], inputs["botocore"], inputs["tfaws"]
    lines = ["## AWS input refresh", ""]
    lines += ["| Input | Vendored | Upstream | Moves |", "|---|---|---|---|"]
    lines.append(f"| CloudFormation archive ({PRIMARY}) | `{_short(cfn['vendored'].get('sha256'))}` "
                 f"{cfn['schemas'][0]} schemas | `{_short(cfn['upstream'].get('sha256'))}` {cfn['schemas'][1]} schemas, "
                 f"{cfn['upstream'].get('last_modified') or '?'} | {'**yes**' if cfn['moved'] else 'no'} |")
    sr = inputs["service_reference"]["moved"]
    lines.append(f"| Service Authorization Reference | | {len(sr)} file(s) moved | "
                 f"{'**yes**: ' + _names(sr) if sr else 'no'} |")
    lines.append(f"| botocore | {boto['vendored']} | {boto['upstream']} | {'**yes**' if boto['moved'] else 'no'} |")
    lines.append(f"| hashicorp/aws (tfaws recording) | {tf['vendored'] or '?'} | {tf['upstream'] or '?'} | "
                 f"{'**yes**: re-record by hand (registry/upstream/tfplugin/NOTICE.md)' if tf['moved'] else 'no'} |")
    bundle = result.get("bundle")
    if bundle is not None:
        before = bundle["before"]
        if bundle.get("error"):
            lines.append(f"| Registry bundle | `{_short(before.get('root', '').split(':')[-1])}` | **build fails** | "
                         f"**yes** |")
        else:
            after = bundle["after"]
            lines.append(f"| Registry bundle | `{_short((before.get('root') or '').split(':')[-1])}` "
                         f"{before.get('types')} types, {before.get('skipped')} skipped | "
                         f"`{_short(after['root'].split(':')[-1])}` {after['types']} types, {after['skipped']} skipped "
                         f"| {'**yes**' if bundle['moved'] else 'no'} |")
    lines.append("")

    if bundle is not None and (bundle.get("error") or bundle.get("newly_skipped") or bundle.get("no_longer_skipped")):
        lines += ["### Bundle", ""]
        for error in bundle.get("error") or []:
            lines.append(f"- build error: `{error}`")
        for name, why in (bundle.get("newly_skipped") or {}).items():
            lines.append(f"- newly skipped `{name}`: {'; '.join(why)}")
        if bundle.get("no_longer_skipped"):
            lines.append(f"- no longer skipped: {_names(bundle['no_longer_skipped'])}")
        lines.append("")

    native = result["native"]
    lines += ["### Native types", ""]
    if not native:
        lines += ["No change to the native types' schemas or API calls.", ""]
    for name, item in native.items():
        lines.append(f"#### `{name}`")
        lines.append("")
        if item.get("absent"):
            lines.append(f"- **absent from the {PRIMARY} archive**")
        if item.get("week"):
            lines.append("- CloudFormation schema, moved this week:")
            lines += [f"  - {line}" for line in _schema_lines(item["week"])]
        if item.get("repin") and item["repin"] != item.get("week"):
            lines.append("- a re-pin of the per-file schema would bring (it stays pinned until then):")
            lines += [f"  - {line}" for line in _schema_lines(item["repin"])]
        elif item.get("week"):
            lines.append("  - (the per-file schema stays pinned: a re-pin brings this)")
        if item.get("api_ahead_landed"):
            lines.append(f"- `api_ahead` now in CloudFormation (retire the marker): {_names(item['api_ahead_landed'])}")
        lines += _api_lines(item.get("api") or {})
        lines.append("")
    if any(m.get("ahead") for item in native.values() for m in ((item.get("api") or {}).get("added") or {}).values()):
        lines += ["★ API before CloudFormation candidate: a member the mapping could send that the type's "
                  "CloudFormation schema has no property for (§ API before CloudFormation).", ""]
    standing = result.get("native_standing") or {}
    if standing:
        lines += ["<details><summary>Pinned per-file schemas vs the archive (older differences, not new this week)"
                  "</summary>", ""]
        for name, moved in standing.items():
            lines.append(f"- `{name}`: " + "; ".join(_schema_lines(moved)))
        lines += ["", "</details>", ""]

    generic = result["generic"]
    lines += ["### Generic types (Cloud Control tier)", ""]
    if generic["added"]:
        provisionable_new = [t for t, p in generic["added"] if p]
        other = [t for t, p in generic["added"] if not p]
        lines.append(f"- new types, provisionable ({len(provisionable_new)}): {_names(provisionable_new, 200)}")
        if other:
            lines.append(f"- new types, not provisionable ({len(other)}): {_names(other, 200)}")
    if generic["removed"]:
        lines.append(f"- **removed types** ({len(generic['removed'])}): {_names(generic['removed'], 200)}")
    changed_types = list(generic["changed"].items())
    lines.append(f"- changed types: {len(changed_types)}; descriptions or other text only: {generic['text_only']}")
    lines.append("")
    if changed_types:
        shown = changed_types if generic_cap is None else changed_types[:generic_cap]
        lines += ["<details><summary>Changed generic types</summary>", ""]
        lines += [_generic_line(n, m) for n, m in shown]
        if len(shown) < len(changed_types):
            lines.append(f"- … {len(changed_types) - len(shown)} more"
                         + (f" (full report: workflow artifact `{artifact}`)" if artifact else ""))
        lines += ["", "</details>", ""]

    regions = result.get("regions") or {}
    for region, data in regions.items():
        lines += [f"### Test region {region}", ""]
        lines.append(f"Archive `{_short(data['meta'].get('sha256'))}`, {data['meta'].get('schemas', '?')} schemas "
                     "(fetched for this report, not stored).")
        if data["native_missing"]:
            lines.append(f"- **native types absent there**: {_names(data['native_missing'])}")
        lines.append(f"- types of the {PRIMARY} archive absent there: {len(data['missing'])}; only there: "
                     f"{len(data['extra'])}")
        if (data["missing"] or data["extra"]) and not region_lists:
            lines.append("- (lists left out for length" + (f": workflow artifact `{artifact}`)" if artifact else ")"))
        elif data["missing"] or data["extra"]:
            lines += ["", "<details><summary>List</summary>", ""]
            if data["missing"]:
                lines.append(f"- absent from {region}: {_names(data['missing'], 400)}")
            if data["extra"]:
                lines.append(f"- only in {region}: {_names(data['extra'], 400)}")
            lines += ["", "</details>"]
        lines.append("")

    if result["botocore"]:
        lines += [f"### botocore {boto['vendored']} → {boto['upstream']} (services the provider calls)", ""]
        for service, moved in result["botocore"].items():
            lines.append(f"- `{service}`: " + "; ".join(f"{k} {_pm(v)}" for k, v in moved.items()))
        lines.append("")

    if result["service_reference"]:
        lines += ["### Service Authorization Reference", ""]
        for prefix, moved in result["service_reference"].items():
            if moved.get("gone"):
                lines.append(f"- `{prefix}`: **gone from the index**")
                continue
            if moved.get("text_only"):
                lines.append(f"- `{prefix}`: file moved, no action, resource, key or authorization change")
                continue
            bits = [f"{label} {_pm(moved[key])}" for key, label in
                    (("actions", "actions"), ("resources", "resource types"), ("condition_keys", "condition keys"))
                    if moved.get(key)]
            lines.append(f"- `{prefix}`: " + "; ".join(bits) if bits else f"- `{prefix}`:")
            for call, m in (moved.get("authorized") or {}).items():
                lines.append(f"  - `{call}` authorizes {_pm(m)} (the derived permissions move)")
            for action, m in (moved.get("used_actions") or {}).items():
                lines.append(f"  - `{prefix}:{action}` (used): " + "; ".join(f"{k} {_pm(v)}" for k, v in m.items()))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_within(result: Mapping[str, Any], max_chars: int | None, artifact: str | None = None) -> str:
    """``render`` cut to ``max_chars`` (GitHub's PR body limit is 65,536) by listing
    fewer changed generic types."""
    text = render(result)
    if max_chars is None or len(text) <= max_chars:
        return text
    text = render(result, region_lists=False, artifact=artifact)  # the region lists go first: a standing fact
    if len(text) <= max_chars:
        return text
    low, high = 0, len(result["generic"]["changed"])
    while low < high:  # the largest cap that fits
        mid = (low + high + 1) // 2
        if len(render(result, generic_cap=mid, region_lists=False, artifact=artifact)) <= max_chars:
            low = mid
        else:
            high = mid - 1
    text = render(result, generic_cap=low, region_lists=False, artifact=artifact)
    if len(text) > max_chars:
        note = f"\n… cut at {max_chars} characters" + (f" (full report: workflow artifact `{artifact}`)" if artifact
                                                       else "") + "\n"
        text = text[:max_chars - len(note)] + note
    return text


# =========================================================================== apply


def apply_archive(stage: Path) -> bool:
    """Pin the staged eu-west-1 archive: write the local copy and SOURCES.json.
    False when it is already the pinned one."""
    from buldoz_aws.registry import inputs

    manifest = json.loads((stage / "manifest.json").read_text("utf-8"))
    meta = manifest["cfn"][PRIMARY]
    data = (stage / "cfn" / f"{PRIMARY}.zip").read_bytes()
    if _sha256(data) != meta["sha256"]:
        raise SystemExit("the staged archive does not hold the bytes its manifest records")
    sources = json.loads(inputs.SOURCES.read_text("utf-8"))
    entry = sources["files"][inputs.ARCHIVE.name]
    if entry["sha256"] == meta["sha256"]:
        return False
    inputs.write_atomic(inputs.ARCHIVE, data)
    entry.update({"url": meta["url"], "sha256": meta["sha256"], "size": meta["size"],
                  "retrieved": manifest["retrieved"], "last_modified": meta["last_modified"], "etag": meta["etag"],
                  "schemas": meta["schemas"], "mirror": inputs.mirror_url(PRIMARY, meta["sha256"])})
    inputs.SOURCES.write_text(json.dumps(sources, indent=2) + "\n", "utf-8")
    return True


# =========================================================================== command line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("stage", type=Path, help="stage directory: upstream's inputs (filled by --fetch)")
    parser.add_argument("--fetch", action="store_true", help="download upstream's current inputs into the stage first")
    parser.add_argument("--bundle", action="store_true",
                        help="build the registry with the staged archive (temporary directory) and report the move")
    parser.add_argument("--apply", action="store_true", help="pin the staged CloudFormation archive (after the report)")
    parser.add_argument("--out", type=Path, help="write the Markdown report there (default: stdout)")
    parser.add_argument("--json", type=Path, help="also write the diff as JSON there")
    parser.add_argument("--max-chars", type=int, help="cut the report to this many characters (PR body: 65000)")
    parser.add_argument("--artifact", help="name of the artifact holding the full report (named where it is cut)")
    parser.add_argument("--github-output", type=Path,
                        help="append `changed=true|false` and `bundle_moved=…` there ($GITHUB_OUTPUT)")
    args = parser.parse_args(argv)

    ctx = repo_context()
    if args.fetch:
        prefixes = json.loads((SERVICE_REFERENCE / "SOURCES.json").read_text("utf-8"))["files"]
        fetch(args.stage, ctx.services, prefixes)
    old = vendored(ctx.services)
    new = load_stage(args.stage)
    bundle = None
    if args.bundle:
        bundle = (bundle_diff(args.stage / "cfn" / f"{PRIMARY}.zip", ctx.report)
                  if old.cfn_meta.get("sha256") != new.cfn_meta.get("sha256") else unchanged_bundle(ctx.report))
    result = diff(old, new, ctx, bundle)
    full = render(result)
    text = render_within(result, args.max_chars, args.artifact)
    if args.out:
        args.out.write_text(text, "utf-8")
        if text != full:
            args.out.with_suffix(".full.md").write_text(full, "utf-8")
    else:
        sys.stdout.write(text)
    if args.json:
        args.json.write_text(json.dumps(result, indent=1, sort_keys=True) + "\n", "utf-8")
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as out:
            out.write(f"changed={'true' if changed(result) else 'false'}\n")
            out.write(f"bundle_moved={'true' if (bundle or {}).get('moved') else 'false'}\n")
    if args.apply and apply_archive(args.stage):
        print("pinned the staged CloudFormation archive", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
