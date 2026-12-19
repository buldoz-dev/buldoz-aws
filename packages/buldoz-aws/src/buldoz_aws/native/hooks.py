"""Named Python hooks a mapping may call (``{hook: <name>, args: {…}}``), for
the few steps a declarative call cannot express. Each takes the driver, the
call context, the evaluation environment and the hook's ``args``; a hook that
grows past a few lines is a sign the type belongs in hand-written Python
(docs/plan/m2-native-mapping.md § Escape hatches).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..types.base import Ctx, paginate

_MAX_POLICY_VERSIONS = 5  # IAM quota of versions per managed policy


def iam_policy_version_room(driver: Any, ctx: Ctx, env: dict[str, Any], args: dict[str, Any]) -> None:
    """Before ``CreatePolicyVersion``: at the five-version quota, delete the oldest
    non-default version (JMESPath cannot order datetimes)."""
    iam = ctx.client("iam")
    arn = env["id"]["PolicyArn"]
    versions = list(paginate(iam, "list_policy_versions", "Versions", PolicyArn=arn))
    if len(versions) >= _MAX_POLICY_VERSIONS:
        oldest = min((v for v in versions if not v["IsDefaultVersion"]), key=lambda v: v["CreateDate"])
        iam.delete_policy_version(PolicyArn=arn, VersionId=oldest["VersionId"])


HOOKS: dict[str, Callable[[Any, Ctx, dict[str, Any], dict[str, Any]], Any]] = {
    "iam_policy_version_room": iam_policy_version_room,
}

# The API calls each hook may make, ``(botocore service, operation)``: what the
# permission derivation (permissions/derive.py) turns into IAM actions, since it
# cannot read Python. A test runs each hook against Floci with a call recorder
# and fails on a call not declared here (conformance/aws/test_permissions.py).
CALLS: dict[str, list[tuple[str, str]]] = {
    "iam_policy_version_room": [("iam", "ListPolicyVersions"), ("iam", "DeletePolicyVersion")],
}
