"""Vendor the AWS Service Authorization Reference files the provider's permission
derivation needs (engine 18 § AWS realization; docs/plan/m7-aws-permissions.md).

    uv run python scripts/sync_service_reference.py            # check the snapshot (offline)
    uv run python scripts/sync_service_reference.py --refresh  # fetch the current files, rewrite the snapshot

The services are the closure of what the provider calls: every operation of the
native mappings, the hooks' declared calls and the provider's own calls
(permissions/derive.py ``SHELL``), each resolved to its service reference file,
then every service an operation authorizes (``AuthorizedActions``, e.g.
``iam:PassRole`` from Lambda's ``CreateFunction``) and every service an
``x-permissions.extra`` action belongs to. Each file is stored verbatim,
gzipped reproducibly (``registry/upstream/service-reference/<prefix>.json.gz``),
and ``SOURCES.json`` records its URL, the index's ``modified`` and the SHA-256
of the uncompressed bytes. ``--check`` (the default, and the test suite) fails
when a file does not match its hash or the set of services is not the closure.

A refresh changes what the provider derives: rerun
``uv run python -m buldoz_aws.permissions.derive --write`` and review both diffs.
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

from buldoz_aws.permissions import derive
from buldoz_aws.permissions.reference import INDEX_URL, SNAPSHOT, Reference, read_document, sha256

# boto3 client names whose operations live in a file of another IAM prefix
FILE_OF_CLIENT = {"cloudcontrol": "cloudformation", "resourcegroupstaggingapi": "tag", "docdb": "rds"}
USER_AGENT = "buldoz-aws-sync/1 (+https://buldoz.dev)"


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as answer:  # noqa: S310 - fixed https URLs
        return answer.read()


def needed(docs: dict[str, dict[str, Any]]) -> tuple[set[str], list[str]]:
    """The service prefixes the provider's calls need, given the documents at
    hand; and what is still unresolved (a client whose file is not loaded)."""
    ref = Reference(docs)
    prefixes: set[str] = set()
    missing: list[str] = []
    for client, op in sorted(derive.provider_calls()):
        prefixes.add(FILE_OF_CLIENT.get(client, client))
        try:
            authorized = ref.authorized(client, op)
        except LookupError:
            missing.append(f"{client} {op}")
            continue
        prefixes.update(a["action"].split(":", 1)[0] for a in authorized)
    prefixes.update(action.split(":", 1)[0] for action in derive.extra_actions())
    return prefixes, missing


def refresh(directory: Path = SNAPSHOT) -> int:
    index = {e["service"]: e for e in json.loads(_get(INDEX_URL))}
    raw: dict[str, bytes] = {}
    docs: dict[str, dict[str, Any]] = {}
    while True:
        prefixes, _ = needed(docs)
        todo = sorted(prefixes - set(raw))
        if not todo:
            break
        for prefix in todo:
            if prefix not in index:
                print(f"service {prefix!r} is not in the service reference index", file=sys.stderr)
                return 1
            raw[prefix] = _get(index[prefix]["url"])
            docs[prefix] = json.loads(raw[prefix])
    _, missing = needed(docs)
    if missing:
        print("unresolved after the refresh: " + ", ".join(missing), file=sys.stderr)
        return 1
    directory.mkdir(parents=True, exist_ok=True)
    for stale in directory.glob("*.json.gz"):
        if stale.name.removesuffix(".json.gz") not in raw:
            stale.unlink()
    files = {}
    for prefix in sorted(raw):
        # mtime 0, no file name: the same bytes give the same file
        (directory / f"{prefix}.json.gz").write_bytes(gzip.compress(raw[prefix], compresslevel=9, mtime=0))
        files[prefix] = {"url": index[prefix]["url"], "modified": index[prefix]["modified"],
                         "sha256": sha256(raw[prefix]), "bytes": len(raw[prefix])}
    sources = {
        "description": "AWS Service Authorization Reference files, verbatim (gzip, uncompressed SHA-256 below), "
                       "the input of the provider's permission derivation (docs/plan/m7-aws-permissions.md). "
                       "Refreshed by scripts/sync_service_reference.py --refresh; `modified` is the index's.",
        "index": INDEX_URL,
        "retrieved": dt.date.today().isoformat(),
        "files": files,
    }
    (directory / "SOURCES.json").write_text(json.dumps(sources, indent=2, sort_keys=True) + "\n", "utf-8")
    print(f"{len(files)} services: {', '.join(sorted(files))}")
    return 0


def check(directory: Path = SNAPSHOT) -> list[str]:
    """Problems with the vendored snapshot (empty: it is sound)."""
    problems = []
    sources = json.loads((directory / "SOURCES.json").read_text("utf-8"))["files"]
    docs = {}
    for prefix, meta in sorted(sources.items()):
        data = read_document(directory, prefix)
        if sha256(data) != meta["sha256"]:
            problems.append(f"{prefix}.json.gz does not hold the bytes SOURCES.json records")
        docs[prefix] = json.loads(data)
    on_disk = {p.name.removesuffix(".json.gz") for p in directory.glob("*.json.gz")}
    if on_disk != set(sources):
        problems.append(f"files without a SOURCES.json entry or the reverse: {sorted(on_disk ^ set(sources))}")
    prefixes, missing = needed(docs)
    problems += [f"not in the snapshot: {m} (run --refresh)" for m in missing]
    if prefixes - set(sources):
        problems.append(f"services needed and not vendored: {sorted(prefixes - set(sources))} (run --refresh)")
    if set(sources) - prefixes:
        problems.append(f"services vendored and no longer needed: {sorted(set(sources) - prefixes)} (run --refresh)")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--refresh", action="store_true", help="fetch the current files and rewrite the snapshot")
    args = parser.parse_args(argv)
    if args.refresh:
        return refresh()
    problems = check()
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
