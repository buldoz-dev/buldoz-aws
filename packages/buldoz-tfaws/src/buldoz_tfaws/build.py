"""Build the tfaws registry bundle and plain-provider overlay.

    uv run python -m buldoz_tfaws.build                  # writes src/buldoz_tfaws/bundle and overlay/tfaws.json
    uv run python -m buldoz_tfaws.build --write-report   # … and registry/tfaws/generated-report.json
    uv run python -m buldoz_tfaws.build --check          # rebuilds in a temp dir, compares with the report

Layers (engine 11 § Layers):

- ``generated``: ``generated:tfplugin:`` from the recorded schema answers of
  hashicorp/aws (``registry/upstream/tfplugin/hashicorp-aws-<v>.json.gz``,
  MPL-2.0). Types without a usable identity are skipped by the importer
  (listed in the report);
- ``curated``: ``registry/tfaws/curated``, one overlay per type of the M2 set
  (identity, location, list completeness, read-only ``region``), each
  replaced generated value with ``override: {base, reason}``.

The overlay is ``plain_overlay(bundle entries, registry/tfaws/overlay-base.json)``
with ``diagnostics`` = the native provider's error table (``buldoz_aws.errors``)
as rules over the AWS SDK's ``api error <Code>:`` text (``diagnostics``).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import BASE, BUNDLE, CURATED, KIND, OVERLAY, RECORDING, REPO, REPORT, VERSION, recorded, stale


def diagnostics() -> list[dict[str, Any]]:
    """The tfaws diagnostic table (05 § Errors in fallback): the AWS SDK puts
    the service's error code in the diagnostic as ``api error <Code>: <message>``
    (hashicorp/aws: SDKv2 resources in the summary, framework ones in the
    detail); each code gets the class the native provider gives it
    (``buldoz_aws.errors``: exact codes, message cases, then patterns), then the
    HTTP status (``StatusCode: <n>``) decides as there. Unmatched → the engine's
    default table, then ``Fatal``."""
    from buldoz_aws import errors

    rules: list[dict[str, Any]] = [
        # an expired session: the engine refreshes the phase's credentials and asks again
        {"match": r"\bapi error (?P<code>ExpiredToken|ExpiredTokenException|RequestExpired):",
         "class": "Transient", "refresh_credentials": True},
    ]
    for code, words, error_class in errors.MESSAGES:
        rules.append({"match": rf"\bapi error (?P<code>{re.escape(code)}):[^\n]*{re.escape(words)}",
                      "class": error_class})
    by_class: dict[str, list[str]] = {}
    for code, error_class in errors.EXACT.items():
        by_class.setdefault(error_class, []).append(code)
    for error_class in sorted(by_class):
        codes = "|".join(re.escape(c) for c in sorted(by_class[error_class], key=lambda c: (-len(c), c)))
        rules.append({"match": rf"\bapi error (?P<code>{codes}):", "class": error_class})
    # errors.PATTERNS, over the code the SDK names (same order, same classes)
    code = r"[\w.\-]+"
    rules += [
        {"match": rf"\bapi error (?P<code>{code}\.NotFound|NoSuch{code}|{code}NotFound(?:Error|Exception)?|"
                  r"NotFound(?:Error|Exception)?):", "class": "NotFound"},
        {"match": rf"\bapi error (?P<code>{code}\.Duplicate|{code}AlreadyExists{code}|{code}AlreadyExists|"
                  rf"AlreadyExists{code}):", "class": "AlreadyExists"},
        {"match": rf"\bapi error (?P<code>{code}LimitExceeded):", "class": "QuotaExceeded"},
        {"match": rf"\bapi error (?P<code>{code}\.Malformed|Invalid{code}):", "class": "Invalid"},
        # errors.classify's status fallback (an unlisted code)
        {"match": r"StatusCode: (?P<code>429)\b", "class": "Throttled"},
        {"match": r"StatusCode: (?P<code>5\d\d)\b", "class": "Transient"},
        {"match": r"StatusCode: (?P<code>404)\b", "class": "NotFound"},
        {"match": r"StatusCode: (?P<code>403)\b", "class": "Forbidden"},
        # SDKv2's "empty result" of a finder: the object is gone
        {"match": r"couldn't find resource", "class": "NotFound", "code": "NotFound"},
    ]
    return rules


def layers() -> list[Any]:
    from buldoz_registry.build import load_layer, tfplugin_layer

    if not RECORDING.is_file() or not CURATED.is_dir():
        raise FileNotFoundError(f"tfaws registry sources not found under {REPO}: the bundle is built from a checkout")
    generated = tfplugin_layer(RECORDING, ns=KIND)
    curated = load_layer("curated", CURATED)
    curated.source = CURATED.relative_to(REPO).as_posix()  # manifest: same bytes in every checkout
    return [generated, curated]


def overlay(entries: dict[str, Any]) -> dict[str, Any]:
    from buldoz_registry.tfplugin import plain_overlay

    base = json.loads(BASE.read_text("utf-8"))
    base["diagnostics"] = diagnostics()
    return plain_overlay(entries, base)


def _overlay_bytes(doc: dict[str, Any]) -> bytes:
    return (json.dumps(doc, indent=1, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def build(bundle: Path = BUNDLE, overlay_file: Path = OVERLAY) -> dict[str, Any]:
    """Build both into place (atomically per directory); returns the report."""
    from buldoz_registry.build import build as build_layers

    bundle.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=".bundle-", dir=bundle.parent))
    try:
        result = build_layers(layers(), ns=KIND, version=VERSION, out_dir=tmp / "bundle")
        doc = overlay(result.entries)
        data = _overlay_bytes(doc)
        if bundle.exists():
            shutil.rmtree(bundle)
        (tmp / "bundle").rename(bundle)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    overlay_file.parent.mkdir(parents=True, exist_ok=True)
    part = overlay_file.with_suffix(".part")
    part.write_bytes(data)
    part.replace(overlay_file)
    return report(result, data)


def report(result: Any, overlay_data: bytes) -> dict[str, Any]:
    return {
        "provider": "registry.opentofu.org/hashicorp/aws", "version": VERSION,
        "recording": RECORDING.relative_to(REPO).as_posix(),
        "recording_sha256": "sha256:" + hashlib.sha256(RECORDING.read_bytes()).hexdigest(),
        "root": result.root,
        "overlay": "sha256:" + hashlib.sha256(overlay_data).hexdigest(),
        "types": len(result.entries),
        "curated": sorted(t for t, p in result.provenance["entries"].items()
                          if any(v.get("layer") == "curated" for v in p.values())),
        "notes": result.notes,
        "skipped": {t: reasons for t, reasons in result.skipped.items()},
    }


def write_report(doc: dict[str, Any]) -> None:
    REPORT.write_text(json.dumps(doc, indent=1, ensure_ascii=False, sort_keys=True) + "\n", "utf-8")


@contextlib.contextmanager
def _locked():
    """One build at a time (pytest-xdist workers may all find the bundle stale)."""
    BUNDLE.parent.mkdir(parents=True, exist_ok=True)
    with open(BUNDLE.parent / ".build.lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def ensure() -> None:
    """Build the bundle and overlay when missing or not the recorded build;
    raise when a fresh build is not the recorded one either (sources changed
    without ``--write-report``)."""
    with _locked():
        if stale() is None:
            return
        got = build()
        want = recorded()
        if want is not None and (got["root"], got["overlay"]) != (want["root"], want["overlay"]):
            raise RuntimeError(f"a build of the tfaws sources gives root {got['root']} and overlay {got['overlay']}; "
                               f"{REPORT.relative_to(REPO)} records {want['root']}, {want['overlay']}: review the "
                               "change and run `uv run python -m buldoz_tfaws.build --write-report`")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m buldoz_tfaws.build", description=__doc__.split("\n\n")[0])
    parser.add_argument("--write-report", action="store_true", help="also write registry/tfaws/generated-report.json")
    parser.add_argument("--check", action="store_true", help="build in a temp dir and compare with the report")
    args = parser.parse_args(argv)
    if args.check:
        with tempfile.TemporaryDirectory() as tmp:
            got = build(Path(tmp) / "bundle", Path(tmp) / "overlay" / f"{KIND}.json")
        want = recorded()
        if got != want:
            print(f"the build differs from {REPORT.relative_to(REPO)}", file=sys.stderr)
            for key in sorted(set(got) | set(want or {})):
                if got.get(key) != (want or {}).get(key):
                    print(f"  {key}: {(want or {}).get(key)!r} -> {got.get(key)!r}"[:400], file=sys.stderr)
            return 1
        print(f"{got['root']} ({got['types']} types): as recorded")
        return 0
    with _locked():
        got = build()
    if args.write_report:
        write_report(got)
    print(f"{got['root']} ({got['types']} types, {len(got['skipped'])} skipped); overlay {got['overlay']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
