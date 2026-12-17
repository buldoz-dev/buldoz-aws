"""AWS::Scheduler::Schedule — identity Name, default group only (docs/plan/m4-infra-types.md ◆ 3).

Schedules have no tags in the API (only schedule groups do): ownership is
``natural_key`` (◆ 2). ``UpdateSchedule`` replaces the whole definition, so an
update merges the patch into the current schedule and sends everything.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from buldoz_provider.errors import CloudError

from ..errors import cloud_error
from .base import Ctx, Driver, Found, Identifier, Props, default_of, drop_none, paginate

GROUP = "default"
_FIELDS = ("Name", "Description", "ScheduleExpression", "ScheduleExpressionTimezone", "State",
           "FlexibleTimeWindow", "Target")
_TARGET = ("Arn", "RoleArn", "Input", "RetryPolicy")


def _params(props: Props) -> dict[str, Any]:
    params = {k: props[k] for k in _FIELDS if props.get(k) is not None}
    params["GroupName"] = GROUP
    return params


class Schedule(Driver):
    type_name = "aws:AWS::Scheduler::Schedule"
    service = "scheduler"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        params = _params(props)
        if client_token:
            params["ClientToken"] = client_token[:64]
        try:
            ctx.client("scheduler").create_schedule(**params)
        except CloudError as exc:
            # The scheduler answers ConflictException for "already exists": the engine
            # then identifies the object by its natural key (ownership: natural_key).
            if exc.code == "ConflictException":
                raise cloud_error("AlreadyExists", exc.code, exc.message or "schedule already exists") from exc
            raise
        return {"Name": props["Name"]}

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        raw = ctx.client("scheduler").get_schedule(Name=identifier["Name"], GroupName=GROUP)
        props: Props = {k: raw[k] for k in _FIELDS if raw.get(k) not in (None, "")}
        props["Target"] = {k: v for k, v in (raw.get("Target") or {}).items() if k in _TARGET}
        props["Arn"] = raw["Arn"]
        created = raw.get("CreationDate")
        return Found({"Name": raw["Name"]}, props, created.timestamp() if created else None)

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        merged = {k: v for k, v in current.properties.items() if k in _FIELDS}
        for key, value in patch.items():
            merged[key] = value if value is not None else default_of(ctx, key)
        ctx.client("scheduler").update_schedule(**_params(drop_none(merged)))

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("scheduler").delete_schedule(Name=identifier["Name"], GroupName=GROUP)

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        for summary in paginate(ctx.client("scheduler"), "list_schedules", "Schedules", GroupName=GROUP):
            try:
                yield self.read(ctx, {"Name": summary["Name"]})
            except CloudError as exc:  # deleted between list and read
                if exc.error_class != "NotFound":
                    raise
