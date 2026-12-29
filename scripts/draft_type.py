"""Draft a native mapping for a CloudFormation type (docs/plan/aws-coverage.md § Draft generator).

    uv run python scripts/draft_type.py AWS::SSM::Parameter               # writes the drafts in place
    uv run python scripts/draft_type.py AWS::SSM::Parameter --out /tmp/d  # … under another root
    uv run python scripts/draft_type.py AWS::SSM::Parameter --print       # mapping + report on stdout
    uv run python scripts/draft_type.py AWS::SQS::Queue --served QueueName,DelaySeconds,Tags
    uv run python scripts/draft_type.py --golden                         # rewrites the golden drafts

Inputs, all local (no AWS profile): the CloudFormation schema (the pinned per-file copy
in ``registry/upstream/cloudformation`` first, else the pinned archive, downloaded once by
digest when the checkout lacks it: ``buldoz_aws/registry/inputs.py``, the only network use),
the locked botocore's service model, paginators and waiters, the Service Authorization
Reference snapshot (``registry/upstream/service-reference``, when the service is
vendored: ARN formats, operation ↔ IAM action) and the other mappings of the same
service (patterns such as EC2's tag filters; the type's own mapping is never read, so a
draft of a mapped type is a draft from scratch).

Outputs (``--out`` root, the repository by default; an existing file is kept unless
``--force``):

- ``packages/buldoz-aws/src/buldoz_aws/mappings/AWS/<Service>/<Type>.yaml``: the mapping,
  with an ``x-permissions`` stub and an ``x-draft`` list (``{at, why}``): every guess
  under the bar and every part left to an agent or a human. Placeholders are strings
  starting with ``TODO``. ``test_native_mapping`` refuses a mapping that still has either.
- ``conformance/aws/samples/AWS/<Service>/<Type>.yaml``: the matrix samples skeleton;
- ``conformance/mapping-vectors/scenarios/<Service>/<Type>.yaml``: the vector scenarios
  skeleton (spec § 17.5 minimum, calls predicted from the draft, answers to write);
- ``docs/plan/aws-coverage/drafts/<Service>-<Type>.md``: the report (what was inferred
  and how, what was not, the unserved properties, the overlay facts and the runner
  policy snippet for the test-infra PR).

Deterministic: the same inputs give the same bytes.

Golden drafts (``--golden``): the drafts of ``GOLDEN_TYPES`` under ``GOLDEN``, byte for
byte (``test_draft_type.test_golden_drafts``). A generator change, or an input refresh
(botocore, the CloudFormation archive, the reference snapshot), rewrites them; the
weekly refresh (.github/workflows/refresh.yml) does it in its pull request and lists
the files that moved in the body (``--golden-report``): reviewed there, as any golden.
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import sys
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import botocore
import botocore.session
import yaml

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM = ROOT / "registry" / "upstream" / "cloudformation"
ARCHIVE = ROOT / "registry" / "upstream" / "cloudformation-archive" / "CloudformationSchema.zip"
REFERENCE = ROOT / "registry" / "upstream" / "service-reference"
MAPPINGS = ROOT / "packages" / "buldoz-aws" / "src" / "buldoz_aws" / "mappings"
SAMPLES = ROOT / "conformance" / "aws" / "samples"
GOLDEN = ROOT / "packages" / "buldoz-aws" / "tests" / "draft-golden"
GOLDEN_TYPES = ("AWS::SSM::Parameter", "AWS::EC2::RouteTable")

LINE = 110  # the repository's line length (ruff), also the mappings'
TODO = "TODO"

# Verbs by role, in preference order (operation = verb + noun).
CREATE_VERBS = ("Create", "Put", "Run", "Allocate", "Register", "Import", "Request", "Publish", "Add", "Associate",
                "Attach", "Authorize", "Start")
READ_VERBS = ("Describe", "Get", "List", "Head")
DELETE_VERBS = ("Delete", "Schedule", "Terminate", "Release", "Deregister", "Remove", "Disassociate", "Detach",
                "Revoke", "Stop")
UPDATE_VERBS = ("Set", "Put", "Update", "Modify", "Enable", "Disable", "Associate", "Disassociate", "Attach",
                "Detach", "Add", "Remove", "Replace", "Change", "Delete")
TAG_OPS = re.compile(r"^(Tag|AddTags|CreateTags)")
UNTAG_OPS = re.compile(r"^(Untag|RemoveTags|DeleteTags)")
LIST_TAG_OPS = re.compile(r"^(List\w*Tags|ListTagsFor\w*|DescribeTags|Get\w*Tagging)")

# IAM actions whose operation is named otherwise, for services the reference snapshot
# does not vendor (the snapshot's own operation ↔ action table wins when it has the service).
ACTION_OPS = {
    "s3:ListAllMyBuckets": ["ListBuckets"],
    "s3:PutEncryptionConfiguration": ["PutBucketEncryption", "DeleteBucketEncryption"],
    "s3:GetEncryptionConfiguration": ["GetBucketEncryption"],
    "s3:PutBucketPublicAccessBlock": ["PutPublicAccessBlock", "DeletePublicAccessBlock"],
    "s3:GetBucketPublicAccessBlock": ["GetPublicAccessBlock"],
    "s3:PutLifecycleConfiguration": ["PutBucketLifecycleConfiguration", "DeleteBucketLifecycle"],
    "s3:GetLifecycleConfiguration": ["GetBucketLifecycleConfiguration"],
    "s3:PutBucketObjectLockConfiguration": ["PutObjectLockConfiguration"],
    "s3:GetBucketObjectLockConfiguration": ["GetObjectLockConfiguration"],
    "lambda:GetFunction": ["GetFunction", "GetFunctionConfiguration"],
}
# Services whose objects a resource policy can keep from the caller's reads: their list
# reads declare `unreadable` (a foreign object is skipped unless its tags say ours).
RESOURCE_POLICY_SERVICES = frozenset({"sqs", "sns", "kms", "s3", "secretsmanager", "lambda", "ecr", "glacier",
                                      "backup", "efs", "opensearch", "es", "events", "logs-destination"})
# Names the evaluation context binds (spec § 8): never used for `as`.
RESERVED = frozenset({"instance", "props", "wire", "tags", "tags_kv", "client_token", "out", "id", "current",
                      "patch", "name", "value", "item", "items", "poll", "keys", "key", "ids", "parent_id", "arn"})
SECRET_READS = frozenset({"GetSecretValue", "BatchGetSecretValue"})  # never read by the provider
EC2_BY_OWNER = "$kv_list(tags, 'k', 'v')[].{Name: join('', ['tag:', k]), Values: [v]}"


# --------------------------------------------------------------------------- names


def norm(name: str) -> str:
    return name.replace("_", "").replace("-", "").lower()


def tokens(name: str) -> list[str]:
    """CamelCase / snake_case words, lowercased (``KMSKeyId`` → kms, key, id)."""
    return [t.lower() for t in re.findall(r"[A-Z]+(?=[A-Z][a-z]|\d|\b|_|$)|[A-Z]?[a-z]+|\d+", name)]


def stem(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("ed") and len(word) > 4:
        return word[:-1]  # enabled → enable
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def stem_norm(name: str) -> str:
    return "".join(stem(t) for t in tokens(name))


def kebab(name: str) -> str:
    return "-".join(tokens(name))


def split_op(op: str) -> tuple[str, str]:
    """``CreateLogGroup`` → (Create, LogGroup)."""
    m = re.match(r"[A-Z][a-z]+", op)
    return (m.group(0), op[m.end():]) if m else ("", op)


def similarity(noun: str, type_name: str) -> float:
    """How much an operation's noun names the type (1.0: the type itself)."""
    if not noun:
        return 0.0
    if norm(noun) in (norm(type_name), norm(type_name) + "s"):
        return 1.0
    a, b = {stem(t) for t in tokens(noun)}, {stem(t) for t in tokens(type_name)}
    return len(a & b) / len(a | b) if a | b else 0.0


def singular(word: str) -> str:
    if word.endswith("ies"):
        return word[:-3] + "y"
    return word[:-1] if word.endswith("s") and not word.endswith("ss") else word


def plural_of(word: str) -> str:
    return word[:-1] + "ies" if word.endswith("y") and not word.endswith("ey") else word + "s"


def html_text(doc: str | None) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", doc or "").split())


# --------------------------------------------------------------------------- inputs


def cfn_schema(type_name: str) -> tuple[dict[str, Any], str]:
    """The CloudFormation schema of ``AWS::S::T`` and where it came from."""
    stem_name = type_name.lower().replace("::", "-")
    pinned = UPSTREAM / f"{stem_name}.json"
    if pinned.is_file():
        return json.loads(pinned.read_text("utf-8")), pinned.relative_to(ROOT).as_posix()
    # the archive is not tracked (fetched by digest, ◆13): a fresh checkout has none yet
    from buldoz_aws.registry import inputs
    with zipfile.ZipFile(inputs.ensure_archive(ARCHIVE)) as z:
        try:
            return json.loads(z.read(f"{stem_name}.json")), f"{ARCHIVE.relative_to(ROOT).as_posix()}!{stem_name}.json"
        except KeyError:
            raise SystemExit(f"{type_name}: not in the CloudFormation archive") from None


@functools.cache
def session() -> botocore.session.Session:
    return botocore.session.get_session()


@functools.cache
def service_model(name: str) -> Any:
    return session().get_service_model(name)


@functools.cache
def service_data(name: str, kind: str) -> dict[str, Any]:
    try:
        return session().get_component("data_loader").load_service_model(name, kind)
    except Exception:  # noqa: BLE001 - no paginators / waiters for this service
        return {}


@functools.cache
def available_services() -> tuple[str, ...]:
    return tuple(sorted(session().get_available_services()))


@functools.cache
def reference(prefix: str) -> dict[str, Any] | None:
    """The Service Authorization Reference document of an IAM prefix, when vendored."""
    import gzip

    path = REFERENCE / f"{prefix}.json.gz"
    return json.loads(gzip.decompress(path.read_bytes())) if path.is_file() else None


def resolve_ref(node: Any, schema: Mapping[str, Any]) -> Any:
    seen = 0
    while isinstance(node, Mapping) and "$ref" in node and seen < 10:
        ref = node["$ref"]
        if not ref.startswith("#/"):
            return node
        target: Any = schema
        for part in ref[2:].split("/"):
            target = target.get(part, {})
        node, seen = target, seen + 1
    return node


def prop_type(node: Any, schema: Mapping[str, Any]) -> str:
    node = resolve_ref(node, schema)
    t = node.get("type") if isinstance(node, Mapping) else None
    if isinstance(t, list):
        return "object" if "object" in t else (t[0] if t else "string")
    if t:
        return t
    if isinstance(node, Mapping) and ("properties" in node or "oneOf" in node or "anyOf" in node):
        return "object"
    return "string"


def top(paths: Iterable[str]) -> list[str]:
    """Top-level property names of JSON pointers (``/properties/A`` only)."""
    out = []
    for p in paths or []:
        parts = p.split("/")
        if len(parts) == 3 and parts[1] == "properties" and parts[2] not in out:
            out.append(parts[2])
    return out


# --------------------------------------------------------------------------- the draft


@dataclass
class Note:
    at: str
    why: str


@dataclass
class Facts:
    """What the schema says about the type."""

    type_name: str  # AWS::S::T
    service_name: str  # S (CloudFormation)
    short: str  # T
    schema: dict[str, Any]
    source: str
    props: dict[str, Any]
    read_only: list[str]
    create_only: list[str]
    write_only: list[str]
    required: list[str]
    primary: list[str]
    tag_prop: str | None
    tag_on_create: bool
    served: list[str]  # the properties the draft tries to serve, schema order

    def ptype(self, name: str) -> str:
        return prop_type(self.props.get(name, {}), self.schema)

    def writable(self, name: str) -> bool:
        return name in self.props and name not in self.read_only

    def mutable(self, name: str) -> bool:
        return self.writable(name) and name not in self.create_only and name != self.tag_prop


@dataclass
class Draft:
    facts: Facts
    service: str = ""  # botocore service
    prefix: str = ""  # IAM prefix
    mapping: dict[str, Any] = field(default_factory=dict)
    notes: list[Note] = field(default_factory=list)
    inferred: list[str] = field(default_factory=list)  # one line per inference, for the report
    unmapped: dict[str, str] = field(default_factory=dict)  # served property → why not mapped
    samples: dict[str, Any] = field(default_factory=dict)
    scenarios: dict[str, Any] = field(default_factory=dict)
    overlay: dict[str, Any] = field(default_factory=dict)
    policy: list[dict[str, Any]] = field(default_factory=list)
    handler_ops: dict[str, list[tuple[str, list[str]]]] = field(default_factory=dict)
    roles: dict[str, Any] = field(default_factory=dict)  # role → op / data the parts share

    def note(self, at: str, why: str) -> None:
        self.notes.append(Note(at, why))

    def why(self, line: str) -> None:
        self.inferred.append(line)


def facts_of(type_name: str, served: Iterable[str] | None = None) -> Facts:
    schema, source = cfn_schema(type_name)
    parts = type_name.split("::")
    if len(parts) != 3 or parts[0] != "AWS":
        raise SystemExit(f"{type_name}: expected AWS::<Service>::<Type>")
    props = dict(schema.get("properties") or {})
    tagging = schema.get("tagging") or {}
    tag_prop = None
    if tagging.get("taggable", True) is not False:
        tp = tagging.get("tagProperty")
        tag_prop = tp.split("/")[-1] if tp else ("Tags" if "Tags" in props else None)
    wanted = list(props) if served is None else [p for p in props if p in set(served)]
    unknown = set(served or []) - set(props)
    if unknown:
        raise SystemExit(f"{type_name}: --served names properties the schema lacks: {sorted(unknown)}")
    return Facts(type_name=type_name, service_name=parts[1], short=parts[2], schema=schema, source=source,
                 props=props, read_only=top(schema.get("readOnlyProperties")),
                 create_only=top(schema.get("createOnlyProperties")),
                 write_only=top(schema.get("writeOnlyProperties")), required=list(schema.get("required") or []),
                 primary=top(schema.get("primaryIdentifier")), tag_prop=tag_prop,
                 tag_on_create=bool(tagging.get("tagOnCreate", False)), served=wanted)


# --------------------------------------------------------------------------- service and operations


def handler_actions(schema: Mapping[str, Any]) -> dict[str, list[str]]:
    return {h: list((spec or {}).get("permissions") or []) for h, spec in (schema.get("handlers") or {}).items()}


def main_prefix(f: Facts) -> str:
    actions = handler_actions(f.schema)
    counts: dict[str, int] = {}
    for a in actions.get("create", []) + actions.get("read", []) + actions.get("delete", []):
        p = a.split(":", 1)[0]
        counts[p] = counts.get(p, 0) + 1
    for a in actions.get("create", []):  # the prefix of the create call itself
        p, _, name = a.partition(":")
        verb, noun = split_op(name)
        if verb in CREATE_VERBS and similarity(noun, f.short) > 0:
            return p
    if not counts:
        raise SystemExit(f"{f.type_name}: the schema's handlers list no permission")
    return sorted(counts, key=lambda p: (-counts[p], p))[0]


def resolve_service(f: Facts, prefix: str) -> tuple[str, list[str]]:
    """The botocore service for an IAM prefix: the candidate whose operations cover the
    most handler actions (ties: the name closest to the CloudFormation service)."""
    names = [a.split(":", 1)[1] for acts in handler_actions(f.schema).values() for a in acts
             if a.startswith(prefix + ":")]
    candidates = [s for s in available_services() if s == prefix]
    if not candidates:
        for s in available_services():
            meta = service_model(s).metadata
            if prefix in (meta.get("signingName"), meta.get("endpointPrefix")):
                candidates.append(s)
    if not candidates:
        raise SystemExit(f"{f.type_name}: no botocore service for the IAM prefix {prefix}")

    def score(s: str) -> tuple[int, float, str]:
        ops = set(service_model(s).operation_names)
        covered = sum(1 for n in names if n in ops or any(o in ops for o in ACTION_OPS.get(f"{prefix}:{n}", [])))
        return (-covered, -similarity(s, f.service_name), s)

    ranked = sorted(candidates, key=score)
    return ranked[0], ranked[1:]


@functools.cache
def action_ops(prefix: str, service: str) -> dict[str, list[str]]:
    """IAM action name → botocore operations that authorize it (the reference snapshot's
    table when the prefix is vendored, else action = operation + ACTION_OPS)."""
    ops = set(service_model(service).operation_names)
    table: dict[str, list[str]] = {}
    doc = reference(prefix)
    if doc:
        for op in doc.get("Operations") or []:
            if not any(sdk.get("Package") == "Boto3" and sdk.get("Name") == service for sdk in op.get("SDK") or []):
                continue
            for a in op.get("AuthorizedActions") or []:
                if a.get("Service") == prefix and op["Name"] in ops:
                    table.setdefault(a["Name"], []).append(op["Name"])
    for name in ops:
        if name not in table:
            table[name] = [name]
    for key, names in ACTION_OPS.items():
        p, _, a = key.partition(":")
        if p == prefix:
            table[a] = [n for n in names if n in ops] or table.get(a, [])
    return {k: sorted(set(v), key=lambda o: (o != k, o)) for k, v in table.items()}


def ops_of_handler(d: Draft, handler: str) -> list[tuple[str, list[str]]]:
    out = []
    table = action_ops(d.prefix, d.service)
    for a in handler_actions(d.facts.schema).get(handler, []):
        p, _, name = a.partition(":")
        if p == d.prefix and table.get(name):
            out.append((a, table[name]))
    return out


def pick(d: Draft, handler: str, verbs: tuple[str, ...], *, exclude: Iterable[str] = (),
         prefer_paginated: bool = False) -> str | None:
    """The handler's operation for a role: the noun closest to the type, then the verb's
    rank, then the handler's order."""
    excluded = set(exclude)
    best: tuple[Any, ...] | None = None
    chosen = None
    pages = service_data(d.service, "paginators-1").get("pagination", {})
    for i, (_, ops) in enumerate(ops_of_handler(d, handler)):
        for op in ops:
            verb, noun = split_op(op)
            if op in excluded or verb not in verbs or TAG_OPS.match(op) or UNTAG_OPS.match(op) \
                    or LIST_TAG_OPS.match(op):
                continue
            key = (-similarity(noun, d.facts.short), -(prefer_paginated and op in pages), verbs.index(verb), i)
            if best is None or key < best:
                best, chosen = key, op
    return chosen


# --------------------------------------------------------------------------- shapes


def op_model(d: Draft, op: str) -> Any:
    return service_model(d.service).operation_model(op)


def members(shape: Any) -> dict[str, Any]:
    return dict(shape.members) if shape is not None and shape.type_name == "structure" else {}


def match_level(prop: str, member: str, type_name: str) -> int:
    """0: no match; 3: same name; 2: the type's prefix added or dropped; 1: same words
    (stemmed, any order)."""
    p, m, t = norm(prop), norm(member), norm(type_name)
    last = tokens(type_name)[-1] if tokens(type_name) else t
    if p == m:
        return 3
    if p == t + m or m == t + p or (p == t + "name" and m == t):
        return 2
    if p == "id" and m in (last + "id", "arn"):  # a generic Id: GroupId (SecurityGroup), the ARN (Secret)
        return 2
    pt, mt, tt = [stem(w) for w in tokens(prop)], [stem(w) for w in tokens(member)], [stem(w) for w in
                                                                                      tokens(type_name)]
    longer, shorter = (pt, mt) if len(pt) > len(mt) else (mt, pt)
    extra = longer[:len(longer) - len(shorter)]
    if shorter and longer[len(extra):] == shorter and extra and any(
            tt[i:i + len(extra)] == extra for i in range(len(tt))):  # ManagedPolicyName ↔ PolicyName
        return 2
    if sorted(stem(w) for w in tokens(prop)) == sorted(stem(w) for w in tokens(member)) and len(tokens(prop)) > 1:
        return 1
    return 0


def best_member(prop: str, names: Iterable[str], type_name: str, *, minimum: int = 2) -> tuple[str | None, int]:
    best, level = None, 0
    for n in names:
        lv = match_level(prop, n, type_name)
        if lv > level:
            best, level = n, lv
    return (best, level) if level >= minimum else (None, 0)


def doc_names(shape: Any) -> set[str]:
    """Words of a map member's documentation that look like attribute names."""
    return set(re.findall(r"\b[A-Z][A-Za-z0-9]+\b", html_text(shape.documentation if shape is not None else "")))


def attribute_keys(member: Any) -> set[str]:
    """The keys a ``map<string, string>`` member takes: its key enum, else the names its
    documentation lists."""
    if member is None or member.type_name != "map":
        return set()
    if member.key.enum:
        return set(member.key.enum)
    return doc_names(member)


def find_path(shape: Any, prop: str, type_name: str, *, depth: int = 2, minimum: int = 2) -> tuple[str | None, int]:
    """Where a property sits in an output structure: ``Subnet.SubnetId``, ``KeyMetadata.Arn``…
    Structures only (not through lists or maps)."""
    best: tuple[str | None, int] = (None, 0)
    for name in members(shape):
        lv = match_level(prop, name, type_name)
        if lv >= minimum and lv > best[1]:
            best = (name, lv)
    if best[0]:
        return best
    if depth > 1:
        for name, m in members(shape).items():
            if m.type_name == "structure":
                sub, lv = find_path(m, prop, type_name, depth=depth - 1, minimum=minimum)
                if sub and lv > best[1]:
                    best = (f"{name}.{sub}", lv)
    return best


def unwrap(shape: Any, path: str) -> str:
    """``EnableDnsSupport`` → ``EnableDnsSupport.Value`` when the member is a ``{Value}`` box (EC2)."""
    for part in path.split("."):
        shape = members(shape).get(part)
    if shape is not None and shape.type_name == "structure" and list(shape.members) == ["Value"]:
        return path + ".Value"
    return path


def list_member(shape: Any, d: Draft | None = None, op: str | None = None) -> tuple[str | None, Any]:
    """The list member of an output holding the type's objects: the one whose items carry the
    identifier, then the paginator's first result key, then the name closest to the type
    (DescribeAlarms: MetricAlarms before CompositeAlarms)."""
    lists = {n: m.member for n, m in members(shape).items() if m.type_name == "list"}
    if not lists:
        return None, None
    keys: list[str] = []
    if d is not None and op:
        rk = service_data(d.service, "paginators-1").get("pagination", {}).get(op, {}).get("result_key") or []
        keys = [rk] if isinstance(rk, str) else list(rk)

    def score(n: str) -> tuple[Any, ...]:
        has_id = bool(d and d.facts.primary and find_path(lists[n], d.facts.primary[0], d.facts.short, depth=1)[0])
        return (not has_id, keys.index(n) if n in keys else len(keys),
                -(similarity(singular(n), d.facts.short) if d else 0), list(lists).index(n))
    best = min(lists, key=score)
    return best, lists[best]


def tag_shape(shape: Any) -> str | None:
    """``map``, ``kv`` (list of Key/Value) or ``kv:<K>:<V>`` (other member names)."""
    if shape is None:
        return None
    if shape.type_name == "map":
        return "map"
    if shape.type_name == "list" and shape.member.type_name == "structure":
        names = list(shape.member.members)
        key = next((n for n in names if n.lower() in ("key", "tagkey")), None)
        val = next((n for n in names if n.lower() in ("value", "tagvalue")), None)
        if key and val:
            return "kv" if (key, val) == ("Key", "Value") else f"kv:{key}:{val}"
    return None


def tags_value(kind: str | None, *, create: bool = True) -> str | None:
    """The expression sending the wanted tags in a member of that shape."""
    if kind == "map":
        return "$tags"
    if kind == "kv":
        return "$tags_kv"
    if kind and kind.startswith("kv:"):
        _, k, v = kind.split(":")
        return f"$kv_list(tags, '{k}', '{v}')"
    return None


def tags_read(kind: str | None, expr: str) -> str:
    if kind and kind.startswith("kv:") and kind != "kv":
        _, k, v = kind.split(":")
        return f"$tag_list(kv_map({expr}, '{k}', '{v}'))"
    return f"$tag_list({expr})"


def codec_for(f: Facts, prop: str, member_type: str) -> str | None:
    pt = f.ptype(prop)
    if member_type != "string":
        return None
    if pt in ("integer", "number"):
        return "int_string"
    if pt == "boolean":
        return "bool_string"
    if pt in ("object", "array"):
        if f.service_name == "IAM" and "Policy" in prop:
            return "iam_json"
        # access policies are documents kept as the program wrote them (KMS: json); other JSON blocks sorted
        access = norm(prop) in (norm(f.short) + "policy", "policy", "policydocument") or \
            re.search(r"(Access|Resource)Policy|PolicyDocument$", prop)
        return "json" if access else "json_string"
    return None


# --------------------------------------------------------------------------- identifiers


def arn_format(d: Draft) -> tuple[str, str, list[str]] | None:
    """The object's resource type in the reference snapshot: (prefix:name, format, variables)."""
    doc = reference(d.prefix)
    if not doc:
        return None
    best = None
    for r in doc.get("Resources") or []:
        sim = 1.0 if norm(r["Name"]) == norm(d.facts.short) else similarity(r["Name"].replace("-", " ").title()
                                                                            .replace(" ", ""), d.facts.short)
        fmts = r.get("ARNFormats") or []
        if fmts and sim > 0.5 and (best is None or sim > best[0]):
            best = (sim, r["Name"], fmts[0])
    if not best:
        return None
    variables = [v for v in re.findall(r"\$\{(\w+)\}", best[2]) if v not in ("Partition", "Region", "Account")]
    return f"{d.prefix}:{best[1]}", best[2], variables


def arn_template(fmt: str, values: Mapping[str, str]) -> str:
    """The format as a mapping template (``${instance.partition}``…)."""
    fixed = {"Partition": "instance.partition", "Region": "instance.region", "Account": "instance.account"}
    return re.sub(r"\$\{(\w+)\}", lambda m: "${" + (fixed.get(m.group(1)) or values[m.group(1)]) + "}", fmt)


def ident_member(d: Draft, op: str, *, arn_expr: str | None) -> tuple[dict[str, Any], str | None]:
    """The parameters naming the object in ``op`` (``{SubnetIds: [$id.SubnetId]}``) and how
    it was matched (``exact``, ``list``, ``prefix``, ``arn``) or ``(…, None)``."""
    f = d.facts
    params: dict[str, Any] = {}
    ins = members(op_model(d, op).input_shape)
    how = None
    for p in f.primary:
        name, _ = best_member(p, [n for n in ins if ins[n].type_name != "list"], f.short)
        if name:
            params[name], how = f"$id.{p}", how or "exact"
            continue
        lists = {singular(n): n for n in ins if ins[n].type_name == "list"}  # SubnetIds, GroupIds
        plural, _ = best_member(p, lists, f.short)
        if plural:
            params[lists[plural]], how = [f"$id.{p}"], "list"
            continue
        if "resources" in (norm(n) for n in ins) and ins.get("Resources") is not None:  # EC2 CreateTags
            params["Resources"], how = [f"$id.{p}"], "list"
            continue
        prefix = next((n for n in ins if norm(n) == norm(p) + "prefix"), None)
        if prefix:
            params[prefix], how = f"$id.{p}", "prefix"
            continue
        arn_m = next((n for n in ins if norm(n).endswith("arn") and n in op_model(d, op).input_shape.required_members),
                     None)
        if arn_m and arn_expr:
            params[arn_m], how = arn_expr, "arn"
            continue
        rid = next((n for n in ins if norm(n) == "resourceid"), None)  # SSM AddTagsToResource
        if rid:
            params[rid], how = f"$id.{p}", "resource_id"
            continue
        return params, None
    rtype = next((n for n in op_model(d, op).input_shape.required_members if norm(n) == "resourcetype"
                  and getattr(ins[n], "enum", None)), None)
    if how and rtype:  # ResourceType: Parameter
        value = next((v for v in ins[rtype].enum if norm(v) == norm(f.short)), None)
        params[rtype] = value or f"{TODO}: resource type"
    return params, how


# --------------------------------------------------------------------------- the parts


def draft(type_name: str, served: Iterable[str] | None = None) -> Draft:
    f = facts_of(type_name, served)
    d = Draft(facts=f)
    d.prefix = main_prefix(f)
    d.service, others = resolve_service(f, d.prefix)
    d.why(f"service: botocore `{d.service}` {service_model(d.service).api_version} for the IAM prefix "
          f"`{d.prefix}`" + (f" (also considered: {', '.join(others)})" if others else ""))
    if not reference(d.prefix):
        d.note("x-permissions", f"the Service Authorization Reference snapshot has no `{d.prefix}`: run "
               "scripts/sync_service_reference.py (ARN formats, dependent actions); the ARN parts are guesses")
    for h in ("create", "read", "update", "delete", "list"):
        d.handler_ops[h] = ops_of_handler(d, h)
    _roles(d)
    m: dict[str, Any] = {"format": 1, "type": f"aws:{type_name}", "service": d.service}
    d.mapping = m
    _arn_let(d)
    _create(d)
    _read(d)
    _update(d)
    _delete(d)
    _tags(d)
    _list(d)
    _lookup(d)
    _codecs_and_order(d)
    _unmapped(d)
    _permissions(d)
    _samples(d)
    _scenarios(d)
    _overlay(d)
    d.note("review", "drafted, never run: Floci matrix, vectors, real AWS (plan § Definition of done); remove "
           "every x-draft entry once checked")
    d.mapping["x-draft"] = [{"at": n.at, "why": n.why} for n in d.notes]
    return d


def _roles(d: Draft) -> None:
    f = d.facts
    r = d.roles
    r["create"] = pick(d, "create", CREATE_VERBS)
    r["read"] = pick(d, "read", READ_VERBS) or pick(d, "list", READ_VERBS)
    r["delete"] = pick(d, "delete", DELETE_VERBS)
    r["list"] = pick(d, "list", ("List", "Describe", "Get"), prefer_paginated=True)
    tagging = (f.schema.get("tagging") or {}).get("permissions") or []
    table = action_ops(d.prefix, d.service)
    tag_ops = [o for a in tagging if a.startswith(d.prefix + ":") for o in table.get(a.split(":", 1)[1], [])]
    if f.tag_prop and not tag_ops:  # no tagging block: look in the update handler
        tag_ops = [o for _, ops in d.handler_ops.get("update", []) for o in ops]
    r["tag"] = next((o for o in tag_ops if TAG_OPS.match(o) or re.match(r"Put\w*Tagging$", o)), None)
    r["untag"] = next((o for o in tag_ops if UNTAG_OPS.match(o) or re.match(r"Delete\w*Tagging$", o)), None)
    read_tags = [o for _, ops in d.handler_ops.get("read", []) for o in ops if LIST_TAG_OPS.match(o)]
    r["list_tags"] = next(iter(read_tags), None) or next((o for o in tag_ops if LIST_TAG_OPS.match(o)), None)
    for role in ("create", "read", "delete"):
        if r[role]:
            d.why(f"{role}: `{r[role]}` (the {role} handler's {split_op(r[role])[0]} call naming the type)")
        else:
            d.note(role, f"no {role} operation found in the {role} handler's permissions")
    if r["list"]:
        d.why(f"list: `{r['list']}` (the list handler)")
    if f.tag_prop:
        d.why(f"tags: tag `{r['tag']}`, untag `{r['untag']}`, read `{r['list_tags']}` (tagging.permissions)")


def _arn_let(d: Draft) -> None:
    """``let: {arn: …}`` when some call names the object by ARN and its identifier is not one."""
    f = d.facts
    d.roles["arn_expr"] = None
    if len(f.primary) == 1 and norm(f.primary[0]).endswith("arn"):
        d.roles["arn_expr"] = f"$id.{f.primary[0]}"
        return
    found = arn_format(d)
    if not found:
        return
    rtype, fmt, variables = found
    values = {}
    for v in variables:
        p = next((p for p in f.primary if norm(p) == norm(v) or match_level(v, p, f.short) >= 2), None)
        if not p:
            return
        values[v] = f"id.{p}"
    d.roles["arn_let"] = arn_template(fmt, values)
    d.roles["arn_rtype"] = rtype


def _use_arn_let(d: Draft) -> str | None:
    if d.roles.get("arn_expr"):
        return d.roles["arn_expr"]
    if d.roles.get("arn_let"):
        d.mapping.setdefault("let", {})["arn"] = d.roles["arn_let"]
        return "$arn"
    return None


def _as_name(word: str) -> str:
    word = re.sub(r"\W", "_", word.lower())
    return word if word not in RESERVED else word + "_info"


def _create(d: Draft) -> None:
    f, r = d.facts, d.roles
    op = r["create"]
    create: dict[str, Any] = {}
    d.mapping["create"] = create
    d.roles["create_props"] = set()
    if not op:
        create["call"] = {"op": f"{TODO}: the create operation", "params": {}}
        create["identifier"] = {p: f"{TODO}: identifier" for p in f.primary}
        return
    model = op_model(d, op)
    ins = members(model.input_shape)
    params: dict[str, Any] = {}
    used: set[str] = set()
    codecs: dict[str, str] = d.roles.setdefault("codecs", {})
    for name, shape in ins.items():
        if name == "DryRun" or shape.metadata.get("idempotencyToken"):
            continue
        low = name.lower()
        if f.tag_prop and low in ("tags", "tagspecifications", "tagset", "taglist"):
            if low == "tagspecifications":
                rtypes = shape.member.members.get("ResourceType")
                rt = kebab(f.short)
                if rtypes is not None and rtypes.enum and rt not in rtypes.enum:
                    rt = next((e for e in rtypes.enum if norm(e) == norm(f.short)), f"{TODO}: resource type")
                params[name] = f"$when(tags, [{{ResourceType: '{rt}', Tags: tags_kv}}])"
            else:
                expr = tags_value(tag_shape(shape))
                if not expr:
                    d.note(f"create.call.params.{name}", f"tag member of an unknown shape ({shape.type_name})")
                    expr = f"{TODO}: tags"
                params[name] = expr
            d.roles["tags_on_create"] = True
            d.why(f"tags on create: `{op}.{name}` ({tag_shape(shape) or 'TagSpecifications'})")
            continue
        keys = attribute_keys(shape) if shape.type_name == "map" and shape.value.type_name == "string" else set()
        if keys and norm(name) in ("attributes", "attributemap", "config"):
            keys |= attribute_keys(_attr_map_of(d))  # what the read answers is settable too
            packed = [p for p in f.served if f.writable(p) and p != f.tag_prop and p not in used
                      and any(match_level(p, k, f.short) >= 2 for k in keys)]
            if packed:
                params[name] = {"$pack": packed}
                used.update(packed)
                for p in packed:
                    c = codec_for(f, p, "string")
                    if c:
                        codecs[p] = c
                d.roles["attributes"] = (name, packed)
                d.why(f"create: {len(packed)} properties packed into `{op}.{name}` (attribute names from the "
                      f"{'key enum' if shape.key.enum else 'documentation'})")
                continue
        prop, level = best_member_prop(f, name, used)
        if prop:
            used.add(prop)
            c = codec_for(f, prop, shape.type_name)
            if c:
                codecs[prop] = c
            params[name] = f"$wire.{prop}" if c else f"$props.{prop}"
            if level < 3:
                d.note(f"create.call.params.{name}", f"`{name}` ← `{prop}` matched by "
                       f"{'type prefix' if level == 2 else 'words only'}: check")
            _check_nested(d, prop, shape, f"create.call.params.{name}")
        elif name in model.input_shape.required_members:
            params[name] = f"{TODO}: required {name}"
            d.note(f"create.call.params.{name}", f"required member `{name}` matches no property")
    d.roles["create_props"] = used
    call: dict[str, Any] = {"op": op, "params": params}
    create["call"] = call
    _create_identifier(d, op, create)
    _create_wait(d, call)
    _returns_existing(d, op, create)


def best_member_prop(f: Facts, member: str, used: set[str]) -> tuple[str | None, int]:
    best, level = None, 0
    for p in f.served:
        if p in used or not f.writable(p) or p == f.tag_prop:
            continue
        lv = match_level(p, member, f.short)
        if lv > level:
            best, level = p, lv
    return (best, level) if level >= 1 else (None, 0)


def _check_nested(d: Draft, prop: str, shape: Any, at: str) -> None:
    """A structure property: do the schema's members match the API's?"""
    node = resolve_ref(d.facts.props.get(prop, {}), d.facts.schema)
    sub = (node.get("properties") or {}) if isinstance(node, Mapping) else {}
    if shape.type_name == "list":
        shape = shape.member
        items = resolve_ref(node.get("items", {}), d.facts.schema) if isinstance(node, Mapping) else {}
        sub = (items.get("properties") or {}) if isinstance(items, Mapping) else {}
    if shape.type_name != "structure" or not sub:
        return
    api = set(shape.members)
    differ = sorted(n for n in sub if n not in api)
    if differ:
        d.note(at, f"`{prop}`'s members {differ} are not the API's {sorted(api)}: rename them in an expression")


def _create_identifier(d: Draft, op: str, create: dict[str, Any]) -> None:
    f = d.facts
    out = op_model(d, op).output_shape
    ident: dict[str, Any] = {}
    if all(f.writable(p) and p in d.roles["create_props"] for p in f.primary):
        ident = {p: f"$props.{p}" for p in f.primary}
        d.roles["identity"] = "derived"
        d.why("identifier: derived from the inputs (the primary identifier is a writable property): known at plan")
    elif len(f.primary) == 1 and norm(f.primary[0]).endswith("arn") and (found := arn_format(d)) is not None:
        rtype, fmt, variables = found
        values = {}
        for v in variables:
            p = next((p for p in d.roles["create_props"] if match_level(v, p, f.short) >= 2), None)
            if p:
                values[v] = f"props.{p}"
        if len(values) == len(variables):
            ident = {f.primary[0]: arn_template(fmt, values)}
            d.roles["identity"] = "derived"
            d.roles["arn_vars"] = {v: values[v].removeprefix("props.") for v in variables}
            d.why(f"identifier: the ARN built from the inputs ({rtype}: {fmt}): known at plan")
            d.note("create.identifier", "derived ARN from the reference's format: check that the create "
                   "answers this ARN (else `$out…`)")
    if not ident:
        for p in f.primary:
            path, _ = find_path(out, p, f.short)
            if path:
                ident[p] = f"$out.{path}"
            else:
                ident[p] = f"{TODO}: identifier {p}"
                d.note("create.identifier", f"`{p}` is not in the {op} answer: build it (template) or read it")
        d.roles["identity"] = "provider"
        d.why(f"identifier: from the create answer ({', '.join(f'{k}: {v}' for k, v in ident.items())})")
    create["identifier"] = ident
    d.roles["create_out"] = {p: v.removeprefix("$out.") for p, v in ident.items() if v.startswith("$out.")}


def _create_wait(d: Draft, call: dict[str, Any]) -> None:
    """A waiter on the read operation named for the type (``SubnetAvailable``) becomes the
    create's ``wait``."""
    read_op = d.roles.get("read")
    waiters = service_data(d.service, "waiters-2").get("waiters", {})
    for name in sorted(waiters):
        w = waiters[name]
        if w.get("operation") != read_op or not re.fullmatch(
                rf"(?i){d.facts.short}(Available|Exists|Active|Created|Running|Ready|InService)", name):
            continue
        until, fail_if = [], []
        for acc in w.get("acceptors", []):
            cond = _acceptor(acc)
            if cond and acc.get("state") == "success":
                until.append(cond)
            elif cond and acc.get("state") == "failure":
                fail_if.append(cond)
        if not until:
            continue
        params, how = ident_member(d, read_op, arn_expr=None)
        out = d.roles.get("create_out") or {}
        if not how or not out:
            d.note("create.call.wait", f"waiter {name}: the poll's parameters are not derivable from the answer")
            return
        params = json.loads(json.dumps(params).replace('"$id.', '"$out.'))
        for p, path in out.items():
            params = json.loads(json.dumps(params).replace(f'"$out.{p}"', f'"$out.{path}"'))
        wait: dict[str, Any] = {"call": {"op": read_op, "params": params}, "until": "$" + " || ".join(until)}
        if fail_if:
            wait["fail_if"] = "$" + " || ".join(fail_if)
        delay = w.get("delay")
        if delay and delay > 5:
            d.note("create.call.wait", f"waiter {name} polls every {delay} s (max {w.get('maxAttempts')}): set "
                   "delay/timeout if the default (1 s doubling to 5 s, 300 s) does not fit")
        call["wait"] = wait
        d.why(f"create wait: botocore waiter `{name}` on `{read_op}`")
        return


def _acceptor(acc: Mapping[str, Any]) -> str | None:
    matcher, arg, expected = acc.get("matcher"), acc.get("argument", ""), acc.get("expected")
    lit = f"'{expected}'" if isinstance(expected, str) else f"`{json.dumps(expected)}`"
    if matcher in ("pathAll", "pathAny", "path"):
        path = arg.replace("[]", "[0]", 1).replace("[]", "")
        return f"poll.{path} == {lit}"
    return None


def _returns_existing(d: Draft, op: str, create: dict[str, Any]) -> None:
    doc = html_text(op_model(d, op).documentation)
    for sentence in re.split(r"(?<=\.)\s", doc):
        if re.search(r"(already owns|existing|same name)", sentence, re.I) and re.search(r"\breturn", sentence, re.I) \
                and not re.search(r"\b(error|fails?|exception)\b", sentence, re.I):
            tags_as = d.roles.setdefault("tags_as", "tagset")
            create["returns_existing"] = {"code": f"{d.facts.short}AlreadyExists", "read": [tags_as]}
            d.note("create.returns_existing", f"the {op} documentation says it answers an existing object: "
                   f"\"{sentence[:160]}\"; check the code and that the read lists the tag call")
            d.why(f"returns_existing: from the {op} documentation")
            return


def _read(d: Draft) -> None:
    f, r = d.facts, d.roles
    op = r["read"]
    read: dict[str, Any] = {}
    d.mapping["read"] = read
    calls: list[dict[str, Any]] = []
    props: dict[str, str] = {}
    found: dict[str, int] = {}
    if not op:
        read["calls"] = [{"op": f"{TODO}: the read operation", "params": {}}]
        read["identifier"] = {p: f"$id.{p}" for p in f.primary}
        return
    arn_expr = None
    params, how = ident_member(d, op, arn_expr=None)
    if not how:
        arn_expr = _use_arn_let(d)
        params, how = ident_member(d, op, arn_expr=arn_expr)
    model = op_model(d, op)
    if not how:
        d.note("read.calls[0]", f"`{op}` takes no member naming the object: write its parameters")
    for name, shape in members(model.input_shape).items():  # AttributeNames: [All]
        enum = getattr(shape.member, "enum", None) if shape.type_name == "list" else None
        if enum and "All" in enum and name not in params:
            params[name] = ["All"]
            d.why(f"read: `{op}.{name}: [All]` (the member's enum has All)")
    out = model.output_shape
    main_as = _as_name(tokens(f.short)[-1])
    call: dict[str, Any] = {"op": op, "params": params}
    base = main_as
    lname, item = list_member(out, d, op)
    item_shape = out
    if lname and (how in ("list", "prefix") or not find_path(out, f.primary[0], f.short)[0]) and (
            similarity(singular(lname), f.short) > 0 or find_path(item, f.primary[0], f.short, depth=1)[0]):
        call["items"] = lname
        ident_in_item, _ = find_path(item, f.primary[0], f.short, depth=1)
        if ident_in_item:
            call["match"] = {ident_in_item: f"$id.{f.primary[0]}"}
        item_shape = item
        d.why(f"read: `{op}` answers a list (`{lname}`): items + match on the identifier")
    gone: list[str] = []  # absent_if conditions: AWS's default objects, objects being deleted
    default = next((n for n, s in members(item_shape).items() if s.type_name == "boolean"
                    and re.fullmatch(r"(Is)?Default\w*", n)), None)
    if default:
        gone.append(f"{main_as}.{default}")
        d.roles["default_member"] = default
        d.note("read.calls[0].absent_if", f"`{default}`: AWS's default objects read as gone (and list skips "
               "them); check")
    gone_date = next((n for n, s in members(item_shape).items() if s.type_name == "timestamp"
                      and re.fullmatch(r"Delet\w*(Date|Time|At)", n)), None)
    if gone_date:
        gone.append(f"{main_as}.{gone_date}")
        d.note("read.calls[0].absent_if", f"`{gone_date}` set: the object is being deleted and reads as gone; check")
    deleting = _deleting_states(item_shape, f.short)
    if deleting:
        state_member, values = deleting
        gone.append(f"contains({json.dumps(values)}, {main_as}.{state_member})".replace('"', "'"))
        d.note("read.calls[0].absent_if", f"`{state_member}` values {values}: an object being deleted reads "
               "as gone; check (and whether delete must read first)")
    if gone:
        call["absent_if"] = "$" + " || ".join(gone)
    if "match" in call or "absent_if" in call:
        code = _not_found_code(d, op)
        if code:
            call["not_found"] = code
    call["as"] = main_as
    calls.append(call)
    attrs = d.roles.get("attributes")
    for p in f.served:
        if p == f.tag_prop:
            continue
        path, lv = find_path(item_shape, p, f.short, depth=2, minimum=1)
        if path:
            props[p] = f"${base}.{unwrap(item_shape, path)}"
            found[p] = lv
            continue
        amap = _attribute_map(item_shape, p, f.short)
        if amap:
            props[p] = f"${base}.{amap}"
            found[p] = 2
    if attrs:
        d.why("read: the attribute map's keys read back as properties")
    # other read calls for the properties the main call lacks
    extra_ops = [o for _, ops in d.handler_ops.get("read", []) for o in ops
                 if o != op and not LIST_TAG_OPS.match(o) and split_op(o)[0] in READ_VERBS]
    for xop in dict.fromkeys(extra_ops):
        missing = [p for p in f.served if p not in props and p != f.tag_prop]
        if not missing:
            break
        if xop in SECRET_READS:
            d.note("read", f"`{xop}` is in the read handler: the provider never reads a secret value (m4 § runner)")
            continue
        xmodel = op_model(d, xop)
        xparams, xhow = ident_member(d, xop, arn_expr=_arn_for(d))
        if not xhow:
            continue
        selector = next((n for n in xmodel.input_shape.required_members if n not in xparams
                         and getattr(members(xmodel.input_shape)[n], "enum", None)), None)
        if selector:  # one call per attribute (EC2 DescribeVpcAttribute: Attribute enableDnsSupport)
            for p in missing:
                value = next((v for v in members(xmodel.input_shape)[selector].enum if norm(v) == norm(p)), None)
                path, _ = find_path(xmodel.output_shape, p, f.short, depth=1)
                if value and path:
                    xas = _as_name(tokens(p)[-1])
                    calls.append({"op": xop, "params": {**xparams, selector: value}, "as": xas})
                    props[p] = f"${xas}.{unwrap(xmodel.output_shape, path)}"
                    found[p] = 3
                    d.why(f"read: `{xop}` with `{selector}: {value}` for {p}")
            continue
        xas = _as_name(_noun_word(d, xop))
        got = []
        for p in missing:
            path, lv = find_path(xmodel.output_shape, p, f.short, depth=2, minimum=1)
            if path:
                props[p] = f"${xas}.{unwrap(xmodel.output_shape, path)}"
                found[p] = lv
                got.append(p)
        if got:
            xcall: dict[str, Any] = {"op": xop, "params": xparams, "as": xas}
            calls.append(xcall)
            d.why(f"read: `{xop}` for {', '.join(got)}")
            for req in xmodel.input_shape.required_members:
                if req not in xparams:
                    xparams[req] = f"{TODO}: required {req}"
                    d.note(f"read.calls[{len(calls) - 1}]", f"`{xop}` requires `{req}`")
    for p, lv in found.items():
        if lv == 1:
            d.note(f"read.properties.{p}", f"`{p}` ← `{props[p]}` matched by words only: check")
    # tags
    if f.tag_prop:
        tag_member = next((n for n, s in members(item_shape).items() if norm(n) in ("tags", "tagset", "taglist")
                           and tag_shape(s)), None)
        if tag_member:
            d.roles["tag_kind"] = tag_shape(members(item_shape)[tag_member])
            props[f.tag_prop] = tags_read(d.roles["tag_kind"], f"{base}.{tag_member}")
            d.roles["tags_in_item"] = True
        elif r.get("list_tags"):
            top_ = _tags_call(d)
            if top_:
                calls.append(top_[0])
                props[f.tag_prop] = top_[1]
        else:
            d.note(f"read.properties.{f.tag_prop}", "no call reads the tags")
    ident = {}
    for p in f.primary:
        ident[p] = props.get(p) or f"$id.{p}"
        if p in f.served and p not in props:
            props[p] = f"$id.{p}"
    # a name property derived from an ARN / URL identifier
    for p in f.served:
        if p in props or not f.writable(p):
            continue
        der = _from_identifier(d, p)
        if der:
            props[p] = der
            d.note(f"read.properties.{p}", f"`{p}` taken from the identifier ({der}): check")
    created = _created_at(item_shape, base)
    read["calls"] = calls
    read["identifier"] = ident
    read["properties"] = {p: props[p] for p in f.served if p in props}
    if created:
        read["created_at"] = created
    d.roles["read_props"] = props
    d.roles["read_item"] = item_shape
    d.roles["read_as"] = main_as


def _noun_word(d: Draft, op: str) -> str:
    _, noun = split_op(op)
    words = [w for w in tokens(noun) if w not in tokens(d.facts.short)] or tokens(noun)
    return words[0]


def _arn_for(d: Draft) -> str | None:
    return d.roles.get("arn_expr") or ("$arn" if d.roles.get("arn_let") else None)


def _attribute_map(shape: Any, prop: str, type_name: str) -> str | None:
    for name, m in members(shape).items():
        if m.type_name == "map" and m.value.type_name == "string":
            k, _ = best_member(prop, sorted(attribute_keys(m)), type_name)
            if k:
                return f"{name}.{k}"
    return None


def _deleting_states(shape: Any, type_name: str, depth: int = 2) -> tuple[str, list[str]] | None:
    """The object's own state member and its deleting values (``KeyMetadata.KeyState``)."""
    names = {"state", "status", "lifecyclestate"} | {norm(w) + s for w in (type_name, tokens(type_name)[-1])
                                                      for s in ("state", "status")}
    for name, m in members(shape).items():
        if m.type_name == "string" and m.enum and norm(name) in names:
            values = [v for v in m.enum if re.search(r"(?i)pending.?\w*delet|deleting|deleted", v)]
            if values:
                return name, values
    if depth > 1:
        for name, m in members(shape).items():
            if m.type_name == "structure":
                sub = _deleting_states(m, type_name, depth - 1)
                if sub:
                    return f"{name}.{sub[0]}", sub[1]
    return None


def _not_found_code(d: Draft, op: str) -> str | None:
    errors = [e.name for e in op_model(d, op).error_shapes]
    for e in errors:
        if re.search(r"NotFound|^NoSuch|DoesNotExist|NonExistent", e):
            return e
    if service_model(d.service).metadata.get("protocol") == "ec2":
        stem_ = d.facts.primary[0].removesuffix("Id") if d.facts.primary else d.facts.short
        return f"Invalid{stem_}ID.NotFound"
    shapes = service_model(d.service).shape_names
    for e in ("ResourceNotFoundException", "NotFoundException"):
        if e in shapes:
            return e
    return None


def _tags_call(d: Draft) -> tuple[dict[str, Any], str] | None:
    op = d.roles["list_tags"]
    params, how = ident_member(d, op, arn_expr=None)
    if not how:
        params, how = ident_member(d, op, arn_expr=_use_arn_let(d))
    if not how:
        d.note("read.properties", f"`{op}` takes no member naming the object (tags)")
        return None
    tags_as = d.roles.setdefault("tags_as", "tagset")
    model = op_model(d, op)
    pages = service_data(d.service, "paginators-1").get("pagination", {})
    out = model.output_shape
    tname = next((n for n, s in members(out).items() if tag_shape(s)), None)
    if not tname:
        d.note("read.properties", f"`{op}` answers no tag list or map")
        return None
    kind = tag_shape(members(out)[tname])
    d.roles["tag_kind"] = kind
    call: dict[str, Any] = {"op": op, "params": params}
    if op in pages and pages[op].get("result_key") == tname:
        call["items"] = tname
        expr = tags_read(kind, tags_as)
    else:
        expr = tags_read(kind, f"{tags_as}.{tname}")
    call["as"] = tags_as
    return call, expr


def _from_identifier(d: Draft, prop: str) -> str | None:
    f = d.facts
    if len(f.primary) != 1 or prop in f.primary:
        return None
    p = f.primary[0]
    if norm(prop) not in (norm(f.short) + "name", "name"):
        return None
    if norm(p).endswith("arn"):
        return f"$last_segment(id.{p}, ':')"
    if norm(p).endswith("url"):
        return f"$last_segment(id.{p}, '/')"
    return None


def _created_at(shape: Any, base: str, depth: int = 2) -> str | None:
    for name, m in members(shape).items():
        if re.fullmatch(r"(?i)(creat\w*(date|time|timestamp|at|on))", name):
            if m.type_name == "timestamp":
                return f"$epoch({base}.{name})"
            if m.type_name == "long":
                return f"$epoch_ms({base}.{name})"
    if depth > 1:  # one structure down (KMS KeyMetadata.CreationDate)
        for name, m in members(shape).items():
            if m.type_name == "structure":
                sub = _created_at(m, f"{base}.{name}", depth - 1)
                if sub:
                    return sub
    for name, m in members(shape).items():  # an attribute map key
        if m.type_name == "map":
            key = next((k for k in sorted(attribute_keys(m)) if re.fullmatch(r"Creat\w*(Date|Time|Timestamp)", k)),
                       None)
            if key:
                return f"$epoch({base}.{name}.{key})"
    return None


def _update(d: Draft) -> None:
    f, r = d.facts, d.roles
    create_perms = {o for _, ops in d.handler_ops.get("create", []) for o in ops}
    skip = {r.get("create"), r.get("delete"), r.get("tag"), r.get("untag"), r.get("read")}
    ops = [o for _, os in d.handler_ops.get("update", []) for o in os
           if o not in skip and split_op(o)[0] in UPDATE_VERBS and not LIST_TAG_OPS.match(o)]
    ops = list(dict.fromkeys(ops))
    covered: set[str] = set()
    entries: list[dict[str, Any]] = []
    mutable = [p for p in f.served if f.mutable(p)]
    in_create = r.get("create_props", set())
    arn_expr = _arn_for(d)
    consumed: set[str] = set()
    # Enable/Disable pairs → one boolean property
    for op in ops:
        verb, noun = split_op(op)
        if verb != "Enable" or f"Disable{noun}" not in ops:
            continue
        prop = next((p for p in mutable if p not in covered and (
            norm(p) in (norm("Enable" + noun), norm(noun + "Enabled"))
            or (norm(noun) == norm(f.short) and norm(p) == "enabled"))), None)
        if not prop:
            continue
        idp, how = ident_member(d, op, arn_expr=arn_expr)
        if not how:
            continue
        entry = {"covers": [prop], "call": [
            {"op": op, "params": idp, "when": f"$patch.{prop} == `true`"},
            {"op": f"Disable{noun}", "params": idp, "when": f"$patch.{prop} == `false`"}]}
        _after_create(d, entry, [prop], op, create_perms | ({op} if f"Disable{noun}" in create_perms else set()),
                      in_create)
        entries.append(entry)
        covered.add(prop)
        consumed.update({op, f"Disable{noun}"})
        d.why(f"update: `{op}`/`Disable{noun}` for the boolean `{prop}`")
    for op in ops:
        if op in consumed:
            continue
        verb, noun = split_op(op)
        if verb == "Delete" and f"Put{noun}" in ops:
            continue  # the unset of a Put
        model = op_model(d, op)
        ins = members(model.input_shape)
        idp, how = ident_member(d, op, arn_expr=arn_expr)
        if not how:
            continue
        id_members = set(idp)
        names = [n for n in ins if n not in id_members and n != "DryRun"]
        entry: dict[str, Any]
        split: list[dict[str, Any]]
        if {"AttributeName", "AttributeValue"} <= set(ins):  # one attribute per call
            keys = doc_names(ins["AttributeName"]) | attribute_keys(_attr_map_of(d))
            props = [p for p in mutable if p not in covered and any(match_level(p, k, f.short) >= 2 for k in keys)]
            if not props:
                continue
            entry = {"covers": props, "per_property": True,
                     "call": {"op": op, "params": {**idp, "AttributeName": "$name", "AttributeValue": "$value"}}}
            d.why(f"update: `{op}` one property per call (AttributeName/AttributeValue)")
            split = [entry]
        else:
            params = dict(idp)
            props = []
            by_prop: dict[str, str] = {}  # property → its member (for a per-attribute split)
            for n in names:
                shape = ins[n]
                keys = attribute_keys(shape) if shape.type_name == "map" and shape.value.type_name == "string" \
                    else set()
                if keys:
                    keys |= attribute_keys(_attr_map_of(d))
                    packed = [p for p in mutable if p not in covered and any(match_level(p, k, f.short) >= 2
                                                                              for k in keys)]
                    if packed:
                        params[n] = {"$pack": packed}
                        props += packed
                    continue
                prop = next((p for p in mutable if p not in covered and p not in props
                             and match_level(p, n, f.short) >= 2), None)
                if not prop:
                    continue
                props.append(prop)
                by_prop[prop] = n
                if shape.type_name == "structure" and list(shape.members) == ["Value"]:
                    params[n] = {"Value": f"$to_bool(props.{prop})" if shape.members["Value"].type_name == "boolean"
                                 else f"$props.{prop}"}
                else:
                    c = r.setdefault("codecs", {}).get(prop) or codec_for(f, prop, shape.type_name)
                    if c:
                        r["codecs"][prop] = c
                    params[n] = f"$wire.{prop}" if c else f"$props.{prop}"
            if not props:
                continue
            for req in model.input_shape.required_members:
                if req not in params:
                    params[req] = f"{TODO}: required {req}"
                    d.note(f"update[{len(entries)}]", f"`{op}` requires `{req}`")
            one_at_a_time = re.search(r"(?i)only (modify|change|set|update) one attribute|one attribute at a time",
                                      html_text(model.documentation)) and len(by_prop) == len(props) > 1
            if one_at_a_time:  # one entry per property, in the API's order
                split = [{"covers": [p], "call": {"op": op, "params": {
                    **{k: v for k, v in params.items() if k not in by_prop.values()}, by_prop[p]: params[by_prop[p]]}}}
                    for p in props]
                d.why(f"update: `{op}` one entry per property (its documentation: one attribute at a time)")
            else:
                split = [{"covers": props, "call": {"op": op, "params": params}}]
                d.why(f"update: `{op}` for {', '.join(props)}")
            unset = f"Delete{noun}" if verb == "Put" and f"Delete{noun}" in ops else None
            if unset:
                uparams, uhow = ident_member(d, unset, arn_expr=arn_expr)
                if uhow:
                    for entry in split:
                        entry["unset"] = {"op": unset, "params": uparams}
                    d.why(f"update: `{unset}` unsets what `{op}` sets")
        for entry in split:
            _after_create(d, entry, entry["covers"], op, create_perms, in_create)
            _sibling_retry(d, entry)
            entries.append(entry)
            covered.update(entry["covers"])
            if "unset" not in entry and "per_property" not in entry:
                d.note(f"update[{len(entries) - 1}]", f"`{op}`: what does removing {', '.join(entry['covers'])} "
                       "send? (registry default, `cleared`, or an `unset` call)")
            elif "per_property" in entry:
                d.note(f"update[{len(entries) - 1}]", "per_property: the `cleared` value of each attribute")
    _put_updates(d, entries, covered, mutable)
    for e in entries:
        if isinstance(e["call"], list):
            d.note(f"update[{entries.index(e)}]", "enable/disable pair: call order and the other covered "
                   "properties' constraints (state preconditions)")
    if entries:
        d.mapping["update"] = entries
    d.roles["covered"] = covered


def _put_updates(d: Draft, entries: list[dict[str, Any]], covered: set[str], mutable: list[str]) -> None:
    """A Put create call the update handler also makes (SSM PutParameter): one entry for the
    mutable properties no other entry covers, the create's parameters with Overwrite."""
    op = d.roles.get("create")
    if not op or split_op(op)[0] != "Put" or op not in {o for _, os in d.handler_ops.get("update", []) for o in os}:
        return
    props = [p for p in mutable if p not in covered and p in d.roles.get("create_props", set())]
    if not props:
        return
    create = d.mapping["create"]["call"]["params"]
    params = {k: v for k, v in create.items() if not (isinstance(v, str) and ("tags" in v or v.startswith(TODO)))}
    ins = members(op_model(d, op).input_shape)
    flag = next((n for n, s in ins.items() if s.type_name == "boolean" and norm(n) in ("overwrite", "replace")),
                None)
    if flag:
        params[flag] = True
    entries.append({"covers": props, "call": {"op": op, "params": params}})
    covered.update(props)
    d.why(f"update: `{op}` again (the update handler's Put), the create's parameters" + (f" + {flag}" if flag else ""))
    d.note(f"update[{len(entries) - 1}]", f"`{op}` as the update: it sends every covered property (unset ones "
           "reset?) and may refuse members on overwrite (tags); check")


def _attr_map_of(d: Draft) -> Any:
    op = d.roles.get("read")
    if not op:
        return None
    for _, m in members(op_model(d, op).output_shape).items():
        if m.type_name == "map":
            return m
    return None


def _after_create(d: Draft, entry: dict[str, Any], props: list[str], op: str, create_perms: set[str],
                  in_create: set[str]) -> None:
    if op in create_perms and any(p not in in_create for p in props):
        entry["after_create"] = True
        d.why(f"update: `{op}` runs after create (the create handler calls it; {', '.join(props)} not in the "
              "create call)")
    elif any(p not in in_create for p in props):
        d.note(f"update[{op}]", f"{', '.join(p for p in props if p not in in_create)} are set neither by the "
               "create call nor after it (the create handler does not call " + op + "): after_create?")


def _sibling_retry(d: Draft, entry: dict[str, Any]) -> None:
    """Copy a sibling mapping's retry on the same kind of after-create call (EC2's settling)."""
    if not entry.get("after_create") or isinstance(entry["call"], list):
        return
    verb = split_op(entry["call"]["op"])[0]
    for path, doc in siblings(d):
        for e in doc.get("update") or []:
            calls = e.get("call") if isinstance(e.get("call"), list) else [e.get("call") or {}]
            for c in calls:
                if e.get("after_create") and c.get("retry") and split_op(c.get("op", ""))[0] == verb:
                    entry["call"]["retry"] = dict(c["retry"])
                    d.why(f"update: retry copied from {path} ({c['op']} after create)")
                    return


@functools.cache
def _siblings(service: str, exclude: str) -> tuple[tuple[str, dict[str, Any]], ...]:
    out = []
    for path in sorted(MAPPINGS.glob("AWS/*/*.yaml")):
        doc = yaml.safe_load(path.read_text("utf-8"))
        if doc.get("service") == service and doc.get("type") != exclude:
            out.append((path.relative_to(MAPPINGS).as_posix(), doc))
    return tuple(out)


def siblings(d: Draft) -> tuple[tuple[str, dict[str, Any]], ...]:
    return _siblings(d.service, f"aws:{d.facts.type_name}")


def _delete(d: Draft) -> None:
    op = d.roles.get("delete")
    if not op:
        d.mapping["delete"] = {"op": f"{TODO}: the delete operation", "params": {}}
        return
    params, how = ident_member(d, op, arn_expr=_arn_for(d))
    if not how:
        d.note("delete", f"`{op}` takes no member naming the object: write its parameters")
    model = op_model(d, op)
    for req in model.input_shape.required_members:
        if req not in params:
            params[req] = f"{TODO}: required {req}"
            d.note("delete", f"`{op}` requires `{req}`")
    call: dict[str, Any] = {"op": op, "params": params}
    busy = [e.name for e in model.error_shapes if re.search(r"InvalidState", e.name)]
    if busy:
        call["errors"] = {busy[0]: "OperationInProgress"}
        d.note("delete", f"`{busy[0]}` on {op} taken as busy (retried); check it never means \"gone\"")
    d.mapping["delete"] = call


def _tags(d: Draft) -> None:
    f, r = d.facts, d.roles
    if not f.tag_prop or f.tag_prop not in f.served:
        return
    arn_expr = _arn_for(d)
    tag, untag = r.get("tag"), r.get("untag")
    if not tag:
        d.note("tags", "no tag operation in tagging.permissions")
        return
    tparams, how = ident_member(d, tag, arn_expr=None)
    if not how:
        tparams, how = ident_member(d, tag, arn_expr=_use_arn_let(d) or arn_expr)
    if not how:
        d.note("tags", f"`{tag}` takes no member naming the object")
    tin = members(op_model(d, tag).input_shape)
    if re.match(r"Put\w*Tagging$", tag):  # whole-set API
        tmember = next(iter(n for n in tin if n not in tparams), None)
        tparams[tmember or "Tagging"] = {"TagSet": "$tags_kv"}
        tags: dict[str, Any] = {"replace": {"op": tag, "params": tparams}}
        if untag:
            uparams, _ = ident_member(d, untag, arn_expr=_arn_for(d))
            tags["clear"] = {"op": untag, "params": uparams}
        d.mapping["tags"] = tags
        d.why(f"tags: whole-set API `{tag}` (replace/clear)")
        return
    tmember = next((n for n in tin if n not in tparams and tag_shape(tin[n])), None)
    if tmember:
        tparams[tmember] = tags_value(tag_shape(tin[tmember]))
    else:
        d.note("tags.tag", f"`{tag}` has no tag list or map member")
    tags = {"tag": {"op": tag, "params": tparams}}
    if untag:
        uparams, _ = ident_member(d, untag, arn_expr=_arn_for(d))
        uin = members(op_model(d, untag).input_shape)
        kmember = next((n for n in uin if n not in uparams and uin[n].type_name == "list"), None)
        if kmember and uin[kmember].member.type_name == "string":
            uparams[kmember] = "$keys"
        elif kmember and tag_shape(uin[kmember]):
            uparams[kmember] = "$keys[].{Key: @}"
        else:
            d.note("tags.untag", f"`{untag}`: which member takes the keys?")
        tags["untag"] = {"op": untag, "params": uparams}
    else:
        d.note("tags.untag", "no untag operation in tagging.permissions")
    d.mapping["tags"] = tags


def _list(d: Draft) -> None:
    f, r = d.facts, d.roles
    op = r.get("list")
    if not op:
        d.note("list", "no list operation in the list handler")
        return
    model = op_model(d, op)
    pages = service_data(d.service, "paginators-1").get("pagination", {})
    result = pages.get(op, {}).get("result_key")
    result = result[0] if isinstance(result, list) else result
    lname, item = list_member(model.output_shape, d, op)
    items = result or lname
    if not items:
        d.note("list", f"`{op}` answers no list")
        return
    item = members(model.output_shape)[items].member if items in members(model.output_shape) else item
    lst: dict[str, Any] = {"call": {"op": op, "items": items}}
    handler = ((f.schema.get("handlers") or {}).get("list") or {}).get("handlerSchema") or {}
    if handler.get("required"):
        d.note("list", f"the list handler needs {handler['required']}: a `children_of` selector")
    if op == r.get("read") and "items" in (d.mapping["read"]["calls"][0]):
        lst["as"] = r["read_as"]
        d.why("list: the read call itself, each item bound as the read's result (`as`)")
    elif item is not None and item.type_name == "string":
        lst["identifier"] = {f.primary[0]: "$item"}
    else:
        idents = {}
        for p in f.primary:
            path, _ = find_path(item, p, f.short, depth=1)
            idents[p] = f"$item.{path}" if path else f"{TODO}: {p} of a listed item"
        lst["identifier"] = idents
    if r.get("default_member"):
        lst["where"] = f"$!(item.{r['default_member']})"
    ins = members(model.input_shape)
    if "Filters" in ins:
        doc = html_text(ins["Filters"].documentation)
        params: dict[str, Any] = {}
        ident_in_item = find_path(item, f.primary[0], f.short, depth=1)[0] if f.primary and item is not None \
            else None
        fname = kebab(ident_in_item or f.primary[0]) if f.primary else None
        if fname and fname in doc:
            params["by_ids"] = {"Filters": [{"Name": fname, "Values": f"$ids[].{f.primary[0]}"}]}
        if "tag:" in doc:
            params["by_owner"] = {"Filters": EC2_BY_OWNER}
        if params:
            lst["params"] = params
            d.why(f"list: server-side filters on `{op}` ({', '.join(params)})")
    if f.tag_prop and not r.get("tags_in_item") and r.get("tags_as") and "by_owner" not in lst.get("params", {}):
        lst["tag_reads"] = [r["tags_as"]]
        if d.service in RESOURCE_POLICY_SERVICES:
            lst["unreadable"] = [r["tags_as"]]
            d.note("list.unreadable", f"{d.service} objects can carry a resource policy hiding them: check")
    d.mapping["list"] = lst


def _lookup(d: Draft) -> None:
    """A natural-key lookup when the identity is provider-assigned and some handler operation
    turns the name into the identifier (SQS GetQueueUrl)."""
    f, r = d.facts, d.roles
    if r.get("identity") != "provider" or len(f.primary) != 1:
        return
    name = next((p for p in f.served if p in f.create_only and f.writable(p)
                 and norm(p) in (norm(f.short) + "name", "name")), None)
    if not name:
        return
    seen = {o for os in d.handler_ops.values() for _, ops in os for o in ops}
    for op in sorted(seen):
        if split_op(op)[0] != "Get" or op == r.get("read"):
            continue
        model = op_model(d, op)
        req = model.input_shape.required_members
        out_path, _ = find_path(model.output_shape, f.primary[0], f.short, depth=1)
        member, _ = best_member(name, members(model.input_shape), f.short)
        if out_path and member and set(req) <= {member}:
            d.mapping["lookup"] = {"call": {"op": op, "params": {member: f"$key.{name}"}},
                                   "identifier": {f.primary[0]: f"$out.{out_path}"}}
            d.note("lookup", f"natural key `{name}` through `{op}` (find_by_natural_key without listing): check")
            return


def _codecs_and_order(d: Draft) -> None:
    codecs = d.roles.get("codecs") or {}
    used = {p for p in codecs if p in d.facts.served}
    if used:
        m = d.mapping
        ordered = {"format": m["format"], "type": m["type"], "service": m["service"],
                   "codecs": {p: codecs[p] for p in d.facts.served if p in used}}
        ordered.update({k: v for k, v in m.items() if k not in ordered})
        d.mapping = ordered
        d.why(f"codecs: {', '.join(f'{p}: {c}' for p, c in ordered['codecs'].items())} (schema type vs API type)")
    if "let" in d.mapping:  # let before create, as the hand-written files
        m = d.mapping
        order = ["format", "type", "service", "codecs", "let"]
        d.mapping = {**{k: m[k] for k in order if k in m}, **{k: v for k, v in m.items() if k not in order}}


def _unmapped(d: Draft) -> None:
    f, r = d.facts, d.roles
    in_create = r.get("create_props", set())
    covered = r.get("covered", set())
    read = r.get("read_props", {})
    for p in f.served:
        if p == f.tag_prop:
            continue
        why = []
        if f.writable(p) and p not in in_create and p not in covered:
            why.append("not sent (neither the create call nor an update entry)")
        if f.mutable(p) and p not in covered:
            why.append("no update entry (create-only in practice)")
        if p not in read and p not in f.write_only:
            why.append("not read back")
        if why:
            d.unmapped[p] = "; ".join(why)
    if d.unmapped:
        d.note("served", f"{len(d.unmapped)} properties not (fully) mapped: "
               + ", ".join(sorted(d.unmapped)) + " (report § Unmapped)")


# --------------------------------------------------------------------------- x-permissions


def mapping_ops(mapping: Mapping[str, Any]) -> list[str]:
    """Every operation a mapping calls (calls, waits, for_each sources, lookup), in order."""
    out: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            if isinstance(node.get("op"), str) and not node["op"].startswith(TODO):
                out.append(node["op"])
            for k, v in node.items():
                if not str(k).startswith("x-"):
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(mapping)
    return list(dict.fromkeys(out))


def _authorized(d: Draft, op: str) -> list[str]:
    doc = reference(d.prefix)
    if not doc:
        return [f"{d.prefix}:{op}"]
    for o in doc.get("Operations") or []:
        if o["Name"] == op and any(s.get("Name") == d.service for s in o.get("SDK") or []):
            return [f"{a['Service']}:{a['Name']}" for a in o.get("AuthorizedActions") or []]
    return [f"{d.prefix}:{op}"]


def _unserved_owner(d: Draft, action: str) -> str | None:
    """The unserved property an action is about (``PutDataProtectionPolicy`` → DataProtectionPolicy)."""
    f = d.facts
    name = action.split(":", 1)[1]
    _, noun = split_op(name)
    noun_n = stem_norm(noun)
    short_n = stem_norm(f.short)
    if noun_n == short_n:  # the object itself (TagLogGroup), not a property
        return None
    if noun_n.startswith(short_n):
        noun_n = noun_n[len(short_n):]
    if len(noun_n) < 4:
        return None
    for p in f.props:
        if p in f.served or p in f.read_only:
            continue
        pn = stem_norm(p)
        if pn.startswith(noun_n) or pn.endswith(noun_n) or (noun_n.startswith(pn) and len(pn) >= 6):
            return p
    return None


def _not_served(p: str) -> str:
    return f"{p} {'are' if p.endswith('s') and not p.endswith('ss') else 'is'} not served"


def _permissions(d: Draft) -> None:
    f, r = d.facts, d.roles
    xp: dict[str, Any] = {}
    found = arn_format(d)
    if found:
        rtype, fmt, variables = found
        binding = {}
        for v in variables:
            p = next((p for p in f.primary if match_level(v, p, f.short) >= 2), None)
            q = next((q for q in f.served if f.writable(q) and match_level(v, q, f.short) >= 2), None)
            if p and f.writable(p):
                binding[v] = f"$id.{p} || props.{p}"
            elif p:
                binding[v] = f"$id.{p}"
            elif q:
                der = _from_identifier(d, q)
                binding[v] = f"$id.{f.primary[0]} && {der[1:]} || props.{q}" if der else f"$props.{q}"
            else:
                binding[v] = f"{TODO}: {v}"
                d.note("x-permissions.arn", f"ARN variable `{v}` of {rtype}: from which property?")
        xp["arn"] = {rtype: binding}
    else:
        xp["arn"] = {f"{d.prefix}:{TODO}": {}}
    ops = mapping_ops(d.mapping)
    produced: set[str] = set()
    calls: dict[str, Any] = {}
    related: list[dict[str, Any]] = []
    tagging = set((f.schema.get("tagging") or {}).get("permissions") or [])
    role_served = any("role" in p.lower() for p in f.served if f.writable(p))
    for op in ops:
        acts = _authorized(d, op)
        own = f"{d.prefix}:{op}" if f"{d.prefix}:{op}" in acts else (acts[0] if acts else f"{d.prefix}:{op}")
        produced.add(own)
        classes: dict[str, Any] = {}
        for a in acts:
            if a == own:
                continue
            owner = _unserved_owner(d, a)
            q = next((q for q in f.served if f.writable(q) and q != f.tag_prop
                      and norm(q) in norm(a.split(":", 1)[1])), None)
            if a in tagging and op == r.get("create") and r.get("tags_on_create"):
                classes[a] = "always"
            elif a == "iam:PassRole" and not role_served:
                classes[a] = "never"
            elif q:
                classes[a] = {"when": f"$props.{q}"}
            elif owner:
                classes[a] = "never"
            else:
                classes[a] = f"{TODO}: always | never | {{when: …}}"
                d.note(f"x-permissions.calls.{op}", f"{op} also authorizes `{a}`: classify it")
            if classes.get(a) == "always" or isinstance(classes.get(a), dict):
                produced.add(a)
        if classes:
            calls[op] = classes
        if op == r.get("create"):
            related += _related(d, own, found[0] if found else None)
    if related:
        xp["related"] = related
    if calls:
        xp["calls"] = calls
    cfn = {a for acts in handler_actions(f.schema).values() for a in acts} | tagging
    dismissed = {}
    for a in sorted(cfn - produced):
        owner = _unserved_owner(d, a)
        if owner:
            dismissed[a] = _not_served(owner)
        else:
            dismissed[a] = f"{TODO}: why the mapping never needs it"
    if any(v.startswith(TODO) for v in dismissed.values()):
        d.note("x-permissions.dismissed", "CloudFormation handler permissions the mapping does not produce: say "
               "why (or serve what needs them)")
    if dismissed:
        xp["dismissed"] = dismissed
    beyond = {a: f"{TODO}: why CloudFormation's handlers do not need it" for a in sorted(produced - cfn)}
    if beyond:
        xp["beyond_cfn"] = beyond
        d.note("x-permissions.beyond_cfn", "actions the mapping needs that the CloudFormation handlers do not list")
    d.mapping["x-permissions"] = xp
    d.policy = _policy(d, cfn | produced, found)


def _related(d: Draft, action: str, own_type: str | None) -> list[dict[str, Any]]:
    """Other resource types the create action is authorized on, bound by a served property
    (``ec2:vpc`` ← VpcId)."""
    doc = reference(d.prefix)
    if not doc:
        return []
    spec = next((a for a in doc.get("Actions") or [] if f"{d.prefix}:{a['Name']}" == action), None)
    resources = {r["Name"]: r for r in doc.get("Resources") or []}
    out = []
    for entry in (spec or {}).get("Resources") or []:
        rtype = f"{d.prefix}:{entry['Name']}"
        if rtype == own_type or entry["Name"] not in resources:
            continue
        fmts = resources[entry["Name"]].get("ARNFormats") or []
        variables = [v for v in re.findall(r"\$\{(\w+)\}", fmts[0] if fmts else "")
                     if v not in ("Partition", "Region", "Account")]
        binding = {}
        for v in variables:
            q = next((q for q in d.facts.served if d.facts.writable(q) and norm(q) == norm(v)), None)
            if not q:
                break
            binding[v] = f"$props.{q}"
        if binding and len(binding) == len(variables):
            out.append({"type": rtype, "arn": binding, "actions": [action]})
    return out


def _policy(d: Draft, actions: set[str], found: tuple[str, str, list[str]] | None) -> list[dict[str, Any]]:
    """The runner statements for the test-infra PR: one per resource scope."""
    resource = "*"
    if found:
        resource = re.sub(r"\$\{(\w+)\}", lambda m: {"Partition": "${aws:partition}", "Region": "*",
                                                    "Account": "${aws:account}"}.get(m.group(1), "bdzt*"), found[1])
    own = sorted(a for a in actions if a.startswith(d.prefix + ":"))
    other = sorted(a for a in actions if not a.startswith(d.prefix + ":"))
    out = [{"actions": own, "resource": resource,
            "note": "name variables scoped to bdzt*; provider-assigned ids cannot be scoped (use aws:ResourceTag)"}]
    if other:
        out.append({"actions": other, "resource": "*", "note": "other services: scope by hand"})
    return out


# --------------------------------------------------------------------------- samples and scenarios


def _placeholder(f: Facts, prop: str, *, name: str = "{name}") -> Any:
    node = resolve_ref(f.props.get(prop, {}), f.schema)
    t = f.ptype(prop)
    if isinstance(node, Mapping) and node.get("enum"):
        return node["enum"][0]
    if t == "boolean":
        return False
    if t in ("integer", "number"):
        lo = node.get("minimum") if isinstance(node, Mapping) else None
        return int(lo) if isinstance(lo, (int, float)) and lo > 0 else 1
    if t == "string":
        if "cidr" in prop.lower():
            return "10.42.1.0/24"
        if norm(prop).endswith("name") or prop in f.primary:
            return name
        return f"{TODO}: {prop}"
    return f"{TODO}: {prop} ({t})"


def _other_value(f: Facts, prop: str, value: Any) -> Any:
    node = resolve_ref(f.props.get(prop, {}), f.schema)
    if isinstance(node, Mapping) and len(node.get("enum") or []) > 1:
        return node["enum"][1]
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        hi = node.get("maximum") if isinstance(node, Mapping) else None
        return value + 1 if not isinstance(hi, (int, float)) or value + 1 <= hi else value - 1
    if isinstance(value, str) and "cidr" in prop.lower():
        return "10.42.2.0/24"
    if isinstance(value, str) and not value.startswith(TODO):
        return value + "-r"
    return f"{TODO}: another {prop}"


@functools.cache
def sample_types() -> dict[str, str]:
    """Types with a samples file: ``VpcId`` → aws:AWS::EC2::VPC (the primary identifier)."""
    out = {}
    for path in sorted(SAMPLES.glob("AWS/*/*.yaml")):
        t = yaml.safe_load(path.read_text("utf-8")).get("type", "")
        stem_name = t.removeprefix("aws:").lower().replace("::", "-")
        pinned = UPSTREAM / f"{stem_name}.json"
        if pinned.is_file():
            schema = json.loads(pinned.read_text("utf-8"))
            for p in top(schema.get("primaryIdentifier")):
                out.setdefault(p, t)
        out.setdefault(t.split("::")[-1] + "Id", t)
    return out


def _samples(d: Draft) -> None:
    f = d.facts
    s: dict[str, Any] = {"type": f"aws:{f.type_name}"}
    roles = []
    if f.tag_prop and "tags" in d.mapping:
        roles.append("tagged")
    if d.roles.get("identity") == "derived":
        roles.append("derived")
    if roles:
        s["roles"] = roles
    needs: dict[str, Any] = {}
    sample: dict[str, Any] = {}
    names = [p for p in f.served if f.writable(p) and p != f.tag_prop]
    wanted = [p for p in names if p in f.required or (p in f.primary and f.writable(p))
              or (p in f.create_only and norm(p).endswith("name"))]
    for p in names:
        if p in wanted:
            continue
        if p in f.create_only and f.ptype(p) == "string" and "cidr" in p.lower():
            wanted.append(p)
    for p in [p for p in names if p in wanted]:
        target = sample_types().get(p) if norm(p).endswith("id") else None
        if target:
            key = _as_name(tokens(target.split("::")[-1])[-1])
            needs[key] = {"sample": target}
            sample[p] = "{" + f"{key}.{p}" + "}"
        else:
            sample[p] = _placeholder(f, p)
    rank = {"integer": 0, "number": 0, "string": 1, "boolean": 2}  # a number changes most safely
    upd = min((p for p in names if f.mutable(p) and p in d.roles.get("covered", set()) and f.ptype(p) in rank),
              key=lambda p: (rank[f.ptype(p)], names.index(p)), default=None)
    if upd and upd not in sample:
        sample[upd] = _placeholder(f, upd)
    if needs:
        s["needs"] = needs
    s["sample"] = sample
    if upd:
        s["update"] = {upd: _other_value(f, upd, sample[upd])}
    rep = next((p for p in names if p in f.create_only and p in sample and isinstance(sample[p], str)
                and not sample[p].startswith("{" + "vpc")), None)
    rep = rep or next((p for p in names if p in f.create_only and p in sample), None)
    if rep:
        s["replace"] = {rep: _other_value(f, rep, sample[rep])}
    drift, verify = _drift_and_verify(d, upd, sample, s.get("update", {}))
    if drift:
        s["drift"] = drift
    if verify:
        s["verify"] = verify
    s["x-draft"] = ["values are placeholders: make them valid for AWS (and Floci)",
                    "drift: an out-of-band change through the update call, then the expected plan"]
    d.samples = s


def _drift_and_verify(d: Draft, upd: str | None, sample: dict[str, Any], update: dict[str, Any]
                      ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    f, r = d.facts, d.roles
    id_place = {p: "{id." + p + "}" for p in f.primary}

    def concrete(params: Any, values: Mapping[str, Any]) -> Any:
        """The call's parameters with the sample's values: ``$id.P`` → ``{id.P}``, a property →
        its value (``values`` first, then the sample's), anything else dropped."""
        if isinstance(params, Mapping):
            out = {k: concrete(v, values) for k, v in params.items()}
            return {k: v for k, v in out.items() if v is not None}
        if isinstance(params, list):
            return [v for v in (concrete(v, values) for v in params) if v is not None]
        if not isinstance(params, str) or not params.startswith("$"):
            return params
        m = re.fullmatch(r"\$(?:to_bool\()?(id|props|wire|patch)\.(\w+)\)?", params)
        if not m:
            return None
        kind, p = m.groups()
        if kind == "id":
            return id_place.get(p)
        if p in values:
            return values[p]
        if p in f.primary:
            return id_place.get(p)
        return sample.get(p)

    drift: list[dict[str, Any]] = []
    verify: dict[str, Any] = {}
    read_call = (d.mapping.get("read") or {}).get("calls", [{}])[0]
    entry = next((e for e in d.mapping.get("update") or [] if upd in e["covers"]), None)
    if entry and upd and not isinstance(entry["call"], list) and "per_property" not in entry:
        call = entry["call"]
        value = _other_value(f, upd, sample.get(upd))  # out of band: neither the sample nor the update
        if value == update.get(upd):
            value = _other_value(f, upd, value)
        c = (r.get("codecs") or {}).get(upd)
        wire = (str(value).lower() if isinstance(value, bool) else str(value)) if c in ("int_string", "bool_string") \
            else value
        params = concrete({k: v for k, v in call["params"].items()
                           if not (isinstance(v, Mapping) and "$pack" in v)}, {upd: wire})
        packed = next((k for k, v in call["params"].items() if isinstance(v, Mapping) and "$pack" in v), None)
        if packed:
            params[packed] = {upd: wire}
        drift.append({"calls": [{"service": d.service, "op": call["op"], "params": params}]})
    if read_call.get("op") and not str(read_call["op"]).startswith(TODO):
        rparams = concrete(read_call.get("params") or {}, {})
        expr = (r.get("read_props") or {}).get(upd or "", "")
        path = _verify_path(d, expr, read_call)
        if upd and path:
            value = update.get(upd)
            c = (r.get("codecs") or {}).get(upd)
            if c in ("int_string", "bool_string"):
                value = str(value).lower() if isinstance(value, bool) else str(value)
            verify["update"] = [{"call": {"service": d.service, "op": read_call["op"], "params": rparams},
                                 "expect": {path: value}}]
    tags_call = next((c for c in (d.mapping.get("read") or {}).get("calls", [])
                      if c.get("as") == r.get("tags_as")), None)
    marker = {"buldoz:stack": "{stack}", "buldoz:address": "subject"}
    if f.tag_prop and (tags_call or r.get("tags_in_item")):
        call = tags_call or read_call
        expr = (r.get("read_props") or {}).get(f.tag_prop, "")
        inner = re.search(r"\(([^,()]+)", expr)
        path = inner.group(1) if inner else ""
        alias = call.get("as", "")
        path = path[len(alias) + 1:] if path.startswith(alias + ".") else ("" if path == alias else path)
        if "items" in call and not path:
            path = call["items"]
        elif "items" in call and call is read_call:
            path = f"{call['items']}[0].{path}"
        if path:
            expect = {}
            for k, v in marker.items():
                if r.get("tag_kind") == "map":
                    expect[f'{path}."{k}"'] = v
                else:
                    expect[f"{path}[?Key=='{k}'].Value | [0]"] = v
            verify["create"] = [{"call": {"service": d.service, "op": call["op"],
                                          "params": concrete(call.get("params") or {}, {})}, "expect": expect}]
    return drift, verify


def _verify_path(d: Draft, expr: str, read_call: Mapping[str, Any]) -> str | None:
    alias = read_call.get("as", "")
    m = re.fullmatch(r"\$([\w.]+)", expr or "")
    if not m or not m.group(1).startswith(alias + "."):
        return None
    path = m.group(1)[len(alias) + 1:]
    return f"{read_call['items']}[0].{path}" if "items" in read_call else path


def _scenarios(d: Draft) -> None:
    """The § 17.5 minimum as data: operation, inputs and the calls the draft predicts."""
    f, r, m = d.facts, d.roles, d.mapping
    sample = {k: v for k, v in d.samples.get("sample", {}).items()}
    ident = {p: _placeholder(f, p, name="jobs") if f.writable(p) else f"{TODO}: a {p}" for p in f.primary}

    def answer(op: str | None) -> dict[str, Any]:
        return {"service": d.service, "op": op or TODO, "response": {"output": f"{TODO}: the {op} answer"}}

    def calls_of(node: Any) -> list[str]:
        return mapping_ops({"x": node})

    out: list[dict[str, Any]] = []
    create_calls = calls_of(m.get("create", {}).get("call"))
    after = [e for e in m.get("update") or [] if e.get("after_create") and any(p in sample for p in e["covers"])]
    tags_read = [r["tags_as"]] if "returns_existing" in m.get("create", {}) else []
    out.append({"name": "create", "operation": "create", "description": f"{TODO}: what it pins",
                "input": {"properties": sample, "tags": "TAGS"},
                "calls": [answer(o) for o in create_calls]
                + [answer(o) for e in after for o in calls_of(e["call"])]
                + [answer(c["op"]) for c in m["read"].get("calls", []) if c.get("as") in tags_read]})
    if all(not str(v).startswith("$out") for v in m.get("create", {}).get("identifier", {}).values()):
        out.append({"name": "plan-identifier", "operation": "plan_identifier",
                    "description": "the identity is known at plan", "input": {"properties": sample}})
    read_ops = [c.get("op") for c in m.get("read", {}).get("calls", [])]
    out.append({"name": "read", "operation": "read", "description": f"{TODO}: what it pins",
                "input": {"identifier": ident}, "calls": [answer(o) for o in read_ops]})
    first = m.get("read", {}).get("calls", [{}])[0]
    code = first.get("not_found") or _not_found_code(d, first.get("op") or "") if first.get("op") and \
        not str(first.get("op")).startswith(TODO) else None
    out.append({"name": "read-not-found", "operation": "read", "description": "the object is gone: NotFound",
                "input": {"identifier": ident},
                "calls": [{"service": d.service, "op": first.get("op") or TODO,
                           "response": {"error": {"code": code or f"{TODO}: the not-found code"}}}]})
    upd = next(iter(d.samples.get("update", {})), None)
    if upd:
        entry = next((e for e in m.get("update") or [] if upd in e["covers"]), {})
        out.append({"name": "update", "operation": "update", "description": f"{TODO}: what it pins",
                    "input": {"identifier": ident, "patch": d.samples["update"], "current": {upd: sample.get(upd)}},
                    "calls": [answer(o) for o in calls_of(entry.get("call"))]})
    rep = next(iter(d.samples.get("replace", {})), None)
    if rep:
        out.append({"name": "update-create-only", "operation": "update",
                    "description": f"{rep} is create-only: Invalid NotUpdatable, nothing sent",
                    "input": {"identifier": ident, "patch": d.samples["replace"], "current": {}}})
    out.append({"name": "delete", "operation": "delete", "description": f"{TODO}: what it pins",
                "input": {"identifier": ident}, "calls": [answer(o) for o in calls_of(m.get("delete"))]})
    tags = m.get("tags") or {}
    if tags:
        tag_ops = calls_of(tags.get("tag") or tags.get("replace"))
        untag_ops = calls_of(tags.get("untag") or tags.get("clear"))
        whole = "replace" in tags
        out.append({"name": "tag", "operation": "tag", "description": f"{TODO}: what it pins",
                    "input": {"identifier": ident, "tags": {"env": "prod"}},
                    "calls": ([answer(o) for o in read_ops] if whole else []) + [answer(o) for o in tag_ops]})
        out.append({"name": "untag", "operation": "untag", "description": f"{TODO}: what it pins",
                    "input": {"identifier": ident, "keys": ["env"]},
                    "calls": ([answer(o) for o in read_ops] if whole else []) + [answer(o) for o in untag_ops]})
    if m.get("list"):
        lst = m["list"]
        per_item = [o for o in read_ops if o != lst["call"]["op"]] if "as" in lst else read_ops
        out.append({"name": "list", "operation": "list", "description": f"{TODO}: what it pins (two items)",
                    "calls": [answer(lst["call"]["op"])] + [answer(o) for o in per_item] * 2})
    d.scenarios = {"path": f"{f.service_name}/{f.short}", "mapping": f"AWS/{f.service_name}/{f.short}.yaml",
                   "x-draft": "skeleton: write the answers (the AWS shapes), the descriptions, and the special "
                              "paths of spec § 17.5 the mapping uses (wait, settle, codecs, absent_if…)",
                   "scenarios": out}


def _overlay(d: Draft) -> None:
    """Curated overlay facts (registry 11 § Overlay files), for the report."""
    f, r = d.facts, d.roles
    timeouts = {h: f"PT{spec['timeoutInMinutes']}M" for h, spec in (f.schema.get("handlers") or {}).items()
                if isinstance(spec, Mapping) and spec.get("timeoutInMinutes") and h in ("create", "update", "delete")}
    natural = [p for p in f.served if p in f.create_only and norm(p) in (norm(f.short) + "name", "name")]
    lst = d.mapping.get("list") or {}
    selectors = ["by_ids", "by_owner"] + (["by_natural_key"] if natural or r.get("identity") == "derived" else []) \
        + ["unowned_since"]
    ov: dict[str, Any] = {
        "identity": {"primary": [[p] for p in f.primary], "location": "regional",
                     "assigned": "derived" if r.get("identity") == "derived" else "provider"},
        "observe": {"bulk": not ((f.schema.get("handlers") or {}).get("list") or {}).get("handlerSchema", {})
                    .get("required"), "list_operation": f"{d.prefix}:{lst.get('call', {}).get('op', TODO)}",
                    "read_operation": f"{d.prefix}:{r.get('read') or TODO}", "selectors": selectors,
                    "tag_filter": "server" if "by_owner" in lst.get("params", {}) else "client"},
    }
    if natural or r.get("identity") == "derived":
        ov["identity"]["natural_key"] = [[p] for p in (natural or f.primary)]
    if f.tag_prop:
        kind = "list_kv"
        ov["ownership"] = {"strategy": "tags", "tag_property": [f.tag_prop], "tag_format": kind,
                           "tag_on_create": bool(r.get("tags_on_create")), "tag_api": "separate"
                           if "tag" in (d.mapping.get("tags") or {}) else "whole_set"}
    if timeouts:
        ov["timeouts"] = timeouts
    api_calls: dict[str, list[str]] = {}
    for part, node in (("create", d.mapping.get("create")), ("read", d.mapping.get("read")),
                       ("delete", d.mapping.get("delete")), ("update:tags", d.mapping.get("tags")),
                       ("update:attributes", d.mapping.get("update")), ("observe", d.mapping.get("list"))):
        ops = mapping_ops({"x": node}) if node else []
        if ops:
            api_calls[part] = [f"{d.prefix}:{o}" for o in ops]
    for e in d.mapping.get("update") or []:
        if e.get("after_create"):
            api_calls.setdefault("create", []).extend(f"{d.prefix}:{o}" for o in mapping_ops({"x": e["call"]})
                                                      if f"{d.prefix}:{o}" not in api_calls["create"])
    ov["api_calls"] = api_calls
    d.overlay = ov


# --------------------------------------------------------------------------- YAML


class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    style = '"' if "'" in data and '"' not in data else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Dumper.add_representer(str, _str)


def flow(value: Any) -> str:
    text = yaml.dump(value, Dumper=_Dumper, default_flow_style=True, sort_keys=False, width=10**9,
                     allow_unicode=True).strip()
    return text[:-4].rstrip() if text.endswith("\n...") else text


def _simple(value: Any, depth: int = 0) -> bool:
    if isinstance(value, Mapping):
        return depth < 3 and all(_simple(v, depth + 1) for v in value.values())
    if isinstance(value, list):
        return depth < 3 and all(_simple(v, depth + 1) for v in value)
    return True


def emit(value: Any, indent: int = 0, comments: Mapping[str, str] | None = None, path: str = "") -> list[str]:
    """Block YAML in the hand-written files' style: flow collections where they fit."""
    comments = comments or {}
    pad = " " * indent
    lines: list[str] = []
    if isinstance(value, Mapping):
        for k, v in value.items():
            key = flow(k)
            here = f"{path}.{k}" if path else str(k)
            note = f"  # x-draft: {comments[here]}" if here in comments else ""
            one = f"{pad}{key}: {flow(v)}"
            if not isinstance(v, (Mapping, list)) or (v in ({}, []) or (_simple(v) and len(one) <= LINE)):
                lines.append(one + note if len(one + note) <= LINE * 2 else one)
            else:
                lines.append(f"{pad}{key}:{note}")
                lines += emit(v, indent + 2, comments, here)
        return lines
    if isinstance(value, list):
        for i, v in enumerate(value):
            here = f"{path}[{i}]"
            one = f"{pad}- {flow(v)}"
            if not isinstance(v, (Mapping, list)) or (_simple(v) and len(one) <= LINE):
                lines.append(one)
            elif isinstance(v, Mapping):
                sub = emit(v, indent + 2, comments, here)
                lines.append(f"{pad}- {sub[0].lstrip()}")
                lines += sub[1:]
            else:
                lines.append(f"{pad}-")
                lines += emit(v, indent + 2, comments, here)
        return lines
    return [pad + flow(value)]


def dump(value: Mapping[str, Any], header: str, comments: Mapping[str, str] | None = None) -> str:
    text = "".join(f"# {line}\n" if line else "#\n" for line in header.splitlines())
    text += "\n".join(emit(value, comments=comments)) + "\n"
    if yaml.safe_load(text) != json.loads(json.dumps(value)):  # the emitter must not change the data
        raise AssertionError("YAML emitter: round trip differs")
    return text


# --------------------------------------------------------------------------- outputs


def mapping_text(d: Draft) -> str:
    f = d.facts
    header = (f"{f.type_name}: DRAFT (scripts/draft_type.py) from {f.source} and botocore {botocore.__version__} "
              f"`{d.service}`.\nComplete every x-draft note and TODO value, then drop them "
              "(docs/plan/aws-coverage.md § Draft generator).")
    comments: dict[str, str] = {}
    for n in d.notes:
        key = n.at.split("[")[0] if n.at.startswith("update[") and not n.at[7:8].isdigit() else n.at
        comments.setdefault(key, n.why[:80] + ("…" if len(n.why) > 80 else ""))
    return dump(d.mapping, header, comments)


def report_text(d: Draft) -> str:
    f = d.facts
    lines = [f"# Draft report: {f.type_name}", "",
             f"Drafted by `scripts/draft_type.py` from `{f.source}` and botocore {botocore.__version__} "
             f"`{d.service}` ({service_model(d.service).metadata.get('protocol')} protocol). "
             f"Served: {len(f.served)} of {len(f.props)} properties"
             + (" (`--served`)." if len(f.served) < len(f.props) else " (full Cloud Control parity)."), "",
             "## Inferred", ""]
    lines += [f"- {w}" for w in d.inferred]
    lines += ["", f"## Left to an agent or a human ({len(d.notes)} x-draft notes)", ""]
    lines += [f"- `{n.at}`: {n.why}" for n in d.notes]
    lines += ["", "Always (spec, plan § What needs an agent or a human): update semantics (`cleared`, unset, "
              "whole-block updates), read assembly and \"not configured\" vs gone, defaults and normalizers, "
              "eventual consistency (`observe.lag`, `settle`), samples AWS accepts, drift calls.", ""]
    if d.unmapped:
        lines += ["## Unmapped properties", "", "| Property | Why |", "|---|---|"]
        lines += [f"| `{p}` | {w} |" for p, w in sorted(d.unmapped.items())]
        lines.append("")
    unserved = [p for p in f.props if p not in f.served and p not in f.read_only]
    if unserved:
        lines += ["## Not served (outside `--served`)", "", ", ".join(f"`{p}`" for p in unserved), ""]
    lines += ["## Curated overlay facts", "", "```yaml", dump(d.overlay, "").rstrip(), "```", "",
              "## Runner policy snippet (test-infra)", "", "```yaml", dump({"statements": d.policy}, "").rstrip(),
              "```", ""]
    return "\n".join(lines)


def outputs(d: Draft) -> dict[str, str]:
    f = d.facts
    rel = f"AWS/{f.service_name}/{f.short}.yaml"
    return {
        f"packages/buldoz-aws/src/buldoz_aws/mappings/{rel}": mapping_text(d),
        f"conformance/aws/samples/{rel}": dump(d.samples, f"{f.type_name}: matrix samples, DRAFT "
                                               "(scripts/draft_type.py): placeholder values"),
        f"conformance/mapping-vectors/scenarios/{f.service_name}/{f.short}.yaml": dump(
            d.scenarios, f"{f.type_name}: vector scenarios skeleton, DRAFT (scripts/draft_type.py); runner: "
            "scripts/record_vectors.py\n(docs/plan/aws-coverage.md § Conformance additions, scenarios as data)"),
        f"docs/plan/aws-coverage/drafts/{f.service_name}-{f.short}.md": report_text(d),
    }


def write(d: Draft, root: Path, *, force: bool = False) -> list[str]:
    written, kept = [], []
    for rel, text in outputs(d).items():
        path = root / rel
        if path.exists() and not force:
            kept.append(rel)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, "utf-8")
        written.append(rel)
    for rel in kept:
        print(f"kept (exists; --force to overwrite): {rel}", file=sys.stderr)
    return written


# the provenance line's botocore version: a refresh moves it in every draft
BOTOCORE_VERSION = re.compile(r"botocore \d+(?:\.\d+)*")


def write_golden(root: Path = GOLDEN) -> list[tuple[str, str | None, str]]:
    """Rewrite the golden drafts; ``(path, old text or None, new text)`` of each file that moved."""
    moved = []
    for type_name in GOLDEN_TYPES:
        for rel, text in outputs(draft(type_name)).items():
            path = root / rel
            old = path.read_text("utf-8") if path.is_file() else None
            if old == text:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, "utf-8")
            moved.append((rel, old, text))
    return moved


def golden_report(moved: list[tuple[str, str | None, str]], root: Path = GOLDEN, *,
                  max_diff_chars: int = 4000) -> str:
    """Markdown for a pull request body: which golden drafts moved, and whether more than
    the botocore version of their provenance line did (that part is worth a review). The
    diffs share ``max_diff_chars`` (the body also holds the input report, and GitHub caps a
    body at 65,536 characters); the pull request's own diff has them whole."""
    import difflib

    base = root.relative_to(ROOT).as_posix()
    lines = ["### Golden drafts", ""]
    if not moved:
        return "\n".join([*lines, f"No golden draft moved (`{base}`).", ""])
    lines += [f"Rewritten by `scripts/draft_type.py --golden` (`{base}`): review them as any golden.", ""]
    content = []
    for rel, old, new in moved:
        if old is None:
            kind = "new file"
        elif BOTOCORE_VERSION.sub("botocore", old) == BOTOCORE_VERSION.sub("botocore", new):
            kind = "botocore version only"
        else:
            kind = "**content**"
            content.append((rel, old, new))
        lines.append(f"- `{rel}`: {kind}")
    budget = max_diff_chars
    for rel, old, new in content:
        diff = "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{rel}", f"b/{rel}",
                                              lineterm=""))
        if len(diff) > budget:
            diff = diff[:max(budget, 0)].rsplit("\n", 1)[0] + "\n… (cut: the pull request's diff has it whole)"
        budget -= len(diff)
        lines += ["", f"<details><summary><code>{rel}</code></summary>", "", "```diff", diff, "```", "",
                  "</details>"]
    return "\n".join([*lines, ""])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("type", nargs="?", help="CloudFormation type, e.g. AWS::SSM::Parameter")
    parser.add_argument("--golden", action="store_true", help="rewrite the golden drafts (GOLDEN_TYPES)")
    parser.add_argument("--golden-report", type=Path, help="with --golden: write what moved as Markdown here")
    parser.add_argument("--out", type=Path, default=ROOT, help="root to write under (default: the repository)")
    parser.add_argument("--force", action="store_true", help="overwrite existing files")
    parser.add_argument("--served", help="comma-separated properties to serve (default: every property)")
    parser.add_argument("--print", action="store_true", help="print the mapping and the report, write nothing")
    parser.add_argument("--batch", help="batch name (recorded in the report)")
    args = parser.parse_args(argv)
    if args.golden:
        if args.type:
            parser.error("--golden drafts GOLDEN_TYPES: no type argument")
        moved = write_golden()
        for rel, _, _ in moved:
            print(f"wrote {GOLDEN.relative_to(ROOT).as_posix()}/{rel}")
        if args.golden_report:
            args.golden_report.write_text(golden_report(moved), "utf-8")
        return 0
    if not args.type:
        parser.error("a CloudFormation type (or --golden)")
    served = [p.strip() for p in args.served.split(",") if p.strip()] if args.served else None
    d = draft(args.type, served)
    if args.batch:
        d.why(f"batch: {args.batch}")
    if args.print:
        texts = outputs(d)
        print(next(iter(texts.values())))
        print(list(texts.values())[-1])
        return 0
    for rel in write(d, args.out, force=args.force):
        print(f"wrote {rel}")
    print(f"{len(d.notes)} x-draft notes, {len(d.unmapped)} unmapped properties", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
