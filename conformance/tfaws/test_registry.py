"""The tfaws registry content: the built bundle and overlay are the build
``registry/tfaws/generated-report.json`` records, carry the provider's
licence, and the recording they come from is still the installed provider's
answers (engine RG-13 for hashicorp/aws)."""

from __future__ import annotations

import copy
import json

from buldoz_core.registry import Bundle
from buldoz_engine.plain import load_overlay
from buldoz_tfaws import BUNDLE, IAM_TYPES, M2_TYPES, OVERLAY, RECORDING, recorded, stale


def test_bundle_and_overlay_are_the_recorded_build(tfaws):
    assert stale() is None
    report = recorded()
    bundle = Bundle.open(BUNDLE, expected_root=report["root"])
    assert len(bundle.types()) == report["types"] == 1640
    notice = (BUNDLE / "NOTICE.md").read_text("utf-8")
    assert "registry.opentofu.org/hashicorp/aws 6.75.0" in notice and "Mozilla Public License, v. 2.0" in notice
    manifest = json.loads((BUNDLE / "manifest.json").read_text("utf-8"))
    assert manifest["layers"][0]["source"] == \
        "hashicorp-aws-6.75.0.json.gz (registry.opentofu.org/hashicorp/aws 6.75.0, MPL-2.0)"
    assert report["curated"] == sorted(f"tfaws:{t}" for t in (*M2_TYPES.values(), *IAM_TYPES))

    overlay = load_overlay(OVERLAY)
    types = overlay["types"]
    assert types["tfaws:aws_iam_role"] == {"tf_type": "aws_iam_role", "identity": ["name"], "read_id": "id",
                                           "global_config": ["region"], "list_complete": False,
                                           "tag_attribute": "tags", "tag_format": "map"}
    assert types["tfaws:aws_s3_bucket"]["identity"] == ["bucket"] and types["tfaws:aws_s3_bucket"]["read_id"] == "id"
    for tf_type in ("aws_vpc", "aws_subnet", "aws_security_group", "aws_vpc_security_group_ingress_rule",
                    "aws_sqs_queue"):
        assert types[f"tfaws:{tf_type}"] == {"tf_type": tf_type, "identity": ["id"], "tag_attribute": "tags",
                                             "tag_format": "map"}
    # attachments: natural identity, the provider's import id built from it, global (#33)
    assert types["tfaws:aws_iam_role_policy_attachment"] == {
        "tf_type": "aws_iam_role_policy_attachment", "identity": ["role", "policy_arn"], "read_id": "id",
        "read_id_format": "{role}/{policy_arn}", "global_config": ["region"], "list_complete": False}
    assert types["tfaws:aws_iam_group_policy_attachment"]["read_id_format"] == "{group}/{policy_arn}"
    assert types["tfaws:aws_iam_role_policy"]["read_id_format"] == "{role}:{name}"
    assert all("global_config" in types[f"tfaws:{t}"] for t in IAM_TYPES)
    # an uncurated type keeps the safe generated defaults: id, regional, each listed object read
    assert types["tfaws:aws_sns_topic"]["list_complete"] is False
    entry = bundle.entry("tfaws:aws_sqs_queue")
    assert entry["observe"]["lag"] == "PT1M" and ["region"] in entry["read_only"]


def _semantic(doc: dict) -> dict:
    """A recording without the order of GetMetadata's lists (the provider's map order)."""
    out = copy.deepcopy(doc)
    for value in (out.get("GetMetadata") or {}).values():
        if isinstance(value, list):
            value.sort(key=lambda v: json.dumps(v, sort_keys=True))
    return out


def test_recording_is_the_installed_providers(tfaws):
    from buldoz_registry.tfplugin import fetch, load_recording, record

    doc = load_recording(RECORDING)
    live = record(fetch([str(tfaws)]), provider=doc["provider"], version=doc["version"], licence=doc["licence"])
    assert _semantic(live) == _semantic(doc)
