"""Permissions (engine 18, M7.4; docs/plan/m7-aws-permissions.md), without an
endpoint: the service-reference snapshot and derived.json current; the
derivation failing on what it cannot know; the ``Permissions`` answers of every
type's sample for every operation the engine asks about (the contract kit's
rules, offline); the ``aws-iam-policy`` render (size, splitting, guards,
determinism); the check's batches and decisions. The simulator itself:
conformance/aws/test_permissions.py (Floci)."""

from __future__ import annotations

import importlib.util
import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from buldoz_aws.cloud import AwsCloud
from buldoz_aws.native.hooks import CALLS, HOOKS
from buldoz_aws.permissions import check, derive, render
from buldoz_aws.permissions.reference import load as load_reference
from buldoz_aws.permissions.runtime import MARKER_KEYS, data
from buldoz_aws.provider import BUNDLE, Extension
from buldoz_aws.registry import REPO
from buldoz_provider.contract_kit import _permission_operations
from buldoz_provider.permissions import LABELS, WRITE_LABELS, Query, phase_violations
from buldoz_provider.registry import Registry

REGISTRY = Registry(BUNDLE)
INSTANCE = {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}
TAGS = {MARKER_KEYS[0]: "store01", MARKER_KEYS[1]: "app"}
SAMPLES = REPO / "conformance" / "aws" / "samples"
GENERIC = ["aws:AWS::DynamoDB::Table", "aws:AWS::Events::Rule"]  # Cloud Control tier
ACTION = re.compile(r"^[a-z0-9-]+:[A-Za-z0-9]+$")


def _extension() -> Extension:
    index = json.loads((BUNDLE / "index.json").read_text("utf-8"))
    return Extension(REGISTRY, index, AwsCloud(REGISTRY))


EXT = _extension()


def ask(type_name: str | None, operation: str, *, phase: str = "apply", **query: Any) -> list[dict[str, Any]] | None:
    spec = REGISTRY.get(type_name) if type_name else None
    q = Query(query_id=1, phase=phase, type=type_name or "", operation=operation,
              ownership_tags=query.pop("ownership_tags", TAGS), **query)
    return EXT.permission_requirements(spec, q, INSTANCE)


def _filled(value: Any) -> Any:
    """A samples file's values as a plan's: ``{name}`` a literal, a whole-string
    need (``{role.Arn}``) a reference, an embedded placeholder some text."""
    if isinstance(value, str):
        whole = re.fullmatch(r"\{([a-z_]+)\.[A-Za-z0-9_.]+\}", value)
        if whole:
            return {"$t": "ref"}
        return re.sub(r"\{[^}]+\}", "bdztperm", value)
    if isinstance(value, dict):
        return {k: _filled(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_filled(v) for v in value]
    return value


def _samples() -> dict[str, dict[str, Any]]:
    out = {}
    for path in sorted(SAMPLES.rglob("*.yaml")):
        doc = yaml.safe_load(path.read_text("utf-8"))
        if isinstance(doc, dict) and "type" in doc and "sample" in doc:
            out[doc["type"]] = _filled(doc["sample"])
    return out


SAMPLE = _samples()


# --------------------------------------------------------------------------- build-time data


def _sync_script():
    spec = importlib.util.spec_from_file_location("sync_service_reference",
                                                  REPO / "scripts" / "sync_service_reference.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_service_reference_snapshot_is_the_closure_and_intact():
    assert _sync_script().check() == []


def test_derived_json_and_crosscheck_are_current():
    """derived.json and the CloudFormation cross-check are what a derivation gives
    now, every difference with the handlers explained (dismissed / beyond_cfn)."""
    assert derive.check() == []


def test_every_call_the_provider_makes_has_a_reference_entry():
    ref = load_reference()
    missing = []
    for client, op in sorted(derive.provider_calls()):
        try:
            ref.authorized(client, op)
        except LookupError:
            missing.append(f"{client}:{op}")
    assert missing == []


def test_every_mapped_type_is_derived():
    assert set(data()["types"]) == set(derive._mappings())
    assert len(data()["types"]) >= 18


def test_every_hook_declares_its_calls():
    assert set(CALLS) == set(HOOKS)


def test_an_unclassified_dependent_action_fails_the_derivation():
    ref = load_reference()
    with pytest.raises(derive.DeriveError, match=r"CreateFunction also authorizes [a-z]+:[A-Za-z]+: classify it"):
        derive.call_actions(ref, "lambda", "CreateFunction", {}, "AWS/Lambda/Function.yaml")


def test_a_stale_classification_fails_the_derivation():
    ref = load_reference()
    with pytest.raises(derive.DeriveError, match=r"does not"):
        derive.call_actions(ref, "sqs", "CreateQueue", {"sqs:TagQueue": "always", "sqs:DeleteQueue": "never"},
                            "AWS/SQS/Queue.yaml")


def test_unknown_overlay_keys_fail_the_derivation():
    ref = load_reference()
    drv = derive._mappings()["aws:AWS::SQS::Queue"]
    doctored = type(drv).__new__(type(drv))
    doctored.__dict__.update(drv.__dict__)
    doctored.doc = {**drv.doc, "x-permissions": {**drv.doc["x-permissions"], "extras": []}}
    with pytest.raises(derive.DeriveError, match=r"unknown x-permissions keys \['extras'\]"):
        derive.derive_type(ref, doctored)


# --------------------------------------------------------------------------- answers


def _ops(type_name: str) -> list[str]:
    return _permission_operations(REGISTRY.bundle.entry(type_name))


CASES = [(t, op) for t in sorted(SAMPLE) + GENERIC for op in _ops(t)]


@pytest.mark.parametrize(("type_name", "operation"), CASES, ids=[f"{t.split('::', 1)[1]}-{op}" for t, op in CASES])
def test_answers_follow_the_contract(type_name, operation):
    """The contract kit's rules (buldoz_provider.contract_kit.check_permissions)
    for every type and operation: well formed, of the query's phase, no write in
    a read-only phase, every action in the vendored reference."""
    read_only = operation.startswith("observe:") or operation == "identify:recover"
    phase = "observe" if read_only else "apply"
    reqs = ask(type_name, operation, phase=phase, desired=SAMPLE.get(type_name, {}))
    if reqs is None:  # unsupported: the engine says so
        return
    if operation == "create":
        assert reqs
    known = data()["labels"]
    for r in reqs:
        assert ACTION.match(r["action"]), r
        assert r["phase"] == phase
        assert set(r["labels"]) <= set(LABELS), r
        assert len(r["resource"]) == 1 and set(r["resource"]) <= {"exact", "pattern", "any"}, r
        assert r["certainty"] in ("always", "conditional", "possible")
        if REGISTRY.get(type_name).name in data()["types"]:
            assert r["action"] in known, r  # native tier: only what the reference lists
    assert phase_violations(reqs) == []
    if read_only:
        assert not [r for r in reqs if set(r["labels"]) & WRITE_LABELS]


def test_sqs_create_writes_markers_update_needs_them():
    created = ask("aws:AWS::SQS::Queue", "create", desired={"QueueName": "orders"})
    by = {r["action"]: r for r in created}
    assert {"sqs:CreateQueue", "sqs:TagQueue", "sqs:GetQueueAttributes", "sqs:ListQueueTags"} <= set(by)
    arn = "arn:aws:sqs:eu-west-3:123456789012:orders"
    assert by["sqs:CreateQueue"]["resource"] == {"exact": arn}
    tags = {(c["kind"], c.get("key"), tuple(c.get("values") or [])) for c in by["sqs:CreateQueue"]["conditions"]}
    assert {("request_tag", MARKER_KEYS[0], ("store01",)), ("request_tag", MARKER_KEYS[1], ("app",)),
            ("native", "aws:RequestedRegion", ("eu-west-3",))} <= tags
    deleted = ask("aws:AWS::SQS::Queue", "delete",
                  identifier={"QueueUrl": "https://sqs.eu-west-3.amazonaws.com/123456789012/orders"})
    assert [r["action"] for r in deleted] == ["sqs:DeleteQueue"]
    assert {(c["kind"], c["key"]) for c in deleted[0]["conditions"]} >= {("resource_tag", MARKER_KEYS[0]),
                                                                         ("resource_tag", MARKER_KEYS[1])}


def test_a_name_the_plan_does_not_know_is_a_pattern():
    reqs = ask("aws:AWS::S3::Bucket", "create", desired={"BucketName": {"$t": "autoname", "prefix": "data"}})
    create = next(r for r in reqs if r["action"] == "s3:CreateBucket")
    assert create["resource"]["pattern"].startswith("arn:aws:s3:::data")
    # ABAC is off on the buckets the provider makes: no resource-tag condition (resource_tag_off)
    assert not [c for r in reqs for c in r["conditions"] if c["kind"] == "resource_tag"]


def test_global_services_carry_no_region_condition():
    reqs = ask("aws:AWS::IAM::Role", "create", desired={"RoleName": "r1", "AssumeRolePolicyDocument": {}})
    assert reqs and not [c for r in reqs for c in r["conditions"] if c.get("key") == "aws:RequestedRegion"]


def test_lambda_create_passes_its_role():
    reqs = ask("aws:AWS::Lambda::Function", "create", desired=SAMPLE["aws:AWS::Lambda::Function"])
    passes = [r for r in reqs if r["action"] == "iam:PassRole"]
    assert passes and passes[0]["resource"] == {"pattern": "arn:aws:iam::123456789012:role/*"}
    assert not [c for c in passes[0]["conditions"] if c["kind"] in ("request_tag", "resource_tag")]
    assert [r for r in reqs if r["action"] == "lambda:DeleteFunction" and r["contingent"]]


ESM = "aws:AWS::Lambda::EventSourceMapping"
ESM_ACTIONS = {f"lambda:{verb}EventSourceMapping" for verb in ("Create", "Get", "Update", "Delete")}


# the operator each mapping action's lambda:FunctionArn condition takes (None: no condition)
ESM_SCOPE = {"lambda:CreateEventSourceMapping": "ArnLike", "lambda:UpdateEventSourceMapping": "ArnLike",
             "lambda:DeleteEventSourceMapping": "ArnLikeIfExists", "lambda:GetEventSourceMapping": None}


def test_event_source_mapping_actions_are_on_any_scoped_by_function():
    """Real AWS authorizes the mapping actions on resource * (M7.5 trial, 12-21: Get and
    Delete denied "on resource: *" under a statement on the mapping's ARN, which the
    reference lists), scoped by lambda:FunctionArn on the function fed. A mapping being
    deleted or gone has no such key (night of 12-23: under ArnLike every Get polling a
    deleted mapping until gone was denied "on resource: *"): Get has no condition, Delete
    ArnLikeIfExists, Create and Update (which send the function) ArnLike."""
    for action, operator in ESM_SCOPE.items():
        own = data()["types"][ESM]["calls"][f"lambda:{action.split(':')[1]}"][0]
        assert own["resource"] == "any" and "bind" not in own, own
        assert [(c["key"], c["operator"]) for c in own.get("conditions") or []] == \
            ([("lambda:FunctionArn", operator)] if operator else []), own
    fn = "arn:aws:lambda:eu-west-3:123456789012:function:"
    for desired, value in (({"FunctionName": "fn1", "EventSourceArn": "x"}, fn + "fn1"),
                           ({"FunctionName": fn + "fn2:live", "EventSourceArn": "x"}, fn + "fn2:live"),
                           ({"FunctionName": {"$t": "ref"}, "EventSourceArn": "x"}, fn + "*"),
                           (None, fn + "*")):
        seen = set()
        for operation in ("create", "read", "update:attributes", "delete"):
            query = {"identifier": {"Id": "6c1f0a52-0000-4000-8000-000000000000"}}
            if desired is not None:
                query["desired"] = desired
            for r in ask(ESM, operation, **query) or []:
                if r["action"] not in ESM_ACTIONS:
                    continue
                seen.add(r["action"])
                assert r["resource"] == {"any": True}, r
                operator = ESM_SCOPE[r["action"]]
                scope = [c for c in r["conditions"] if c.get("key") == "lambda:FunctionArn"]
                assert scope == ([{"kind": "native", "key": "lambda:FunctionArn", "operator": operator,
                                   "values": [value]}] if operator else []), r
                assert not [c for c in r["conditions"] if c["kind"] == "resource_tag"], r
        assert seen >= ESM_ACTIONS - ({"lambda:CreateEventSourceMapping"} if desired is None else set())


def test_vpc_endpoint_writes_are_also_authorized_on_its_attachments():
    """A1 run of 12-23: CreateVpcEndpoint of a gateway endpoint denied "on resource:
    …:route-table/rtb-…". Create and Modify (the Add*/Remove* lists) are asked on the
    route tables, subnets and security groups too (lists of ids: any of the type in the
    account and region); the delete is on the endpoint alone."""
    ec2 = "arn:aws:ec2:eu-west-3:123456789012:"
    want = {f"{ec2}{t}/*" for t in ("route-table", "subnet", "security-group")}
    desired = {"VpcId": "vpc-1", "ServiceName": "com.amazonaws.eu-west-3.s3", "VpcEndpointType": "Gateway",
               "RouteTableIds": ["rtb-1", "rtb-2"]}
    for operation, action in (("create", "ec2:CreateVpcEndpoint"), ("update:attributes", "ec2:ModifyVpcEndpoint")):
        reqs = ask("aws:AWS::EC2::VPCEndpoint", operation, identifier={"Id": "vpce-1"}, desired=desired) or []
        on = {r["resource"].get("pattern", r["resource"].get("exact")) for r in reqs if r["action"] == action}
        assert want <= on, (operation, sorted(on))
    reqs = ask("aws:AWS::EC2::VPCEndpoint", "delete", identifier={"Id": "vpce-1"}, desired=desired) or []
    on = {r["resource"].get("pattern", r["resource"].get("exact")) for r in reqs if r["action"] == "ec2:DeleteVpcEndpoints"}
    assert on and not on & want, sorted(on)


def test_route_table_disassociation_is_also_authorized_on_the_subnet():
    """A1 run of 12-23: DisassociateRouteTable denied "on resource: …:subnet/subnet-…"
    under a statement on the route table alone (the reference lists both, optional)."""
    reqs = ask("aws:AWS::EC2::SubnetRouteTableAssociation", "delete", identifier={"Id": "rtbassoc-1"},
               desired={"SubnetId": "subnet-1", "RouteTableId": "rtb-1"}) or []
    on = {r["resource"].get("pattern", r["resource"].get("exact")) for r in reqs
          if r["action"] == "ec2:DisassociateRouteTable"}
    ec2 = "arn:aws:ec2:eu-west-3:123456789012:"
    assert {f"{ec2}subnet/subnet-1", f"{ec2}route-table/rtb-1"} <= on, sorted(on)


def test_observe_by_owner_reads_the_tagging_index_and_writes_nothing():
    reqs = ask("aws:AWS::IAM::Role", "observe:by_owner", phase="observe")
    assert reqs and not [r for r in reqs if set(r["labels"]) & WRITE_LABELS]


def test_cloud_control_tier_lists_the_handler_permissions():
    reqs = ask("aws:AWS::DynamoDB::Table", "create", desired={"TableName": "t"})
    actions = {r["action"] for r in reqs}
    assert {"cloudformation:CreateResource", "dynamodb:CreateTable"} <= actions
    handler = next(r for r in reqs if r["action"] == "dynamodb:CreateTable")
    assert handler["certainty"] == "possible" and handler["resource"] == {"any": True}


def test_untyped_calls():
    check_reqs = ask(None, "check_permissions", phase="observe")
    assert "iam:SimulatePrincipalPolicy" in {r["action"] for r in check_reqs}
    secret = ask(None, "get_secret", phase="secrets", uri="ssm:/app/db")
    assert {r["action"] for r in secret} >= {"ssm:GetParameter"}
    assert secret[0]["resource"] == {"exact": "arn:aws:ssm:eu-west-3:123456789012:parameter/app/db"}
    assert ask(None, "get_secret", phase="secrets", uri="vault:x") is None


def test_answers_are_fast():
    """Pure lookups in data precomputed at build time: a 1,000-query stack in well
    under a second (engine 18 § Performance)."""
    queries = [(t, op) for t, op in CASES if not op.startswith("observe")]
    queries = (queries * (1000 // len(queries) + 1))[:1000]
    data()  # loaded once per process
    start = time.perf_counter()
    for t, op in queries:
        ask(t, op, desired=SAMPLE.get(t, {}))
    assert time.perf_counter() - start < 5.0  # ~0.3 s here; the margin is for loaded CI runners


# --------------------------------------------------------------------------- render


def _stack_requirements() -> list[dict[str, Any]]:
    out = []
    for t in sorted(SAMPLE):
        for op in ("create", "update", "delete", "tag", "untag"):
            out += ask(t, op, desired=SAMPLE[t]) or []
        out += ask(t, "observe:by_owner", phase="observe") or []
    return out


def _policies(rendered) -> list[dict[str, Any]]:
    return [json.loads(d["content"]) for d in rendered["documents"]]


def test_render_covers_every_requirement_within_the_size_limit():
    reqs = _stack_requirements()
    out = render.render(reqs, name_prefix="app")
    covered = {i for d in out["documents"] for i in d["requirement_indexes"]}
    covered |= {n["requirement_index"] for n in out["not_rendered"]}
    assert covered == set(range(len(reqs)))
    for doc in out["documents"]:
        assert len(re.sub(r"\s", "", doc["content"])) <= render.MAX_SIZE
        assert doc["media_type"] == render.MEDIA_TYPE
        policy = json.loads(doc["content"])
        assert policy["Version"] == "2012-10-17"
        assert set(policy) == {"Version", "Statement"}
        sids = [s["Sid"] for s in policy["Statement"]]
        assert len(set(sids)) == len(sids)  # IAM refuses a repeated Sid
        for stmt in policy["Statement"]:
            assert set(stmt) <= {"Sid", "Effect", "Action", "Resource", "Condition"}
            assert stmt["Effect"] in ("Allow", "Deny") and stmt["Action"] and stmt["Resource"]
            assert re.fullmatch(r"[A-Za-z0-9]+", stmt["Sid"])
            for action in stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]:
                assert ACTION.match(action) or re.fullmatch(r"[a-z0-9-]+:[A-Za-z0-9]*\*", action), action
            for operator, keys in (stmt.get("Condition") or {}).items():
                assert re.fullmatch(r"((ForAnyValue|ForAllValues):)?(String(Not)?Equals|StringLike|ArnLike|Null|Bool)(IfExists)?",
                                    operator), operator
                assert all(isinstance(v, (str, list)) for v in keys.values())
    assert len({d["name"] for d in out["documents"]}) == len(out["documents"])
    assert {d["name"].rsplit("-", 1)[0] for d in out["documents"]} == {"app-apply", "app-observe"}


def test_render_is_deterministic():
    reqs = _stack_requirements()
    once, twice = render.render(reqs), render.render(list(reqs))
    assert once == twice
    shuffled = list(reversed(reqs))
    assert [d["content"] for d in render.render(shuffled)["documents"]] == [d["content"] for d in once["documents"]]


def test_render_splits_and_reports():
    reqs = [{"phase": "apply", "action": "sqs:DeleteQueue", "certainty": "always", "labels": ["write"],
             "resource": {"exact": f"arn:aws:sqs:eu-west-3:123456789012:queue-number-{n:04d}"}, "conditions": []}
            for n in range(400)]
    out = render.render(reqs, guard_markers=False)
    assert len(out["documents"]) > 1
    assert [w["code"] for w in out["warnings"]] == ["split"]
    assert sorted(i for d in out["documents"] for i in d["requirement_indexes"]) == list(range(400))
    tiny = render.render(reqs[:1], max_size=60)
    assert tiny["documents"] == [] and [n["requirement_index"] for n in tiny["not_rendered"]] == [0]


def test_conflicting_conditions_are_not_rendered_never_dropped():
    req = {"phase": "apply", "action": "sqs:CreateQueue", "resource": {"any": True}, "labels": ["write"],
           "certainty": "always", "conditions": [
               {"kind": "request_tag", "key": MARKER_KEYS[1], "values": ["a"]},
               {"kind": "request_tag", "key": MARKER_KEYS[1], "values": ["b"]}]}
    out = render.render([req])
    assert [n["requirement_index"] for n in out["not_rendered"]] == [0]


def test_marker_guard_shape():
    """◆ settled in M7.4 (render.py docstring): Deny writing a marker other than
    the set's values, Deny removing a marker; S3's whole-set tagging unguarded."""
    reqs = ask("aws:AWS::SQS::Queue", "create", desired={"QueueName": "orders"})
    reqs += ask("aws:AWS::SQS::Queue", "untag",
                identifier={"QueueUrl": "https://sqs.eu-west-3.amazonaws.com/123456789012/orders"}) or []
    reqs += ask("aws:AWS::S3::Bucket", "update:tags", identifier={"BucketName": "b1"},
                desired={"BucketName": "b1", "Tags": [{"Key": "team", "Value": "a"}]})
    out = render.render(reqs, name_prefix="app")
    first = _policies(out)[0]["Statement"]
    deny = {s["Sid"]: s for s in first if s["Effect"] == "Deny"}
    assert set(deny) == {"ApplyGuardMarkersBuldozManagedBy", "ApplyGuardMarkersBuldozStack", "ApplyGuardMarkersRemoval"}
    stack = deny["ApplyGuardMarkersBuldozStack"]
    assert "sqs:TagQueue" in stack["Action"] and stack["Resource"] == "*"
    assert stack["Condition"] == {"ForAnyValue:StringEquals": {"aws:TagKeys": [MARKER_KEYS[1]]},
                                  "StringNotEquals": {f"aws:RequestTag/{MARKER_KEYS[1]}": ["app"]}}
    removal = deny["ApplyGuardMarkersRemoval"]["Condition"]
    assert removal["ForAnyValue:StringEquals"] == {"aws:TagKeys": list(MARKER_KEYS[:2])}
    assert removal["Null"] == {f"aws:RequestTag/{k}": "true" for k in MARKER_KEYS[:2]}
    assert "sqs:UntagQueue" in deny["ApplyGuardMarkersRemoval"]["Action"]
    unguarded = [w for w in out["warnings"] if w["code"] == "unguarded"]
    assert unguarded and "s3:PutBucketTagging" in unguarded[0]["message"]


def test_without_scope_tags_no_tag_condition_and_no_guard():
    reqs = ask("aws:AWS::SQS::Queue", "create", desired={"QueueName": "orders"})
    out = render.render(reqs, scope_tags=False)
    text = "".join(d["content"] for d in out["documents"])
    assert "aws:RequestTag" not in text and "Deny" not in text
    assert "aws:RequestedRegion" in text  # native conditions stay


def test_compaction_is_exact():
    reqs = [{"phase": "observe", "action": a, "resource": {"any": True}, "labels": ["read"], "certainty": "always",
             "conditions": []} for a in sorted(data()["labels"]) if a.startswith("sqs:Get")]
    out = render.render(reqs, compact=True)
    stmt = _policies(out)[0]["Statement"][0]
    assert stmt["Action"] == "sqs:Get*"
    assert [w["code"] for w in out["warnings"]] == ["compacted"]


# --------------------------------------------------------------------------- check


def test_check_principals():
    assert check.session_role("arn:aws:sts::123456789012:assumed-role/deployer/run-1") == \
        ("aws", "123456789012", "deployer")
    assert check.simulable("arn:aws:iam::123456789012:role/deployer")
    assert check.simulable("arn:aws:iam::123456789012:user/ci")
    assert not check.simulable("arn:aws:iam::123456789012:root")


def test_check_batches_and_context():
    reqs = ask("aws:AWS::SQS::Queue", "create", desired={"QueueName": "orders"})
    reqs += ask("aws:AWS::S3::Bucket", "create", desired={"BucketName": {"$t": "autoname", "prefix": "data"}})
    planned = check.batches(reqs)
    answered = sorted(i for b in planned for ids in b["indexes"].values() for i in ids)
    assert answered == list(range(len(reqs)))
    create = next(b for b in planned if "sqs:CreateQueue" in b["actions"])
    context = {e["ContextKeyName"]: e for e in create["context"]}
    assert context[f"aws:RequestTag/{MARKER_KEYS[1]}"]["ContextKeyValues"] == ["app"]
    assert context["aws:TagKeys"]["ContextKeyType"] == "stringList"
    assert sorted(context["aws:TagKeys"]["ContextKeyValues"]) == sorted(MARKER_KEYS[:2])
    bucket = next(b for b in planned if "s3:CreateBucket" in b["actions"])
    assert bucket["resource"].startswith("arn:aws:s3:::data") and "*" not in bucket["resource"]
    many = [{"action": f"sqs:Action{n}", "resource": {"any": True}, "conditions": []} for n in range(250)]
    assert [len(b["actions"]) for b in check.batches(many)] == [100, 100, 50]


@pytest.mark.parametrize(("result", "want"), [
    ({"EvalDecision": "allowed", "MatchedStatements": [{"SourcePolicyId": "p"}]}, ("allowed", None)),
    ({"EvalDecision": "implicitDeny"}, ("denied", "not_granted")),
    ({"EvalDecision": "explicitDeny", "MatchedStatements": [{"SourcePolicyId": "guard"}]}, ("denied", "explicit_deny")),
    ({"EvalDecision": "implicitDeny", "PermissionsBoundaryDecisionDetail": {"AllowedByPermissionsBoundary": False}},
     ("denied", "boundary")),
    ({"EvalDecision": "implicitDeny", "OrganizationsDecisionDetail": {"AllowedByOrganizations": False}},
     ("denied", "organization")),
    ({"EvalDecision": "implicitDeny", "MissingContextValues": ["aws:RequestTag/x"]}, ("unknown", None)),
    ({"EvalDecision": "allowed", "ResourceSpecificResults": [{"EvalResourceDecision": "explicitDeny"}]},
     ("denied", "explicit_deny")),
])
def test_check_decisions(result, want):
    got = check.decision(result)
    assert (got["decision"], got.get("denied_by")) == want


def test_check_results_cover_every_requirement():
    reqs = [{"action": "sqs:CreateQueue", "resource": {"any": True}, "conditions": []},
            {"action": "sns:CreateTopic", "resource": {"any": True}, "conditions": []}]
    planned = check.batches(reqs)
    out = check.results(reqs, planned, [{"results": [{"EvalActionName": "sqs:createqueue",
                                                       "EvalDecision": "allowed"}]}])
    assert [(r["index"], r["decision"]) for r in out] == [(0, "allowed"), (1, "unknown")]
    failed = check.results(reqs, planned, [{"error": "AccessDenied: no"}])
    assert {r["decision"] for r in failed} == {"unknown"} and "AccessDenied" in failed[0]["reason"]


def test_capability():
    cap = EXT.permissions_capability()
    assert cap.requirements and cap.check and list(cap.render_formats) == [render.FORMAT]
    assert len(cap.condition_kinds) == 4


def test_derived_json_ships_in_the_package():
    assert Path(derive.DERIVED).is_file() and derive.DERIVED.parent.name == "permissions"
