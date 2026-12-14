"""AWS::IAM::Role and AWS::IAM::ManagedPolicy — global (the IAM API answers in us-east-1).

Role: identity derived from RoleName (``assigned: derived``).
ManagedPolicy (docs/plan/m4-infra-types.md): identity the policy ARN, derived
from Path and ManagedPolicyName; the document lives in the default version;
``Roles`` are the policy's attachments.

Policy documents come back from IAM URL-encoded; botocore decodes them to
objects. The registry normalizes them with ``iam_policy@1`` for comparison
(the provider sends what the program wrote, 11 § Normalization). Inline
policies and managed-policy attachments are out of this slice
(docs/plan/m2-aws.md § Not yet).
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import unquote

from buldoz_fake.client import CloudError

from .base import Ctx, Driver, Found, Identifier, Props, default_of, paginate, tag_list


def _doc(value: Any) -> Any:
    if isinstance(value, str):  # some endpoints answer the raw URL-encoded JSON
        return json.loads(unquote(value))
    return value


def _update_role(iam: Any, params: dict[str, Any]) -> None:
    """``UpdateRole``. Floci 2.6.0 answers without the empty ``<UpdateRoleResult/>``
    element and botocore's query parser fails on that with ``KeyError`` after the
    change was applied (docs/plan/m2-aws.md § Floci findings). That one parse error
    is tolerated; the read-back that follows every update verifies the effect."""
    try:
        iam.update_role(**params)
    except CloudError as exc:
        if exc.code != "KeyError" or "UpdateRoleResult" not in (exc.message or ""):
            raise


class Role(Driver):
    type_name = "aws:AWS::IAM::Role"
    service = "iam"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        params: dict[str, Any] = {"RoleName": props["RoleName"],
                                  "AssumeRolePolicyDocument": json.dumps(props["AssumeRolePolicyDocument"])}
        for key in ("Description", "MaxSessionDuration", "Path"):
            if props.get(key) is not None:
                params[key] = props[key]
        if tags:
            params["Tags"] = tag_list(tags)
        ctx.client("iam").create_role(**params)
        return {"RoleName": props["RoleName"]}

    def _found(self, ctx: Ctx, role: dict[str, Any], tags: list[dict[str, str]]) -> Found:
        props = {"RoleName": role["RoleName"], "Arn": role["Arn"], "RoleId": role["RoleId"],
                 "Path": role.get("Path", "/"), "AssumeRolePolicyDocument": _doc(role["AssumeRolePolicyDocument"]),
                 "MaxSessionDuration": role.get("MaxSessionDuration", 3600), "Tags": tag_list(
                     {t["Key"]: t["Value"] for t in tags})}
        if role.get("Description"):
            props["Description"] = role["Description"]
        created = role.get("CreateDate")
        return Found({"RoleName": role["RoleName"]}, props, created.timestamp() if created else None)

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        iam = ctx.client("iam")
        role = iam.get_role(RoleName=identifier["RoleName"])["Role"]
        tags = list(paginate(iam, "list_role_tags", "Tags", RoleName=identifier["RoleName"]))
        return self._found(ctx, role, tags)

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        iam = ctx.client("iam")
        name = identifier["RoleName"]
        if "AssumeRolePolicyDocument" in patch:
            iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(patch["AssumeRolePolicyDocument"]))
        rest = {k: patch[k] for k in ("Description", "MaxSessionDuration") if k in patch}
        if rest:
            params: dict[str, Any] = {"RoleName": name}
            if "Description" in rest:
                params["Description"] = rest["Description"] or ""  # "" clears
            if "MaxSessionDuration" in rest:
                value = rest["MaxSessionDuration"]
                params["MaxSessionDuration"] = value if value is not None else default_of(ctx, "MaxSessionDuration")
            _update_role(iam, params)

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("iam").delete_role(RoleName=identifier["RoleName"])

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        ctx.client("iam").tag_role(RoleName=identifier["RoleName"], Tags=tag_list(tags))

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        ctx.client("iam").untag_role(RoleName=identifier["RoleName"], TagKeys=keys)

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        iam = ctx.client("iam")
        for role in paginate(iam, "list_roles", "Roles"):
            if role.get("Path", "/").startswith("/aws-service-role/"):
                continue  # service-linked roles belong to AWS
            tags = list(paginate(iam, "list_role_tags", "Tags", RoleName=role["RoleName"]))
            yield self._found(ctx, role, tags)


_MAX_VERSIONS = 5  # IAM quota of versions per managed policy


def _attach_roles(iam: Any, arn: str, roles: list[str]) -> None:
    """Attach, retrying ``NoSuchEntity`` a few seconds: a role created in the same
    run may not be visible to IAM yet (eventual consistency)."""
    for role in roles:
        delay = 0.5
        for attempt in range(7):
            try:
                iam.attach_role_policy(RoleName=role, PolicyArn=arn)
                break
            except CloudError as exc:
                if exc.error_class != "NotFound" or attempt == 6:
                    raise
            time.sleep(delay)
            delay = min(delay * 2, 8)


class ManagedPolicy(Driver):
    type_name = "aws:AWS::IAM::ManagedPolicy"
    service = "iam"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        iam = ctx.client("iam")
        params: dict[str, Any] = {"PolicyName": props["ManagedPolicyName"],
                                  "PolicyDocument": json.dumps(props["PolicyDocument"])}
        for key in ("Path", "Description"):
            if props.get(key) is not None:
                params[key] = props[key]
        if tags:
            params["Tags"] = tag_list(tags)
        arn = iam.create_policy(**params)["Policy"]["Arn"]
        _attach_roles(iam, arn, sorted(props.get("Roles") or []))
        return {"PolicyArn": arn}

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        iam = ctx.client("iam")
        arn = identifier["PolicyArn"]
        policy = iam.get_policy(PolicyArn=arn)["Policy"]
        version = iam.get_policy_version(PolicyArn=arn, VersionId=policy["DefaultVersionId"])["PolicyVersion"]
        tags = list(paginate(iam, "list_policy_tags", "Tags", PolicyArn=arn))
        roles = sorted(r["RoleName"] for r in paginate(iam, "list_entities_for_policy", "PolicyRoles",
                                                       PolicyArn=arn, EntityFilter="Role"))
        props: Props = {"ManagedPolicyName": policy["PolicyName"], "Path": policy.get("Path", "/"),
                        "PolicyDocument": _doc(version["Document"]), "Roles": roles,
                        "Tags": tag_list({t["Key"]: t["Value"] for t in tags}),
                        "PolicyArn": policy["Arn"], "PolicyId": policy["PolicyId"]}
        if policy.get("Description"):
            props["Description"] = policy["Description"]
        created = policy.get("CreateDate")
        return Found({"PolicyArn": policy["Arn"]}, props, created.timestamp() if created else None)

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        iam = ctx.client("iam")
        arn = identifier["PolicyArn"]
        if patch.get("PolicyDocument") is not None:
            versions = list(paginate(iam, "list_policy_versions", "Versions", PolicyArn=arn))
            if len(versions) >= _MAX_VERSIONS:  # make room: drop the oldest non-default version
                oldest = min((v for v in versions if not v["IsDefaultVersion"]), key=lambda v: v["CreateDate"])
                iam.delete_policy_version(PolicyArn=arn, VersionId=oldest["VersionId"])
            iam.create_policy_version(PolicyArn=arn, PolicyDocument=json.dumps(patch["PolicyDocument"]),
                                      SetAsDefault=True)
        if "Roles" in patch:
            want, have = set(patch["Roles"] or []), set(current.properties.get("Roles") or [])
            for role in sorted(have - want):
                iam.detach_role_policy(RoleName=role, PolicyArn=arn)
            _attach_roles(iam, arn, sorted(want - have))

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        iam = ctx.client("iam")
        arn = identifier["PolicyArn"]
        # Detach everything first: IAM refuses to delete an attached policy (DeleteConflict).
        for role in paginate(iam, "list_entities_for_policy", "PolicyRoles", PolicyArn=arn, EntityFilter="Role"):
            iam.detach_role_policy(RoleName=role["RoleName"], PolicyArn=arn)
        for user in paginate(iam, "list_entities_for_policy", "PolicyUsers", PolicyArn=arn, EntityFilter="User"):
            iam.detach_user_policy(UserName=user["UserName"], PolicyArn=arn)
        for group in paginate(iam, "list_entities_for_policy", "PolicyGroups", PolicyArn=arn, EntityFilter="Group"):
            iam.detach_group_policy(GroupName=group["GroupName"], PolicyArn=arn)
        for version in paginate(iam, "list_policy_versions", "Versions", PolicyArn=arn):
            if not version["IsDefaultVersion"]:
                iam.delete_policy_version(PolicyArn=arn, VersionId=version["VersionId"])
        iam.delete_policy(PolicyArn=arn)

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        ctx.client("iam").tag_policy(PolicyArn=identifier["PolicyArn"], Tags=tag_list(tags))

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        ctx.client("iam").untag_policy(PolicyArn=identifier["PolicyArn"], TagKeys=keys)

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        # Customer-managed policies only (Scope=Local): AWS-managed ones are not ownable.
        for policy in paginate(ctx.client("iam"), "list_policies", "Policies", Scope="Local"):
            try:
                yield self.read(ctx, {"PolicyArn": policy["Arn"]})
            except CloudError as exc:  # deleted between list and read
                if exc.error_class != "NotFound":
                    raise
