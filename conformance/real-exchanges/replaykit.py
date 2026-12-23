"""Offline replay of the recorded exchanges (docs/plan/aws-coverage.md § Recorded
real-AWS exchanges; format: buldoz_aws/recording.py).

A recorded file is one test's provider operations, each with the AWS calls it
made. The replay does not run the test again: it runs each **provider
operation** again, with the inputs the test gave it (the ``op`` line's
``input``: what the engine or the contract kit passed to ``AwsCloud``), against
the stub client of ``conformance/mapping-vectors/vectorkit.py`` answering from
the recorded calls, and checks that

- the same calls are made, in the same order, with the same parameters (those
  of the replay scrubbed as the recorder scrubs: ``sensitive`` members and the
  deny list; the recorded inputs already carry the placeholders, so what the
  provider derives from them carries them too);
- the operation ends the same way: the same result, or an error of the same
  class and code.

The operations of one provider process (``proc``) share one ``AwsCloud`` (its
Cloud Control requests, credential sets), each with its own stub; time is the
vectors' fake clock (sleeps recorded, never slept) and no engine deadline
applies.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "mapping-vectors"))

import vectorkit as vk  # noqa: E402

from buldoz_aws import recording  # noqa: E402
from buldoz_aws.cloud import AwsCloud  # noqa: E402
from buldoz_aws.native.driver import call_deadline  # noqa: E402
from buldoz_provider.errors import CloudError  # noqa: E402


def files() -> list[Path]:
    return sorted(ROOT.glob("*/*/*.jsonl"))


def scrub_params(actual: Any, model: Any) -> Any:
    """A replayed call's parameters as the recorder writes them (its stateless scrubbing)."""
    return recording.scrub_tree(recording.scrub_shape(actual, model.input_shape))


def _vector_call(line: dict[str, Any]) -> dict[str, Any]:
    """A recorded call → the vectors' call (vectorkit ``Script``)."""
    if "output" in line:
        response: dict[str, Any] = {"output": line["output"]}
    elif "error" in line:
        response = {"error": line["error"]}
    else:
        response = {"sdk_error": line["sdk_error"]}
    return {"service": line["service"], "op": line["operation"], "params": line["params"], "response": response}


def _owned_types(value: Any) -> Any:
    return frozenset(value) if isinstance(value, list) else value


def _run(cloud: AwsCloud, op: dict[str, Any]) -> Any:
    inp = vk.from_json(copy.deepcopy(op["input"]))
    if op["op"] == "read_after_update":
        return cloud.read_after_update(**inp)
    return cloud.cloud(op["op"], **inp)


def replay_op(cloud: AwsCloud, op: dict[str, Any], calls: list[dict[str, Any]]) -> list[str]:
    """Replay one recorded operation on ``cloud``; the differences (empty: the same)."""
    script = vk.Script([_vector_call(c) for c in calls], normalize=scrub_params)
    region = ((op["input"].get("instance") or {}).get("region")) or "us-east-1"
    clients = vk.VectorClients(script, region)
    cloud.clients = lambda instance, credentials=None: clients  # type: ignore[method-assign]
    clock = vk.Clock()
    outcome: dict[str, Any] = {}
    with vk._fake_time(clock), call_deadline(None):
        try:
            outcome["result"] = vk.to_json(_run(cloud, op))
        except vk.VectorError:
            pass  # in script.problems
        except CloudError as exc:
            if not script.problems:
                outcome["error"] = {"class": exc.error_class, "code": exc.code}
        try:
            script.finish()
        except vk.VectorError:
            pass
    found = list(script.problems)
    if found:
        return found
    if "error" in op:
        want = {"class": op["error"]["class"], "code": op["error"]["code"]}
        if outcome.get("error") != want:
            found.append(f"expected error {want}, got {outcome.get('error') or 'result'}")
    elif "error" in outcome:
        found.append(f"expected a result, got error {outcome['error']}")
    else:
        got = recording.scrub_op({"op": op["op"], "result": outcome.get("result")})["result"]
        if not vk.same(got, op.get("result")):
            found.append(f"result differs\n  recorded {json.dumps(op.get('result'), sort_keys=True)}\n  "
                         f"replayed {json.dumps(got, sort_keys=True)}")
    return found


def replay(path: str | Path) -> list[str]:
    """Replay every operation of a recorded file, in order; the differences."""
    header, ops = recording.load(path)
    clouds: dict[int, AwsCloud] = {}
    problems: list[str] = []
    for item in ops:
        op = item["op"]
        cloud = clouds.get(op["proc"])
        if cloud is None:
            cloud = clouds[op["proc"]] = AwsCloud(vk.registry())
        cloud.owned_types_mode = _owned_types(op.get("owned_types", header.get("owned_types")))
        for problem in replay_op(cloud, op, item["calls"]):
            problems.append(f"op {op['n']} ({op['op']} {op['input'].get('type', '')}): {problem}")
    if problems:
        changed = [t for t, digest in (header.get("mappings") or {}).items()
                   if recording.mapping_digests([t]).get(t) != digest]
        if changed:
            problems.append(f"the mapping of {', '.join(changed)} changed since this recording: if the change is "
                            "meant, record the test again (docs/plan/aws-coverage.md § Recorded real-AWS exchanges)")
    return problems
