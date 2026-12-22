"""Per-type drivers: the only AWS-specific code per resource type.

A driver translates between the registry's CloudFormation-shaped properties
and one service's API. It never decides *what* to do (that is the registry
entry plus the engine); it only knows *how* to create, read, change, tag,
list and delete one type. ``AwsCloud`` (cloud.py) builds views and selectors
on top of these primitives.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from buldoz_provider.errors import CloudError
from buldoz_provider.registry import TypeSpec

from ..errors import cloud_error

Props = dict[str, Any]
Identifier = dict[str, Any]


@dataclass
class Ctx:
    """What a driver call needs: botocore clients for the instance, the instance and its type spec."""

    clients: Any  # cloud.Clients: .get(service) -> botocore client for the instance's region
    instance: dict[str, Any]  # {partition, account, region}
    spec: TypeSpec

    def client(self, service: str) -> Any:
        return self.clients.get(service)


@dataclass
class Found:
    """One object read from AWS: its identifier, CloudFormation-shaped properties, creation time."""

    identifier: Identifier
    properties: Props
    created_at: float | None = None


class Driver:
    type_name: str = ""
    service: str = ""  # botocore service for op families and rates
    # An update's read-back on a type whose reads trail its writes: {reads, every}
    # (a native mapping's `settle`; cloud.py ``_read_settled``). None: one read
    # showing the values just set is enough.
    settle: Mapping[str, Any] | None = None

    # -- required --------------------------------------------------------------
    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        raise NotImplementedError

    def create_generated(self, ctx: Ctx, props: Props, tags: dict[str, str] | None,
                         client_token: str | None) -> tuple[Identifier, Props]:
        """``create``, and the generated sensitive attributes its answer carries (none by default)."""
        return self.create(ctx, props, tags, client_token), {}

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        """The object, or ``CloudError`` NotFound."""
        raise NotImplementedError

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        raise NotImplementedError

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        """Patch semantics (fake daemon `update`): given keys set, ``None`` = back to the default."""
        raise cloud_error("Invalid", "UpdateUnsupported", f"{self.type_name} has no updatable properties")

    # -- tags (types with ownership tags) ----------------------------------------
    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        raise cloud_error("Invalid", "TagsUnsupported", f"{self.type_name} has no tags")

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        raise cloud_error("Invalid", "TagsUnsupported", f"{self.type_name} has no tags")

    # -- composites ----------------------------------------------------------------
    def update_step(self, ctx: Ctx, identifier: Identifier, step: str, props: Props, current: Found) -> None:
        raise cloud_error("Invalid", "NoSteps", f"{self.type_name} is not composite")

    def delete_step(self, ctx: Ctx, identifier: Identifier, step: str) -> None:
        raise cloud_error("Invalid", "NoSteps", f"{self.type_name} has no delete step {step!r}")

    # -- listing ---------------------------------------------------------------------
    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        """Every object of the type in the instance (bulk types)."""
        raise cloud_error("Invalid", "NoListApi", f"{self.type_name} has no list API")

    def list_tagged(self, ctx: Ctx, tags: dict[str, str]) -> Iterator[Found]:
        """Objects carrying all ``tags``. Default: list everything, filter client-side
        (``observe.tag_filter: client``); EC2 drivers filter server-side."""
        for found in self.list_all(ctx):
            current = owned_tags(ctx.spec, found.properties)
            if all(current.get(k) == v for k, v in tags.items()):
                yield found

    def find_by_natural_key(self, ctx: Ctx, keys: list[Props]) -> list[Found]:
        """``by_natural_key``: the objects carrying one of ``keys``. Default: list
        everything and match; a type whose list lags its creates while a read by
        name does not overrides it (SQS: mapping ``lookup``)."""
        return [f for f in self.list_all(ctx) if any(self.matches(f, key) for key in keys)]

    def matches(self, found: Found, key: Props) -> bool:
        """``by_natural_key``: does ``found`` carry this key? The engine keys on
        top-level properties; a type whose natural key is nested (a budget's
        ``Budget.BudgetName``) compares inside."""
        return all(found.properties.get(p) == v for p, v in key.items())

    def read_many(self, ctx: Ctx, identifiers: list[Identifier]) -> tuple[list[Found], list[Identifier]]:
        """(found, absent) for ``by_ids``. Default: one read per identifier."""
        found, absent = [], []
        for identifier in identifiers:
            try:
                found.append(self.read(ctx, identifier))
            except CloudError as exc:
                if exc.error_class != "NotFound":
                    raise
                absent.append(identifier)
        return found, absent

    def children(self, ctx: Ctx, parent_id: str) -> Iterator[Found]:
        raise cloud_error("Invalid", "NoChildren", f"{self.type_name} has no parent")

    def plan_identifier(self, instance: dict[str, Any], desired: Props) -> Identifier | None:
        """Identify PLAN of a derived identity that is not a desired property itself
        (an ARN built from a name): the identifier, or ``None`` when unknown until create."""
        return None

    # -- Cloud Control (M3) -------------------------------------------------------------
    def cc_desired(self, ctx: Ctx, props: Props, tags: dict[str, str] | None) -> Props:
        """``DesiredState`` of a Cloud Control create: the CloudFormation-shaped
        properties (the registry's names) plus the tags, in the type's tag property
        and format (a budget's ``ResourceTags``)."""
        from ..generic import desired_state  # generic builds on this module

        return desired_state(ctx.spec, props, tags)


# --------------------------------------------------------------------------- helpers


def tags_of(props: Props) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in props.get("Tags") or []}


def owned_tags(spec: TypeSpec, props: Props) -> dict[str, str]:
    """Tags of an object read back, from the type's own tag property (``Tags``,
    or ``ResourceTags`` for budgets); none for tagless types."""
    prop = spec.tag_property
    return {t["Key"]: t.get("Value", "") for t in props.get(prop) or []} if prop else {}


def default_of(ctx: Ctx, prop: str) -> Any:
    """Registry default of a property (``None`` when it has none)."""
    return ctx.spec.meta(prop).get("default")


def paginate(client: Any, operation: str, key: str, **params: Any) -> Iterator[Any]:
    for page in client.get_paginator(operation).paginate(**params):
        yield from page.get(key) or []
