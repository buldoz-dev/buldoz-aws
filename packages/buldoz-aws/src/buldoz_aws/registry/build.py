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
  archive vendored verbatim in ``registry/upstream/cloudformation-archive``
  (every other type; docs/plan/m2-cloudcontrol-generic.md). Types the
  importer cannot provision (no create or read handler, nested primary
  identifier) and generated-only types failing a registry rule are skipped
  with their reasons (``skip_invalid``);
- ``curated``: ``registry/aws/curated`` — one overlay per type
  (``AWS/<Service>/<Name>.yaml``) plus ``normalizers/vectors.yaml``.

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
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from buldoz_registry.build import BuildResult, cfn_layer, load_layer
from buldoz_registry.build import build as build_layers

from .. import tagindex
from . import REPO, REPORT, bundle_root, stale

HERE = Path(__file__).resolve().parent
BUNDLE = HERE.parent / "bundle"
UPSTREAM = REPO / "registry" / "upstream" / "cloudformation"
ARCHIVE = REPO / "registry" / "upstream" / "cloudformation-archive" / "CloudformationSchema.zip"
CURATED = REPO / "registry" / "aws" / "curated"
VERSION = "2026.12.2"


def layers() -> list[Any]:
    if not UPSTREAM.is_dir() or not ARCHIVE.is_file() or not CURATED.is_dir():
        raise FileNotFoundError(f"registry sources not found under {REPO}: the bundle is built from a checkout")
    generated = cfn_layer(UPSTREAM, ARCHIVE)
    generated.source = " + ".join(p.relative_to(REPO).as_posix() for p in (UPSTREAM, ARCHIVE))
    curated = load_layer("curated", CURATED)
    curated.source = CURATED.relative_to(REPO).as_posix()  # manifest: same bytes in every checkout
    return [generated, curated]


def result(out: Path | None = None) -> BuildResult:
    return build_layers(layers(), ns="aws", version=VERSION, out_dir=out, skip_invalid=True)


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


def ensure(out: Path = BUNDLE, report: Path | None = None) -> Path:
    """The bundle at ``out``, built first when missing or not the one the
    report records (a fresh checkout, an engine or registry change). When it
    builds and ``report`` is given, the report of that build is written there
    (the test session checks it against the checked-in one instead of building
    a second time: conftest.py, test_aws_scale.py)."""
    manifest = out / "manifest.json"
    if manifest.is_file() and json.loads(manifest.read_text("utf-8")).get("root") == expected_root():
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
        why = stale(args.verify)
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
