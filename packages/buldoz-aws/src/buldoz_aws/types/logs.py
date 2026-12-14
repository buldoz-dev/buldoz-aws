"""AWS::Logs::LogGroup — identity LogGroupName (``assigned: derived``).

Retention unset means "never expire" (no registry default): setting it back to
unset deletes the retention policy. Tags go through ``TagResource`` on the
log-group ARN (the one without the ``:*`` suffix). docs/plan/m4-infra-types.md.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from ..errors import cloud_error
from .base import Ctx, Driver, Found, Identifier, Props, paginate, tag_list


def _tag_arn(group: dict[str, Any]) -> str:
    return group.get("logGroupArn") or group["arn"].removesuffix(":*")


class LogGroup(Driver):
    type_name = "aws:AWS::Logs::LogGroup"
    service = "logs"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        logs = ctx.client("logs")
        name = props["LogGroupName"]
        params: dict[str, Any] = {"logGroupName": name}
        if tags:
            params["tags"] = dict(tags)
        logs.create_log_group(**params)
        if props.get("RetentionInDays") is not None:
            logs.put_retention_policy(logGroupName=name, retentionInDays=props["RetentionInDays"])
        return {"LogGroupName": name}

    def _found(self, ctx: Ctx, group: dict[str, Any]) -> Found:
        tags = ctx.client("logs").list_tags_for_resource(resourceArn=_tag_arn(group)).get("tags") or {}
        props: Props = {"LogGroupName": group["logGroupName"], "Tags": tag_list(tags), "Arn": group["arn"]}
        if group.get("retentionInDays") is not None:
            props["RetentionInDays"] = group["retentionInDays"]
        created = group.get("creationTime")
        return Found({"LogGroupName": group["logGroupName"]}, props, created / 1000 if created else None)

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        name = identifier["LogGroupName"]
        for group in paginate(ctx.client("logs"), "describe_log_groups", "logGroups", logGroupNamePrefix=name):
            if group["logGroupName"] == name:
                return self._found(ctx, group)
        raise cloud_error("NotFound", "ResourceNotFoundException", f"log group {name} does not exist")

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        if "RetentionInDays" in patch:
            logs, name = ctx.client("logs"), identifier["LogGroupName"]
            if patch["RetentionInDays"] is None:
                logs.delete_retention_policy(logGroupName=name)
            else:
                logs.put_retention_policy(logGroupName=name, retentionInDays=patch["RetentionInDays"])

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("logs").delete_log_group(logGroupName=identifier["LogGroupName"])

    def _arn(self, ctx: Ctx, identifier: Identifier) -> str:
        i = ctx.instance
        return f"arn:{i.get('partition', 'aws')}:logs:{i['region']}:{i['account']}:log-group:{identifier['LogGroupName']}"

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        ctx.client("logs").tag_resource(resourceArn=self._arn(ctx, identifier), tags=dict(tags))

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        ctx.client("logs").untag_resource(resourceArn=self._arn(ctx, identifier), tagKeys=keys)

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        for group in paginate(ctx.client("logs"), "describe_log_groups", "logGroups"):
            yield self._found(ctx, group)
