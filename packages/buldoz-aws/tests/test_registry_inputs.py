"""The CloudFormation archive pinned by digest and fetched, not tracked
(buldoz_aws/registry/inputs.py; docs/plan/aws-coverage.md § Tracking AWS, ◆13)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from buldoz_aws.registry import inputs


def _sources(tmp_path: Path, data: bytes) -> Path:
    path = tmp_path / "SOURCES.json"
    path.write_text(json.dumps({"files": {"CloudformationSchema.zip": {
        "url": "https://schema.cloudformation.eu-west-1.amazonaws.com/CloudformationSchema.zip",
        "sha256": hashlib.sha256(data).hexdigest()}}}))
    return path


def test_ensure_archive_uses_the_local_copy(tmp_path):
    data = b"archive"
    (tmp_path / "a.zip").write_bytes(data)
    assert inputs.ensure_archive(tmp_path / "a.zip", _sources(tmp_path, data), fetch=pytest.fail) == tmp_path / "a.zip"


def test_ensure_archive_fetches_by_digest(tmp_path):
    data = b"archive"
    sources = _sources(tmp_path, data)
    digest = hashlib.sha256(data).hexdigest()
    asked = []

    def fetch(url):
        asked.append(url)
        return b"upstream moved on" if "github.com" in url else data

    (tmp_path / "a.zip").write_bytes(b"stale")
    inputs.ensure_archive(tmp_path / "a.zip", sources, fetch=fetch)
    assert (tmp_path / "a.zip").read_bytes() == data
    # the mirror first (by digest), then upstream; a wrong answer is refused, not kept
    assert asked == [inputs.mirror_url("eu-west-1", digest),
                     "https://schema.cloudformation.eu-west-1.amazonaws.com/CloudformationSchema.zip"]


def test_ensure_archive_refuses_other_bytes(tmp_path):
    sources = _sources(tmp_path, b"archive")
    with pytest.raises(inputs.InputError, match="not the pinned one"):
        inputs.ensure_archive(tmp_path / "a.zip", sources, fetch=lambda url: b"something else")
    assert not (tmp_path / "a.zip").exists()


def test_the_checkout_pins_its_archive():
    entry = inputs.pinned()
    assert inputs.region_of(entry["url"]) == "eu-west-1"
    assert hashlib.sha256(inputs.ensure_archive().read_bytes()).hexdigest() == entry["sha256"]
