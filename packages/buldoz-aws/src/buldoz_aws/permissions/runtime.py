"""Run-time ``Permissions`` answers (engine 18 § Backend contract,
``permissions``; docs/plan/m7-aws-permissions.md): pure, no cloud call, no
credentials. Everything heavy was decided at build time (derive.py →
``derived.json``); per query this module only picks the parts of the type's
mapping the SDK call runs (the SDK's ``calls_for`` names the calls of the
operation API ``AwsCloud`` serves), evaluates the overlay's expressions on the
query's values and fills the ARN formats.

- **Native tier** (a mapping): each API call of the part → its action entries
  (the operation's own action, the classified dependent ones, the extras).
- **Cloud Control tier** (every other type, or a native one the backend's
  ``api`` sends there): ``cloudformation:<Op>Resource`` plus the handler's
  permissions (the registry's ``api_calls``, or the CloudFormation schema's
  for a native type), run with the caller's rights since the provider never
  passes a ``RoleArn``: resource ``any``, ``certainty: possible`` (engine 18 §
  Cloud Control types).
- **Untyped operations**: ``get_secret`` / ``put_secret`` / ``secret_meta``
  (SSM parameters, Secrets Manager secrets), ``owned_types`` (the Tagging
  API), ``check_permissions`` (the simulator).

Values the query does not know (a ref, an autoname in stack mode, a value
the plan computes) become ``*`` in an ARN: a pattern; a ``when`` it cannot
decide makes the requirement ``conditional``.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from buldoz_provider.permissions import Call, Query, known, marker_conditions
from buldoz_provider.registry import TypeSpec

from ..native.expr import evaluate

DERIVED = Path(__file__).with_name("derived.json")  # derive.py writes it; the build tool is not imported at run time
UNKNOWN = "\x00?\x00"  # stands for a value the query does not know, through expressions
MARKER_PREFIX = "buldoz:"  # the AWS ownership codec's keys (provider SDK CODECS["aws"])
MARKER_KEYS = (f"{MARKER_PREFIX}managed-by", f"{MARKER_PREFIX}stack", f"{MARKER_PREFIX}address")
WRITE_LABELS = frozenset({"write", "tagging", "permission_management"})
READ_ONLY_PHASES = frozenset({"resolve", "observe"})
_PROPS = re.compile(r"\bprops\.([A-Za-z0-9_]+)")
_VAR = re.compile(r"\$\{([^}]+)\}")
# Cloud Control handler actions of services outside the snapshot: labels from the verb
_READ_VERBS = re.compile(r"(?i)^(get|describe|list|search|batchget|batchdescribe|query|select|scan|view|head|lookup|"
                         r"check|does|read|download)")


@functools.cache
def data() -> dict[str, Any]:
    return json.loads(DERIVED.read_text("utf-8"))


@functools.cache
def answers() -> Answers:
    return Answers()


def _masked(value: Any, spec: TypeSpec | None = None, prop: str | None = None) -> Any:
    """Query values with every unknown marker replaced by ``UNKNOWN`` (an
    autoname by ``<prefix><sep>UNKNOWN``, its suffix being what is unknown)."""
    if isinstance(value, dict):
        if "$t" in value:
            ok, concrete = known(value)
            if ok:
                return _masked(concrete)
            if value.get("$t") == "autoname" and spec is not None and prop is not None:
                charset = ((spec.meta(prop).get("autoname") or {}).get("charset")) or "[-]"
                sep = "-" if re.fullmatch(charset, "-") else ""
                return f"{value.get('prefix', '')}{sep}{UNKNOWN}"
            return UNKNOWN
        return {k: _masked(v, spec, k if spec is not None and prop is None else None) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked(v) for v in value]
    return value


def _text(value: Any) -> str | None:
    """An evaluated ARN piece as text; None when nothing is known of it."""
    if value is None or value == UNKNOWN:
        return None
    if isinstance(value, (dict, list)):
        return None
    return str(value).replace(UNKNOWN, "*")


def _unique(reqs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One requirement per (action, resource, conditions, certainty, contingent):
    a call reading an object before and after its write needs each read once
    (the first one's note kept)."""
    seen: set[str] = set()
    out = []
    for req in reqs:
        key = json.dumps([req["action"], req["resource"], req["conditions"], req.get("certainty"),
                          req.get("contingent")], sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(req)
    return out


def _selector(arn: str) -> dict[str, Any]:
    return {"pattern": arn} if "*" in arn else {"exact": arn}


def _label_of(action: str) -> list[str]:
    """Labels of an action outside the snapshot (Cloud Control handlers)."""
    name = action.split(":", 1)[-1]
    if action == "iam:PassRole":
        return ["permission_management", "write"]
    if re.match(r"(?i)^(tag|untag)", name):
        return ["tagging"]
    if re.match(r"(?i)^list", name):
        return ["list"]
    return ["read"] if _READ_VERBS.match(name) else ["write"]


class _Ctx:
    """One query's evaluation context."""

    def __init__(self, spec: TypeSpec | None, query: Query, instance: Mapping[str, Any], call: Call):
        self.spec = spec
        self.query = query
        self.call = call
        self.instance = {"partition": "aws", **instance}
        # one masking per query, not per SDK call of it
        props = getattr(query, "_masked", None)
        if props is None and query.desired is not None:
            props = _masked(query.desired, spec)
            query._masked = props  # type: ignore[attr-defined]
        self.props = props
        self.env = {"props": props, "id": dict(query.identifier or {}), "instance": self.instance}
        self.region = str(self.instance.get("region") or "")
        self.markers = marker_conditions(call, query, MARKER_KEYS, MARKER_KEYS[0])

    def eval(self, expression: Any) -> Any:
        try:
            return evaluate(expression, self.env)
        except Exception:  # noqa: BLE001 - an expression over unknown values (a function on a marker)
            return UNKNOWN

    def decided(self, expression: str) -> bool | None:
        """A ``when``: True / False, or None when the query cannot tell."""
        if self.props is None and "props" in expression:
            return None
        for name in _PROPS.findall(expression):
            if (self.props or {}).get(name) == UNKNOWN:
                return None
        value = self.eval(expression)
        if value == UNKNOWN or (isinstance(value, str) and UNKNOWN in value):
            return None
        return bool(value) and value not in ({}, [])

    def fill(self, fmt: str, variables: Mapping[str, Any] | None, *, type_wide: bool = False) -> str:
        """An ARN format with the instance's partition, region, account and the
        bound variables (unknown, unbound or type-wide: ``*``)."""
        def one(match: re.Match[str]) -> str:
            name = match.group(1)
            if name == "Partition":
                return str(self.instance["partition"])
            if name == "Region":
                return self.region
            if name == "Account":
                return str(self.instance.get("account") or "*")
            if type_wide or not variables or name not in variables:
                return "*"
            return _text(self.eval(variables[name])) or "*"

        return _VAR.sub(one, fmt)


class Answers:
    """The provider's ``Permissions`` answers from ``derived.json``."""

    def __init__(self, derived: Mapping[str, Any] | None = None):
        derived = derived or data()
        self.types: Mapping[str, Any] = derived["types"]
        self.facts: Mapping[str, Any] = derived["actions"]
        self.labels: Mapping[str, str] = derived["labels"]
        self.shell: Mapping[str, list[dict[str, Any]]] = derived["shell"]

    # -- entry point --------------------------------------------------------------------

    def requirements(self, spec: TypeSpec | None, call: Call, query: Query, instance: Mapping[str, Any],
                     tier: str | None) -> list[dict[str, Any]] | None:
        """The neutral requirements of one SDK call (``Extension.call_requirements``);
        None: no data (the query answers ``unsupported``)."""
        ctx = _Ctx(spec, query, instance, call)
        if spec is None:
            return self._untyped(ctx)
        if tier == "native" and spec.name in self.types:
            out = self._native(ctx, self.types[spec.name])
        else:
            out = self._cloudcontrol(ctx)
        if out is not None and query.phase in READ_ONLY_PHASES:
            # 18 § Operations and phases: a read-only phase never holds a write (a Cloud
            # Control read handler listing kms:Decrypt, labelled write: left out, documented)
            out = [r for r in out if not set(r["labels"]) & WRITE_LABELS]
        return _unique(out) if out else out

    # -- native tier ----------------------------------------------------------------------

    def _native(self, ctx: _Ctx, tdata: Mapping[str, Any]) -> list[dict[str, Any]] | None:
        parts = tdata["parts"]
        call = ctx.call
        out: list[dict[str, Any]] = []

        def run(calls: Sequence[Mapping[str, Any]], **flags: Any) -> None:
            for item in calls:
                gated = {"certainty": "conditional", "why": "when the mapping's condition holds"} \
                    if item.get("gated") else {}
                out.extend(self._call(ctx, tdata, item["call"], **{**gated, **flags}))

        read = parts["read"]
        op = call.op
        if op == "create":
            run(parts["create"])
            run(parts.get("create_existing") or [], why="an existing object answered: ours?")
            if not ctx.spec.steps:
                for entry in parts["update"]:
                    if entry.get("after_create"):
                        state = self._covered(ctx, entry["covers"])
                        if state is not False:
                            run(entry.get("call") or [], why="set after the create",
                                **({"certainty": "conditional"} if state is None else {}))
            run(read, why="read back")
            if parts.get("rollback"):
                run(parts["delete"], contingent=True, why="a create whose wait failed is deleted")
        elif op == "read":
            run(read)
        elif op == "update":
            run(read, why="current values")
            if call.step:
                covers = {str(p[0]) for s in ctx.spec.steps if s.get("name") == call.step for p in s.get("covers") or []}
                for entry in parts["update"]:
                    if set(entry["covers"]) & covers:
                        state = self._covered(ctx, sorted(set(entry["covers"]) & covers))
                        if state is not False:
                            run(entry.get("call") or [], **({"certainty": "conditional"} if state is None else {}))
                        if state is not True:
                            run(entry.get("unset") or [], certainty="conditional", why="when unset")
            else:
                several = len(parts["update"]) > 1
                for entry in parts["update"]:
                    flags = {"certainty": "conditional", "why": f"when {', '.join(entry['covers'])} change"} \
                        if several else {}
                    run(entry.get("call") or [], **flags)
                    run(entry.get("add") or [], **flags)
                    run(entry.get("unset") or [], certainty="conditional", why="when unset")
                    run(entry.get("remove") or [], certainty="conditional", why="when removed")
            run(read, why="read back")
        elif op == "delete":
            if call.step:
                steps = parts["delete_steps"]
                if call.step not in steps:
                    return None
                run(steps[call.step])
            else:
                run(parts["delete"])
        elif op in ("tag", "untag"):
            tags = parts["tags"]
            if not tags:
                return None
            if op == "tag" and "tag" in tags:
                run(tags["tag"])
            elif op == "untag" and "untag" in tags:
                run(tags["untag"])
            else:  # a whole-set tag API: read, merge, put the whole set (or clear it)
                run(read, why="current tags")
                run(tags.get("replace") or [], **({"certainty": "conditional"} if op == "untag" else {}))
                if op == "untag":
                    run(tags.get("clear") or [], certainty="conditional", why="when no tag is left")
            run(read, why="read back")
        elif op == "list":
            listing = parts.get("list")
            if listing is None:
                return None
            selector = call.selector
            if selector == "by_ids" and "by_ids" not in listing["params"]:
                run(read, why="one read per object")
            elif selector == "by_natural_key" and parts.get("lookup"):
                run(parts["lookup"], why="by natural key")
                run(read, why="by natural key")
            else:
                run(listing["call"])
                run(listing.get("tag_reads") or [] if selector == "by_owner" else [], why="the tags first")
                run(read, why="each listed object")
            if selector == "by_owner" and "owned" in listing:
                for entry in self.shell["tag_index"]:
                    out.extend(self._shell_req(ctx, entry, certainty="conditional",
                                               why="when the Tagging API index serves the type"))
                run(listing["owned"], certainty="conditional", why="when the Tagging API index serves the type")
        elif op in ("find_by_token", "poll"):
            return []  # no client-token type and no LRO on the native tier
        else:
            return None
        return out

    def _covered(self, ctx: _Ctx, covers: Sequence[str]) -> bool | None:
        """Are covered properties set (True), all unset (False), or unknown (None)?"""
        if ctx.props is None:
            return None
        values = [ctx.props.get(p) for p in covers]
        if any(v == UNKNOWN for v in values):
            return None if not any(v not in (None, UNKNOWN) for v in values) else True
        return any(v is not None for v in values)

    def _call(self, ctx: _Ctx, tdata: Mapping[str, Any], call_id: str, *, certainty: str = "always",
              contingent: bool = False, why: str = "") -> list[dict[str, Any]]:
        out = []
        op = call_id.split(":", 1)[1]
        for entry in tdata["calls"][call_id]:
            cert = entry.get("certainty", certainty) if certainty == "always" else certainty
            notes = [op + (f" (needs {entry['action']})" if entry.get("dependent") or entry.get("extra") else "")]
            if entry.get("note"):
                notes.append(str(entry["note"]))
            if "when" in entry:
                decided = ctx.decided(entry["when"])
                if decided is False:
                    continue
                if decided is None:
                    cert = "conditional"
                    notes.append(f"when {entry['when'].lstrip('$')}")
            if why:
                notes.append(why)
            conditions = self._fixed_conditions(ctx, entry, op)
            for resource, scoped in self._resources(ctx, tdata, entry):
                out.append(self._req(ctx, entry["action"], resource, scoped, conditions, cert,
                                     entry.get("contingent", contingent), "; ".join(notes)))
        return out

    def _resources(self, ctx: _Ctx, tdata: Mapping[str, Any], entry: Mapping[str, Any]
                   ) -> list[tuple[dict[str, Any], str]]:
        """``[(selector, scope)]``: scope ``object`` (the object's resource
        type, where its tags are evaluated), ``request`` (no resource: the
        request's tags only), ``none`` (a related resource)."""
        type_wide = ctx.call.target == "type"
        if entry.get("resource") == "any":
            return [({"any": True}, "request")]
        if "resource" in entry:
            text = _text(ctx.eval(entry["resource"]))
            return [(_selector(text) if text else {"any": True}, "request")]
        if "bind" not in entry:
            return [({"any": True}, "request")]
        out = []
        for index, tag_scoped in entry["bind"]:
            b = tdata["bindings"][index]
            if "resource" in b and not type_wide:
                text = _text(ctx.eval(b["resource"]))
                arn = text if text else ctx.fill(b["format"], None)
            else:
                arn = ctx.fill(b["format"], b.get("vars"), type_wide=type_wide)
            scope = ("object" if tag_scoped else "object_untagged") if b["object"] else "none"
            out.append((_selector(arn), scope))
        return out

    def _fixed_conditions(self, ctx: _Ctx, entry: Mapping[str, Any], op: str) -> list[dict[str, Any]]:
        """The conditions an entry carries whatever its resource: the reference's
        ``Context`` (``iam:PassedToService``), the overlay's, EC2's create action."""
        out = [{"kind": "native", "key": k, "operator": "StringEquals", "values": list(v)}
               for k, v in sorted((entry.get("context") or {}).items())]
        for cond in entry.get("conditions") or []:
            cond = dict(cond)
            if "values" in cond:
                cond["values"] = [_text(ctx.eval(v)) or "*" for v in cond["values"]]
            out.append(cond)
        if entry["action"] == "ec2:CreateTags" and op != "CreateTags":
            # 18 § Tag conditions: EC2 tagging allowed only inside the create that tags
            out.append({"kind": "native", "key": "ec2:CreateAction", "operator": "StringEquals", "values": [op]})
        return out

    def _req(self, ctx: _Ctx, action: str, resource: dict[str, Any], scope: str, fixed: list[dict[str, Any]],
             certainty: str, contingent: bool, note: str, *, labels: list[str] | None = None,
             region: bool = True) -> dict[str, Any]:
        facts = self.facts.get(action) or {}
        conditions = list(fixed)
        if scope in ("object", "object_untagged", "request") and ctx.spec is not None and ctx.spec.tag_property:
            for cond in ctx.markers:
                kind = cond["kind"]
                if (kind == "resource_tag" and scope == "object" and not resource.get("any")) or \
                        (kind == "request_tag" and facts.get("request_tag")) or \
                        (kind == "request_tag_keys" and facts.get("tag_keys")):
                    conditions.append(cond)
        if region and ctx.region and not facts.get("global"):
            conditions.append({"kind": "native", "key": "aws:RequestedRegion", "operator": "StringEquals",
                               "values": [ctx.region]})
        if labels is None:
            labels = list(facts["labels"]) if facts else self._labels(action)
        return {"action": action, "resource": resource, "conditions": conditions, "certainty": certainty,
                "contingent": contingent, "labels": labels, "note": note}

    def _labels(self, action: str) -> list[str]:
        known_labels = self.labels.get(action)
        return known_labels.split(",") if known_labels else _label_of(action)

    def _shell_req(self, ctx: _Ctx, entry: Mapping[str, Any], *, resource: dict[str, Any] | None = None,
                   certainty: str = "always", why: str = "", contingent: bool = False) -> list[dict[str, Any]]:
        op = entry["call"].split(":", 1)[1]
        note = "; ".join(n for n in (op, why) if n)
        return [self._req(ctx, entry["action"], resource or {"any": True}, "none",
                          self._fixed_conditions(ctx, entry, op), certainty, contingent, note)]

    # -- Cloud Control tier -------------------------------------------------------------------

    def _handler(self, ctx: _Ctx, handler: str) -> list[str]:
        """The CloudFormation handler's permissions of the type: the schema's for
        a native type, else the registry's ``api_calls`` (built from the same
        handlers: create, read, delete, observe = list, update:all = update)."""
        spec = ctx.spec
        assert spec is not None
        native = self.types.get(spec.name)
        if native is not None:
            return list(native["cfn"].get(handler) or [])
        api = spec.entry.get("api_calls") or {}
        key = {"list": "observe", "update": "update:all"}.get(handler, handler)
        return list(api.get(key) or [])

    def _cloudcontrol(self, ctx: _Ctx) -> list[dict[str, Any]] | None:
        call, spec = ctx.call, ctx.spec
        assert spec is not None
        out: list[dict[str, Any]] = []

        def cc(part: str, why: str = "", certainty: str = "always") -> None:
            for entry in self.shell[f"cloudcontrol:{part}"]:
                out.extend(self._shell_req(ctx, entry, why=why, certainty=certainty))

        def handler(name: str, why: str = "", certainty: str = "possible") -> None:
            for action in self._handler(ctx, name):
                # no region condition: a handler may call a global service (IAM, CloudFront…)
                out.append(self._req(ctx, action, {"any": True}, "none", [], certainty, False,
                                     f"Cloud Control {name} handler, with the caller's rights"
                                     + (f"; {why}" if why else ""), labels=self._labels(action), region=False))

        op = call.op
        if op == "create":
            cc("create")
            cc("poll", "create in progress")
            handler("create")
            if spec.tag_property and not spec.tag_on_create:
                cc("update", "tags written after the create")
                handler("update", "tags written after the create")
            cc("read", "read back")
            handler("read", "read back")
        elif op == "read":
            cc("read")
            handler("read")
        elif op in ("update", "tag", "untag"):
            cc("read", "current values")
            handler("read", "current values")
            cc("update")
            cc("poll", "update in progress")
            handler("update")
        elif op == "delete":
            if call.step:
                return None
            cc("delete")
            cc("poll", "delete in progress")
            handler("delete")
        elif op == "list":
            if call.selector == "by_ids" or not spec.bulk:
                cc("read", "one read per object")
                handler("read", "one read per object")
            else:
                cc("list")
                handler("list")
                cc("read", "each listed object")
                handler("read", "each listed object")
        elif op == "poll":
            cc("poll")
        elif op == "find_by_token":
            return []
        else:
            return None
        return out

    # -- untyped operations ---------------------------------------------------------------------

    def _untyped(self, ctx: _Ctx) -> list[dict[str, Any]] | None:
        op, uri = ctx.call.op, ctx.query.uri
        partition, account = ctx.instance["partition"], ctx.instance.get("account") or "*"
        scheme, _, name = uri.partition(":")
        if op in ("get_secret", "put_secret", "secret_meta"):
            if scheme == "ssm" and name:
                resource = _selector(f"arn:{partition}:ssm:{ctx.region}:{account}:parameter/{name.lstrip('/')}")
            elif scheme == "secretsmanager" and name and op == "get_secret":
                # a name: the ARN ends with a random suffix
                resource = _selector(name if name.startswith("arn:")
                                     else f"arn:{partition}:secretsmanager:{ctx.region}:{account}:secret:{name}-*")
            else:
                return None
            part = f"{op}:{scheme}"
            if part not in self.shell:
                return None
            return [r for e in self.shell[part] for r in self._shell_req(ctx, e, resource=resource)]
        if op == "owned_types":
            return [r for e in self.shell["tag_index"] for r in self._shell_req(ctx, e)]
        if op == "check_permissions":
            # the apply phase's principal is not in the query: any role (or user) of the account
            out = []
            for e in self.shell["check_permissions"]:
                kinds = ("role", "user") if e["action"] == "iam:SimulatePrincipalPolicy" else ("role",)
                for kind in kinds:
                    out += self._shell_req(ctx, e, resource={"pattern": f"arn:{partition}:iam::{account}:{kind}/*"},
                                           certainty="always" if e["action"] != "iam:GetRole" else "conditional",
                                           why="" if e["action"] != "iam:GetRole"
                                           else "when the principal is an assumed-role session (its role's path)")
            return out
        return None  # wrap_key / unwrap_key / events: not served by this provider

