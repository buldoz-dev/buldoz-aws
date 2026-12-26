"""The generic Cloud Control tier: any CloudFormation type, no per-type code
(docs/plan/m2-cloudcontrol-generic.md).

``CloudControlDriver`` is the synchronous half (a ``Driver`` like the native
ones, built per type from its registry entry): ``GetResource`` reads,
``ListResources`` listings for bulk observe. The mutations
(``CreateResource``, ``UpdateResource``, ``DeleteResource``) answer
``Pending`` + an LRO token and live in ``AwsCloud`` (cloud.py), on top of the
helpers here: the desired state of a create, the JSON Patch of an update,
models read back in the registry's shape.

List completeness: a CloudFormation list handler only promises the primary
identifier of each object (Floci 2.6.0: VPC complete with tags, IAM Role
partial, S3 Bucket identifiers only). Unless the entry says
``observe.list_complete: true`` (proposal), every object a listing keeps is
read with ``GetResource``, ``READ_CONCURRENCY`` at a time; for ``by_owner``
an object whose listed model carries the tag property is filtered on it
first, so foreign objects are not read.

Narrowed listings (``NARROWED``): a type whose list handler reads every object
of a larger family to keep a few is listed by the provider instead, from the
family's own list call and an identifier test AWS documents, then read with
``GetResource`` as any identifier-only listing (KMS replica keys).
"""

from __future__ import annotations

import contextvars
import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from buldoz_provider.errors import CloudError
from buldoz_provider.registry import TypeSpec

from . import cloudcontrol
from .errors import cloud_error
from .types.base import Ctx, Driver, Found

READ_CONCURRENCY = 8  # GetResource calls in flight per listing


def local_type(type_name: str) -> str:
    return type_name.split(":", 1)[1]


# --------------------------------------------------------------------------- tags


def tag_format(spec: TypeSpec) -> str:
    return spec.ownership.get("tag_format") or "list_kv"


def tags_from(value: Any) -> dict[str, str]:
    """A tag property value (``[{Key, Value}]`` or ``{k: v}``) → ``{k: v}``."""
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {t["Key"]: t.get("Value", "") for t in value or [] if isinstance(t, dict) and "Key" in t}


def tags_value(spec: TypeSpec, tags: dict[str, str]) -> Any:
    """``{k: v}`` → the type's tag property value, in its ``tag_format``."""
    if tag_format(spec) == "map":
        return dict(sorted(tags.items()))
    return [{"Key": k, "Value": v} for k, v in sorted(tags.items())]


# --------------------------------------------------------------------------- models


def model_of(spec: TypeSpec, identifier: dict[str, Any], raw: str | dict[str, Any] | None) -> dict[str, Any]:
    """A Cloud Control model in the registry's shape: properties the entry's
    schema does not know are dropped (a curated subset schema, or an upstream
    property added since the bundle was built), and the primary identifier
    values are always present."""
    model = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    known = spec.properties
    out = {k: v for k, v in model.items() if k in known}
    for key, value in identifier.items():
        out.setdefault(key, value)
    return out


def desired_state(spec: TypeSpec, props: dict[str, Any], tags: dict[str, str] | None) -> dict[str, Any]:
    """``DesiredState`` of a create: the writable properties, and ``tags`` in
    the type's tag property (in its format) when given."""
    desired = {k: v for k, v in props.items() if v is not None}
    if tags and spec.tag_property:
        desired[spec.tag_property] = tags_value(spec, tags)
    return desired


def _escape(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def json_patch(spec: TypeSpec, current: dict[str, Any], changes: dict[str, Any]) -> list[dict[str, Any]]:
    """RFC 6902 patch from the current model to ``changes`` applied on it, at
    top-level granularity: ``add`` for a property the model lacks, ``replace``
    for one that differs (arrays and objects whole: no index arithmetic on
    lists the API may reorder), ``remove`` for ``None`` (back to the
    provider's default). Tags compare as maps (order and format free)."""
    ops: list[dict[str, Any]] = []
    for key in sorted(changes):
        value = changes[key]
        path = "/" + _escape(key)
        if value is None:
            if key in current:
                ops.append({"op": "remove", "path": path})
            continue
        if key == spec.tag_property and tags_from(current.get(key)) == tags_from(value):
            continue
        if key in current and current[key] == value:
            continue
        ops.append({"op": "replace" if key in current else "add", "path": path, "value": value})
    return ops


# --------------------------------------------------------------------------- narrowed listings

# The states a KMS key reads as gone in (CloudFormation's KMS handlers: CfnNotFound).
KMS_GONE = frozenset({"PendingDeletion", "PendingReplicaDeletion"})


def kms_replica_keys(ctx: Ctx) -> Iterator[dict[str, Any]]:
    """The identifiers ``AWS::KMS::ReplicaKey``'s list handler answers (its
    ``listKeysAndFilterByMetadata``: multi-Region, ``REPLICA``, not pending
    deletion), with ``DescribeKey`` for the multi-Region keys only. The handler
    describes every key of the account, from ``ListKeys``: ~600 keys pending
    deletion in the nightly account, each ``ListResources`` page a describe per
    key (~2,270 a night, 12-25). A replica shares its primary's key id, and the
    id of a multi-Region key always starts with ``mrk-`` (KMS developer guide,
    multi-Region key ids), so no other key can be one. A key deleted since
    ``ListKeys`` is skipped; any other failure fails the listing, as the
    handler's does."""
    kms = ctx.client("kms")
    for page in kms.get_paginator("list_keys").paginate(PaginationConfig={"PageSize": 1000}):
        for key in page.get("Keys") or []:
            key_id = key["KeyId"]
            if not key_id.startswith("mrk-"):
                continue
            try:
                meta = kms.describe_key(KeyId=key_id)["KeyMetadata"]
            except CloudError as exc:
                if exc.error_class == "NotFound":
                    continue
                raise
            replica = (meta.get("MultiRegionConfiguration") or {}).get("MultiRegionKeyType") == "REPLICA"
            if replica and meta.get("MultiRegion") and meta.get("KeyState") not in KMS_GONE:
                yield {"KeyId": key_id}


# Types listed by the provider instead of their list handler (module doc): type → identifiers.
NARROWED: dict[str, Callable[[Ctx], Iterator[dict[str, Any]]]] = {
    "aws:AWS::KMS::ReplicaKey": kms_replica_keys,
}


# --------------------------------------------------------------------------- driver


class CloudControlDriver(Driver):
    """Reads and listings of any type through Cloud Control (the mutations,
    which may be long-running, are ``AwsCloud``'s)."""

    service = "cloudcontrol"

    def __init__(self, spec: TypeSpec):
        self.type_name = spec.name
        self.spec = spec

    # -- read ---------------------------------------------------------------------

    def read(self, ctx: Ctx, identifier: dict[str, Any]) -> Found:
        out = ctx.client("cloudcontrol").get_resource(
            TypeName=local_type(self.type_name),
            Identifier=cloudcontrol.cc_identifier(self.spec.primary, identifier))
        description = out["ResourceDescription"]
        ident = cloudcontrol.identifier_of(self.spec.primary, description.get("Identifier") or
                                           cloudcontrol.cc_identifier(self.spec.primary, identifier))
        return Found(ident, model_of(self.spec, ident, description.get("Properties")))

    def read_many(self, ctx: Ctx, identifiers: list[dict[str, Any]]) -> tuple[list[Found], list[dict[str, Any]]]:
        found, absent = [], []
        for identifier, result in zip(identifiers, self._read_all(ctx, identifiers), strict=True):
            if result is None:
                absent.append(identifier)
            else:
                found.append(result)
        return found, absent

    def _read_all(self, ctx: Ctx, identifiers: list[dict[str, Any]]) -> list[Found | None]:
        """``GetResource`` for each identifier, ``READ_CONCURRENCY`` at a time,
        in order; ``None`` for an object that does not exist (any other
        failure raises: the selector is then ``Partial``)."""

        def one(identifier: dict[str, Any]) -> Found | None:
            try:
                return self.read(ctx, identifier)
            except CloudError as exc:
                if exc.error_class == "NotFound":
                    return None
                raise

        if len(identifiers) <= 1 or READ_CONCURRENCY <= 1:
            return [one(i) for i in identifiers]
        # each read in a copy of this context: its calls are steps of the running
        # ObserveBatch request (buldoz_provider.progress)
        contexts = [contextvars.copy_context() for _ in identifiers]
        with ThreadPoolExecutor(max_workers=min(READ_CONCURRENCY, len(identifiers))) as pool:
            return list(pool.map(lambda context, identifier: context.run(one, identifier), contexts, identifiers))

    # -- list -----------------------------------------------------------------------

    @property
    def list_complete(self) -> bool:
        return bool(self.spec.observe.get("list_complete"))

    def listed(self, ctx: Ctx) -> Iterator[Found]:
        """``ListResources``, every page, as the list handler returns it (a
        ``NARROWED`` type: the provider's listing of its identifiers)."""
        if not self.spec.bulk:
            raise cloud_error("Invalid", "NoListApi", f"{self.type_name} cannot be listed without a parent")
        narrowed = NARROWED.get(self.type_name)
        if narrowed is not None:  # identifiers only: each is read (_complete)
            for ident in narrowed(ctx):
                yield Found(ident, model_of(self.spec, ident, None))
            return
        pages = ctx.client("cloudcontrol").get_paginator("list_resources").paginate(TypeName=local_type(self.type_name))
        for page in pages:
            for description in page.get("ResourceDescriptions") or []:
                ident = cloudcontrol.identifier_of(self.spec.primary, description["Identifier"])
                yield Found(ident, model_of(self.spec, ident, description.get("Properties")))

    def _complete(self, ctx: Ctx, items: list[Found]) -> list[Found]:
        if self.list_complete:
            return items
        return [f for f in self._read_all(ctx, [i.identifier for i in items]) if f is not None]

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        yield from self._complete(ctx, list(self.listed(ctx)))

    def list_tagged(self, ctx: Ctx, tags: dict[str, str]) -> Iterator[Found]:
        prop = self.spec.tag_property
        if not prop:
            raise cloud_error("Invalid", "TagsUnsupported", f"{self.type_name} has no tags")

        def ours(found: Found) -> bool:
            have = tags_from(found.properties.get(prop))
            return all(have.get(k) == v for k, v in tags.items())

        listed = list(self.listed(ctx))
        # a listed model with the tag property can be filtered as it is; one without is read first
        candidates = [f for f in listed if prop not in f.properties or ours(f)]
        for found in self._complete(ctx, candidates):
            if ours(found):
                yield found
