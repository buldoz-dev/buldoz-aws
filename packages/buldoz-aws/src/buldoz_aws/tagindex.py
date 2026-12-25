"""The account's tag index for ``owned_types`` (engine 05 § owned_types, ◆
proposal): which registry types hold objects carrying a stack's ownership
markers, from one paged Resource Groups Tagging API ``GetResources`` instead of
one by-owner listing per type (``state rebuild``, the nightly sweep).

Two questions, answered from a table generated with the registry bundle
(``tag_index.json``, written by ``python -m buldoz_aws.registry.build --write-report``):

- **Which types can an ARN belong to?** The ARN's service namespace names a
  *group*: every tagged type whose CloudFormation schema tags through that
  IAM service prefix (``tagging.permissions``: ``sqs:TagQueue`` → ``sqs``),
  plus the curated ``NAMESPACES`` below for schemas that list none. The
  answer is the whole group, which may name more types than hold objects:
  over-inclusion only costs listings. ``ARN_RESOURCE_TYPES`` narrows a few
  ARN resource types known to be one type's only (EC2 VPCs, subnets,
  security groups). An ARN whose namespace no group knows means the table is
  wrong for some type: the call fails (``UnmappedArn``) and the engine lists
  every type, rather than trusting an answer that may miss one.
- **Which types is the answer complete for?** ``GetResources`` covers the
  services and resource types the Tagging API lists as supported, not every
  type that takes tags (review of 12-17: claiming every regional tagged type
  was too broad); it answers for the region it is called in, global services
  (IAM, CloudFront, Route 53…) answering in their home region only. So
  against AWS a type is complete only when it is in ``VERIFIED_TYPES`` — its
  objects seen in the index by the conformance check
  (``conformance/aws/test_owned_types.py``, nightly on real AWS) — and
  regional, every namespace of its group indexed: ``NOT_INDEXED`` and
  ``GLOBAL_NAMESPACES`` are never complete, nor is a type the registry places
  globally. Every other type is listed by the engine as without the index.
  The list grows with the check: a type joins it with a stack of that test
  holding it.

Where the index runs (``BULDOZ_AWS_OWNED_TYPES``): ``aws`` (the default
against AWS) covers the verified types; ``off`` turns the capability off;
a comma-separated list of namespaces trusts only those (an emulator whose
index was checked for them). With ``AWS_ENDPOINT_URL`` set (Floci, any
emulator) the default is ``off``: an emulator's index covers what it
implements, not what AWS documents (Floci 2.6 indexes neither Scheduler
schedule groups nor IAM).

Eventual consistency: the index lags fresh tag writes (and deletes). A type
whose object was tagged a moment ago may be missing from ``types``; the
provider accepts that gap (05 § owned_types) rather than leave every type
out of ``complete_for``. Right after a write, ``bdz state rebuild
--no-owner-index`` lists every type. The nightly sweep finds the stacks it
rebuilds through the same index, so the lag cannot hide more there than it
already did.
"""

from __future__ import annotations

import json
import os
import zipfile
from collections.abc import Iterable, Mapping
from functools import cache
from pathlib import Path
from typing import Any

TABLE = Path(__file__).resolve().parent / "tag_index.json"
MODE_ENV = "BULDOZ_AWS_OWNED_TYPES"

# Namespaces GetResources does not answer for: IAM users and roles ("GetResources
# does not currently support IAM users and roles"; policies and the other IAM
# resources are left out too, unverified), Auto Scaling groups ("return an empty
# response for this service"). Resource Groups Tagging API reference, Welcome.
NOT_INDEXED = frozenset({"iam", "autoscaling"})

# Namespaces whose objects live outside the backend's region (global services,
# answering in us-east-1 or us-west-2): GetResources in the backend's region does
# not see them. Types of these namespaces are always listed (they are few).
GLOBAL_NAMESPACES = frozenset({
    "iam", "cloudfront", "route53", "budgets", "ce", "cur", "organizations", "shield", "waf",
    "globalaccelerator", "networkmanager", "route53-recovery-control-config", "route53-recovery-readiness",
    "route53globalresolver", "arc-region-switch", "invoicing", "billing", "account", "account-access",
    "bcm-dashboards", "bcm-pricing-calculator", "bcm-data-exports", "supportauthz", "support", "health",
    "chatbot", "notifications", "freetier", "savingsplans",
})

# Types whose objects the conformance check found in GetResources (network.py in
# conformance/aws/test_owned_types.py: a rebuild through the index finds every
# row; nightly on real AWS). The only types an "aws" answer is complete for; the
# check refuses a type here that none of its stacks holds.
VERIFIED_TYPES = frozenset({
    "aws:AWS::EC2::VPC", "aws:AWS::EC2::Subnet", "aws:AWS::EC2::SecurityGroup",
    "aws:AWS::SQS::Queue", "aws:AWS::S3::Bucket",
    "aws:AWS::KMS::Key",  # network.py's `key` (with_key); its ARNs: kms:key, the pending-deletion ones too
})
# Not verifiable here: AWS::KMS::ReplicaKey (kms:key ARNs too). A replica lives in
# another region than its primary, and the nightly runner writes in one region only
# (buldoz-testinfra policies.py, aws:RequestedRegion), so no stack of the check can
# hold one. Its listing is narrowed instead (generic.NARROWED: multi-Region keys only).

# Curated namespaces (ARN service) of tagged types whose schema lists no tagging
# permission, or tags under another prefix than its ARNs carry. Added to what the
# schema gives.
NAMESPACES: dict[str, list[str]] = {
    "aws:AWS::CodeBuild::Project": ["codebuild"],            # arn:aws:codebuild:<r>:<a>:project/<name>
    "aws:AWS::CodeBuild::ReportGroup": ["codebuild"],        # …:report-group/<name>
    "aws:AWS::CloudFormation::Stack": ["cloudformation"],    # …:stack/<name>/<id>
    "aws:AWS::GuardDuty::Detector": ["guardduty"],           # …:detector/<id>
    "aws:AWS::ApiGateway::VpcLink": ["apigateway"],          # arn:aws:apigateway:<r>::/vpclinks/<id>
    "aws:AWS::ServiceCatalog::Portfolio": ["catalog"],       # arn:aws:catalog:<r>:<a>:portfolio/port-…
    "aws:AWS::ServiceCatalog::CloudFormationProduct": ["catalog"],  # …:product/prod-…
    "aws:AWS::IAM::ManagedPolicy": ["iam"],                  # global, never complete
    "aws:AWS::Budgets::Budget": ["budgets"],                 # global, never complete
    # no handlers upstream (native only): arn:aws:rds:<r>:<a>:cluster:<id>, the RDS control plane's
    "aws:AWS::DocDB::DBCluster": ["rds"],
    # tags under es:, its ARNs may carry opensearch: (both groups: over-inclusion is harmless)
    "aws:AWS::OpenSearchService::Application": ["opensearch"],
}

# ARN resource types that only one registry type has, per namespace: an ARN of
# that resource type maps to that type alone instead of its whole group (EC2
# groups ~75 types). Others fall back to the group.
ARN_RESOURCE_TYPES: dict[tuple[str, str], str] = {
    ("ec2", "vpc"): "aws:AWS::EC2::VPC",
    ("ec2", "subnet"): "aws:AWS::EC2::Subnet",
    ("ec2", "security-group"): "aws:AWS::EC2::SecurityGroup",
    ("ec2", "internet-gateway"): "aws:AWS::EC2::InternetGateway",
    ("ec2", "route-table"): "aws:AWS::EC2::RouteTable",
    ("ec2", "elastic-ip"): "aws:AWS::EC2::EIP",
    ("ec2", "vpc-endpoint"): "aws:AWS::EC2::VPCEndpoint",
    ("ec2", "key-pair"): "aws:AWS::EC2::KeyPair",
}


# --------------------------------------------------------------------------- the table (build time)


def _schemas(upstream: Path, archive: Path) -> dict[str, dict[str, Any]]:
    """CloudFormation schemas by registry type name, ``upstream`` (pinned) first."""
    out: dict[str, dict[str, Any]] = {}
    with zipfile.ZipFile(archive) as z:
        for name in z.namelist():
            if name.endswith(".json"):
                schema = json.loads(z.read(name))
                out["aws:" + schema["typeName"]] = schema
    for path in sorted(upstream.glob("*.json")):
        schema = json.loads(path.read_text("utf-8"))
        if "typeName" in schema:
            out["aws:" + schema["typeName"]] = schema
    return out


def derive(entries: Iterable[Mapping[str, Any]], upstream: Path, archive: Path) -> dict[str, Any]:
    """The table for the registry ``entries`` (bundle entries): every type with a
    tag property and a known namespace, its namespaces; the types the registry
    places globally."""
    schemas = _schemas(upstream, archive)
    types: dict[str, list[str]] = {}
    global_types: list[str] = []
    for entry in entries:
        name = entry["type"]
        if not (entry.get("ownership") or {}).get("tag_property"):
            continue
        permissions = ((schemas.get(name) or {}).get("tagging") or {}).get("permissions") or []
        namespaces = {p.split(":", 1)[0].lower() for p in permissions if ":" in p} | set(NAMESPACES.get(name, []))
        if not namespaces:
            continue  # never complete, never mapped to: listed by owner as without the index
        types[name] = sorted(namespaces)
        if (entry.get("identity") or {}).get("location") == "global":
            global_types.append(name)
    return {
        "about": "buldoz_aws/tagindex.py: ARN namespace(s) of every tagged registry type; "
                 "generated by `python -m buldoz_aws.registry.build --write-report`, do not edit",
        "types": dict(sorted(types.items())),
        "global": sorted(global_types),
    }


# --------------------------------------------------------------------------- the index (run time)


def mode(env: Mapping[str, str] | None = None) -> frozenset[str] | str | None:
    """``"aws"`` (AWS's documented coverage), a set of trusted namespaces, or
    None (capability off), from ``BULDOZ_AWS_OWNED_TYPES`` (see the module doc)."""
    env = os.environ if env is None else env
    value = (env.get(MODE_ENV) or "").strip()
    if not value:
        return None if env.get("AWS_ENDPOINT_URL") else "aws"
    if value == "off":
        return None
    if value == "aws":
        return "aws"
    return frozenset(n.strip().lower() for n in value.split(",") if n.strip())


class TagIndex:
    """ARN → types and the coverage of an answer, from the generated table."""

    def __init__(self, table: Mapping[str, Any]):
        self.namespaces: dict[str, tuple[str, ...]] = {t: tuple(ns) for t, ns in table["types"].items()}
        self.global_types = frozenset(table.get("global") or [])
        groups: dict[str, set[str]] = {}
        for type_name, namespaces in self.namespaces.items():
            for namespace in namespaces:
                groups.setdefault(namespace, set()).add(type_name)
        self.groups = {k: frozenset(v) for k, v in groups.items()}

    def types_of(self, arn: str) -> frozenset[str] | None:
        """The types an object with this ARN can be (None: no group knows its namespace)."""
        parts = arn.split(":", 5)
        if len(parts) < 6 or parts[0] != "arn":
            return None
        namespace, resource = parts[2], parts[5]
        group = self.groups.get(namespace)
        if group is None:
            return None
        only = ARN_RESOURCE_TYPES.get((namespace, resource.split("/", 1)[0]))
        return frozenset({only}) if only in group else group

    def complete_for(self, coverage: frozenset[str] | str) -> list[str]:
        """Types an answer is complete for under ``coverage``: ``"aws"`` (the
        verified types) or trusted namespaces (an emulator's index, every type
        of those namespaces)."""
        out = []
        for type_name, namespaces in self.namespaces.items():
            if type_name in self.global_types:
                continue
            if coverage == "aws" and type_name not in VERIFIED_TYPES:
                continue
            if any(n in NOT_INDEXED or n in GLOBAL_NAMESPACES for n in namespaces):
                continue
            if coverage != "aws" and not all(n in coverage for n in namespaces):
                continue
            out.append(type_name)
        return sorted(out)


@cache
def load() -> TagIndex:
    return TagIndex(json.loads(TABLE.read_text("utf-8")))
