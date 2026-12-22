"""Per-type test samples as data, and which of them run in full
(conformance/aws/test_matrix.py; schema: samples/samples.schema.json).

**Samples.** One file per type, mirroring the mapping path:
``samples/AWS/<Service>/<Type>.yaml``. Values are registry-shaped properties.
A string may carry placeholders:

| Placeholder | Value |
|---|---|
| ``{name}`` | a name unique to the test (``bdzt`` prefix: the nightly runner may only create those) |
| ``{account}``, ``{region}``, ``{partition}`` | the target's |
| ``{role_path}``, ``{boundary}`` | IAM path and permissions boundary roles must carry (real AWS: ``/buldoz-test/`` and the ceiling; Floci: ``/`` and none) |
| ``{<need>.<Prop>}`` | a property of an object the type ``needs`` (a whole-string value: in a program it is a reference) |
| ``{id.<Key>}``, ``{props.<Prop>}`` | ``drift`` / ``verify`` only: the object's identifier and observed properties (dotted paths go deeper) |
| ``{stack}`` | ``verify`` only: the engine's stack (its ownership marker) |
| ``{before.…}`` | a drift's ``verify`` only: the values before the drift |
| ``{<as>.<path>}`` | ``verify`` only: the response of an earlier check of the list that names itself ``as`` |

A value that is exactly one placeholder resolving to nothing (``{boundary}`` on
Floci) removes its key. ``needs`` name other samples files (a Lambda function
needs a role): the kit creates them through the provider first, a program
declares them beside the object, each after its own needs (``depends_on``),
referenced or not. A need's ``share`` maps needs of its own to needs declared
before it in the same file, which it takes instead of making its own (an event
source mapping's function and the policy letting it read the queue share one
role: ``{role: role}``).

**Drift** entries make out-of-band ``calls``, then expect the next run to plan
``expect`` (``revert`` by default; ``create`` when the calls deleted the
object; or by address, ``subject`` and the needs' keys, when the calls reach
a need too), revert it and plan nothing more, with the ``refresh`` they name.

**Quotas.** Types the account holds few of (``QUOTA``: VPCs, 5 per region by
default) are tested by one xdist worker on real AWS (conformance/aws/conftest.py):
a test whose object or needs include one carries ``quota_types``.

**Selection** (``BULDOZ_MATRIX``; docs/plan/aws-coverage.md § CI minutes): the
per-push cost stays flat as types grow.

- ``changed`` (the default, except on real AWS: ``full``) runs the whole matrix
  for the types whose samples, mapping, curated overlay, schema, hand-written
  driver or Floci divergences differ from ``BULDOZ_MATRIX_BASE`` (default
  ``origin/main``; the merge base is taken), nothing for the others. A change to
  shared code (``CORE``: the interpreter, the cloud layer, the matrix itself…)
  adds the ``SENTINELS``; a base git cannot resolve makes every type full.
- ``sentinel``: the ``SENTINELS`` only (the nightly against the engine's main).
- ``full``: every type (the weekly run, sharded; real AWS).
- ``smoke``: every type created and destroyed through the engine, nothing more.

``BULDOZ_MATRIX_SHARD=<k>/<n>`` keeps the selected types of shard ``k`` of ``n``
(balanced by an estimate of each type's cost; the weekly workflow's job matrix).
The unselected types and every vector of every type still run on each push
(conformance/mapping-vectors, offline), and the weekly run takes them all whole.

**Floci divergences** (``floci-divergences.yaml``): checks Floci cannot pass for a
type, each with what differs and since when; on Floci the matrix skips them with
that reason (never on real AWS), and runs each once more as a probe
(``test_floci_divergence_still_needed``) that fails when Floci passes it now.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
SAMPLES = Path(__file__).resolve().parent / "samples"
SCHEMA = SAMPLES / "samples.schema.json"

MODE_ENV = "BULDOZ_MATRIX"
BASE_ENV = "BULDOZ_MATRIX_BASE"
SHARD_ENV = "BULDOZ_MATRIX_SHARD"
MODES = ("full", "changed", "sentinel", "smoke")
DIVERGENCES = Path(__file__).resolve().parent / "floci-divergences.yaml"

# Contract-kit checks a type's roles select (the role-free ones stay in test_contract_kit.py).
KIT_CHECKS = {
    "create_and_observe": "tagged", "identify_recover": "tagged", "import": "tagged",
    "update_and_delete": "tagged", "identify_plan": "tagged|derived", "tag_after_create": "late_tag",
    "lro": "lro", "sensitive_marks": "secret",
}
PLAIN_CHECKS = {
    "plain_lifecycle": "tagged", "plain_unknowns": "tagged", "plain_tag_after_create": "late_tag",
    "plain_composite": "composite", "plain_lro": "lro", "plain_secrets": "secret",
}
# Engine stages after create (create and destroy always run).
STAGES = ("noop", "update", "back", "replace", "drift", "rebuild", "verify")
CHECK_NAMES = {*KIT_CHECKS, *PLAIN_CHECKS, *STAGES}
# Placeholders every samples file may use (test_matrix.scope).
SCOPE = ("name", "account", "region", "partition", "role_path", "boundary")
# Types an account holds few of (default quota per region): on real AWS, one worker tests them.
QUOTA = {"aws:AWS::EC2::VPC": "vpc"}

# Shared code: a change here makes every type full.
CORE = (
    "packages/buldoz-aws/src/buldoz_aws/native/", "packages/buldoz-aws/src/buldoz_aws/types/base.py",
    "packages/buldoz-aws/src/buldoz_aws/types/__init__.py", "packages/buldoz-aws/src/buldoz_aws/cloud.py",
    "packages/buldoz-aws/src/buldoz_aws/provider.py", "packages/buldoz-aws/src/buldoz_aws/errors.py",
    "packages/buldoz-aws/src/buldoz_aws/tagindex.py", "packages/buldoz-aws/src/buldoz_aws/registry/",
    "registry/aws/curated/normalizers/", "conformance/aws/matrix.py", "conformance/aws/test_matrix.py",
    "conformance/aws/conftest.py", "conformance/fixtures/aws/matrix.py", "conformance/aws/samples/samples.schema.json",
    "BULDOZ_REV", "uv.lock",
)
# Types that run in full whenever shared code changes (``changed``) and every night
# (``sentinel``): together they drive every construct of the interpreter and the
# matrix end to end on Floci, so a shared regression shows on a pull request
# without running every type (test_matrix.py::test_sentinels_cover_every_construct
# checks it against the vectors' ``covers``). Each with what it brings.
SENTINELS: dict[str, str] = {
    "aws:AWS::SQS::Queue": "the kit's default sample; settle and observe lag; string codecs ($pack); "
                           "returns_existing; page_size pagination; the CreateOnly shell",
    "aws:AWS::S3::Bucket": "composite steps (update_step, delete_step, the composite role); for_each; optional "
                           "and gone calls; HEAD 404; more_results pagination; a region-pinned client",
    "aws:AWS::IAM::Role": "IAM retries and consistency pairs (the role others wait for); add/remove collections; "
                          "iam_json normalizers; update key; tag_reads; a parse failure remapped",
    "aws:AWS::IAM::ManagedPolicy": "a Python hook (iam_policy_version_room); version add/remove",
    "aws:AWS::Lambda::Function": "waits with fail_if and create rollback; inline zip; the secret role "
                                 "(write-only Code); the role → function pair",
    "aws:AWS::EC2::VPC": "EC2 tag filters (by_owner, by_ids); waits; absent_if; a quota-bound type",
    "aws:AWS::EC2::SecurityGroupIngress": "tagless; children_of listing; a need's need (group → VPC)",
    "aws:AWS::Lambda::EventSourceMapping": "needs that share a need; create.calls; wait poll_again; a type "
                                           "errors table; two drifts",
    "aws:AWS::SNS::Topic": "natural key; per_property updates; plan_identifier; a need (KMS key)",
    "aws:AWS::CodeBuild::Project": "for_each batches; list items; whole-set tags; pairs on update",
    "aws:AWS::SecretsManager::Secret": "wait in_row and timeout; settle after delete",
    "aws:AWS::EC2::VPCEndpoint": "add/remove collections on one call (ModifyVpcEndpoint); a batch delete's "
                                 "failures re-raised and classified (call.fail.classify); json codec",
    "aws:AWS::EC2::KeyPair": "conditional creates (create.call.when: import vs generate); a derived name "
                             "identity with the tag API on another id",
    "aws:AWS::SQS::QueuePolicy": "native only (no Cloud Control handler: imported from its pinned schema); "
                                 "for_each over values; a natural-key lookup without a list API (bulk selectors)",
    "aws:AWS::IAM::AccessKey": "a generated secret (create.generated: the kit's sensitive_marks); state_only; "
                               "a write-only create-only property (Serial) replacing",
}
# Constructs of the vectors' ``covers`` no Floci run can exercise, each with why
# (the sentinel coverage check leaves them to the vectors).
VECTORS_ONLY: dict[str, str] = {
    "call.retry.message": "Floci never answers the role-not-yet-assumable error the retry matches",
    "let": "a value binding, evaluated the same by every operation (pure: the vectors pin it)",
    "list.owned": "the provider shell's by_owner from the Tagging API index, off on an emulator by default: "
                  "the vectors pin it, test_owned_types.py checks the index on real AWS (nightly)",
}
# Coverage labels of pure evaluation (values, functions, codecs): pinned offline only.
PURE_COVERS = ("fn.", "codec.", "value.", "$pack", "yaml.")

_PER_TYPE = (
    re.compile(r"^conformance/aws/samples/AWS/(\w+)/(\w+)\.yaml$"),
    re.compile(r"^packages/buldoz-aws/src/buldoz_aws/mappings/AWS/(\w+)/(\w+)\.yaml$"),
    re.compile(r"^registry/aws/curated/AWS/(\w+)/(\w+)\.yaml$"),
)
_UPSTREAM = re.compile(r"^registry/upstream/cloudformation/aws-([a-z0-9]+)-([a-z0-9]+)\.json$")


class SamplesError(ValueError):
    pass


# --------------------------------------------------------------------------- loading


@dataclass
class Samples:
    type: str
    path: Path
    doc: dict[str, Any]
    roles: dict[str, dict[str, Any]] = field(default_factory=dict)  # role -> overlay

    @property
    def short(self) -> str:
        """``SQS.Queue``: test ids."""
        return ".".join(self.type.split("::")[1:])

    @property
    def needs(self) -> dict[str, dict[str, Any]]:
        return self.doc.get("needs") or {}

    def skipped(self, check: str) -> str | None:
        return ((self.doc.get("skip") or {}).get("checks") or {}).get(check)

    def target_skip(self, target: str) -> str | None:
        """Why the type is not tested on ``target`` at all (real AWS only: what Floci
        cannot do is a divergence, per check: floci-divergences.yaml)."""
        return (self.doc.get("skip") or {}).get("real_aws") if target == "aws" else None


@cache
def schema() -> dict[str, Any]:
    return json.loads(SCHEMA.read_text("utf-8"))


def type_of_path(path: Path) -> str:
    service, name = path.relative_to(SAMPLES).with_suffix("").parts[-2:]
    return f"aws:AWS::{service}::{name}"


def check(doc: Any, path: Path) -> None:
    import jsonschema

    errors = sorted(jsonschema.Draft202012Validator(schema()).iter_errors(doc), key=lambda e: list(e.path))
    where = path.relative_to(SAMPLES).as_posix() if path.is_relative_to(SAMPLES) else str(path)
    if errors:
        raise SamplesError(f"{where}: " + "; ".join(f"/{'/'.join(map(str, e.path))}: {e.message}" for e in errors))
    if doc["type"] != type_of_path(path):
        raise SamplesError(f"{where}: type {doc['type']} does not match the path ({type_of_path(path)})")
    unknown = sorted(set((doc.get("skip") or {}).get("checks") or {}) - CHECK_NAMES)
    if unknown:
        raise SamplesError(f"{where}: skip.checks names unknown checks {unknown} (known: {sorted(CHECK_NAMES)})")
    for i, drift in enumerate(doc.get("drift") or []):
        expect = drift.get("expect")
        if isinstance(expect, dict) and set(expect) - {"subject", *(doc.get("needs") or {})}:
            raise SamplesError(f"{where}: drift {i}: expect names {sorted(set(expect) - {'subject'})}, "
                               "not the subject or a need")
    known = {*SCOPE, *(doc.get("needs") or {})}
    sections = [("sample", doc.get("sample"), known), ("update", doc.get("update"), known),
                ("replace", doc.get("replace"), known)]
    for i, drift in enumerate(doc.get("drift") or []):
        sections.append((f"drift {i} calls", drift["calls"], known | {"id", "props", "stack"}))
        sections += _checks(f"drift {i} verify", drift.get("verify") or [], known | {"id", "props", "stack", "before"})
    for when, checks in (doc.get("verify") or {}).items():
        sections += _checks(f"verify {when}", checks, known | {"id", "props", "stack"})
    for what, value, names in sections:
        unknown = sorted({p.split(".")[0] for p in _placeholders(value)} - names)
        if unknown:
            raise SamplesError(f"{where}: {what}: unknown placeholders {unknown} (known here: {sorted(names)})")
    roles = doc.get("roles") or []
    if "secret" in roles and not (doc.get("write_only") or doc.get("generated")):
        raise SamplesError(f"{where}: role secret needs write_only or generated")


def _placeholders(value: Any) -> list[str]:
    if isinstance(value, str):
        return _PLACEHOLDER.findall(value)
    if isinstance(value, dict):
        return [p for v in value.values() for p in _placeholders(v)]
    if isinstance(value, list):
        return [p for v in value for p in _placeholders(v)]
    return []


def _checks(what: str, checks: list[dict[str, Any]], names: set[str]) -> list[tuple[str, Any, set[str]]]:
    """A verify list's sections: each check may use the responses named before it."""
    out = []
    for item in checks:
        out.append((what, item, set(names)))
        if "as" in item:
            names = names | {item["as"]}
    return out


@cache
def load_all() -> dict[str, Samples]:
    found: dict[str, Samples] = {}
    for path in sorted((SAMPLES / "AWS").rglob("*.yaml")):
        doc = yaml.safe_load(path.read_text("utf-8"))
        check(doc, path)
        roles = doc.get("roles") or []
        overlays = {r: {} for r in roles} if isinstance(roles, list) else {r: o or {} for r, o in roles.items()}
        found[doc["type"]] = Samples(doc["type"], path, doc, overlays)
    for samples in found.values():
        for key, need in samples.needs.items():
            if need["sample"] not in found:
                raise SamplesError(f"{samples.short}: need {key!r} names {need['sample']}, which has no samples file")
            _check_share(samples, key, need, found)
    for samples in found.values():  # no cycle through needs
        need_order(samples, found)
    return found


def _check_share(samples: Samples, key: str, need: dict[str, Any], found: dict[str, Samples]) -> None:
    """A need's ``share``: needs of its sample, taken from needs of the same type declared before it."""
    before = list(samples.needs)[:list(samples.needs).index(key)]
    theirs = found[need["sample"]].needs
    for sub, mine in (need.get("share") or {}).items():
        if sub not in theirs:
            raise SamplesError(f"{samples.short}: need {key!r} shares {sub!r}, which {need['sample']} does not need")
        if mine not in before:
            raise SamplesError(f"{samples.short}: need {key!r} shares {mine!r}, not a need declared before it")
        if samples.needs[mine]["sample"] != theirs[sub]["sample"]:
            raise SamplesError(f"{samples.short}: need {key!r} shares {mine!r} ({samples.needs[mine]['sample']}) "
                               f"as its {sub!r} ({theirs[sub]['sample']})")


def need_addresses(sub: Samples, address: str, need: dict[str, Any] | None) -> dict[str, str]:
    """The addresses of the needs of ``sub``, needed at ``address`` (``""``: the object
    under test): ``<address>-<key>``, or the sharer's own need for a shared one."""
    if not address:
        return {k: k for k in sub.needs}
    prefix = address[:address.rfind("-") + 1]
    share = (need or {}).get("share") or {}
    return {k: f"{prefix}{share[k]}" if k in share else f"{address}-{k}" for k in sub.needs}


def need_order(samples: Samples, every: dict[str, Samples] | None = None) -> list[tuple[str, str, dict[str, Any]]]:
    """The objects ``samples`` needs, dependencies first: ``(address, type, need)``;
    a need of a need is addressed ``<need>-<its need>``; a shared one is not made again."""
    every = every if every is not None else load_all()
    out: list[tuple[str, str, dict[str, Any]]] = []

    def walk(current: Samples, prefix: str, seen: tuple[str, ...], shared: frozenset[str]) -> None:
        for key, need in current.needs.items():
            if key in shared:
                continue
            if need["sample"] in seen:
                raise SamplesError(f"{samples.short}: needs cycle through {need['sample']}")
            address = f"{prefix}{key}"
            walk(every[need["sample"]], f"{address}-", (*seen, need["sample"]), frozenset(need.get("share") or {}))
            out.append((address, need["sample"], need))

    walk(samples, "", (samples.type,), frozenset())
    return out


def quota_types(samples: Samples, every: dict[str, Samples] | None = None) -> set[str]:
    """The quota-bound types (``QUOTA``) a test of ``samples`` creates: its own, its needs'."""
    every = every if every is not None else load_all()
    return {samples.type, *(t for _, t, _ in need_order(samples, every))} & set(QUOTA)


# --------------------------------------------------------------------------- values


@dataclass(frozen=True)
class Ref:
    """``{<need>.<Prop>}`` in a program: a reference to another resource's property."""

    address: str
    prop: str

    def ir(self) -> dict[str, Any]:
        return {"$ref": [self.address, self.prop]}


@dataclass(frozen=True)
class NeedRef:
    address: str


_DROP = object()
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)\}")


def _lookup(path: str, scope: dict[str, Any]) -> Any:
    head, *rest = path.split(".")
    if head not in scope:
        raise SamplesError(f"placeholder {{{path}}}: {head!r} is not known here (known: {sorted(scope)})")
    value = scope[head]
    if isinstance(value, NeedRef):
        if len(rest) != 1:
            raise SamplesError(f"placeholder {{{path}}}: a need is referenced as {{<need>.<Prop>}}")
        return Ref(value.address, rest[0])
    for part in rest:
        if isinstance(value, list):
            value = value[int(part)] if part.isdigit() and int(part) < len(value) else None
        else:
            value = (value or {}).get(part)
    return value


def resolve(value: Any, scope: dict[str, Any]) -> Any:
    """``value`` with its placeholders replaced (module docstring)."""
    if isinstance(value, str):
        whole = _PLACEHOLDER.fullmatch(value)
        if whole:
            got = _lookup(whole.group(1), scope)
            return _DROP if got is None or got == "" else got

        def text(match: re.Match[str]) -> str:
            got = _lookup(match.group(1), scope)
            if got is None or isinstance(got, Ref):
                raise SamplesError(f"{value!r}: {{{match.group(1)}}} must be the whole value here")
            return str(got)

        return _PLACEHOLDER.sub(text, value)
    if isinstance(value, dict):
        out = {k: resolve(v, scope) for k, v in value.items()}
        return {k: v for k, v in out.items() if v is not _DROP}
    if isinstance(value, list):
        return [v for v in (resolve(item, scope) for item in value) if v is not _DROP]
    return value


def overlay(base: dict[str, Any], *layers: dict[str, Any] | None) -> dict[str, Any]:
    """Deep merge: maps merge key by key, anything else replaces; a ``None`` in a
    layer removes the key (``update: {Budget: {BudgetLimit: {Amount: 30}}}``)."""
    out = dict(base)
    for layer in layers:
        for key, value in (layer or {}).items():
            if value is None:
                out.pop(key, None)
            elif isinstance(value, dict) and isinstance(out.get(key), dict):
                out[key] = overlay(out[key], value)
            else:
                out[key] = value
    return out


def to_ir(value: Any) -> Any:
    """Resolved values for the program's spec file: ``Ref``s become ``{"$ref": …}``."""
    if isinstance(value, Ref):
        return value.ir()
    if isinstance(value, dict):
        return {k: to_ir(v) for k, v in value.items()}
    if isinstance(value, list):
        return [to_ir(v) for v in value]
    return value


# --------------------------------------------------------------------------- selection


def mode(real_aws: bool) -> str:
    chosen = os.environ.get(MODE_ENV) or ("full" if real_aws else "changed")
    if chosen not in MODES:
        raise SamplesError(f"{MODE_ENV}={chosen!r}: one of {', '.join(MODES)}")
    return chosen


def _git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True).stdout


def merge_base(base: str | None = None) -> str | None:
    """The merge base of ``HEAD`` with ``base`` (default ``BULDOZ_MATRIX_BASE``, else
    ``origin/main``); ``None`` when git cannot say."""
    base = base or os.environ.get(BASE_ENV) or "origin/main"
    try:
        return _git("merge-base", base, "HEAD").strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def changed_files(base: str | None = None) -> set[str] | None:
    """Paths (relative to the repository) that differ from the merge base with
    ``base``, working tree and untracked files included; ``None`` when git cannot say."""
    commit = merge_base(base)
    if commit is None:
        return None
    try:
        files = set(_git("diff", "--name-only", commit).split())
        files |= set(_git("ls-files", "--others", "--exclude-standard").split())
    except (OSError, subprocess.CalledProcessError):
        return None
    return files


def _hand_written_files() -> dict[str, set[str]]:
    from buldoz_aws.types import HAND_WRITTEN

    out: dict[str, set[str]] = {}
    for type_name, driver in HAND_WRITTEN.items():
        source = Path(inspect.getsourcefile(type(driver)) or "").resolve()
        if source.is_relative_to(ROOT):
            out.setdefault(source.relative_to(ROOT).as_posix(), set()).add(type_name)
    return out


def shared(files: set[str]) -> bool:
    """Does a change to ``files`` reach every type (``CORE``)?"""
    return any(f.startswith(CORE) for f in files)


def touched_types(files: set[str], every: set[str]) -> set[str]:
    """The types among ``every`` whose own files are in ``files`` (the divergences
    file is per type too: ``divergence_types``)."""
    lower = {t.lower(): t for t in every}
    hand = _hand_written_files()
    out: set[str] = set()
    for path in files:
        for pattern in _PER_TYPE:
            match = pattern.match(path)
            if match:
                out.add(f"aws:AWS::{match.group(1)}::{match.group(2)}")
        match = _UPSTREAM.match(path)
        if match and f"aws:aws::{match.group(1)}::{match.group(2)}" in lower:
            out.add(lower[f"aws:aws::{match.group(1)}::{match.group(2)}"])
        out |= hand.get(path, set())
    return out & set(every)


def changed_selection(files: set[str], every: set[str], before: list[dict[str, Any]] | None = None) -> set[str]:
    """``changed``: the touched types, the sentinels too on a shared-code change;
    ``before``: the divergences at the merge base, when the file changed."""
    out = touched_types(files, every)
    if DIVERGENCES.relative_to(ROOT).as_posix() in files:
        out |= divergence_types(before or [], divergences()) & set(every)
    if shared(files):
        out |= set(SENTINELS) & set(every)
    return out


def selected(every: set[str], real_aws: bool) -> set[str]:
    """The types whose whole matrix runs (module docstring § Selection), before sharding."""
    chosen = mode(real_aws)
    if chosen == "full":
        return set(every)
    if chosen == "smoke":
        return set()
    if chosen == "sentinel":
        return set(SENTINELS) & set(every)
    commit = merge_base()
    files = changed_files(commit) if commit else None
    if files is None:
        return set(every)
    before = None
    if DIVERGENCES.relative_to(ROOT).as_posix() in files:
        before = _divergences_at(commit)
    return changed_selection(files, every, before)


def full_types(every: set[str], real_aws: bool) -> set[str]:
    """The types whose whole matrix runs here: ``selected``, then this shard's."""
    return shard(selected(every, real_aws), every)


# --------------------------------------------------------------------------- shards


def _settle_seconds(type_name: str) -> int:
    """The fixed wait after each write of a mapping (``settle``: reads × every, on Floci too)."""
    service, name = type_name.split("::")[1:]
    path = ROOT / "packages" / "buldoz-aws" / "src" / "buldoz_aws" / "mappings" / "AWS" / service / f"{name}.yaml"
    settle = (yaml.safe_load(path.read_text("utf-8")) or {}).get("settle") if path.is_file() else None
    return int((settle["reads"] - 1) * settle["every"]) if settle else 0


def weight(samples: Samples, every: dict[str, Samples] | None = None) -> int:
    """A type's cost estimate for sharding, ~worker-seconds on Floci: its tests (kit
    checks, plain checks, the engine test), each a few writes, each write followed by
    the mapping's settle wait; plus its needs (12-19: SQS ≈ 140 s with a 25 s settle,
    KMS ≈ 55 s with 8 s, most types 12–20 s)."""
    every = every if every is not None else load_all()
    roles = set(samples.roles)
    tests = 1 + sum(1 for wanted in (*KIT_CHECKS.values(), *PLAIN_CHECKS.values()) if roles & set(wanted.split("|")))
    return tests * (2 + _settle_seconds(samples.type) // 2) + len(need_order(samples, every))


def shards(types: set[str], count: int, every: dict[str, Samples] | None = None) -> list[set[str]]:
    """``types`` in ``count`` shards: heaviest first, each to the lightest shard so far
    (ties by name: the same split on every runner)."""
    every = every if every is not None else load_all()
    out: list[set[str]] = [set() for _ in range(count)]
    load = [0] * count
    for type_name in sorted(types, key=lambda t: (-weight(every[t], every), t)):
        i = min(range(count), key=lambda k: (load[k], k))
        out[i].add(type_name)
        load[i] += weight(every[type_name], every)
    return out


def shard_env() -> tuple[int, int] | None:
    """``BULDOZ_MATRIX_SHARD=<k>/<n>`` (1 ≤ k ≤ n), or ``None``."""
    value = os.environ.get(SHARD_ENV)
    if not value:
        return None
    match = re.fullmatch(r"(\d+)/(\d+)", value)
    if not match or not 1 <= int(match.group(1)) <= int(match.group(2)):
        raise SamplesError(f"{SHARD_ENV}={value!r}: <k>/<n> with 1 ≤ k ≤ n")
    return int(match.group(1)), int(match.group(2))


def shard(types: set[str], every: set[str]) -> set[str]:
    """This run's share of ``types`` (all of them without ``BULDOZ_MATRIX_SHARD``). The
    split is over every type, so a type keeps its shard whatever else is selected."""
    chosen = shard_env()
    if chosen is None:
        return set(types)
    k, n = chosen
    return types & shards(every, n)[k - 1]


# --------------------------------------------------------------------------- Floci divergences


def check_divergences(doc: Any, known: dict[str, Samples], where: str = "floci-divergences.yaml") -> list[dict[str, Any]]:
    """The entries of a divergences document, checked: known type and check, what
    differs, a date; one entry per (type, check)."""
    import datetime as dt

    if not isinstance(doc, dict) or set(doc) != {"divergences"} or not isinstance(doc["divergences"], list):
        raise SamplesError(f"{where}: a mapping with one key, divergences (a list)")
    seen: set[tuple[str, str]] = set()
    for i, entry in enumerate(doc["divergences"]):
        if not isinstance(entry, dict) or set(entry) != {"type", "check", "differs", "since"}:
            raise SamplesError(f"{where}: entry {i}: exactly type, check, differs, since")
        if entry["type"] not in known:
            raise SamplesError(f"{where}: entry {i}: {entry['type']} has no samples file")
        if entry["check"] not in CHECK_NAMES:
            raise SamplesError(f"{where}: entry {i}: unknown check {entry['check']!r} (known: {sorted(CHECK_NAMES)})")
        if not isinstance(entry["differs"], str) or not entry["differs"].strip():
            raise SamplesError(f"{where}: entry {i}: differs says what AWS does that Floci does not")
        if not isinstance(entry["since"], dt.date):
            raise SamplesError(f"{where}: entry {i}: since is a date (YYYY-MM-DD)")
        key = (entry["type"], entry["check"])
        if key in seen:
            raise SamplesError(f"{where}: entry {i}: a second entry for {key}")
        seen.add(key)
    return doc["divergences"]


@cache
def _divergences() -> tuple[dict[str, Any], ...]:
    doc = yaml.safe_load(DIVERGENCES.read_text("utf-8"))
    return tuple(check_divergences(doc, load_all()))


def divergences() -> list[dict[str, Any]]:
    return list(_divergences())


def _divergences_at(commit: str) -> list[dict[str, Any]]:
    """The divergences file at ``commit`` (unchecked: types may have gone since); [] if absent."""
    try:
        text = _git("show", f"{commit}:{DIVERGENCES.relative_to(ROOT).as_posix()}")
    except (OSError, subprocess.CalledProcessError):
        return []
    doc = yaml.safe_load(text) or {}
    return [e for e in doc.get("divergences") or [] if isinstance(e, dict) and "type" in e]


def divergence_types(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> set[str]:
    """Types with an entry added, removed or changed between two versions of the file."""
    def keyed(entries: list[dict[str, Any]]) -> set[str]:
        return {json.dumps(e, sort_keys=True, default=str) for e in entries}

    return {json.loads(e)["type"] for e in keyed(before) ^ keyed(after)}


def divergent(samples: Samples, target: str) -> dict[str, str]:
    """check → reason, for the checks Floci cannot pass for ``samples``' type (none
    elsewhere: real AWS runs everything)."""
    if target != "floci":
        return {}
    return {e["check"]: f"{e['differs']} (Floci divergence since {e['since']})"
            for e in divergences() if e["type"] == samples.type}
