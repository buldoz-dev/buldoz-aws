"""Mapping conformance: replay the language-neutral vectors through the Python
interpreter (docs/specs/mapping-format.md § Conformance).

* ``<Service>/<Type>/*.json``: one operation on one mapping, against a stub
  botocore client answering from the vector (``vectorkit.py``); the calls, their
  parameters, the result or error class and the sleeps must match.
* ``values.json``: values, expressions, JMESPath functions, ``$pack``, codecs.
* ``classification.json``: AWS error → class.

No network, no AWS profile. Another implementation mirrors this file and
``vectorkit.py`` over the same JSON files.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import vectorkit as vk
from botocore.exceptions import ClientError, ParamValidationError
from jsonschema import Draft202012Validator

from buldoz_aws.errors import from_botocore
from buldoz_aws.native.expr import Packer, decode, encode, evaluate

pytestmark = [pytest.mark.offline, pytest.mark.xdist_group("mapping-vectors")]

FILES = vk.vector_files()
VALUES = json.loads((vk.ROOT / "values.json").read_text("utf-8"))
CLASSIFICATION = json.loads((vk.ROOT / "classification.json").read_text("utf-8"))
VALIDATOR = Draft202012Validator(json.loads(vk.SCHEMA.read_text("utf-8")))


def _id(path: Path) -> str:
    return path.relative_to(vk.ROOT).with_suffix("").as_posix()


@pytest.mark.parametrize("path", FILES, ids=_id)
def test_vector(path: Path) -> None:
    vector = json.loads(path.read_text("utf-8"))
    errors = [f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in VALIDATOR.iter_errors(vector)]
    assert not errors, "schema: " + "\n".join(errors)
    assert vector["mapping"]["path"] == f"AWS/{path.parent.relative_to(vk.ROOT).as_posix()}.yaml", "misplaced vector"
    problems = vk.check(vector)
    assert not problems, "\n".join(problems)


def test_every_mapped_type_has_vectors() -> None:
    covered = {json.loads(p.read_text("utf-8"))["mapping"]["type"] for p in FILES}
    mapped = {name for name, driver in vk.MAPPED.items() if isinstance(driver, vk.MappedDriver)}
    assert mapped <= covered, f"types without vectors: {sorted(mapped - covered)}"


def test_every_operation_has_vectors() -> None:
    used = {json.loads(p.read_text("utf-8"))["operation"] for p in FILES}
    assert used == set(vk.OPERATIONS)


# --------------------------------------------------------------------------- values.json


def _value_id(case: dict[str, Any]) -> str:
    return case["description"]


@pytest.mark.parametrize("case", VALUES["cases"], ids=_value_id)
def test_value(case: dict[str, Any]) -> None:
    scope = dict(vk.from_json(VALUES["context"]))
    if "wire" in case:
        scope["__packer__"] = Packer(case["wire"])
    if case.get("raises"):
        with pytest.raises(Exception):  # noqa: B017 - any evaluation failure is the expected outcome
            evaluate(case["value"], scope)
        return
    result = vk.to_json(evaluate(case["value"], scope))
    assert vk.same(result, case["result"]), f"{case['value']!r}: {result!r} != {case['result']!r}"


@pytest.mark.parametrize("case", VALUES["codecs"], ids=lambda c: f"{c['codec']}-{c['direction']}-{c['value']!r}")
def test_codec(case: dict[str, Any]) -> None:
    function = encode if case["direction"] == "encode" else decode
    result = function({"P": case["codec"]}, "P", case["value"])
    assert vk.same(result, case["result"]), f"{result!r} != {case['result']!r}"


# --------------------------------------------------------------------------- classification.json


@pytest.mark.parametrize("case", CLASSIFICATION["cases"], ids=lambda c: f"{c['code'] or '-'}-{c['http_status']}")
def test_classification(case: dict[str, Any]) -> None:
    exc = from_botocore(ClientError({"Error": {"Code": case["code"], "Message": case["message"]},
                                     "ResponseMetadata": {"HTTPStatusCode": case["http_status"]}}, "Op"))
    assert (exc.error_class, exc.code, exc.retry_after) == (case["class"], case["as_code"], case.get("retry_after"))


@pytest.mark.parametrize("case", CLASSIFICATION["sdk"], ids=lambda c: c["sdk_error"])
def test_sdk_classification(case: dict[str, Any]) -> None:
    name = case["sdk_error"]
    exc = ParamValidationError(report="vector") if name == "ParamValidationError" else vk._SDK_ERRORS[name]()
    cloud = from_botocore(exc)
    assert (cloud.error_class, cloud.code) == (case["class"], case["as_code"])


# --------------------------------------------------------------------------- freshness


def test_recorder_agrees() -> None:
    """The committed files are what ``scripts/record_vectors.py`` writes: a scenario
    changed without re-recording (or a vector edited by hand away from its scenario)
    shows here."""
    script = vk.ROOT.parent.parent / "scripts" / "record_vectors.py"
    done = subprocess.run([sys.executable, str(script), "--check"], capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
