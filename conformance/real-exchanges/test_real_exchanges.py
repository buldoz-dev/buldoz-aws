"""The recorded exchanges (``<Service>/<Type>/<test>.jsonl``, docs/plan/aws-coverage.md
§ Recorded real-AWS exchanges): each file is well formed, passes the scrub check,
and replays offline (replaykit.py): the provider sends the same calls with the
same parameters and reaches the same outcome. No network, no AWS profile.

Recorded by the conformance tests with ``BULDOZ_AWS_RECORD=<dir>``
(conformance/aws/conftest.py); ``source: floci`` files come from Floci and are
replaced by real-AWS ones (step R3)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import replaykit

from buldoz_aws import recording

pytestmark = pytest.mark.offline

FILES = replaykit.files()


def _id(path: Path) -> str:
    return path.relative_to(replaykit.ROOT).with_suffix("").as_posix()


@pytest.mark.parametrize("path", FILES, ids=_id)
def test_replay(path: Path) -> None:
    problems = replaykit.replay(path)
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("path", FILES, ids=_id)
def test_file_is_well_formed_and_scrubbed(path: Path) -> None:
    header, ops = recording.load(path)
    assert header["format"] == recording.FORMAT
    assert header["source"] in ("aws", "floci")
    assert path.parent.relative_to(replaykit.ROOT) == recording.type_dir(header["type"]), "misplaced file"
    assert path.stem == recording.test_file_name(header["test"]), "file not named after its test"
    assert header["type"] in header["types"]
    assert ops, "no operation recorded"
    assert [o["op"]["n"] for o in ops] == list(range(1, len(ops) + 1))
    assert all(o["op"]["input"].get("type", header["type"]) in header["types"] for o in ops)
    lines = path.read_text("utf-8").splitlines()
    problems = [p for i, text in enumerate(lines, 1) for p in recording.problems(json.loads(text), f"line {i}")]
    assert not problems, "\n".join(problems)


def test_recordings_exist() -> None:
    """At least the Floci recordings of step R1: the harness always has a file to replay."""
    assert FILES, f"no recorded exchanges under {replaykit.ROOT}"
