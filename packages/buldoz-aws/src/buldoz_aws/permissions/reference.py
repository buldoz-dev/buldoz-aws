"""The AWS Service Authorization Reference snapshot (engine 18 § AWS
realization, Sources): one JSON document per IAM service prefix, as
``https://servicereference.us-east-1.amazonaws.com/`` serves it, vendored
verbatim (gzip) in ``registry/upstream/service-reference/`` with a
``SOURCES.json`` (URL, ``modified``, SHA-256 of the uncompressed bytes).
``scripts/sync_service_reference.py`` refreshes and checks it.

Build-time only (``derive.py``): the provider never reads the snapshot at
run time, it reads the derived ``permissions.json``.
"""

from __future__ import annotations

import functools
import gzip
import hashlib
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from ..registry import REPO

SNAPSHOT = REPO / "registry" / "upstream" / "service-reference"
SOURCES = SNAPSHOT / "SOURCES.json"
INDEX_URL = "https://servicereference.us-east-1.amazonaws.com/"

# Annotations.Properties → neutral labels (18 § Model `labels`)
_LABEL_OF = (("IsList", "list"), ("IsTaggingOnly", "tagging"), ("IsPermissionManagement", "permission_management"),
             ("IsWrite", "write"))


class ReferenceError(LookupError):  # noqa: A001 - a lookup in the reference, not the builtin
    pass


def _file(directory: Path, prefix: str) -> Path:
    return directory / f"{prefix}.json.gz"


def read_document(directory: Path, prefix: str) -> bytes:
    """The verbatim bytes of one service's document."""
    return gzip.decompress(_file(directory, prefix).read_bytes())


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Reference:
    """Lookups over the snapshot: operations by (boto3 client, operation name),
    actions and resource types by (service prefix, name)."""

    def __init__(self, docs: Mapping[str, Mapping[str, Any]]):
        self.docs = dict(docs)
        self._ops: dict[tuple[str, str], Mapping[str, Any]] = {}
        self._actions: dict[tuple[str, str], Mapping[str, Any]] = {}
        self._resources: dict[tuple[str, str], Mapping[str, Any]] = {}
        for prefix, doc in self.docs.items():
            for op in doc.get("Operations") or []:
                for sdk in op.get("SDK") or []:
                    if sdk.get("Package") == "Boto3":
                        self._ops[(sdk["Name"], op["Name"])] = op
            for action in doc.get("Actions") or []:
                self._actions[(prefix, action["Name"])] = action
            for resource in doc.get("Resources") or []:
                self._resources[(prefix, resource["Name"])] = resource

    @classmethod
    def load(cls, directory: Path = SNAPSHOT) -> Reference:
        sources = json.loads((directory / "SOURCES.json").read_text("utf-8"))
        return cls({prefix: json.loads(read_document(directory, prefix)) for prefix in sorted(sources["files"])})

    # -- lookups ---------------------------------------------------------------------

    def operation(self, client: str, op: str) -> Mapping[str, Any]:
        """The ``Operations[]`` entry of ``op`` called through the boto3 client
        ``client`` (the SDK name, not the file: Cloud Control's operations live in
        ``cloudformation.json``)."""
        found = self._ops.get((client, op))
        if found is None:
            raise ReferenceError(f"{client} {op}: no operation of the service reference snapshot has a Boto3 SDK "
                                 "entry for it (scripts/sync_service_reference.py)")
        return found

    def authorized(self, client: str, op: str) -> list[dict[str, Any]]:
        """``[{action: "svc:Name", context?: {...}}]`` the operation authorizes."""
        out = []
        for item in self.operation(client, op).get("AuthorizedActions") or []:
            entry: dict[str, Any] = {"action": f"{item['Service']}:{item['Name']}"}
            if item.get("Context"):
                entry["context"] = {k: list(v) for k, v in sorted(item["Context"].items())}
            out.append(entry)
        return out

    def has_action(self, action: str) -> bool:
        prefix, _, name = action.partition(":")
        return (prefix, name) in self._actions

    def action(self, action: str) -> Mapping[str, Any]:
        prefix, _, name = action.partition(":")
        found = self._actions.get((prefix, name))
        if found is None:
            raise ReferenceError(f"{action}: not in the service reference snapshot"
                                 + ("" if prefix in self.docs else f" (service {prefix} not vendored)"))
        return found

    def resource(self, prefix: str, name: str) -> Mapping[str, Any]:
        found = self._resources.get((prefix, name))
        if found is None:
            raise ReferenceError(f"{prefix}:{name}: no such resource type in the snapshot")
        return found

    def actions_of(self, prefix: str) -> Iterable[str]:
        return (f"{p}:{a}" for (p, a) in self._actions if p == prefix)

    # -- derived facts ---------------------------------------------------------------

    def labels(self, action: str) -> list[str]:
        props = ((self.action(action).get("Annotations") or {}).get("Properties")) or {}
        labels = [label for key, label in _LABEL_OF if props.get(key)]
        if action == "iam:PassRole":  # 18 § Resources: PassRole hands a role's rights to a service
            labels.append("permission_management")
        return sorted(set(labels)) or ["read"]

    def facts(self, action: str) -> dict[str, Any]:
        """What the provider needs of one action at run time: labels, whether the
        request can carry ``aws:RequestTag`` / ``aws:TagKeys``, and per resource
        type its ARN formats and whether ``aws:ResourceTag`` is evaluated on it
        (the action's own resource entry's condition keys first: EC2 puts them
        there, and a create's new resource has no resource tags yet)."""
        prefix = action.partition(":")[0]
        spec = self.action(action)
        action_keys = set(spec.get("ActionConditionKeys") or [])
        request_tag = "aws:RequestTag/${TagKey}" in action_keys
        tag_keys = "aws:TagKeys" in action_keys
        resources: dict[str, Any] = {}
        for entry in spec.get("Resources") or []:
            rtype = self.resource(prefix, entry["Name"])
            keys = set(entry["ConditionKeys"]) if "ConditionKeys" in entry else set(rtype.get("ConditionKeys") or [])
            request_tag = request_tag or "aws:RequestTag/${TagKey}" in (entry.get("ConditionKeys") or [])
            tag_keys = tag_keys or "aws:TagKeys" in (entry.get("ConditionKeys") or [])
            resources[f"{prefix}:{entry['Name']}"] = {"arn": list(rtype.get("ARNFormats") or []),
                                                     "resource_tag": "aws:ResourceTag/${TagKey}" in keys}
        return {"labels": self.labels(action), "request_tag": request_tag, "tag_keys": tag_keys,
                "resources": resources}


@functools.cache
def load() -> Reference:
    return Reference.load()
