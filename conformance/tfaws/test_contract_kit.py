"""CF-02 (engine 07 § G) on a real Terraform provider: the contract kit's plain
mode (``PLAIN_CHECKS``, ``PlainKit``) against hashicorp/aws 6.75.0 on Floci,
through ``V5Channel`` (the kit speaks tfplugin6, the provider protocol 5).

Samples: ``tagged`` is ``aws_cloudwatch_event_bus`` (tags, an identity
schema, an in-place ``description`` and a create-only ``name``, fast on
Floci, and no list resource: the kit's list step sends a ``tags`` list
filter that no hashicorp/aws list schema has, see ``KIT_GAPS``);
``composite`` is ``aws_s3_bucket`` (an M2 type: bucket, tagging and the
read of its fourteen sub-resources in one ``ApplyResourceChange``). SQS
stays out (25 s create, 42 s delete: the engine lifecycle covers it)."""

from __future__ import annotations

import shutil
import tempfile
import uuid
from typing import Any

import pytest

from buldoz_provider.contract_kit import PLAIN_CHECKS, PlainKit, Sample
from buldoz_provider.goplugin import launch

from .conftest import ACCOUNT, NAME_PREFIX, REGION, tfaws_env
from .v5 import V5Channel

NO_SAMPLE = {
    "tag_after_create": "hashicorp/aws tags inside the create call of every M2 type (no late-tag sample)",
    "lro": "the provider waits inside ApplyResourceChange; no type of the slice is asynchronous on Floci",
    "secrets": "no M2 type has a sensitive or write-only attribute (tf-aws.md § Per-type schemas)",
}
# Checks that assume what a buldoz.v1 provider promises, not what a Terraform
# provider does: buldoz-python contract-kit changes (docs/plan/tfaws.md § Kit
# changes). Run, and expected to fail (strict): a fixed kit shows as XPASS.
KIT_GAPS = {
    "schema": "the kit requires an identity schema for every resource type; hashicorp/aws has 594 of 1,775 "
              "(identity schemas are optional in tfplugin 5.10)",
    "configure": "the kit's invalid msgpack config is every attribute null, which hashicorp/aws accepts "
                 "(all its provider attributes are optional: region and keys may come from the environment)",
    "lifecycle": "the kit reads the identity schema's attributes from the state (account_id and region are "
                 "not resource attributes: take the answer's new_identity), compares the ImportResourceState "
                 "answer without the ReadResource Terraform and the engine send after it (SDKv2 passthrough "
                 "importers answer the id alone), and lists with a tags filter no hashicorp/aws list schema has",
}


class TfawsDriver:
    """PlainDriver for hashicorp/aws on Floci (no fault injection: real API conditions only)."""

    backend_id = "tfaws.paris"
    config = {"account": ACCOUNT, "region": REGION}
    store_id = "kitstore01"
    lag_s = 0.0  # Floci lists at once

    def __init__(self) -> None:
        self.suffix = uuid.uuid4().hex[:6]

    def samples(self) -> dict[str, Sample]:
        run = f"{NAME_PREFIX}kit-{self.suffix}"
        return {
            "tagged": Sample("tfaws:aws_cloudwatch_event_bus", lambda s: {"name": f"{run}-{s}", "description": "v1"},
                             update={"description": "v2"}, replace={"name": f"{run}-renamed"}),
            "composite": Sample("tfaws:aws_s3_bucket", lambda s: {"bucket": f"{run}-comp-{s}", "force_destroy": True}),
        }

    def expected_identity(self) -> dict[str, str]:
        return {"account_id": ACCOUNT}

    def injectable_classes(self) -> list[str]:
        return []

    def inject(self, op: str, type_name: str, error_class: str) -> str | None:
        raise AssertionError("no fault injection against hashicorp/aws")

    def provider_config(self) -> dict[str, Any]:
        # endpoints and keys come from the environment (tfaws_env), as in the engine runs
        return {"region": REGION}

    def tf_type(self, type_name: str) -> str:
        return type_name.split(":", 1)[1]

    def tags_config(self, type_name: str, tags: dict[str, str]) -> dict[str, Any]:
        return {"tags": dict(tags)}

    def identity_data_source(self) -> str:
        return "aws_caller_identity"


@pytest.fixture(scope="module")
def channel(tfaws):
    """One hashicorp/aws process for the module (each check configures it itself)."""
    socket_dir = tempfile.mkdtemp(prefix="tfk-", dir="/tmp")
    client = launch([str(tfaws)], env=tfaws_env(), auto_mtls=False, versions=(5, 6), socket_dir=socket_dir,
                    timeout=60)
    try:
        assert client.protocol_version == 5
        yield V5Channel(client.channel)
    finally:
        client.shutdown()
        shutil.rmtree(socket_dir, ignore_errors=True)


def _name(check) -> str:
    return check.__name__.removeprefix("plain_check_")


def _param(check) -> object:
    name = _name(check)
    marks = [pytest.mark.xfail(strict=True, reason=KIT_GAPS[name])] if name in KIT_GAPS else []
    return pytest.param(check, id=name, marks=marks)


@pytest.mark.parametrize("check", [_param(c) for c in PLAIN_CHECKS])
def test_cf02_plain_mode(check, channel):
    """msgpack only: Terraform core sends msgpack, and SDKv2 resources read nothing else."""
    if _name(check) in NO_SAMPLE:
        pytest.skip(NO_SAMPLE[_name(check)])
    check(PlainKit(channel, TfawsDriver(), encoding="msgpack"))
