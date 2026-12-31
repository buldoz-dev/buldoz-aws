"""Build the AWS registry bundle with the registry build tool (11, step 16).

    uv run python -m buldoz_aws.registry.build                  # writes src/buldoz_aws/bundle
    uv run python -m buldoz_aws.registry.build --write-report   # … and the tracked report + tag index table
    uv run python -m buldoz_aws.registry.build --check          # rebuilds in a temp dir, compares with the report
    uv run python -m buldoz_aws.registry.build --verify dist/buldoz_aws-*.whl   # the wheel ships the recorded build
    uv run python -m buldoz_aws.registry.build --help

Layers, in order (11 § Layers):

- ``generated``: CloudFormation resource provider schemas, from two sources
  in priority order: ``registry/upstream/cloudformation`` (per-file schemas
  pinned for the curated, natively implemented types) and the whole public
  archive, used verbatim and pinned by digest in
  ``registry/upstream/cloudformation-archive/SOURCES.json`` (every other type;
  docs/plan/m2-cloudcontrol-generic.md; fetched by ``inputs.ensure_archive``,
  not tracked: docs/plan/aws-coverage.md § Tracking AWS). Types the
  importer cannot provision (no create or read handler, nested primary
  identifier) and generated-only types failing a registry rule are skipped
  with their reasons (``skip_invalid``);
- ``curated``: ``registry/aws/curated`` — one overlay per type
  (``AWS/<Service>/<Name>.yaml``) plus ``normalizers/vectors.yaml``.

The Terraform map (``registry/aws/terraform``, one file per hashicorp/aws
type, drafted by ``tfmap.py``; engine 11 § Terraform map) is compiled into
the bundle's ``tfmap.json``: listed in the manifest's ``files``, outside the
root, except for the ``classic_aliases`` its renames generate. The report
records its hash and entry counts, so a stale map is caught like a stale
bundle.

Every curated value that replaces a generated one carries ``override: {base,
reason}``; when the vendored schemas are refreshed, each override whose
upstream value moved fails the build with ``stale_override`` (look again).

The bundle (~1,700 types, tens of MB) is **not** checked in: it is built
into ``src/buldoz_aws/bundle`` (gitignored, shipped in the wheel). The build
is deterministic; ``registry/aws/generated-report.json`` (checked in) records
its root, the counts and every skipped type with its reasons, and a test
fails when a build gives anything else. The tag index table
(``src/buldoz_aws/tag_index.json``, checked in and shipped: the ARN
namespaces of the tagged types, tagindex.py) is derived from the same build
and checked the same way. Both tracked files are written only with
``--write-report``; a plain build writes the bundle alone.
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import shutil
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from buldoz_registry.build import BuildResult, cfn_layer, load_layer
from buldoz_registry.build import build as build_layers

from .. import tagindex
from . import REPO, REPORT, bundle_root, inputs, stale

HERE = Path(__file__).resolve().parent
BUNDLE = HERE.parent / "bundle"
UPSTREAM = REPO / "registry" / "upstream" / "cloudformation"
ARCHIVE = inputs.ARCHIVE
CURATED = REPO / "registry" / "aws" / "curated"
VERSION = "2026.12.2"


def layers(archive: Path | None = None) -> list[Any]:
    """The build's layers; ``archive``: another CloudFormation archive than the
    pinned one (scripts/input_diff.py: what a refresh would build), recorded in the
    manifest under the pinned one's name."""
    if not UPSTREAM.is_dir() or not inputs.SOURCES.is_file() or not CURATED.is_dir():
        raise FileNotFoundError(f"registry sources not found under {REPO}: the bundle is built from a checkout")
    if archive is None:
        archive = inputs.ensure_archive()
    generated = cfn_layer(UPSTREAM, archive)
    generated.source = " + ".join(p.relative_to(REPO).as_posix() for p in (UPSTREAM, ARCHIVE))
    serve_native(generated)
    curated = load_layer("curated", CURATED)
    curated.source = CURATED.relative_to(REPO).as_posix()  # manifest: same bytes in every checkout
    docs = upstream_schemas(archive)
    describe(generated, curated, docs)
    note_unserved(generated, curated, docs)
    no_tag_methods(generated, curated)
    return [generated, curated]


@functools.cache
def upstream_schemas(archive: Path = ARCHIVE) -> dict[str, dict[str, Any]]:
    """The CloudFormation schemas by registry type (pinned files first, then the archive)."""
    return tagindex._schemas(UPSTREAM, archive)  # noqa: SLF001


# --------------------------------------------------------------------------- native-only types
#
# The engine's CloudFormation importer leaves out the types Cloud Control cannot provision
# or read back (no create or no read handler: `provisionable`), since the generic tier is
# its only way to serve a type. A type with a native mapping does not need Cloud Control:
# its pinned per-file schema (registry/upstream/cloudformation, required for a native type)
# is imported here whatever its handlers, and the type leaves the skipped list
# (docs/plan/aws-coverage.md § Types not served at all today). A nested primary identifier still
# cannot be an identity (engine 02): such a type stays skipped, mapping or not.


def _pinned_files() -> dict[str, Path]:
    """The pinned per-file schemas by registry type."""
    out = {}
    for path in sorted(UPSTREAM.glob("*.json")):
        if path.name == "SOURCES.json":
            continue
        doc = json.loads(path.read_text("utf-8"))
        out[f"aws:{doc.get('typeName')}"] = path
    return out


def native_only() -> set[str]:
    """The native types whose pinned schema Cloud Control cannot serve (cloudcontrol.NATIVE_ONLY
    is this set, checked by test_aws_registry.py)."""
    from buldoz_registry.cfn import provisionable

    from ..types import MAPPED

    pinned = _pinned_files()
    return {t for t in MAPPED if t in pinned and provisionable(json.loads(pinned[t].read_text("utf-8")))}


def serve_native(generated: Any) -> None:
    """Import, into the generated layer, the skipped types a native mapping serves (above)."""
    from buldoz_registry.build import Overlay
    from buldoz_registry.cfn import cfn_overlay

    from ..types import MAPPED

    pinned = _pinned_files()
    for type_name in sorted(set(generated.skipped) & set(MAPPED)):
        path = pinned.get(type_name)
        if path is None:
            raise FileNotFoundError(f"{type_name}: a native type needs its pinned schema in {UPSTREAM}")
        overlay, notes = cfn_overlay(json.loads(path.read_text("utf-8")), ns="aws")  # ValueError: not an identity
        generated.overlays.append(Overlay(overlay, f"{UPSTREAM.name}/{path.name}"))
        generated.notes += [f"{type_name}: {n}" for n in notes]
        del generated.skipped[type_name]
    generated.overlays.sort(key=lambda o: o.doc["type"])


# --------------------------------------------------------------------------- unserved properties
#
# A native type's curated schema is the subset its mapping serves; the CloudFormation
# properties left out were listed in prose in the type's description, by hand (DX audit
# A4). They are now computed: every writable top-level property of the upstream schema
# that the type's schema lacks. The report records them per type (a reviewed diff when a
# mapping serves one more), and the type's description ends with them in the program's
# spelling, which the front-end shows when a name has no other explanation ("type
# notes"). A field of their own in the entry (`unserved`) needs the entry schema (02/11).


def unserved(schema: Mapping[str, Any], doc: Mapping[str, Any]) -> list[str]:
    """The writable top-level properties of the CloudFormation schema ``doc`` that
    ``schema`` (a registry entry's) does not have, sorted."""
    read_only = {p.removeprefix("/properties/") for p in doc.get("readOnlyProperties") or []}
    have = set(schema.get("properties") or {})
    return sorted(p for p in doc.get("properties") or {} if p not in read_only and p not in have)


def unserved_note(props: list[str]) -> str:
    from buldoz_core.naming import property_name
    from buldoz_registry.paths import snake_case

    return "Not served by the native mapping: " + ", ".join(property_name(snake_case(p)) for p in props) + "."


def note_unserved(generated: Any, curated: Any, docs: Mapping[str, Mapping[str, Any]]) -> None:
    """End the description of each native type whose curated schema leaves properties
    out with them (the layer whose description wins: curated when it sets one)."""
    from ..types import DRIVERS

    lower = {o.doc["type"]: o.doc for o in generated.overlays}
    for overlay in curated.overlays:
        doc = overlay.doc
        if not isinstance(doc, Mapping) or doc.get("type") not in DRIVERS or not isinstance(doc.get("schema"), dict):
            continue
        props = unserved(doc["schema"], docs.get(doc["type"]) or {})
        if not props:
            continue
        target = doc if "description" in doc else lower.get(doc["type"])
        if target is None or not isinstance(target.get("description"), str):
            continue
        target["description"] = f"{target['description'].rstrip()} {unserved_note(props)}".lstrip()


# --------------------------------------------------------------------------- front-end methods
#
# The registry build derives every type's front-end methods of compound properties
# (engine 12 § A9: `set_<stem>` for an object property, `add_<stem>` for a list one),
# and a type's curated overlay names the exceptions (`methods: {pointer: stem | null}`,
# docs/plan/m2-aws.md § Method names). One exception holds for every type, so it is
# made here rather than in a few dozen overlays: a tag list (`Tags`, items `{Key,
# Value}`) gets no method. The spec already leaves out the ownership tag property;
# this extends it to a `Tags` the ownership does not use (a type whose tagging could
# not be confirmed, a sub-resource's tags inside an object): tags are given whole.


def _tag_lists(schema: Mapping[str, Any]) -> list[str]:
    """Pointers of the `Tags` lists of ``schema`` that could get a method: top level,
    or one level down in an object property."""
    from buldoz_registry.paths import schema_node

    def is_tag_list(path: tuple[str, ...]) -> bool:
        node = schema_node(schema, path)
        item = schema_node(schema, (*path, "*")) if isinstance(node, Mapping) and "items" in node else None
        return isinstance(item, Mapping) and {"Key", "Value"} <= set(item.get("properties") or {})

    out = []
    for top in schema.get("properties") or {}:
        if top == "Tags" and is_tag_list((top,)):
            out.append("/Tags")
        node = schema_node(schema, (top,))
        if isinstance(node, Mapping) and "Tags" in (node.get("properties") or {}) and is_tag_list((top, "Tags")):
            out.append(f"/{top}/Tags")
    return out


def no_tag_methods(generated: Any, curated: Any) -> None:
    """A ``null`` method exception for each tag list that would get a method
    (above), in the curated overlay when it names methods of its own (a lower
    layer's would need an override), else in the generated layer. A type whose
    curated overlay names the pointer keeps that name."""
    from buldoz_registry.methods import method_kind

    upper = {o.doc["type"]: o.doc for o in curated.overlays if isinstance(o.doc, Mapping) and "type" in o.doc}
    for overlay in generated.overlays:
        doc = overlay.doc
        top = upper.get(doc["type"]) or {}
        # the merge replaces these fields whole: the curated value wins where it sets one
        entry = {k: top[k] if k in top else doc.get(k) for k in ("schema", "read_only", "ownership")}
        keys = [k for k in _tag_lists(entry["schema"] or {}) if method_kind(entry, k) == "add"]
        if not keys:
            continue
        target = top if isinstance(top.get("methods"), dict) else doc
        methods = target.setdefault("methods", {})
        for key in keys:
            methods.setdefault(key, None)


# --------------------------------------------------------------------------- descriptions
#
# The engine's CloudFormation importer keeps a type's description but drops the
# properties' (DX audit A2). They are put back here, in both layers, before the merge:
# the first sentence of each upstream description, on the schema node of the same
# place. A curated overlay that replaces the schema gets them in its own schema (the
# upstream text is the source; a description the overlay writes stays), and its type
# keeps the generated schema's override base: the generated schema of a type whose
# schema a curated overlay replaces is left as the importer made it. Type
# descriptions are cut to their first sentence the same way, unless a curated
# overlay sets the type's description (its override base is the full upstream text).

_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_TAG = re.compile(r"</?[a-zA-Z][^>]*>")  # a few schemas write HTML (<p>, <code>)
# a sentence ends at ". " before a capital, a quote, a parenthesis, markup or a list bullet
# ("+"); not after "e.g", "i.e", "etc", "vs" (fixed-width look-behinds: one per abbreviation)
_END = re.compile(r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)\.(?=\s+[A-Z(`*\[\"'+]|$)")
_BULLET = re.compile(r"\s\+\s")  # a Markdown list flattened onto one line: its items are not the summary
_MAX = 300  # characters: a hover line, not the manual


def first_sentence(text: str) -> str:
    """The first sentence of an upstream description, whitespace collapsed,
    Markdown links and HTML tags reduced to their text, a flattened list cut
    off, at most ``_MAX`` characters."""
    text = _LINK.sub(r"\1", " ".join(_TAG.sub(" ", text).split()))
    end = _END.search(text)
    if end:
        text = text[:end.end()]
    bullet = _BULLET.search(text)
    if bullet and bullet.start() > 0:
        text = text[:bullet.start()].rstrip()
    if len(text) > _MAX:
        text = text[:_MAX].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return text


def _resolve(node: Any, root: Mapping[str, Any]) -> Any:
    for _ in range(8):
        ref = node.get("$ref") if isinstance(node, Mapping) else None
        if not (isinstance(ref, str) and ref.startswith("#/definitions/")):
            break
        node = (root.get("definitions") or {}).get(ref.rsplit("/", 1)[1])
    return node


def _describe_node(node: Any, upstream: Any, root: Mapping[str, Any]) -> None:
    """Fill ``node``'s missing descriptions (its own, its members') from ``upstream``,
    the upstream schema node of the same place; a ``$ref`` node's definition is
    described where it is defined."""
    if not isinstance(node, dict) or not isinstance(upstream, Mapping):
        return
    text = upstream.get("description")
    if "description" not in node and isinstance(text, str) and first_sentence(text):
        node["description"] = first_sentence(text)
    if "$ref" in node:
        return
    upstream = _resolve(upstream, root)
    if not isinstance(upstream, Mapping):
        return
    members = upstream.get("properties") or {}
    for name, child in (node.get("properties") or {}).items():
        _describe_node(child, members.get(name), root)
    _describe_node(node.get("items"), upstream.get("items"), root)
    values = upstream.get("additionalProperties")
    if not isinstance(values, Mapping):
        values = next(iter((upstream.get("patternProperties") or {}).values()), None)
    _describe_node(node.get("additionalProperties"), values, root)


def describe_schema(schema: dict[str, Any], doc: Mapping[str, Any]) -> None:
    """Fill the descriptions of an entry schema from the CloudFormation schema ``doc``."""
    for name, node in (schema.get("properties") or {}).items():
        _describe_node(node, (doc.get("properties") or {}).get(name), doc)
    for name, node in (schema.get("definitions") or {}).items():
        _describe_node(node, (doc.get("definitions") or {}).get(name), doc)


def describe(generated: Any, curated: Any, docs: Mapping[str, Mapping[str, Any]]) -> None:
    """Descriptions in both layers (see above); ``docs``: upstream schemas by type."""
    replaced = {o.doc["type"]: o.doc for o in curated.overlays if isinstance(o.doc, Mapping) and "type" in o.doc}
    for overlay in generated.overlays:
        doc, type_name = overlay.doc, overlay.doc["type"]
        upstream = docs.get(type_name) or {}
        lower = replaced.get(type_name) or {}
        if "schema" not in lower:
            describe_schema(doc["schema"], upstream)
        if "description" not in lower and isinstance(doc.get("description"), str):
            doc["description"] = first_sentence(doc["description"]) or doc["description"]
    for type_name, doc in replaced.items():
        if isinstance(doc.get("schema"), dict):
            describe_schema(doc["schema"], docs.get(type_name) or {})


def tfmap_source() -> Any:
    """The Terraform map's per-type files (``registry/aws/terraform``)."""
    from buldoz_registry.tfmap import load_tfmap

    from .tfmap import PROVIDER, TERRAFORM

    return load_tfmap(PROVIDER, TERRAFORM)


def result(out: Path | None = None, archive: Path | None = None, with_tfmap: bool = True) -> BuildResult:
    """The build; ``with_tfmap=False``: without the Terraform map (its drafts
    match against the entries the map has not touched: tfmap.py)."""
    return build_layers(layers(archive), ns="aws", version=VERSION, out_dir=out, skip_invalid=True,
                        tfmap=tfmap_source() if with_tfmap else None)


def tfmap_report(built: BuildResult) -> dict[str, Any] | None:
    """What the report records of the compiled map: its hash, the entries by
    origin, and the Terraform types left out (``skip_invalid``)."""
    from buldoz_core import canonicalize
    from buldoz_core.hashing import digest_bytes

    if built.tfmap is None:
        return None
    origins: dict[str, int] = {}
    for kind in ("types", "data_sources"):
        for entry in (built.tfmap.get(kind) or {}).values():
            key = f"{kind}:{entry.get('origin', 'generated')}"
            origins[key] = origins.get(key, 0) + 1
    return {"hash": digest_bytes(canonicalize(built.tfmap)), "entries": dict(sorted(origins.items())),
            "skipped": sorted(k for k in built.skipped if k.startswith("tfmap:"))}


def report_of(built: BuildResult, bundle_dir: Path | None = None) -> dict[str, Any]:
    """The checked-in summary of a build (deterministic)."""
    from ..types import DRIVERS

    archive = json.loads((ARCHIVE.parent / "SOURCES.json").read_text("utf-8"))["files"][ARCHIVE.name]
    reasons: dict[str, int] = {}
    for why in built.skipped.values():
        key = why[0].split(":", 1)[0] if why[0].startswith("registry.") else why[0].split(" (")[0].split(" [")[0]
        reasons[key] = reasons.get(key, 0) + 1
    ownership: dict[str, int] = {}
    for entry in built.entries.values():
        strategy = entry["ownership"]["strategy"]
        ownership[strategy] = ownership.get(strategy, 0) + 1
    out: dict[str, Any] = {
        "version": VERSION,
        "root": built.root,
        "archive": {"sha256": archive["sha256"], "retrieved": archive["retrieved"], "schemas": archive["schemas"]},
        "counts": {
            "types": len(built.entries),
            "native": len(set(DRIVERS) & set(built.entries)),
            "cloudcontrol": len(set(built.entries) - set(DRIVERS)),
            "bulk": sum(1 for e in built.entries.values() if e["observe"]["bulk"]),
            "ownership": dict(sorted(ownership.items())),
            "skipped": len(built.skipped),
            "skipped_by_reason": dict(sorted(reasons.items())),
        },
        "skipped": built.skipped,
        "tfmap": tfmap_report(built),
        # DX audit A4: what each native type's schema leaves out of CloudFormation's
        "unserved": {t: props for t in sorted(set(DRIVERS) & set(built.entries))
                     if (props := unserved(built.entries[t]["schema"], upstream_schemas().get(t) or {}))},
    }
    if bundle_dir is not None:
        files = [p for p in bundle_dir.rglob("*") if p.is_file()]
        out["bundle"] = {"files": len(files), "bytes": sum(p.stat().st_size for p in files)}
    return out


def tag_table_of(built: BuildResult) -> dict[str, Any]:
    """The tag index table of a build (tagindex.py: ARN namespaces of the tagged types)."""
    return tagindex.derive(built.entries.values(), UPSTREAM, ARCHIVE)


def _write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", "utf-8")


def build(out: Path = BUNDLE, report: Path | None = REPORT, table: Path | None = tagindex.TABLE) -> str:
    """Write the bundle into ``out`` (replaced) and, unless None, the report and
    the tag index table (both checked in)."""
    if out.exists():
        shutil.rmtree(out)
    built = result(out)
    if report is not None:
        _write_json(report, report_of(built, out))
    if table is not None:
        _write_json(table, tag_table_of(built))
    return built.root


def expected_root() -> str:
    return json.loads(REPORT.read_text("utf-8"))["root"]


def expected_tfmap_hash() -> str | None:
    """The hash of tfmap.json the report records (outside the root: a bundle
    with the right root may still carry an older map)."""
    return (json.loads(REPORT.read_text("utf-8")).get("tfmap") or {}).get("hash")


def stale_tfmap(bundle: Path) -> str | None:
    """Why the Terraform map ``bundle`` (a directory or a wheel) ships is not the
    one the report records, or None (the root does not cover it: ``stale``
    alone would let an older map ship)."""
    import zipfile

    from . import WHEEL_MANIFEST

    if bundle.is_file() and bundle.suffix == ".whl":
        with zipfile.ZipFile(bundle) as wheel:
            files = json.loads(wheel.read(WHEEL_MANIFEST)).get("files") or {}
        got = files.get("tfmap.json")
    else:
        got = _tfmap_hash(bundle)
    want = expected_tfmap_hash()
    if got == want:
        return None
    return (f"the Terraform map in {bundle} is stale: tfmap.json {got}, the report records {want}; rebuild with "
            "`uv run python -m buldoz_aws.registry.build`")


def _tfmap_hash(bundle: Path) -> str | None:
    manifest = bundle / "manifest.json"
    if not manifest.is_file():
        return None
    return (json.loads(manifest.read_text("utf-8")).get("files") or {}).get("tfmap.json")


def ensure(out: Path = BUNDLE, report: Path | None = None) -> Path:
    """The bundle at ``out``, built first when missing or not the one the
    report records (a fresh checkout, an engine or registry change). When it
    builds and ``report`` is given, the report of that build is written there
    (the test session checks it against the checked-in one instead of building
    a second time: conftest.py, test_aws_scale.py)."""
    manifest = out / "manifest.json"
    if manifest.is_file() and json.loads(manifest.read_text("utf-8")).get("root") == expected_root() \
            and _tfmap_hash(out) == expected_tfmap_hash():
        return out
    with tempfile.TemporaryDirectory(prefix="buldoz-aws-bundle-", dir=out.parent) as tmp:
        built = Path(tmp) / "bundle"
        root = build(built, report=report, table=None)
        if root != expected_root():
            raise RuntimeError(f"the registry build gives {root}, the report records {expected_root()}: run "
                               "`uv run python -m buldoz_aws.registry.build --write-report` and review the "
                               "report diff")
        if out.exists():
            shutil.rmtree(out)
        built.rename(out)
    return out


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m buldoz_aws.registry.build",
        description="Build the AWS registry bundle from registry/ (CloudFormation schemas + curated overlays).",
        epilog=f"The report ({REPORT.relative_to(REPO)}) and the tag index table "
               f"({tagindex.TABLE.relative_to(REPO)}) are tracked: they change only with --write-report, "
               "whose diff is reviewed.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true",
                      help="rebuild in a temporary directory and compare with the recorded report and tag index "
                           "table (exit 1 when they differ); writes nothing")
    mode.add_argument("--write-report", action="store_true",
                      help="also write the report and the tag index table")
    mode.add_argument("--verify", type=Path, metavar="PATH",
                      help="check that a bundle directory or a wheel holds the build the report records "
                           "(exit 1 when not: a stale bundle must not ship); builds nothing")
    parser.add_argument("--out", type=Path, default=BUNDLE, metavar="DIR",
                        help="bundle directory, replaced (default: src/buldoz_aws/bundle)")
    return parser


def check() -> int:
    """0 when a clean build gives the recorded report and tag index table, else 1 (stderr says which)."""
    with tempfile.TemporaryDirectory() as tmp:
        built = result(Path(tmp) / "bundle")
        got = report_of(built, Path(tmp) / "bundle")
        table = tag_table_of(built)
    want = json.loads(REPORT.read_text("utf-8"))
    if got != want:
        print(f"registry build differs from {REPORT.relative_to(REPO)}: root {got['root']} "
              f"(recorded {want.get('root')})", file=sys.stderr)
        return 1
    if table != json.loads(tagindex.TABLE.read_text("utf-8")):
        print(f"tag index table differs from {tagindex.TABLE.relative_to(REPO)}", file=sys.stderr)
        return 1
    print(got["root"])
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if (args.check or args.verify) and args.out != BUNDLE:
        parser.error("--check and --verify write no bundle: no --out")
    if args.check:
        return check()
    if args.verify:
        why = stale(args.verify) or stale_tfmap(args.verify)
        if why:
            print(why, file=sys.stderr)
            return 1
        print(bundle_root(args.verify))
        return 0
    if args.write_report:
        print(build(args.out))
        return 0
    root = build(args.out, report=None, table=None)
    print(root)
    if root != expected_root():
        print(f"the root differs from the one {REPORT.relative_to(REPO)} records ({expected_root()}): run with "
              "--write-report and review the diff", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
