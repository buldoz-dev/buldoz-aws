"""``CheckPermissions`` through ``iam:SimulatePrincipalPolicy`` (engine 18 §
Checking; docs/plan/m7-aws-permissions.md).

- The principal: a role, user or group ARN as it is; an assumed-role session
  (``arn:…:sts::A:assumed-role/R/S``) is mapped to its role with
  ``iam:GetRole`` (the session ARN lacks the role's path) and returned as the
  evaluated principal; anything else (the account root) cannot be simulated:
  every requirement ``unknown``.
- One call per (resource, context): the requirements sharing them are one
  ``ActionNames`` list (chunks of ``MAX_ACTIONS``), pages followed.
- Context entries from the conditions: ``aws:RequestTag/<k>`` (and
  ``aws:TagKeys``, the keys the request sets), ``aws:ResourceTag/<k>``,
  ``aws:TagKeys`` of a ``request_tag_keys`` subset, ``native`` keys verbatim.
- A pattern resource is checked on a synthetic name: each ``*`` becomes
  ``buldozcheck`` (the simulator matches resource strings literally: a
  statement on ``orders-*`` matches ``orders-buldozcheck``); ``any`` is
  ``*``.
- Decisions: ``allowed``; ``explicitDeny`` → denied by ``organization`` /
  ``boundary`` when their detail says so, else ``explicit_deny``;
  ``implicitDeny`` → ``boundary`` / ``organization`` / ``not_granted``; a
  decision other than allowed with ``MissingContextValues`` → ``unknown``.
  What the simulator does not evaluate (session policies, resource control
  policies, resource-based policies for roles) can make it wrong both ways:
  the engine never enforces by default.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

SYNTHETIC = "buldozcheck"
MAX_ACTIONS = 100  # ActionNames per call (the simulator pages results, 1,000 at most per page)
_SESSION = re.compile(r"^arn:(?P<p>[^:]+):sts::(?P<a>\d+):assumed-role/(?P<r>[^/]+)/.+$")
_SIMULABLE = re.compile(r"^arn:[^:]+:iam::\d+:(role|user|group)/.+$")


def session_role(principal: str) -> tuple[str, str, str] | None:
    """(partition, account, role name) of an assumed-role session ARN."""
    match = _SESSION.match(principal)
    return (match["p"], match["a"], match["r"]) if match else None


def simulable(principal: str) -> bool:
    return bool(_SIMULABLE.match(principal))


def resource_of(req: Mapping[str, Any]) -> str:
    sel = req.get("resource") or {"any": True}
    if sel.get("any"):
        return "*"
    if "pattern" in sel:
        return str(sel["pattern"]).replace("*", SYNTHETIC)
    return str(sel["exact"])


def context_of(req: Mapping[str, Any]) -> list[dict[str, Any]]:
    """``ContextEntries`` for one requirement's conditions (sorted, stable)."""
    entries: dict[str, list[str]] = {}
    request_keys: set[str] = set()
    for cond in req.get("conditions") or []:
        kind = cond.get("kind")
        values = [str(v) for v in cond.get("values") or []]
        if kind == "request_tag" and values:
            entries[f"aws:RequestTag/{cond['key']}"] = values[:1]
            request_keys.add(str(cond["key"]))
        elif kind == "resource_tag" and cond.get("op", "equals") == "equals" and values:
            entries[f"aws:ResourceTag/{cond['key']}"] = values[:1]
        elif kind == "request_tag_keys" and cond.get("op", "subset") == "subset":
            request_keys |= {str(k) for k in cond.get("keys") or []}
        elif kind == "native" and values:
            # a pattern value (StringLike) is checked on its synthetic instance
            entries[str(cond["key"])] = [v.replace("*", SYNTHETIC) for v in values[:1]]
    if request_keys:
        entries["aws:TagKeys"] = sorted(request_keys)
    return [{"ContextKeyName": k, "ContextKeyValues": v,
             "ContextKeyType": "stringList" if k == "aws:TagKeys" else "string"}
            for k, v in sorted(entries.items())]


def batches(requirements: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The simulator calls: ``[{resource, context, actions}]`` with, per action,
    the indexes of the requirements it answers (``indexes``)."""
    grouped: dict[tuple[str, str], dict[str, list[int]]] = {}
    contexts: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for index, req in enumerate(requirements):
        context = context_of(req)
        key = (resource_of(req), json.dumps(context, sort_keys=True))
        contexts[key] = context
        grouped.setdefault(key, {}).setdefault(str(req["action"]), []).append(index)
    out = []
    for key in sorted(grouped):
        actions = sorted(grouped[key])
        for start in range(0, len(actions), MAX_ACTIONS):
            chunk = actions[start:start + MAX_ACTIONS]
            out.append({"resource": key[0], "context": contexts[key], "actions": chunk,
                        "indexes": {a: grouped[key][a] for a in chunk}})
    return out


def decision(result: Mapping[str, Any]) -> dict[str, Any]:
    """One ``EvaluationResults`` item → ``{decision, denied_by?, reason, matched?, missing_context}``."""
    specific = (result.get("ResourceSpecificResults") or [{}])[0]
    raw = specific.get("EvalResourceDecision") or result.get("EvalDecision") or ""
    missing = sorted(set(result.get("MissingContextValues") or []) | set(specific.get("MissingContextValues") or []))
    matched = (specific.get("MatchedStatements") or result.get("MatchedStatements") or [{}])[0].get("SourcePolicyId")
    org = (result.get("OrganizationsDecisionDetail") or {}).get("AllowedByOrganizations")
    boundary = (specific.get("PermissionsBoundaryDecisionDetail")
                or result.get("PermissionsBoundaryDecisionDetail") or {}).get("AllowedByPermissionsBoundary")
    out: dict[str, Any] = {"missing_context": missing}
    if matched:
        out["matched"] = str(matched)
    if raw == "allowed":
        return {**out, "decision": "allowed", "reason": f"allowed by {matched}" if matched else "allowed"}
    if missing:
        return {**out, "decision": "unknown", "reason": f"{raw}; the simulator lacked {', '.join(missing)}"}
    if org is False:
        by = "organization"
    elif boundary is False:
        by = "boundary"
    elif raw == "explicitDeny":
        by = "explicit_deny"
    elif raw == "implicitDeny":
        by = "not_granted"
    else:
        return {**out, "decision": "unknown", "reason": f"simulator decision {raw!r}"}
    reasons = {"organization": "denied by an organization policy (SCP)",
               "boundary": "not allowed by the permissions boundary",
               "explicit_deny": f"explicitly denied by {matched}" if matched else "explicitly denied",
               "not_granted": "not granted by any statement (implicit deny)"}
    return {**out, "decision": "denied", "denied_by": by, "reason": reasons[by]}


def results(requirements: Sequence[Mapping[str, Any]], planned: Sequence[Mapping[str, Any]],
            answers: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One result per requirement (``index``), from the simulator's answer to each
    planned batch (``{"results": [...]}`` or ``{"error": message}``)."""
    out: dict[int, dict[str, Any]] = {}
    for batch, answer in zip(planned, answers, strict=True):
        if "error" in answer:
            for indexes in batch["indexes"].values():
                for i in indexes:
                    out[i] = {"decision": "unknown", "reason": f"the simulator failed: {answer['error']}",
                              "missing_context": []}
            continue
        by_action = {str(r.get("EvalActionName", "")).lower(): r for r in answer.get("results") or []}
        for action, indexes in batch["indexes"].items():
            found = by_action.get(action.lower())
            result = decision(found) if found else {"decision": "unknown", "missing_context": [],
                                                    "reason": "the simulator did not answer for it"}
            for i in indexes:
                out[i] = result
    return [{"index": i, **out.get(i, {"decision": "unknown", "reason": "not checked", "missing_context": []})}
            for i in range(len(requirements))]
