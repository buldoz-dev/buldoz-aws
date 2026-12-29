"""The draft generator (scripts/draft_type.py) and its back-test (scripts/backtest_draft.py):
docs/plan/aws-coverage.md § Draft generator.

Golden files: the drafts of ``draft_type.GOLDEN_TYPES``, byte for byte, under
``draft-golden/`` (the repository layout). After a change to the generator, or a
botocore / CloudFormation archive refresh, review the diff of::

    uv run python scripts/draft_type.py --golden

The weekly input refresh runs it and lists what moved in its pull request's body.
"""

from __future__ import annotations

import importlib.util
import json
import sys

import botocore.session
import jsonschema
import pytest
import yaml

from buldoz_aws.native import check
from buldoz_aws.registry import REPO

pytestmark = pytest.mark.offline



def _module(name: str):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


dt = _module("draft_type")
bt = _module("backtest_draft")
GOLDEN, GOLDEN_TYPES = dt.GOLDEN, dt.GOLDEN_TYPES


@pytest.fixture(scope="module")
def drafts():
    cache: dict[str, object] = {}

    def get(type_name: str, served: tuple[str, ...] | None = None):
        key = (type_name, served)
        if key not in cache:
            cache[key] = dt.draft(type_name, served)
        return cache[key]
    return get


def shape(service: str, op: str, member: str, *, output: bool = False):
    model = botocore.session.get_session().get_service_model(service).operation_model(op)
    return (model.output_shape if output else model.input_shape).members[member]


# --------------------------------------------------------------------------- names


def test_words_and_stems():
    assert dt.tokens("KMSKeyId") == ["kms", "key", "id"]
    assert dt.tokens("logGroupNamePrefix") == ["log", "group", "name", "prefix"]
    assert dt.stem("enabled") == dt.stem("enable") == "enable"
    assert dt.stem("policies") == "policy"
    assert dt.split_op("CreateLogGroup") == ("Create", "LogGroup")
    assert dt.kebab("SecurityGroup") == "security-group"
    assert dt.singular("SubnetIds") == "SubnetId"


@pytest.mark.parametrize(("prop", "member", "type_name", "level"), [
    ("QueueName", "QueueName", "Queue", 3),
    ("TopicName", "Name", "Topic", 2),          # the type's prefix dropped
    ("Arn", "QueueArn", "Queue", 2),            # … or added
    ("BucketName", "Bucket", "Bucket", 2),
    ("Id", "GroupId", "SecurityGroup", 2),      # a generic Id
    ("ManagedPolicyName", "PolicyName", "ManagedPolicy", 2),
    ("EnableKeyRotation", "KeyRotationEnabled", "Key", 1),  # same words only: flagged
    ("VpcId", "SubnetId", "Subnet", 0),
])
def test_property_member_matching(prop, member, type_name, level):
    assert dt.match_level(prop, member, type_name) == level


def test_similarity_names_the_type():
    assert dt.similarity("Subnets", "Subnet") == 1.0
    assert dt.similarity("SubnetAttribute", "Subnet") == 0.5
    assert dt.similarity("Vpc", "Subnet") == 0.0


# --------------------------------------------------------------------------- inputs


def test_service_and_action_operations():
    f = dt.facts_of("AWS::ElasticLoadBalancingV2::TargetGroup")
    assert dt.resolve_service(f, dt.main_prefix(f))[0] == "elbv2"  # the prefix is elasticloadbalancing
    ops = dt.action_ops("s3", "s3")  # the reference snapshot's operation ↔ action table
    assert "PutBucketEncryption" in ops["PutEncryptionConfiguration"]
    assert ops["ListAllMyBuckets"] == ["ListBuckets"]
    assert dt.action_ops("ssm", "ssm")["PutParameter"] == ["PutParameter"]


def test_tag_shapes_and_expressions():
    assert dt.tag_shape(shape("sqs", "TagQueue", "Tags")) == "map"
    assert dt.tag_shape(shape("sns", "TagResource", "Tags")) == "kv"
    kms = dt.tag_shape(shape("kms", "TagResource", "Tags"))
    assert kms == "kv:TagKey:TagValue"
    assert dt.tags_value("map") == "$tags" and dt.tags_value("kv") == "$tags_kv"
    assert dt.tags_value(kms) == "$kv_list(tags, 'TagKey', 'TagValue')"
    assert dt.tags_read(kms, "t") == "$tag_list(kv_map(t, 'TagKey', 'TagValue'))"


def test_attribute_keys_from_the_key_enum_or_the_documentation():
    assert "VisibilityTimeout" in dt.attribute_keys(shape("sqs", "CreateQueue", "Attributes"))  # enum
    assert "DisplayName" in dt.attribute_keys(shape("sns", "CreateTopic", "Attributes"))  # documentation


def test_codecs_from_the_type_mismatch():
    f = dt.facts_of("AWS::SQS::Queue")
    assert dt.codec_for(f, "DelaySeconds", "string") == "int_string"
    assert dt.codec_for(f, "FifoQueue", "string") == "bool_string"
    assert dt.codec_for(f, "RedrivePolicy", "string") == "json_string"
    assert dt.codec_for(f, "DelaySeconds", "integer") is None
    assert dt.codec_for(dt.facts_of("AWS::KMS::Key"), "KeyPolicy", "string") == "json"  # an access policy


def test_waiter_acceptors_become_conditions():
    assert dt._acceptor({"matcher": "pathAll", "argument": "Subnets[].State", "expected": "available",
                         "state": "success"}) == "poll.Subnets[0].State == 'available'"
    assert dt._acceptor({"matcher": "path", "argument": "Table.TableStatus", "expected": "ACTIVE"}) \
        == "poll.Table.TableStatus == 'ACTIVE'"
    assert dt._acceptor({"matcher": "error", "expected": "X"}) is None


def test_arn_formats_and_templates(drafts):
    d = drafts("AWS::Logs::LogGroup")
    rtype, fmt, variables = dt.arn_format(d)
    assert (rtype, variables) == ("logs:log-group", ["LogGroupName"])
    assert dt.arn_template(fmt, {"LogGroupName": "id.LogGroupName"}) == \
        "arn:${instance.partition}:logs:${instance.region}:${instance.account}:log-group:${id.LogGroupName}"


# --------------------------------------------------------------------------- the parts


def test_sns_topic_identity_is_the_derived_arn_and_attributes_go_one_per_call(drafts):
    m = drafts("AWS::SNS::Topic").mapping
    assert m["create"]["identifier"] == {
        "TopicArn": "arn:${instance.partition}:sns:${instance.region}:${instance.account}:${props.TopicName}"}
    assert m["create"]["call"]["params"]["Name"] == "$props.TopicName"
    entry = next(e for e in m["update"] if e.get("per_property"))
    assert entry["call"]["params"] == {"TopicArn": "$id.TopicArn", "AttributeName": "$name",
                                       "AttributeValue": "$value"}
    assert "FifoTopic" not in entry["covers"]  # create-only
    assert m["create"]["returns_existing"]["code"] == "TopicAlreadyExists"


def test_sqs_queue_packs_attributes_with_codecs(drafts):
    m = drafts("AWS::SQS::Queue").mapping
    assert m["create"]["identifier"] == {"QueueUrl": "$out.QueueUrl"}
    assert "VisibilityTimeout" in m["create"]["call"]["params"]["Attributes"]["$pack"]
    assert m["codecs"]["VisibilityTimeout"] == "int_string"
    assert m["read"]["properties"]["Arn"] == "$queue.Attributes.QueueArn"
    assert m["read"]["calls"][0]["params"]["AttributeNames"] == ["All"]
    assert m["lookup"]["call"] == {"op": "GetQueueUrl", "params": {"QueueName": "$key.QueueName"}}


def test_log_group_tags_on_the_built_arn_and_retention_after_create(drafts):
    m = drafts("AWS::Logs::LogGroup").mapping
    assert m["create"]["identifier"] == {"LogGroupName": "$props.LogGroupName"}
    assert m["tags"]["tag"]["params"] == {"resourceArn": "$arn", "tags": "$tags"}
    call = m["read"]["calls"][0]
    assert (call["params"], call["items"], call["match"]) == (
        {"logGroupNamePrefix": "$id.LogGroupName"}, "logGroups", {"logGroupName": "$id.LogGroupName"})
    retention = next(e for e in m["update"] if e["covers"] == ["RetentionInDays"])
    assert retention["after_create"] is True
    assert retention["unset"]["op"] == "DeleteRetentionPolicy"
    assert m["read"]["created_at"] == "$epoch_ms(group.creationTime)"


def test_subnet_waits_filters_and_skips_default_subnets(drafts):
    m = drafts("AWS::EC2::Subnet", ("VpcId", "CidrBlock", "AvailabilityZone", "MapPublicIpOnLaunch", "Tags",
                                    "SubnetId")).mapping
    assert m["create"]["call"]["wait"] == {"call": {"op": "DescribeSubnets",
                                                    "params": {"SubnetIds": ["$out.Subnet.SubnetId"]}},
                                           "until": "$poll.Subnets[0].State == 'available'"}
    assert m["read"]["calls"][0]["not_found"] == "InvalidSubnetID.NotFound"
    assert m["list"]["where"] == "$!(item.DefaultForAz)"
    assert m["list"]["params"]["by_ids"] == {"Filters": [{"Name": "subnet-id", "Values": "$ids[].SubnetId"}]}
    assert m["tags"]["untag"]["params"]["Tags"] == "$keys[].{Key: @}"
    entry = m["update"][0]
    assert entry["call"]["params"]["MapPublicIpOnLaunch"] == {"Value": "$to_bool(props.MapPublicIpOnLaunch)"}
    assert entry["call"]["retry"]["classes"] == ["NotFound"]  # the sibling VPC mapping's pattern
    assert m["x-permissions"]["related"] == [{"type": "ec2:vpc", "arn": {"VpcId": "$props.VpcId"},
                                              "actions": ["ec2:CreateSubnet"]}]


def test_ec2_attributes_one_entry_each(drafts):
    m = drafts("AWS::EC2::Subnet").mapping
    modify = [e for e in m["update"] if e["call"]["op"] == "ModifySubnetAttribute"]
    assert len(modify) > 1 and all(len(e["covers"]) == 1 for e in modify)


def test_kms_key_enable_disable_pairs_and_deleting_states(drafts):
    m = drafts("AWS::KMS::Key").mapping
    rotation = next(e for e in m["update"] if e["covers"] == ["EnableKeyRotation"])
    assert [c["op"] for c in rotation["call"]] == ["EnableKeyRotation", "DisableKeyRotation"]
    assert rotation["after_create"] is True
    assert "PendingDeletion" in m["read"]["calls"][0]["absent_if"]
    assert m["delete"]["errors"] == {"KMSInvalidStateException": "OperationInProgress"}
    assert m["x-permissions"]["calls"]["CreateKey"]["kms:PutKeyPolicy"] == {"when": "$props.KeyPolicy"}


def test_unserved_properties_explain_dismissed_permissions(drafts):
    d = drafts("AWS::Logs::LogGroup", ("LogGroupName", "RetentionInDays", "Tags", "Arn"))
    dismissed = d.mapping["x-permissions"]["dismissed"]
    assert dismissed["logs:PutDataProtectionPolicy"] == "DataProtectionPolicy is not served"
    assert dismissed["logs:PutIndexPolicy"] == "FieldIndexPolicies are not served"
    assert dismissed["logs:CreateLogDelivery"].startswith("TODO")


def test_ssm_parameter_update_is_the_put_again(drafts):
    m = drafts("AWS::SSM::Parameter").mapping
    entry = next(e for e in m["update"] if e["call"]["op"] == "PutParameter")
    assert entry["call"]["params"]["Overwrite"] is True and "Tags" not in entry["call"]["params"]
    assert m["tags"]["tag"]["params"] == {"ResourceId": "$id.Name", "ResourceType": "Parameter",
                                          "Tags": "$tags_kv"}


# --------------------------------------------------------------------------- outputs


@pytest.mark.parametrize("type_name", ["AWS::SQS::Queue", "AWS::EC2::Subnet", "AWS::KMS::Key", *GOLDEN_TYPES,
                                       "AWS::DynamoDB::Table", "AWS::ElasticLoadBalancingV2::TargetGroup"])
def test_drafts_load_and_validate(drafts, type_name):
    """The draft is a mapping the interpreter loads (schema, expressions), always refused by
    test_no_draft_left (x-draft); the samples skeleton is a valid samples file."""
    d = drafts(type_name)
    texts = dt.outputs(d)
    mapping = yaml.safe_load(next(iter(texts.values())))
    check(mapping, type_name)
    assert mapping["x-draft"], "a draft always carries x-draft notes"
    samples = json.loads((REPO / "conformance" / "aws" / "samples" / "samples.schema.json").read_text("utf-8"))
    jsonschema.validate(d.samples, samples)
    assert [s["name"] for s in d.scenarios["scenarios"]][:2] in (["create", "read"], ["create", "plan-identifier"])


def test_drafts_are_deterministic():
    assert dt.outputs(dt.draft("AWS::KMS::Key")) == dt.outputs(dt.draft("AWS::KMS::Key"))


def test_write_keeps_existing_files_unless_forced(tmp_path, drafts):
    d = drafts("AWS::EC2::RouteTable")
    first = dt.write(d, tmp_path)
    assert len(first) == 4
    target = tmp_path / first[0]
    target.write_text("mine", "utf-8")
    assert dt.write(d, tmp_path) == [] and target.read_text("utf-8") == "mine"
    assert len(dt.write(d, tmp_path, force=True)) == 4 and target.read_text("utf-8") != "mine"


def test_yaml_emitter_round_trips():
    value = {"a": {"$pack": ["X", "Y"]}, "b": "$kv_list(tags, 'k', 'v')", "c": [{"op": "Op", "params": {}}],
             "d": "x: y", "e": ["$keys[].{Key: @}"], "f": True}
    assert yaml.safe_load(dt.dump(value, "header")) == value


@pytest.mark.parametrize("type_name", GOLDEN_TYPES)
def test_golden_drafts(drafts, type_name):
    for rel, text in dt.outputs(drafts(type_name)).items():
        golden = GOLDEN / rel
        assert golden.is_file(), f"missing golden file {rel} (module docstring: how to write them)"
        assert text == golden.read_text("utf-8"), f"{rel} differs from the golden draft (module docstring)"


def test_golden_report_tells_a_version_bump_from_a_content_change():
    old = "# X: DRAFT from s.json and botocore 1.44.23 `ssm`.\nformat: 1\n"
    bumped = old.replace("1.44.23", "1.45.8")
    report = dt.golden_report([("a.yaml", old, bumped), ("b.yaml", old, bumped + "read: {}\n"),
                               ("c.md", None, "new\n")])
    assert "- `a.yaml`: botocore version only" in report
    assert "- `b.yaml`: **content**" in report and "+read: {}" in report
    assert "- `c.md`: new file" in report
    assert "<code>a.yaml</code>" not in report  # a version bump gets no diff
    assert "No golden draft moved" in dt.golden_report([])
    big = old + "".join(f"line {i}\n" for i in range(2000))
    cut = dt.golden_report([("d.yaml", old, big), ("e.yaml", old, big)], max_diff_chars=1000)
    assert len(cut) < 2000 and cut.count("(cut: the pull request's diff has it whole)") == 2


# --------------------------------------------------------------------------- back-test


def test_backtest_counts_facts():
    hand = yaml.safe_load((dt.MAPPINGS / "AWS" / "Logs" / "LogGroup.yaml").read_text("utf-8"))
    same = bt.compare(hand, hand)
    assert same["total"]["wrong"] == same["total"]["missing"] == same["total"]["extra"] == 0
    renamed = json.loads(json.dumps(hand).replace('"group"', '"g"').replace("$group.", "$g.")
                         .replace("(group.", "(g."))
    assert bt.compare(hand, renamed)["total"]["right"] == same["total"]["right"]  # `as` names do not count
    todo = json.loads(json.dumps(hand).replace('"$props.RetentionInDays"', '"TODO: x"'))
    assert bt.compare(hand, todo)["total"]["missing"] == 1


def test_backtest_holds_its_share():
    """Build step 1's back-test (plan § Draft generator, Back-test (12-19)): a regression in the
    generator shows here first. Floors a little under the recorded figures."""
    results = {t: bt.run(t) for t in bt.TYPES}
    right = sum(r["total"]["right"] for r in results.values())
    wrong = sum(r["total"]["wrong"] for r in results.values())
    total = sum(r["total"]["right"] + r["total"]["wrong"] + r["total"]["missing"] for r in results.values())
    assert right / total >= 0.75, right / total
    assert wrong / total <= 0.08, wrong / total
