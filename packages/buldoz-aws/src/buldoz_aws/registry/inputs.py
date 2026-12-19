"""The CloudFormation schema archive, fetched by digest (docs/plan/aws-coverage.md
§ Tracking AWS, ◆13).

``registry/upstream/cloudformation-archive/SOURCES.json`` pins the archive the
build reads: its SHA-256, size, upstream URL and a content-addressed mirror. The
archive itself (3.3 MB, replaced whole by every weekly refresh: ≈ 170 MB of
history a year) is not tracked; ``ensure_archive()`` returns the local copy when
it holds the pinned bytes and downloads them otherwise: first from the mirror (a
release asset of buldoz-aws named by the digest, uploaded by the refresh
workflow before its pull request is opened), then from the upstream URL (AWS
serves only its current archive there: right until AWS publishes the next one).
Bytes whose SHA-256 is not the pinned one are refused, whatever their source:
the archive is still used verbatim, only its transport changed.

Commits from before the switch track the file (it is then simply found).
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import REPO

ARCHIVE_DIR = REPO / "registry" / "upstream" / "cloudformation-archive"
ARCHIVE = ARCHIVE_DIR / "CloudformationSchema.zip"
SOURCES = ARCHIVE_DIR / "SOURCES.json"
# the release that holds the mirrored inputs (a pre-release, never a package release)
MIRROR_RELEASE = "upstream-inputs"
MIRROR = "https://github.com/buldoz-dev/buldoz-aws/releases/download/" + MIRROR_RELEASE + "/{name}"
USER_AGENT = "buldoz-aws-inputs/1 (+https://buldoz.dev)"
MAX_BYTES = 64 * 1024 * 1024  # the archive is ~3.3 MB: a much larger answer is not it


class InputError(RuntimeError):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def region_of(url: str) -> str:
    """``eu-west-1`` from ``https://schema.cloudformation.eu-west-1.amazonaws.com/…``."""
    host = url.split("://", 1)[-1].split("/", 1)[0]
    return host.removeprefix("schema.cloudformation.").removesuffix(".amazonaws.com")


def mirror_name(region: str, digest: str) -> str:
    return f"CloudformationSchema-{region}-{digest}.zip"


def mirror_url(region: str, digest: str) -> str:
    return MIRROR.format(name=mirror_name(region, digest))


def pinned(sources: Path = SOURCES) -> dict[str, Any]:
    """The SOURCES.json entry of the archive the build reads."""
    return json.loads(sources.read_text("utf-8"))["files"][ARCHIVE.name]


def get(url: str, *, timeout: float = 60) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as answer:  # noqa: S310 - https URLs from SOURCES.json
        data = answer.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise InputError(f"{url}: more than {MAX_BYTES} bytes")
    return data


def write_atomic(path: Path, data: bytes) -> None:
    """``path`` replaced by ``data`` in one rename (a parallel reader sees the old or the new bytes)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    with os.fdopen(fd, "wb") as out:
        out.write(data)
    os.replace(tmp, path)


def _matches(path: Path, digest: str) -> bool:
    return path.is_file() and sha256(path.read_bytes()) == digest


def ensure_archive(path: Path = ARCHIVE, sources: Path = SOURCES,
                   fetch: Callable[[str], bytes] = get) -> Path:
    """``path`` holding the archive SOURCES.json pins, downloaded first when it is
    missing or holds other bytes. Raises ``InputError`` when no source serves them."""
    entry = pinned(sources)
    digest = entry["sha256"]
    if _matches(path, digest):
        return path
    urls = [entry.get("mirror") or mirror_url(region_of(entry["url"]), digest), entry["url"]]
    tried = []
    for url in urls:
        try:
            data = fetch(url)
        except (urllib.error.URLError, TimeoutError, OSError, InputError) as exc:
            tried.append(f"{url}: {exc}")
            continue
        if sha256(data) != digest:
            tried.append(f"{url}: SHA-256 {sha256(data)}, not the pinned one")
            continue
        write_atomic(path, data)
        return path
    raise InputError(f"no source serves the pinned CloudFormation archive (sha256 {digest}): " + "; ".join(tried))
