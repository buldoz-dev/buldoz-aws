"""AWS::SecretsManager::Secret — the container only; identity the ARN (provider-assigned).

The secret value is never managed (docs/plan/m4-infra-types.md): ``CreateSecret``
is called without ``SecretString``, so the secret starts with no version and
its value is written out of band. A secret scheduled for deletion reads as
NotFound; delete is immediate (``ForceDeleteWithoutRecovery``, ◆ 4).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from ..errors import cloud_error
from .base import Ctx, Driver, Found, Identifier, Props, paginate, tag_list

DEFAULT_KEY = "alias/aws/secretsmanager"


def _found(raw: dict[str, Any]) -> Found:
    props: Props = {"Name": raw["Name"], "Id": raw["ARN"],
                    "Tags": tag_list({t["Key"]: t.get("Value", "") for t in raw.get("Tags") or []})}
    for key in ("Description", "KmsKeyId"):
        if raw.get(key):
            props[key] = raw[key]
    created = raw.get("CreatedDate")
    return Found({"Id": raw["ARN"]}, props, created.timestamp() if created else None)


class Secret(Driver):
    type_name = "aws:AWS::SecretsManager::Secret"
    service = "secretsmanager"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        params: dict[str, Any] = {"Name": props["Name"]}
        for key in ("Description", "KmsKeyId"):
            if props.get(key) is not None:
                params[key] = props[key]
        if tags:
            params["Tags"] = tag_list(tags)
        return {"Id": ctx.client("secretsmanager").create_secret(**params)["ARN"]}

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        raw = ctx.client("secretsmanager").describe_secret(SecretId=identifier["Id"])
        if raw.get("DeletedDate"):
            raise cloud_error("NotFound", "ResourceNotFoundException", f"secret {identifier['Id']} is deleted")
        return _found(raw)

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        params: dict[str, Any] = {"SecretId": identifier["Id"]}
        if "Description" in patch:
            params["Description"] = patch["Description"] or ""  # "" clears
        if "KmsKeyId" in patch:
            params["KmsKeyId"] = patch["KmsKeyId"] or DEFAULT_KEY
        ctx.client("secretsmanager").update_secret(**params)

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("secretsmanager").delete_secret(SecretId=identifier["Id"], ForceDeleteWithoutRecovery=True)

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        ctx.client("secretsmanager").tag_resource(SecretId=identifier["Id"], Tags=tag_list(tags))

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        ctx.client("secretsmanager").untag_resource(SecretId=identifier["Id"], TagKeys=keys)

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        # ListSecrets carries the tags: no read per secret (tag_filter: client).
        for raw in paginate(ctx.client("secretsmanager"), "list_secrets", "SecretList"):
            if not raw.get("DeletedDate"):
                yield _found(raw)
