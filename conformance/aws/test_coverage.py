"""Every native type carries what the definition of done asks (coverage.py): a type
added without its samples, scenarios, vectors, permissions… fails here, with the
list of what it lacks."""

from __future__ import annotations

import pytest

from . import coverage

pytestmark = pytest.mark.offline

# Gaps that predate the definition of done (docs/plan/aws-coverage.md, 12-19), each
# closed by the type's next batch or property step (a verify only lands after a
# real-AWS run has shown it holds). Nothing may be added here for a new type — with one
# argued exception (A1 review, 12-21): a create-only property whose every second valid
# value needs a non-native resource (EIP: NetworkBorderGroup is the region, the other
# three need a BYOIP pool, an IPAM pool or a cross-account transfer) cannot carry a
# replace stage the matrix could run; the gap closes with the batch that makes one
# native, and the create-only refusal stays pinned by the type's vectors.
KNOWN_GAPS: dict[str, set[str]] = {
    "aws:AWS::Budgets::Budget": {"vectors.list"},
    "aws:AWS::EC2::EIP": {"samples.replace"},  # the A1 exception above
    "aws:AWS::EC2::SecurityGroup": {"samples.verify.update"},
    "aws:AWS::KMS::Key": {"samples.verify.create"},
    "aws:AWS::Lambda::EventSourceMapping": {"samples.verify.create"},
    "aws:AWS::Lambda::Function": {"samples.verify.create"},
    "aws:AWS::SNS::Topic": {"samples.verify.create"},
    "aws:AWS::Scheduler::Schedule": {"samples.verify.create"},
}


@pytest.mark.parametrize(("type_name", "hand_written"), sorted(coverage.native_types().items()))
def test_native_type_is_covered(type_name, hand_written):
    missing = set(coverage.gaps(type_name, hand_written))
    new = sorted(missing - KNOWN_GAPS.get(type_name, set()))
    assert not new, f"{type_name} lacks {new} (conformance/aws/coverage.py says what each is)"
    closed = sorted(KNOWN_GAPS.get(type_name, set()) - missing)
    assert not closed, f"{type_name}: {closed} closed, remove them from KNOWN_GAPS"


def test_known_gaps_name_native_types():
    assert set(KNOWN_GAPS) <= set(coverage.native_types())


def test_gaps_follow_the_files(tmp_path, monkeypatch):
    """A type whose own files are missing lacks them; an x-draft note left is a gap."""
    queue = "aws:AWS::SQS::Queue"
    assert coverage.gaps(queue) == []
    mappings = tmp_path / "mappings"
    (mappings / "AWS" / "SQS").mkdir(parents=True)
    text = (coverage.MAPPINGS / "AWS" / "SQS" / "Queue.yaml").read_text("utf-8")
    (mappings / "AWS" / "SQS" / "Queue.yaml").write_text(text + "\nx-draft: [{at: create, why: check}]\n", "utf-8")
    monkeypatch.setattr(coverage, "MAPPINGS", mappings)
    assert coverage.gaps(queue) == ["no-draft"]
    monkeypatch.setattr(coverage, "MAPPINGS", tmp_path / "none")
    monkeypatch.setattr(coverage, "CURATED", tmp_path / "none")
    monkeypatch.setattr(coverage, "SAMPLES", tmp_path / "none")
    assert coverage.gaps(queue) == ["mapping", "overlay", "samples"]
