"""hashicorp/aws through Buldoz's plain-provider layer (engine docs/plan/tf-aws.md, step 6).

The provider is the unmodified ``terraform-provider-aws`` the engine installs
from ``registry.opentofu.org`` (``[providers] tfaws = { source =
"registry.opentofu.org/hashicorp/aws", version = "6.75.0" }``); this package
holds what Buldoz needs next to it:

- ``bundle/``: the registry bundle of namespace ``tfaws`` (types
  ``tfaws:<tf type>``), generated from the recorded schema of that version
  (``registry/upstream/tfplugin``, MPL-2.0: the bundle's ``NOTICE.md``) plus
  the curated layer (``registry/tfaws/curated``);
- ``overlay/tfaws.json``: the plain-provider overlay (05 § Plain-provider
  overlay) generated from the bundle and ``registry/tfaws/overlay-base.json``,
  with the diagnostics table derived from the native provider's error table.

Both are built (``python -m buldoz_tfaws.build``), not checked in;
``registry/tfaws/generated-report.json`` records what a build of the
checkout's sources gives. ``registry/tfaws/buldoz.lock`` pins the provider
(every platform's zip hash from OpenTofu's signed ``SHA256SUMS``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]  # …/packages/buldoz-tfaws/src/buldoz_tfaws → repository root
KIND = "tfaws"
SOURCE = "registry.opentofu.org/hashicorp/aws"
VERSION = "6.75.0"
BUNDLE = HERE / "bundle"
OVERLAY_DIR = HERE / "overlay"
OVERLAY = OVERLAY_DIR / f"{KIND}.json"
RECORDING = REPO / "registry" / "upstream" / "tfplugin" / f"hashicorp-aws-{VERSION}.json.gz"
SOURCES = REPO / "registry" / "tfaws"
CURATED = SOURCES / "curated"
BASE = SOURCES / "overlay-base.json"
LOCK = SOURCES / "buldoz.lock"
REPORT = SOURCES / "generated-report.json"

# The M2 type set (docs/plan/m2-aws.md) as hashicorp/aws spells it: native type → tf type.
M2_TYPES = {
    "aws:AWS::EC2::VPC": "aws_vpc",
    "aws:AWS::EC2::Subnet": "aws_subnet",
    "aws:AWS::EC2::SecurityGroup": "aws_security_group",
    "aws:AWS::EC2::SecurityGroupIngress": "aws_vpc_security_group_ingress_rule",
    "aws:AWS::SQS::Queue": "aws_sqs_queue",
    "aws:AWS::IAM::Role": "aws_iam_role",
    "aws:AWS::S3::Bucket": "aws_s3_bucket",
}

# Curated beyond the M2 set: natural identities and global location of the IAM
# and Organizations types a ported Terraform IAM stack uses (buldoz-aws #33).
IAM_TYPES = (
    "aws_iam_account_alias", "aws_iam_group", "aws_iam_group_policy_attachment", "aws_iam_policy",
    "aws_iam_role_policy", "aws_iam_role_policy_attachment", "aws_organizations_account",
)


def provider_pin(lock: Path = LOCK) -> dict[str, Any]:
    """The ``providers.tfaws`` pin of the lock file (what ``install(expected=…)`` checks)."""
    return json.loads(lock.read_text("utf-8"))["providers"][KIND]


def zip_hash(platform: str = "linux_amd64", lock: Path = LOCK) -> str:
    """This platform's zip hash: the plan's pin and the schema cache key (engine config.providers)."""
    return provider_pin(lock)["hashes"][platform]


def recorded(report: Path = REPORT) -> dict[str, Any] | None:
    """The checked-in report of the build, None outside a checkout."""
    return json.loads(report.read_text("utf-8")) if report.is_file() else None


def stale() -> str | None:
    """Why the built bundle or overlay is not the build the report records, or None."""
    want = recorded()
    if want is None:
        return None
    manifest = BUNDLE / "manifest.json"
    if not manifest.is_file() or not OVERLAY.is_file():
        return f"no tfaws bundle or overlay in {HERE}: build them with `uv run python -m buldoz_tfaws.build`"
    import hashlib

    got_root = json.loads(manifest.read_text("utf-8")).get("root")
    got_overlay = "sha256:" + hashlib.sha256(OVERLAY.read_bytes()).hexdigest()
    if (got_root, got_overlay) != (want["root"], want["overlay"]):
        return (f"the tfaws bundle/overlay in {HERE} are stale (root {got_root}, overlay {got_overlay}; the "
                f"report records {want['root']}, {want['overlay']}): rebuild with "
                "`uv run python -m buldoz_tfaws.build`")
    return None
