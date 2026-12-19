"""The semantic backend operations of 05 (whoami, apply, observe by ids and by
owner, identify recover, import) served by the engine's plain-provider layer
(``BackendClient`` → ``PlainBackend``) over hashicorp/aws 6.75.0 on Floci,
with the tfaws overlay, for each M2 type but the queue (SQS: the engine
lifecycle; Floci's ``localhost:4566`` queue URLs cannot be imported,
tf-aws.md "what did not" 3)."""

from __future__ import annotations

import json
import uuid

import pytest

from buldoz_engine.backend import BackendClient
from buldoz_tfaws import KIND, OVERLAY, zip_hash

from .conftest import ACCOUNT, INSTANCE, NAME_PREFIX, tfaws_env

BACKEND = "tfaws.paris"
STORE = "plainstore"
TRUST = json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                             "Principal": {"Service": "lambda.amazonaws.com"}}]})


@pytest.fixture(scope="module")
def client(tfaws):
    c = BackendClient(KIND, [str(tfaws)], env=tfaws_env(), binary=str(tfaws), plain_overlay=str(OVERLAY),
                      schema_key=zip_hash(), pin=zip_hash()).start()
    yield c
    c.close()


def test_describe_and_whoami(client):
    described = client.description
    assert described["plain"] is True and described["protocol_version"] == 5
    assert {f"tfaws:{t}" for t in ("aws_vpc", "aws_iam_role", "aws_s3_bucket")} <= set(described["types"])
    me = client.whoami(BACKEND, INSTANCE, "observe")
    assert me["identity"] == {"account": ACCOUNT} and me["principal"].startswith("arn:aws:iam::")


def _parents(client, run: str, markers) -> dict[str, dict]:
    """A VPC and a security group the subnet and the rule need."""
    vpc = client.apply(BACKEND, INSTANCE, op="create", type_name="tfaws:aws_vpc", desired={"cidr_block": "10.7.0.0/16"},
                       ownership_tags=markers("vpc"))
    sg = client.apply(BACKEND, INSTANCE, op="create", type_name="tfaws:aws_security_group",
                      desired={"vpc_id": vpc.identifier["id"], "name": f"g-{run}", "description": "plain"},
                      ownership_tags=markers("sg"))
    return {"vpc": vpc, "sg": sg}


CASES = {
    "aws_vpc": (lambda run, p: {"cidr_block": "10.6.0.0/16"}, ["id"]),
    "aws_subnet": (lambda run, p: {"vpc_id": p["vpc"].identifier["id"], "cidr_block": "10.7.3.0/24"}, ["id"]),
    "aws_security_group": (lambda run, p: {"vpc_id": p["vpc"].identifier["id"], "name": f"s-{run}",
                                           "description": "x"}, ["id"]),
    "aws_vpc_security_group_ingress_rule": (lambda run, p: {
        "security_group_id": p["sg"].identifier["id"], "ip_protocol": "tcp", "from_port": 443, "to_port": 443,
        "cidr_ipv4": "10.0.0.0/8"}, ["id"]),
    "aws_iam_role": (lambda run, p: {"name": f"r-{run}", "assume_role_policy": TRUST}, ["name"]),
    "aws_s3_bucket": (lambda run, p: {"bucket": f"b-{run}"}, ["bucket"]),
}


@pytest.mark.parametrize("tf_type", sorted(CASES))
def test_semantic_operations(client, tf_type):
    run = NAME_PREFIX + uuid.uuid4().hex[:8]
    stack = f"st-{run}"

    def markers(address: str) -> dict[str, str]:
        return {"buldoz:managed-by": STORE, "buldoz:stack": stack, "buldoz:address": address}

    type_name = f"tfaws:{tf_type}"
    desired_of, identity = CASES[tf_type]
    made: list[tuple[str, object]] = []
    try:
        needs = tf_type in ("aws_subnet", "aws_security_group", "aws_vpc_security_group_ingress_rule")
        parents = _parents(client, run, markers) if needs else {}
        made += [(f"tfaws:aws_{'vpc' if k == 'vpc' else 'security_group'}", v) for k, v in parents.items()]
        desired = {**desired_of(run, parents), "tags": {"team": "a"}}
        done = client.apply(BACKEND, INSTANCE, op="create", type_name=type_name, desired=desired,
                            ownership_tags=markers("subject"))
        made.append((type_name, done))
        assert sorted(done.identifier) == identity
        assert done.properties["tags"] == {"team": "a", **markers("subject")}

        [slot] = client.observe(BACKEND, INSTANCE, [{"type": type_name, "by_ids": [done.identifier]}])
        [obs] = slot["observations"]
        assert obs["pid"] == done.pid and not slot["absent"] and not slot["partial"]

        owner = {"by_owner": {"store": STORE, "stack": stack}}
        [slot] = client.observe(BACKEND, INSTANCE, [{"type": type_name, **owner}])
        mine = [o["pid"] for o in slot["observations"] if o["tags"].get("buldoz:address") == "subject"]
        assert mine == [done.pid], slot  # (the security group case also finds its parent group: same stack)

        found = client.identify(BACKEND, INSTANCE, type_name=type_name, mode="recover", desired=desired,
                                ownership_tags=markers("subject"))
        assert found["found"]["pid"] == done.pid

        imported = client.import_(BACKEND, INSTANCE, type_name=type_name, identifier=done.identifier)
        assert imported["pid"] == done.pid
        assert imported["properties"]["tags"]["buldoz:address"] == "subject"

        updated = client.apply(BACKEND, INSTANCE, op="update", type_name=type_name,
                               desired={**desired, "tags": {"team": "b"}}, identifier=done.identifier,
                               ownership_tags=markers("subject"),
                               prior={"observed": obs["properties"], "applied": desired})
        assert updated.properties["tags"] == {"team": "b", **markers("subject")}  # markers kept
    finally:
        for name, item in reversed(made):
            client.apply(BACKEND, INSTANCE, op="delete", type_name=name, identifier=item.identifier,
                         prior={"observed": item.properties})
    [slot] = client.observe(BACKEND, INSTANCE, [{"type": type_name, "by_ids": [done.identifier]}])
    assert slot["absent"] == [done.identifier]
