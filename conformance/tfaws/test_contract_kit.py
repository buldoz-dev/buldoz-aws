"""CF-02 (engine 07 § G) on a real Terraform provider: the contract kit's plain
mode (``PLAIN_CHECKS``, ``PlainKit``) against hashicorp/aws 6.75.0 on Floci,
protocol 5 (``PlainKit(..., protocol=5)``: the kit converts its tfplugin6
calls itself).

Samples: ``tagged`` is ``aws_cloudwatch_event_bus`` (tags, an identity
schema, an in-place ``description`` and a create-only ``name``, fast on
Floci, and no list resource: the lifecycle's list step is skipped);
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

NO_SAMPLE = {
    "tag_after_create": "hashicorp/aws tags inside the create call of every M2 type (no late-tag sample)",
    "lro": "the provider waits inside ApplyResourceChange; no type of the slice is asynchronous on Floci",
    "secrets": "no M2 type has a sensitive or write-only attribute (tf-aws.md § Per-type schemas)",
}
# A kit bug (buldoz-python contract_kit at the pinned commit), run and expected to
# fail (strict, that exception only): a fixed kit shows as XPASS. Checked with the
# comparison taught nested blocks: the lifecycle then passes on Floci.
KIT_BUGS = {
    "lifecycle": (KeyError, "plain_check_lifecycle compares the imported state key by key through "
                            "attributes[name].sensitive, but PlainKit.attributes lists the block's attributes "
                            "only: a nested block in the state (aws_cloudwatch_event_bus.dead_letter_config) "
                            "raises KeyError (docs/plan/tfaws.md § Kit changes)"),
}


class TfawsDriver:
    """PlainDriver for hashicorp/aws on Floci (no fault injection: real API conditions only)."""

    backend_id = "tfaws.paris"
    config = {"account": ACCOUNT, "region": REGION}
    store_id = "kitstore01"
    lag_s = 0.0  # Floci lists at once
    identity_schemas = "samples"  # hashicorp/aws has 594 identity schemas for 1,775 resource types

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

    def invalid_provider_config(self) -> dict[str, Any]:
        # every hashicorp/aws provider attribute is optional and few have a validator
        # (retry_mode, endpoints… pass validation with any value): the two account
        # lists conflict (ConflictsWith), refused by ValidateProviderConfig
        return {"region": REGION, "allowed_account_ids": [ACCOUNT], "forbidden_account_ids": [ACCOUNT]}

    def list_config(self, type_name: str, tags: dict[str, str]) -> dict[str, Any]:
        # hashicorp/aws list resources take the region, no tag filter: the kit
        # looks for its object among every object of the type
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
        yield client.channel
    finally:
        client.shutdown()
        shutil.rmtree(socket_dir, ignore_errors=True)


def _name(check) -> str:
    return check.__name__.removeprefix("plain_check_")


def _param(check) -> object:
    name = _name(check)
    marks = []
    if name in KIT_BUGS:
        raises, reason = KIT_BUGS[name]
        marks = [pytest.mark.xfail(strict=True, raises=raises, reason=reason)]
    return pytest.param(check, id=name, marks=marks)


@pytest.mark.parametrize("check", [_param(c) for c in PLAIN_CHECKS])
def test_cf02_plain_mode(check, channel):
    """msgpack only: Terraform core sends msgpack, and SDKv2 resources read nothing else."""
    if _name(check) in NO_SAMPLE:
        pytest.skip(NO_SAMPLE[_name(check)])
    check(PlainKit(channel, TfawsDriver(), encoding="msgpack", protocol=5))
