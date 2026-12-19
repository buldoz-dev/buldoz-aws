"""Back-test of the draft generator (docs/plan/aws-coverage.md § Draft generator, Back-test).

    uv run python scripts/backtest_draft.py                 # the five types of build step 1, Markdown
    uv run python scripts/backtest_draft.py AWS::S3::Bucket --details

Each type is drafted from scratch (``draft_type.draft``: its own mapping is never read)
over the properties its hand-written mapping serves (the curated overlay's schema), then
both mappings are reduced to *facts*: one per leaf of the loaded YAML (a parameter, a
property expression, a flag, a covered property, a permission classification), with the
calls keyed by operation and the ``as`` names canonicalized, so that layout, anchors,
order and naming do not count. Each fact of the hand-written mapping is then:

- **right**: the draft has the same value;
- **wrong**: the draft has another value (a guess an agent must catch);
- **missing**: the draft lacks it or leaves a ``TODO`` there (flagged work).

Facts only the draft has are counted apart (``extra``). Categories are the mapping's
top-level parts (create, read, update, delete, tags, list, lookup, codecs, settle,
x-permissions…).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
CURATED = ROOT / "registry" / "aws" / "curated"
TYPES = ("AWS::SQS::Queue", "AWS::SNS::Topic", "AWS::Logs::LogGroup", "AWS::EC2::Subnet", "AWS::KMS::Key")
SKIP = {"format", "type", "service", "x-draft"}
SETS = ("$pack", "covers", "tag_reads", "unreadable", "read", "actions", "classes", "optional")


def _load_draft_type() -> Any:
    spec = importlib.util.spec_from_file_location("draft_type", ROOT / "scripts" / "draft_type.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("draft_type", module)
    spec.loader.exec_module(module)
    return module


dt = _load_draft_type()


def served_of(type_name: str) -> list[str]:
    _, service, short = type_name.split("::")
    doc = yaml.safe_load((CURATED / "AWS" / service / f"{short}.yaml").read_text("utf-8"))
    upstream = dt.cfn_schema(type_name)[0].get("properties") or {}
    # the overlay may add a property CloudFormation lacks (IAM ManagedPolicy Tags): not draftable
    return [p for p in (doc.get("schema") or {}).get("properties") or {} if p in upstream]


def hand_of(type_name: str) -> dict[str, Any]:
    _, service, short = type_name.split("::")
    return yaml.safe_load((dt.MAPPINGS / "AWS" / service / f"{short}.yaml").read_text("utf-8"))


# --------------------------------------------------------------------------- facts


def _calls(node: Any) -> list[dict[str, Any]]:
    if node is None:
        return []
    return [c for c in (node if isinstance(node, list) else [node]) if isinstance(c, Mapping)]


def _rename(node: Any, names: Mapping[str, str]) -> Any:
    if not names:
        return node
    pattern = re.compile(r"(?<![\w.'\"])(" + "|".join(map(re.escape, sorted(names, key=len, reverse=True)))
                         + r")(?![\w'])")
    if isinstance(node, str):
        if node in names:
            return names[node]
        return pattern.sub(lambda m: names[m.group(1)], node) if node.startswith("$") or "${" in node else node
    if isinstance(node, list):
        return [_rename(v, names) for v in node]
    if isinstance(node, Mapping):
        return {k: _rename(v, names) for k, v in node.items()}
    return node


def canonical(doc: Mapping[str, Any]) -> dict[str, Any]:
    """The mapping with every read/delete call's ``as`` named after its operation."""
    doc = json.loads(json.dumps(doc))
    names: dict[str, str] = {}
    seen: dict[str, int] = {}
    for c in _calls((doc.get("read") or {}).get("calls")) + _calls(doc.get("delete")):
        if c.get("as") and c["as"] not in names:
            n = seen[c["op"]] = seen.get(c["op"], 0) + 1
            names[c["as"]] = f"A_{c['op']}" + (f"_{n}" if n > 1 else "")
    for part in ("read", "delete", "list", "lookup"):
        if part in doc:
            doc[part] = _rename(doc[part], names)
    if "returns_existing" in (doc.get("create") or {}):
        doc["create"]["returns_existing"] = _rename(doc["create"]["returns_existing"], names)
    return doc


def _norm(value: Any) -> Any:
    if isinstance(value, str):
        return " ".join(value.split())
    return value


def _flat(prefix: str, node: Any, out: dict[str, Any]) -> None:
    last = prefix.rsplit(".", 1)[-1]
    if isinstance(node, Mapping):
        if not node:
            out[prefix] = {}
        for k, v in node.items():
            _flat(f"{prefix}.{k}", v, out)
    elif isinstance(node, list) and node and all(isinstance(v, Mapping) for v in node):
        for i, v in enumerate(node):
            _flat(f"{prefix}[{i}]", v, out)
    elif isinstance(node, list):
        out[prefix] = tuple(sorted(map(str, node))) if last in SETS else tuple(_norm(v) for v in node)
    else:
        out[prefix] = _norm(node)


def _calls_facts(prefix: str, node: Any, out: dict[str, Any]) -> None:
    count: dict[str, int] = {}
    for c in _calls(node):
        op = c.get("op") or c.get("hook") or "?"
        n = count[op] = count.get(op, 0) + 1
        key = f"{prefix}[{op}]" + (f"#{n}" if n > 1 else "")
        out[f"{key}.op"] = op
        for k, v in c.items():
            if k != "op":
                _flat(f"{key}.{k}", v, out)


def facts(doc: Mapping[str, Any]) -> dict[str, Any]:
    doc = canonical(doc)
    out: dict[str, Any] = {}
    for part, value in doc.items():
        if part in SKIP or (part.startswith("x-") and part != "x-permissions"):
            continue
        if part == "create":
            _calls_facts("create.call", value.get("call"), out)
            for k, v in value.items():
                if k != "call":
                    _flat(f"create.{k}", v, out)
        elif part == "read":
            _calls_facts("read.calls", value.get("calls"), out)
            props = {}
            unpack = value.get("unpack") or {}
            for p in unpack.get("props") or []:
                props[p] = f"{unpack['from']}.{p}"
            props.update(value.get("properties") or {})
            for p, v in props.items():
                out[f"read.properties.{p}"] = _norm(v)
            for k, v in value.items():
                if k not in ("calls", "properties", "unpack"):
                    _flat(f"read.{k}", v, out)
        elif part == "update":
            count: dict[str, int] = {}
            for entry in value:
                calls = _calls(entry.get("call"))
                op = calls[0].get("op") if calls else "?"
                n = count[op] = count.get(op, 0) + 1
                key = f"update[{op}]" + (f"#{n}" if n > 1 else "")
                for p in entry.get("covers") or []:
                    out[f"{key}.covers.{p}"] = True
                _calls_facts(f"{key}.call", entry.get("call"), out)
                for k, v in entry.items():
                    if k not in ("covers", "call"):
                        _flat(f"{key}.{k}", v, out)
        elif part == "delete":
            _calls_facts("delete", value, out)
        elif part == "x-permissions":
            for k, v in value.items():
                if k == "related":
                    for rel in v:
                        _flat(f"x-permissions.related[{rel.get('type')}]", rel, out)
                else:
                    _flat(f"x-permissions.{k}", v, out)
        else:
            _flat(part, value, out)
    return out


def category(key: str) -> str:
    head = re.split(r"[.\[]", key, maxsplit=1)[0]
    if key.startswith("create.identifier") or key.startswith("read.identifier"):
        return "identifier"
    return head


def compare(hand: Mapping[str, Any], draft: Mapping[str, Any]) -> dict[str, Any]:
    h, d = facts(hand), facts(draft)
    rows: dict[str, dict[str, int]] = {}
    details: list[tuple[str, str, Any, Any]] = []
    for key, value in h.items():
        cat = category(key)
        row = rows.setdefault(cat, {"right": 0, "wrong": 0, "missing": 0, "extra": 0})
        got = d.get(key)
        if key not in d or "TODO" in json.dumps(got):
            row["missing"] += 1
            details.append(("missing", key, value, got))
        elif got == value:
            row["right"] += 1
        else:
            row["wrong"] += 1
            details.append(("wrong", key, value, got))
    for key in d.keys() - h.keys():
        rows.setdefault(category(key), {"right": 0, "wrong": 0, "missing": 0, "extra": 0})["extra"] += 1
        details.append(("extra", key, None, d[key]))
    total = {k: sum(r[k] for r in rows.values()) for k in ("right", "wrong", "missing", "extra")}
    return {"rows": rows, "total": total, "details": sorted(details, key=lambda x: (x[0], x[1]))}


def run(type_name: str) -> dict[str, Any]:
    d = dt.draft(type_name, served_of(type_name))
    drafted = yaml.safe_load(dt.mapping_text(d))
    result = compare(hand_of(type_name), drafted)
    result["notes"] = len(d.notes)
    result["lines"] = (len((dt.MAPPINGS / "AWS" / type_name.split("::")[1] / f"{type_name.split('::')[2]}.yaml")
                           .read_text("utf-8").splitlines()), len(dt.mapping_text(d).splitlines()))
    return result


def pct(n: int, total: int) -> str:
    return f"{100 * n / total:.0f} %" if total else "-"


def markdown(results: Mapping[str, Mapping[str, Any]]) -> str:
    lines = ["| Type | Hand facts | Right | Wrong | Missing | Extra | x-draft notes | Lines (hand / draft) |",
             "|---|---|---|---|---|---|---|---|"]
    all_ = {"right": 0, "wrong": 0, "missing": 0, "extra": 0}
    for t, r in results.items():
        tot = r["total"]
        n = tot["right"] + tot["wrong"] + tot["missing"]
        for k in all_:
            all_[k] += tot[k]
        lines.append(f"| `{t.removeprefix('AWS::')}` | {n} | {tot['right']} ({pct(tot['right'], n)}) | "
                     f"{tot['wrong']} ({pct(tot['wrong'], n)}) | {tot['missing']} ({pct(tot['missing'], n)}) | "
                     f"{tot['extra']} | {r['notes']} | {r['lines'][0]} / {r['lines'][1]} |")
    n = all_["right"] + all_["wrong"] + all_["missing"]
    lines.append(f"| **all** | {n} | {all_['right']} ({pct(all_['right'], n)}) | {all_['wrong']} "
                 f"({pct(all_['wrong'], n)}) | {all_['missing']} ({pct(all_['missing'], n)}) | {all_['extra']} | | |")
    cats: dict[str, dict[str, int]] = {}
    for r in results.values():
        for c, row in r["rows"].items():
            agg = cats.setdefault(c, {"right": 0, "wrong": 0, "missing": 0, "extra": 0})
            for k in agg:
                agg[k] += row[k]
    lines += ["", "| Category | Right | Wrong | Missing | Extra |", "|---|---|---|---|---|"]
    for c in sorted(cats, key=lambda c: -(cats[c]["right"] + cats[c]["wrong"] + cats[c]["missing"])):
        row = cats[c]
        n = row["right"] + row["wrong"] + row["missing"]
        lines.append(f"| {c} | {row['right']} ({pct(row['right'], n)}) | {row['wrong']} | {row['missing']} | "
                     f"{row['extra']} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("types", nargs="*", default=list(TYPES))
    parser.add_argument("--details", action="store_true", help="list every wrong, missing and extra fact")
    args = parser.parse_args(argv)
    results = {t: run(t) for t in args.types}
    print(markdown(results))
    if args.details:
        for t, r in results.items():
            print(f"\n## {t}\n")
            for kind, key, want, got in r["details"]:
                print(f"- {kind:7} {key}: hand {json.dumps(want)} / draft {json.dumps(got)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
