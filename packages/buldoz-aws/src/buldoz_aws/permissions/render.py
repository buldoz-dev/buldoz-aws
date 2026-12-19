"""``aws-iam-policy`` documents (engine 18 § Rendering; docs/plan/m7-aws-permissions.md):
pure, from aggregated neutral requirements of one AWS backend instance.

Per phase (``resolve`` … ``apply``; the engine's store phases too):

1. Each requirement → one action on one resource (``*`` for ``any``) under a
   ``Condition`` block: ``request_tag`` → ``StringEquals aws:RequestTag/<k>``,
   ``resource_tag`` → ``StringEquals aws:ResourceTag/<k>`` (``absent``:
   ``Null … "true"``), ``request_tag_keys`` → ``ForAllValues:StringEquals
   aws:TagKeys`` (``disjoint``: ``ForAllValues:StringNotEquals``), ``native``
   verbatim. Two conditions on one operator and key that cannot be one
   (``StringEquals`` values are intersected) → ``not_rendered``, never dropped.
   Without ``scope_tags`` the tag conditions are left out.
2. Statements group the requirements of one condition block and resource,
   then those of one condition block and action set; ``Action`` and
   ``Resource`` sorted; ``Sid`` = ``<Phase><Service><n>`` in statement order.
3. Documents bin-pack the statements in order, each at most
   ``max_document_size`` characters without whitespace (default 6,144, a
   managed policy's limit); a statement too large alone is split by
   resources, then by actions; one action on one resource still too large is
   ``not_rendered``. More than one document → warning ``split``; more than 10
   for a phase (the default managed policies per role) → it says so.
4. The marker guard (``guard_markers`` with ``scope_tags``), ◆ settled in
   M7.4, in the phase's first document: ``Deny`` statements on the tagging
   actions of the set that take ``aws:TagKeys``, so no statement of the set
   can rewrite or remove the managed-by and stack markers (never the address
   one) beyond what its requirements write:

   - ``<Phase>GuardMarkers<Key>`` per marker key, on the tagging actions that
     take ``aws:RequestTag``: ``ForAnyValue:StringEquals aws:TagKeys [key]``
     and ``StringNotEquals aws:RequestTag/<key> [values the set's
     request_tag conditions write]`` (no such value: the key alone, any write
     denied);
   - ``<Phase>GuardMarkersRemoval``, on every guarded action:
     ``ForAnyValue:StringEquals aws:TagKeys [managed-by, stack]`` and ``Null
     aws:RequestTag/<key> "true"`` for both (a removal: an untag carries no
     value), whichever way IAM evaluates a negated operator on an absent key;
   - ``<Phase>GuardMarkersRelease``: the same removal deny for the actions a
     ``release`` requirement uses (``request_tag_keys`` ⊆ the marker keys),
     except on the stack's own objects (``StringNotEquals
     aws:ResourceTag/<stack key>`` the released stacks).

   Tagging actions that take no ``aws:TagKeys`` (S3 ``PutBucketTagging``,
   CodeBuild's ``UpdateProject``) cannot be guarded: warning ``unguarded``.
5. ``compact``: an action wildcard only where every action of the snapshot it
   matches is in the statement (exact, never a widening); warning
   ``compacted``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .runtime import MARKER_KEYS, data

FORMAT = "aws-iam-policy"
MEDIA_TYPE = "application/vnd.aws.iam-policy+json"
MAX_SIZE = 6144  # characters of a managed policy, whitespace excluded
MAX_POLICIES = 10  # managed policies per role (default quota)
VERSION = "2012-10-17"
PHASE_ORDER = ("resolve", "observe", "secrets", "apply", "state_read", "state_write", "")
TAG_KINDS = frozenset({"request_tag", "resource_tag", "request_tag_keys"})
GUARD_KEYS = MARKER_KEYS[:2]  # managed-by, stack: the address marker is no ownership boundary
_SET_OPS = frozenset({"StringEquals", "StringEqualsIgnoreCase", "ArnEquals"})


class Unexpressible(ValueError):
    pass


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def condition_block(conditions: Iterable[Mapping[str, Any]], *, scope_tags: bool = True) -> dict[str, dict[str, list]]:
    """The ``Condition`` of a statement (ANDed conditions)."""
    block: dict[str, dict[str, list[str]]] = {}
    for cond in conditions:
        kind = cond.get("kind")
        if kind in TAG_KINDS and not scope_tags:
            continue
        if kind == "request_tag":
            op, key, values = "StringEquals", f"aws:RequestTag/{cond['key']}", cond.get("values") or []
        elif kind == "resource_tag":
            if cond.get("op") == "absent":
                op, key, values = "Null", f"aws:ResourceTag/{cond['key']}", ["true"]
            else:
                op, key, values = "StringEquals", f"aws:ResourceTag/{cond['key']}", cond.get("values") or []
        elif kind == "request_tag_keys":
            op = "ForAllValues:StringNotEquals" if cond.get("op") == "disjoint" else "ForAllValues:StringEquals"
            key, values = "aws:TagKeys", cond.get("keys") or []
        elif kind == "native":
            op, key, values = cond.get("operator") or "StringEquals", str(cond.get("key")), cond.get("values") or []
        else:
            raise Unexpressible(f"condition kind {kind!r}")
        values = sorted({str(v) for v in values})
        have = block.setdefault(op, {}).get(key)
        if have is not None and have != values:
            if op not in _SET_OPS or not set(have) & set(values):
                raise Unexpressible(f"two {op} conditions on {key} ({have} and {values}) cannot be one")
            values = sorted(set(have) & set(values))
        block[op][key] = values
    return {op: dict(sorted(keys.items())) for op, keys in sorted(block.items())}


def _resource(req: Mapping[str, Any]) -> str:
    sel = req.get("resource") or {"any": True}
    if sel.get("any"):
        return "*"
    return str(sel.get("exact", sel.get("pattern")))


def _service(actions: Iterable[str]) -> str:
    prefixes = {a.split(":", 1)[0] for a in actions}
    if len(prefixes) != 1:
        return "Multi"
    return "".join(p.capitalize() for p in re.split(r"[^A-Za-z0-9]+", prefixes.pop()) if p)


def _statement(actions: Sequence[str], resources: Sequence[str], condition: Mapping[str, Any],
               effect: str = "Allow") -> dict[str, Any]:
    out: dict[str, Any] = {"Sid": "", "Effect": effect,
                           "Action": actions[0] if len(actions) == 1 else list(actions),
                           "Resource": resources[0] if len(resources) == 1 else list(resources)}
    if condition:
        out["Condition"] = condition
    return out


def _compacted(actions: list[str], universe: Mapping[str, list[str]]) -> tuple[list[str], list[str]]:
    """Exact compaction: ``svc:Prefix*`` where every snapshot action of the
    service matching it is in ``actions`` (and at least two are). Returns
    (actions, wildcards made)."""
    wanted = set(actions)
    out, made = set(actions), []
    by_service: dict[str, list[str]] = {}
    for action in actions:
        by_service.setdefault(action.split(":", 1)[0], []).append(action.split(":", 1)[1])
    for service, names in sorted(by_service.items()):
        catalog = universe.get(service)
        if not catalog:
            continue
        for name in sorted(names):
            # the shortest camel-case prefix of `name` whose matches are all wanted
            pieces = re.findall(r"[A-Z][a-z0-9]*|[a-z0-9]+", name)
            for i in range(1, len(pieces)):
                prefix = "".join(pieces[:i])
                matches = [n for n in catalog if n.startswith(prefix)]
                if len(matches) >= 2 and all(f"{service}:{n}" in wanted for n in matches):
                    wildcard = f"{service}:{prefix}*"
                    if wildcard not in made:
                        made.append(wildcard)
                    out -= {f"{service}:{n}" for n in matches}
                    out.add(wildcard)
                    break
    return sorted(out), made


def _universe() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for action in data()["labels"]:
        service, _, name = action.partition(":")
        out.setdefault(service, []).append(name)
    return out


def _guard(phase: str, reqs: Sequence[tuple[int, Mapping[str, Any]]], facts: Mapping[str, Any]
           ) -> tuple[list[dict[str, Any]], list[str]]:
    """The marker guard's ``Deny`` statements for one phase, and the tagging
    actions it cannot guard (see the module docstring, 4)."""
    tagging = sorted({r["action"] for _, r in reqs if "tagging" in (r.get("labels") or [])})
    guarded = [a for a in tagging if (facts.get(a) or {}).get("tag_keys")]
    unguarded = [a for a in tagging if a not in guarded]
    if not guarded:
        return [], unguarded
    writes = [a for a in guarded if (facts.get(a) or {}).get("request_tag")]
    allowed: dict[str, set[str]] = {k: set() for k in GUARD_KEYS}
    released_by: set[str] = set()
    released_stacks: set[str] = set()
    for _, r in reqs:
        conds = r.get("conditions") or []
        for c in conds:
            if c.get("kind") == "request_tag" and c.get("key") in allowed:
                allowed[c["key"]] |= {str(v) for v in c.get("values") or []}
        if any(c.get("kind") == "request_tag_keys" and c.get("op", "subset") == "subset" for c in conds) and \
                r["action"] in guarded:
            released_by.add(r["action"])
            released_stacks |= {str(v) for c in conds if c.get("kind") == "resource_tag"
                                and c.get("key") == GUARD_KEYS[1] for v in c.get("values") or []}
    title = phase.title().replace("_", "")
    out = []
    for key in GUARD_KEYS:
        if not writes:
            break
        cond: dict[str, Any] = {"ForAnyValue:StringEquals": {"aws:TagKeys": [key]}}
        if allowed[key]:
            cond["StringNotEquals"] = {f"aws:RequestTag/{key}": sorted(allowed[key])}
        stmt = _statement(writes, ["*"], cond, "Deny")
        stmt["Sid"] = f"{title}GuardMarkers{''.join(p.capitalize() for p in re.split(r'[^A-Za-z0-9]+', key) if p)}"
        out.append(stmt)
    removal = {"ForAnyValue:StringEquals": {"aws:TagKeys": list(GUARD_KEYS)},
               "Null": {f"aws:RequestTag/{k}": "true" for k in GUARD_KEYS}}
    plain = [a for a in guarded if a not in released_by]
    if plain:
        stmt = _statement(plain, ["*"], removal, "Deny")
        stmt["Sid"] = f"{title}GuardMarkersRemoval"
        out.append(stmt)
    if released_by:
        cond = {**removal, "StringNotEquals": {f"aws:ResourceTag/{GUARD_KEYS[1]}": sorted(released_stacks) or ["*"]}}
        stmt = _statement(sorted(released_by), ["*"], cond, "Deny")
        stmt["Sid"] = f"{title}GuardMarkersRelease"
        out.append(stmt)
    return out, unguarded


def render(requirements: Sequence[Mapping[str, Any]], *, name_prefix: str = "", scope_tags: bool = True,
           guard_markers: bool = True, compact: bool = False, max_size: int = 0) -> dict[str, Any]:
    """``{documents: [{name, media_type, content, requirement_indexes}],
    not_rendered: [{requirement_index, reason}], warnings: [{code, message,
    requirement_indexes}]}``."""
    max_size = max_size or MAX_SIZE
    facts = data()["actions"]
    universe = _universe() if compact else {}
    prefix = name_prefix or "buldoz"
    envelope = _size({"Version": VERSION, "Statement": []})
    by_phase: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    for index, req in enumerate(requirements):
        by_phase.setdefault(str(req.get("phase") or ""), []).append((index, req))
    documents: list[dict[str, Any]] = []
    not_rendered: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    order = {p: i for i, p in enumerate(PHASE_ORDER)}
    for phase in sorted(by_phase, key=lambda p: (order.get(p, len(order)), p)):
        reqs = by_phase[phase]
        # 1. one (action, resource) under one condition block
        groups: dict[tuple[str, str], dict[str, set]] = {}
        widened = []
        for index, req in reqs:
            try:
                block = condition_block(req.get("conditions") or [], scope_tags=scope_tags)
            except Unexpressible as exc:
                not_rendered.append({"requirement_index": index, "reason": str(exc)})
                continue
            resource = _resource(req)
            sel = req.get("resource") or {}
            if ("exact" in sel and re.search(r"[*?]", resource)) or ("pattern" in sel and "?" in resource):
                widened.append(index)  # IAM reads `*` and `?` in a resource as wildcards
            key = (json.dumps(block, sort_keys=True), resource)
            group = groups.setdefault(key, {"actions": set(), "indexes": set()})
            group["actions"].add(req["action"])
            group["indexes"].add(index)
        if widened:
            warnings.append({"code": "widened", "message": f"phase {phase or '-'}: {len(widened)} resource name(s) "
                             "hold `*` or `?`, which IAM reads as wildcards", "requirement_indexes": widened})
        # 2. one condition block and action set → its resources
        merged: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}
        for (block_json, resource), group in groups.items():
            key = (block_json, tuple(sorted(group["actions"])))
            item = merged.setdefault(key, {"resources": set(), "indexes": set()})
            item["resources"].add(resource)
            item["indexes"] |= group["indexes"]
        statements: list[tuple[dict[str, Any], set[int]]] = []
        compacted: list[str] = []
        for (block_json, actions), item in sorted(merged.items(), key=lambda kv: (_service(kv[0][1]), kv[0][1],
                                                                                    kv[0][0], sorted(kv[1]["resources"]))):
            action_list = list(actions)
            if compact:
                action_list, made = _compacted(action_list, universe)
                compacted += made
            resources = sorted(item["resources"])
            if "*" in resources:
                resources = ["*"]
            statements.append((_statement(action_list, resources, json.loads(block_json)), set(item["indexes"])))
        if compacted:
            warnings.append({"code": "compacted", "message": f"phase {phase or '-'}: "
                             f"{', '.join(sorted(set(compacted)))} (each matches only required actions)",
                             "requirement_indexes": []})
        # 3. Sids, guard, split, bin-pack
        title = phase.title().replace("_", "") or "All"
        counters: dict[str, int] = {}
        for stmt, _ in statements:
            service = _service(stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]])
            counters[service] = counters.get(service, 0) + 1
            stmt["Sid"] = f"{title}{service}{counters[service]}"
        guard: list[dict[str, Any]] = []
        if guard_markers and scope_tags:
            guard, unguarded = _guard(phase, [(i, r) for i, r in reqs], facts)
            if unguarded:
                warnings.append({"code": "unguarded", "message": f"phase {phase or '-'}: {', '.join(unguarded)} "
                                 "take no aws:TagKeys: the marker guard cannot cover them",
                                 "requirement_indexes": [i for i, r in reqs if r["action"] in unguarded]})
        guard_size = sum(_size(s) + 1 for s in guard)
        pieces: list[tuple[dict[str, Any], set[int]]] = []
        for stmt, indexes in statements:
            pieces += _split(stmt, indexes, max_size - envelope, reqs, not_rendered)
        bins: list[list[Any]] = []  # [statements, indexes, characters used]
        for stmt, indexes in pieces:
            size = _size(stmt) + 1
            if not bins:  # the guard opens the phase's first document
                bins.append([[], set(), envelope + guard_size])
            if bins[-1][2] + size > max_size:
                bins.append([[], set(), envelope])
            bins[-1][0].append(stmt)
            bins[-1][1] |= indexes
            bins[-1][2] += size
        if guard and not bins:
            bins.append([[], set(), envelope + guard_size])
        if guard:
            bins[0][0] = guard + bins[0][0]
        for n, (stmts, indexes, _) in enumerate(bins, 1):
            content = json.dumps({"Version": VERSION, "Statement": stmts}, indent=2, ensure_ascii=False) + "\n"
            name = f"{prefix}-{phase}-{n}" if phase else f"{prefix}-{n}"
            documents.append({"name": name, "media_type": MEDIA_TYPE, "content": content,
                              "requirement_indexes": sorted(indexes)})
        if len(bins) > 1:
            more = f", over the {MAX_POLICIES} managed policies a role takes by default" if len(bins) > MAX_POLICIES \
                else ""
            warnings.append({"code": "split", "message": f"phase {phase or '-'}: {len(bins)} documents of at most "
                             f"{max_size} characters{more}",
                             "requirement_indexes": sorted({i for b in bins for i in b[1]})})
    return {"documents": documents, "not_rendered": not_rendered, "warnings": warnings}


def _split(stmt: dict[str, Any], indexes: set[int], budget: int, reqs: Sequence[tuple[int, Mapping[str, Any]]],
           not_rendered: list[dict[str, Any]]) -> list[tuple[dict[str, Any], set[int]]]:
    """A statement within ``budget`` characters: whole, else by resources, then
    by actions; each piece keeps the indexes of the requirements it covers."""
    if _size(stmt) + 1 <= budget:
        return [(stmt, indexes)]
    actions = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
    resources = stmt["Resource"] if isinstance(stmt["Resource"], list) else [stmt["Resource"]]
    by_index = dict(reqs)

    def covered(acts: Sequence[str], ress: Sequence[str]) -> set[int]:
        return {i for i in indexes if _resource(by_index[i]) in ress and _matches(by_index[i]["action"], acts)}

    def piece(acts: Sequence[str], ress: Sequence[str], n: int) -> dict[str, Any]:
        part = _statement(acts, ress, stmt.get("Condition") or {})
        part["Sid"] = f"{stmt['Sid']}x{n}"
        return part

    out: list[tuple[dict[str, Any], set[int]]] = []
    if len(resources) > 1:
        half = len(resources) // 2
        for n, ress in enumerate((resources[:half], resources[half:]), 1):
            part = piece(actions, ress, n)
            out += _split(part, covered(actions, ress), budget, reqs, not_rendered)
        return out
    if len(actions) > 1:
        half = len(actions) // 2
        for n, acts in enumerate((actions[:half], actions[half:]), 1):
            part = piece(acts, resources, n)
            out += _split(part, covered(acts, resources), budget, reqs, not_rendered)
        return out
    for index in sorted(indexes):
        not_rendered.append({"requirement_index": index, "reason": (
            f"its statement alone holds {_size(stmt)} characters, over max_document_size {budget}")})
    return []


def _matches(action: str, actions: Sequence[str]) -> bool:
    for pattern in actions:
        if pattern == action or (pattern.endswith("*") and action.startswith(pattern[:-1])):
            return True
    return False
