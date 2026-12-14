"""AWS::CodeBuild::Project — identity Name (``assigned: derived``).

The registry speaks CloudFormation's PascalCase; the CodeBuild API camelCase.
The driver converts the served subset both ways (docs/plan/m4-infra-types.md)
and reads back only that subset. Projects have no tag call of their own:
``UpdateProject(tags=…)`` replaces the whole list, so ``tag``/``untag`` read the
current tags and write the merged list.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from ..errors import cloud_error
from .base import Ctx, Driver, Found, Identifier, Props, default_of, paginate

# CloudFormation name → API name, per object of the subset.
_TOP = {"Name": "name", "Description": "description", "ServiceRole": "serviceRole",
        "TimeoutInMinutes": "timeoutInMinutes", "QueuedTimeoutInMinutes": "queuedTimeoutInMinutes",
        "SourceVersion": "sourceVersion", "Source": "source", "Artifacts": "artifacts",
        "Environment": "environment", "LogsConfig": "logsConfig"}
_SOURCE = {"Type": "type", "Location": "location", "BuildSpec": "buildspec", "GitCloneDepth": "gitCloneDepth"}
_ARTIFACTS = {"Type": "type"}
_ENVIRONMENT = {"Type": "type", "Image": "image", "ComputeType": "computeType", "PrivilegedMode": "privilegedMode",
                "EnvironmentVariables": "environmentVariables"}
_VARIABLE = {"Name": "name", "Value": "value", "Type": "type"}
_LOGS = {"CloudWatchLogs": "cloudWatchLogs"}
_CLOUDWATCH = {"Status": "status", "GroupName": "groupName", "StreamName": "streamName"}


def _map(value: dict[str, Any], names: dict[str, str]) -> dict[str, Any]:
    return {names[k]: v for k, v in value.items() if k in names and v is not None}


def _unmap(value: dict[str, Any] | None, names: dict[str, str]) -> dict[str, Any]:
    back = {api: cfn for cfn, api in names.items()}
    return {back[k]: v for k, v in (value or {}).items() if k in back and v is not None}


def _to_api(key: str, value: Any) -> Any:
    if key == "Source":
        return _map(value, _SOURCE)
    if key == "Artifacts":
        return _map(value, _ARTIFACTS)
    if key == "Environment":
        env = _map(value, _ENVIRONMENT)
        if "environmentVariables" in env:
            env["environmentVariables"] = [_map(v, _VARIABLE) for v in env["environmentVariables"]]
        return env
    if key == "LogsConfig":
        logs = _map(value, _LOGS)
        if "cloudWatchLogs" in logs:
            logs["cloudWatchLogs"] = _map(logs["cloudWatchLogs"], _CLOUDWATCH)
        return logs
    return value


def _from_api(project: dict[str, Any]) -> Props:
    props: Props = {}
    for cfn, api in _TOP.items():
        if project.get(api) in (None, ""):
            continue
        value = project[api]
        if cfn == "Source":
            value = _unmap(value, _SOURCE)
        elif cfn == "Artifacts":
            value = _unmap(value, _ARTIFACTS)
        elif cfn == "Environment":
            variables = value.get("environmentVariables")
            value = _unmap(value, _ENVIRONMENT)
            if variables:
                # PLAINTEXT is the API's default type: read back without it, as programs write it.
                value["EnvironmentVariables"] = [
                    {k: v for k, v in _unmap(var, _VARIABLE).items() if not (k == "Type" and v == "PLAINTEXT")}
                    for var in variables]
            else:
                value.pop("EnvironmentVariables", None)
        elif cfn == "LogsConfig":
            cloudwatch = (value or {}).get("cloudWatchLogs")
            value = {"CloudWatchLogs": _unmap(cloudwatch, _CLOUDWATCH)} if cloudwatch else {}
            if not value:
                continue
        props[cfn] = value
    props["Tags"] = [{"Key": t["key"], "Value": t.get("value", "")}
                     for t in sorted(project.get("tags") or [], key=lambda t: t["key"])]
    props["Arn"] = project["arn"]
    return props


def _api_tags(tags: dict[str, str]) -> list[dict[str, str]]:
    return [{"key": k, "value": v} for k, v in sorted(tags.items())]


class Project(Driver):
    type_name = "aws:AWS::CodeBuild::Project"
    service = "codebuild"

    def create(self, ctx: Ctx, props: Props, tags: dict[str, str] | None, client_token: str | None) -> Identifier:
        params = {_TOP[k]: _to_api(k, v) for k, v in props.items() if k in _TOP and v is not None}
        if tags:
            params["tags"] = _api_tags(tags)
        ctx.client("codebuild").create_project(**params)
        return {"Name": props["Name"]}

    def _project(self, ctx: Ctx, name: str) -> dict[str, Any]:
        projects = ctx.client("codebuild").batch_get_projects(names=[name]).get("projects") or []
        if not projects:
            raise cloud_error("NotFound", "ResourceNotFoundException", f"project {name} does not exist")
        return projects[0]

    def _found(self, project: dict[str, Any]) -> Found:
        created = project.get("created")
        return Found({"Name": project["name"]}, _from_api(project), created.timestamp() if created else None)

    def read(self, ctx: Ctx, identifier: Identifier) -> Found:
        return self._found(self._project(ctx, identifier["Name"]))

    def update(self, ctx: Ctx, identifier: Identifier, patch: Props, current: Found) -> None:
        params: dict[str, Any] = {"name": identifier["Name"]}
        for key, value in patch.items():
            if key not in _TOP:
                continue
            if value is None:
                value = default_of(ctx, key)
                if value is None:
                    if key in ("Description", "SourceVersion"):
                        params[_TOP[key]] = ""  # "" clears
                    elif key == "LogsConfig":
                        params["logsConfig"] = {"cloudWatchLogs": {"status": "ENABLED"}}  # the API's default
                    continue
            params[_TOP[key]] = _to_api(key, value)
        ctx.client("codebuild").update_project(**params)

    def delete(self, ctx: Ctx, identifier: Identifier) -> None:
        ctx.client("codebuild").delete_project(name=identifier["Name"])

    def _set_tags(self, ctx: Ctx, name: str, change: Any) -> None:
        current = {t["key"]: t.get("value", "") for t in self._project(ctx, name).get("tags") or []}
        ctx.client("codebuild").update_project(name=name, tags=_api_tags(change(current)))

    def tag(self, ctx: Ctx, identifier: Identifier, tags: dict[str, str]) -> None:
        self._set_tags(ctx, identifier["Name"], lambda current: {**current, **tags})

    def untag(self, ctx: Ctx, identifier: Identifier, keys: list[str]) -> None:
        self._set_tags(ctx, identifier["Name"], lambda current: {k: v for k, v in current.items() if k not in keys})

    def list_all(self, ctx: Ctx) -> Iterator[Found]:
        codebuild = ctx.client("codebuild")
        names = list(paginate(codebuild, "list_projects", "projects"))
        for start in range(0, len(names), 100):  # BatchGetProjects takes at most 100 names
            for project in codebuild.batch_get_projects(names=names[start:start + 100]).get("projects") or []:
                yield self._found(project)
