"""`state rebuild` through the Tagging API index (engine 05 § owned_types, ◆
proposal; buldoz_aws/tagindex.py): one `GetResources` names the types holding
the stack's objects, the owner sweep lists those and the types the index does
not cover (IAM, global services…) instead of every type.

Floci 2.6 serves `GetResources` for the types of network.py except IAM (which
AWS does not index either), so the provider is told to trust its index like
AWS's (`BULDOZ_AWS_OWNED_TYPES=aws`); by default it keeps the capability off
on an emulator, and the rebuild lists every type (test_rebuild_credentials.py).
Measured on Floci (12-16, network.py): 1,027 listings / ~60 s without the
index, 73 listings / ~12 s with it, same rows (before the answer was
complete only for the verified types, review of 12-17).

It is also the check behind ``tagindex.VERIFIED_TYPES``, the only types an
answer against AWS is complete for: a rebuild through the index must find
every row, so a verified type the index missed fails it (nightly on real
AWS), and every verified type must be held by the stack. network.py declares
its KMS key here only (`with_key`; Floci 2.6 indexes keys too): a verified
type serves `by_owner` from the index (`list.owned`), the nightly's ~580
leftover keys otherwise read one by one by every owner search (12-25)."""

from __future__ import annotations

import os

import pytest

import adapter
from aws.conftest import aws_env, finished
from buldoz_aws.tagindex import MODE_ENV, VERIFIED_TYPES

# network.py: a VPC; the Tagging API index of the whole account (conftest.py § parallel runs)
pytestmark = [pytest.mark.quota("vpc"), pytest.mark.account_wide]

# with_key: network.py's KMS key (VERIFIED_TYPES), there only
ADDRESSES = {"vpc", "subnet", "web", "https", "jobs", "worker", "data", "key"}


def test_rebuild_lists_only_the_types_the_index_names(aws_engine):
    aws_engine.defaults["with_key"] = "yes"
    finished(aws_engine.run())
    before = {a: r["pid"] for a, r in aws_engine.state().items()}
    held = {r["type"] for r in aws_engine.state().values()}
    assert VERIFIED_TYPES <= held, f"verified without a stack here: {sorted(VERIFIED_TYPES - held)}"
    store_id = adapter.store_meta(aws_engine.store_path)["store_id"]
    try:
        aws_engine.providers["aws"]["env"] = {**aws_env(), MODE_ENV: "aws"}
        os.remove(aws_engine.store_path)
        report = aws_engine.rebuild(store_id=store_id)
        assert report["status"] == "rebuilt", report
        # the same rows as the type-by-type sweep: IAM (not indexed) still found by listing
        assert {r["address"] for r in report["rows"]} == ADDRESSES, report
        assert not report["conflicts"] and not report["vanished"], report
        # (Floci answers `partial` for the many types its Cloud Control does not list)
        assert {a: r["pid"] for a, r in aws_engine.state().items()} == before
        backend = report["search"]["backends"]["aws.default"]
        assert backend["owner_index"] == "used", report["search"]
        assert backend["listed"] <= backend["eligible"], report["search"]
        assert report["search"]["requests"] == backend["listed"] + report["search"]["retries"]
        finished(aws_engine.run(strict=True))
        assert aws_engine.run()["actions"] == []
    finally:
        aws_engine.providers["aws"]["env"] = aws_env()
        finished(aws_engine.run(case="empty"))
