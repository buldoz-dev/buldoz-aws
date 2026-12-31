"""The AWS bundle: generated CloudFormation layer + curated overlays; every
driver has a curated registry type (the build itself: test_aws_scale.py)."""

from __future__ import annotations

import json

from buldoz_aws.cloud import identifier_from_pid, pid_for
from buldoz_aws.provider import BUNDLE, tf_name
from buldoz_aws.types import DRIVERS
from buldoz_core.registry import Bundle
from buldoz_provider.registry import Registry


def test_every_driver_has_a_curated_type():
    from buldoz_aws.registry.build import CURATED

    assert set(DRIVERS) <= set(Bundle.open(BUNDLE).types())
    curated = {"aws:" + "::".join(p.relative_to(CURATED).with_suffix("").parts) for p in CURATED.rglob("*.yaml")
               if p.parent != CURATED / "normalizers"}
    assert set(DRIVERS) <= curated


def test_pid_format_round_trips():
    registry = Registry(BUNDLE)
    instance = {"partition": "aws", "account": "123456789012", "region": "eu-west-3"}
    queue = registry.get("aws:AWS::SQS::Queue")
    url = "https://sqs.eu-west-3.amazonaws.com/123456789012/jobs"
    pid = pid_for(queue, instance, {"QueueUrl": url})
    assert pid == "aws/aws/123456789012/eu-west-3/AWS::SQS::Queue/https%3A%2F%2Fsqs.eu-west-3.amazonaws.com%2F123456789012%2Fjobs"
    assert identifier_from_pid(queue, pid) == {"QueueUrl": url}
    role = registry.get("aws:AWS::IAM::Role")
    assert pid_for(role, instance, {"RoleName": "worker"}) == "aws/aws/123456789012/-/AWS::IAM::Role/worker"
    budget = registry.get("aws:AWS::Budgets::Budget")  # global, like IAM (us-east-1 API)
    assert pid_for(budget, instance, {"Id": "nightly"}) == "aws/aws/123456789012/-/AWS::Budgets::Budget/nightly"


def test_terraform_type_names():
    assert sorted(tf_name(t) for t in DRIVERS) == [
        "aws_budgets_budget", "aws_codebuild_project", "aws_docdb_db_cluster", "aws_ec2_eip",
        "aws_ec2_internet_gateway", "aws_ec2_key_pair", "aws_ec2_launch_template", "aws_ec2_network_acl",
        "aws_ec2_network_acl_entry", "aws_ec2_route", "aws_ec2_route_table", "aws_ec2_security_group",
        "aws_ec2_security_group_egress", "aws_ec2_security_group_ingress", "aws_ec2_subnet",
        "aws_ec2_subnet_route_table_association", "aws_ec2_vpc", "aws_ec2_vpc_endpoint",
        "aws_ec2_vpc_gateway_attachment", "aws_iam_access_key", "aws_iam_group", "aws_iam_managed_policy",
        "aws_iam_role", "aws_iam_user", "aws_iam_user_to_group_addition", "aws_kms_key",
        "aws_lambda_event_source_mapping", "aws_lambda_function", "aws_lambda_permission",
        "aws_logs_log_group", "aws_s3_bucket", "aws_scheduler_schedule", "aws_secretsmanager_secret",
        "aws_ses_receipt_rule", "aws_ses_receipt_rule_set", "aws_sns_topic", "aws_sns_topic_policy",
        "aws_sqs_queue", "aws_sqs_queue_policy"]


def test_native_only_types_agree_with_the_pinned_schemas():
    """cloudcontrol.NATIVE_ONLY (the mode refusal) is the set registry/build.py imports
    whatever its handlers: the native types Cloud Control cannot provision or read back."""
    from buldoz_aws.cloudcontrol import NATIVE_ONLY
    from buldoz_aws.registry.build import native_only

    assert native_only() == set(NATIVE_ONLY)
    assert set(NATIVE_ONLY) <= set(Bundle.open(BUNDLE).types())  # served, not skipped


def test_bundle_layers_and_provenance():
    """The bundle is the generated CloudFormation layer plus the curated
    overlays (step 16); the manifest names both, sources repo-relative."""
    manifest = json.loads((BUNDLE / "manifest.json").read_text())
    assert [(lay["layer"], lay["source"]) for lay in manifest["layers"]] == [
        ("generated", "registry/upstream/cloudformation + "
                      "registry/upstream/cloudformation-archive/CloudformationSchema.zip"),
        ("curated", "registry/aws/curated")]
    provenance = json.loads((BUNDLE / "provenance.json").read_text())
    entries = provenance.get("entries", provenance)
    # upstream values kept as is (no curated override)
    assert entries["aws:AWS::EC2::VPC"]["/identity"]["layer"] == "generated"
    assert entries["aws:AWS::EC2::Subnet"]["/ownership"]["layer"] == "generated"
    # reviewed values come from the curated overlay of the type
    assert entries["aws:AWS::SQS::Queue"]["/schema"] == {"layer": "curated", "source": "AWS/SQS/Queue.yaml"}
    # a type of the archive, no overlay
    assert entries["aws:AWS::StepFunctions::StateMachine"]["/schema"]["layer"] == "generated"


def test_upstream_change_fails_the_build_as_stale_override(tmp_path):
    """Refreshing the vendored CloudFormation schemas must make every
    override whose upstream value moved fail loudly (11 § Overlay files)."""
    import pytest

    from buldoz_aws.registry import build as aws_build
    from buldoz_registry.build import BuildError, cfn_layer, load_layer
    from buldoz_registry.build import build as build_layers

    generated = cfn_layer(aws_build.UPSTREAM)
    queue = next(o for o in generated.overlays if o.doc["type"] == "aws:AWS::SQS::Queue")
    queue.doc["schema"]["properties"]["NewUpstreamProperty"] = {"type": "string"}
    with pytest.raises(BuildError) as raised:
        build_layers([generated, load_layer("curated", aws_build.CURATED)], ns="aws", version="0")
    codes = {(d.code, tuple(d.path[:2])) for d in raised.value.diagnostics}
    assert ("registry.build.stale_override", ("aws:AWS::SQS::Queue", "/schema")) in codes


def test_global_apis_use_the_backends_partition(monkeypatch):
    """Review 12-18, finding 8: IAM and Budgets were pinned to us-east-1, so aws-cn
    and aws-us-gov backends signed for the wrong partition (InvalidClientTokenId).
    botocore resolves each partition's global endpoint from the backend's region."""
    import botocore.session

    from buldoz_aws.cloud import Clients

    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    keys = {"access_key_id": "k", "secret_access_key": "s"}
    for region, iam_host, budgets_host in (
            ("cn-north-1", "https://iam.cn-north-1.amazonaws.com.cn", "https://budgets.amazonaws.com.cn"),
            ("us-gov-west-1", "https://iam.us-gov.amazonaws.com", None),
            ("eu-west-3", "https://iam.amazonaws.com", "https://budgets.amazonaws.com")):
        clients = Clients(botocore.session.Session(), region, keys)
        for service, op, params, host in (("iam", "GetUser", {}, iam_host),
                                          ("budgets", "DescribeBudgets", {"AccountId": "1"}, budgets_host)):
            raw = clients.get(service)._client
            if host:
                model = raw._service_model.operation_model(op)
                assert raw._resolve_endpoint_ruleset(model, params, {})[0] == host, (service, region)


def test_identity_checks_never_share_a_credential_set():
    """Review 12-18, finding 9: every whoami used one set named "whoami", so two
    backends checked at once could create clients with each other's keys."""
    from buldoz_aws.cloud import AwsCloud

    cloud = AwsCloud(Registry(BUNDLE))
    seen: dict[str, str] = {}

    class Sts:
        def __init__(self, name):
            self.name = name

        def get_caller_identity(self):
            key = cloud._credentials[self.name]["access_key_id"]
            return {"Arn": f"arn:aws:iam::{key}:user/u", "Account": key}

    class Fake:
        def __init__(self, name):
            self.name = name

        def get(self, service):
            return Sts(self.name)

    def clients(instance, credentials=None):
        seen[credentials] = cloud._credentials[credentials]["access_key_id"]
        return Fake(credentials)

    cloud.clients = clients
    for account in ("111111111111", "222222222222"):
        out = cloud.op_whoami({"access_key_id": account, "secret_access_key": "s"})
        assert out["identity"]["account"] == account
    assert sorted(seen.values()) == ["111111111111", "222222222222"]  # two sets, each its own keys


def test_identity_check_asks_the_regional_sts_of_the_run(monkeypatch):
    """Real AWS 12-19: WhoAmI asked STS in us-east-1 (the default) from a run in
    eu-north-1 and timed out. The credentials' region, else the run's region
    (``AWS_REGION``, then the session's), before the us-east-1 default."""
    from buldoz_aws.cloud import AwsCloud

    cloud = AwsCloud(Registry(BUNDLE))
    regions: list[str] = []

    class Sts:
        def get_caller_identity(self):
            return {"Arn": "arn:aws:iam::111111111111:user/u", "Account": "111111111111"}

    def clients(instance, credentials=None):
        regions.append(instance["region"])
        return type("C", (), {"get": lambda self, service: Sts()})()

    cloud.clients = clients
    monkeypatch.setenv("AWS_REGION", "eu-north-1")
    cloud.op_whoami({})
    cloud.op_whoami({"region": "eu-west-3"})
    monkeypatch.delenv("AWS_REGION")
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    monkeypatch.setattr(cloud, "session", lambda: type("S", (), {"get_config_variable": lambda self, k: None})())
    cloud.op_whoami({})
    assert regions == ["eu-north-1", "eu-west-3", "us-east-1"]


def test_secret_sink_tags_are_written_in_a_form_ssm_takes(monkeypatch):
    """Review 12-18, finding 16: the ``buldoz:pid`` tag of a secret sink is a pid,
    with ``%`` (URL-encoded identifiers) and ``|`` (compound ones), which SSM's tag
    values refuse: PutSecret failed after the value was written. Such values are
    written base64-encoded and read back decoded."""
    import re

    import botocore.session
    from botocore.stub import Stubber

    from buldoz_aws.cloud import AwsCloud, _Guarded

    raw = botocore.session.Session().create_client("ssm", region_name="eu-west-3", aws_access_key_id="k",
                                                   aws_secret_access_key="s")
    cloud = AwsCloud(Registry(BUNDLE))
    monkeypatch.setattr(cloud, "clients", lambda instance, credentials=None: type(
        "C", (), {"get": lambda self, service: _Guarded(raw)})())
    pid = "aws/aws/123456789012/eu-west-3/AWS::Logs::LogStream/g%2Fa|s"
    tags = {"buldoz:pid": pid, "buldoz:generation": "3", "buldoz:stack": "app"}
    with Stubber(raw) as stub:
        stub.add_response("put_parameter", {"Version": 1}, {"Name": "/app/key", "Value": "v", "Type": "SecureString",
                                                            "Overwrite": True})
        written: list = []

        def capture(params, **kwargs):
            written.extend(params.get("Tags") or [])

        raw.meta.events.register("provide-client-params.ssm.AddTagsToResource", capture)
        stub.add_response("add_tags_to_resource", {})
        cloud.cloud("put_secret", uri="ssm:/app/key", value="v", tags=tags)
        ssm_value = re.compile(r"^[\w .:/=+\-@]{0,256}$")
        assert written and all(ssm_value.match(t["Value"]) for t in written), written
        assert {t["Key"]: t["Value"] for t in written}["buldoz:stack"] == "app"  # a plain value stays as it is
        stub.add_response("get_parameter", {"Parameter": {"Name": "/app/key", "Version": 1}},
                          {"Name": "/app/key", "WithDecryption": False})
        stub.add_response("list_tags_for_resource", {"TagList": written},
                          {"ResourceType": "Parameter", "ResourceId": "/app/key"})
        meta = cloud.cloud("secret_meta", uri="ssm:/app/key")
    assert meta["tags"] == tags


def test_build_cli_writes_the_tracked_files_only_when_asked(monkeypatch, tmp_path, capsys):
    """DX audit A7: ``--help`` printed nothing and built into ``./--help``, and every
    build rewrote the tracked report and tag index table. ``--help`` prints the
    usage; a build writes the bundle alone unless ``--write-report``."""
    import pytest

    from buldoz_aws import tagindex
    from buldoz_aws.registry import build as aws_build

    calls = []

    def fake_build(out, report=aws_build.REPORT, table=tagindex.TABLE):
        calls.append((out, report, table))
        return aws_build.expected_root()

    monkeypatch.setattr(aws_build, "build", fake_build)
    with pytest.raises(SystemExit) as raised:
        aws_build.main(["--help"])
    assert raised.value.code == 0 and "usage: python -m buldoz_aws.registry.build" in capsys.readouterr().out
    assert calls == []
    assert aws_build.main(["--out", str(tmp_path)]) == 0
    assert calls == [(tmp_path, None, None)]
    assert aws_build.main(["--out", str(tmp_path), "--write-report"]) == 0
    assert calls[-1] == (tmp_path, aws_build.REPORT, tagindex.TABLE)
    for wrong in (["--check", "--write-report"], ["--check", "--out", str(tmp_path)], ["somewhere"]):
        with pytest.raises(SystemExit) as raised:
            aws_build.main(wrong)
        assert raised.value.code == 2
    assert len(calls) == 2


def _bundle_with_root(directory, root: str, tfmap: str | None = None):
    from buldoz_aws.registry import build as aws_build

    directory.mkdir(parents=True, exist_ok=True)
    files = {"tfmap.json": tfmap or aws_build.expected_tfmap_hash()}
    (directory / "manifest.json").write_text(json.dumps({"root": root, "files": files}))
    return directory


def test_a_stale_bundle_is_refused(monkeypatch, tmp_path, capsys):
    """DX audit A3: a checkout's bundle built before a registry change (the Lambda
    Function autoname missing) served programs until they failed at apply. The
    provider refuses to start on a bundle whose root is not the one the report
    records, and ``build --verify`` refuses a wheel shipping one."""
    import zipfile

    from buldoz_aws import provider
    from buldoz_aws.registry import WHEEL_MANIFEST, bundle_root, recorded_root, stale
    from buldoz_aws.registry import build as aws_build

    want = recorded_root()
    assert want == aws_build.expected_root()
    assert stale(BUNDLE) is None  # the session's bundle (conftest.py)
    old = _bundle_with_root(tmp_path / "old", "sha256:" + "0" * 64)
    assert "is stale" in stale(old) and want in stale(old)
    assert "no registry bundle" in stale(tmp_path / "missing")
    assert stale(old, report=tmp_path / "no-report.json") is None  # an installed wheel: nothing to compare with

    monkeypatch.delenv(provider.REGISTRY_ENV, raising=False)
    monkeypatch.setattr(provider, "BUNDLE", old)
    assert provider.main() == 1
    assert "buldoz-aws: the registry bundle in" in capsys.readouterr().err

    # the Terraform map is outside the root: --verify checks the hash the report records too
    tfmap, old_map = aws_build.expected_tfmap_hash(), "sha256:" + "2" * 64
    for name, root, files, code in (("good", want, tfmap, 0), ("stale", "sha256:" + "1" * 64, tfmap, 1),
                                    ("old-map", want, old_map, 1)):
        wheel = tmp_path / f"buldoz_aws-{name}-py3-none-any.whl"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(WHEEL_MANIFEST, json.dumps({"root": root, "files": {"tfmap.json": files}}))
        assert bundle_root(wheel) == root
        assert aws_build.main(["--verify", str(wheel)]) == code
    assert aws_build.main(["--verify", str(_bundle_with_root(tmp_path / "fresh", want))]) == 0
    assert aws_build.main(["--verify", str(_bundle_with_root(tmp_path / "old-map", want, old_map))]) == 1
    err = capsys.readouterr().err
    assert "is stale" in err and "Terraform map" in err


def test_classic_aliases_of_the_native_types(tmp_path):
    """DX audit A1: the Pulumi-classic / Terraform names of the native types'
    properties (``visibility_timeout_seconds``, ``assume_role_policy``, ``name``…)
    are registry data (``classic_aliases``, 11 § Per-property metadata), so the
    front-end's "did you mean" names the property exactly. Each alias is a
    snake_case top-level name that no property of the type has, and names one
    property only."""
    import re

    from buldoz.testing import synth

    bundle = Bundle.open(BUNDLE)
    count = 0
    for type_name in DRIVERS:
        entry = bundle.entry(type_name)
        top = {name for pointer, name in entry["names"].items() if pointer.count("/") == 1}
        seen: dict[str, str] = {}
        for pointer, meta in (entry.get("properties") or {}).items():
            for alias in meta.get("classic_aliases", []):
                assert pointer.count("/") == 1 and pointer[1:] in entry["schema"]["properties"], (type_name, pointer)
                assert re.fullmatch(r"[a-z][a-z0-9_]*", alias), (type_name, alias)
                assert alias not in top, (type_name, alias, "is the name of a property")
                assert alias not in seen, (type_name, alias, seen.get(alias), pointer)
                seen[alias] = pointer
                count += 1
    assert count >= 40

    def aliases(type_name: str, prop: str) -> list[str]:
        return bundle.entry(type_name)["properties"][f"/{prop}"]["classic_aliases"]

    assert "visibility_timeout_seconds" in aliases("aws:AWS::SQS::Queue", "VisibilityTimeout")
    assert "message_retention_seconds" in aliases("aws:AWS::SQS::Queue", "MessageRetentionPeriod")
    assert "url" in aliases("aws:AWS::SQS::Queue", "QueueUrl")
    assert "assume_role_policy" in aliases("aws:AWS::IAM::Role", "AssumeRolePolicyDocument")
    assert "description" in aliases("aws:AWS::EC2::SecurityGroup", "GroupDescription")
    assert "function" in aliases("aws:AWS::Lambda::Permission", "FunctionName")
    for type_name, prop in (("aws:AWS::SQS::Queue", "QueueName"), ("aws:AWS::IAM::Role", "RoleName"),
                            ("aws:AWS::Lambda::Function", "FunctionName"), ("aws:AWS::EC2::SecurityGroup", "GroupName")):
        assert "name" in aliases(type_name, prop)
    # the KMS KeySpec block keeps the generated default under its alias
    assert bundle.entry("aws:AWS::KMS::Key")["properties"]["/KeySpec"]["default"] == "SYMMETRIC_DEFAULT"

    program = tmp_path / "main.py"
    program.write_text("from buldoz.providers import aws\n"
                       "aws.sqs.Queue('q', visibility_timeout_seconds=60, message_retention_seconds=3600)\n")
    import pytest

    from buldoz import BuldozError

    with pytest.raises(BuldozError) as raised:
        synth(program, config={"aws:region": "eu-west-1", "aws:account": "123456789012"}, registries={"aws": BUNDLE})
    text = str(raised.value)
    assert "'visibility_timeout_seconds'; did you mean 'visibility_timeout'? (Pulumi-classic name)" in text
    assert "'message_retention_seconds'; did you mean 'message_retention_period'? (Pulumi-classic name)" in text


def test_first_sentence_of_an_upstream_description():
    from buldoz_aws.registry.build import _MAX, first_sentence

    assert first_sentence("The time in seconds.\n More text. Even more.") == "The time in seconds."
    assert first_sentence("Use e.g. a name. Then more.") == "Use e.g. a name."
    assert first_sentence("See [the guide](https://docs.aws/x) first. Next.") == "See the guide first."
    assert first_sentence("<p>Details about the content.</p> More.") == "Details about the content."
    assert first_sentence("The strategy. + *OPTIMISTIC*: reject. + *AUTOMERGE*: merge.") == "The strategy."
    assert first_sentence("The method, by country: + ``none``: no restriction") == "The method, by country:"
    assert first_sentence("version 1.2 of the API") == "version 1.2 of the API"
    long = first_sentence("word " * 200)
    assert len(long) <= _MAX + 1 and long.endswith("…")
    assert first_sentence("<p></p>") == ""


def test_descriptions_ship_in_the_bundle():
    """DX audit A2: the CloudFormation importer kept a type's description but
    dropped its properties', so stubs had no docstrings and editors no hover.
    The build puts back the first sentence of each upstream description, on
    generated and curated schemas alike, at every depth (definitions too); a
    description a curated schema writes, and a curated type description, stay."""
    bundle = Bundle.open(BUNDLE)
    queue = bundle.entry("aws:AWS::SQS::Queue")
    props = queue["schema"]["properties"]
    assert props["VisibilityTimeout"]["description"].startswith("The length of time during which a message")
    assert props["RedrivePolicy"]["description"].endswith(".")
    assert queue["description"].startswith(  # then what it leaves out (test_unserved_properties_are_data)
        "The ``AWS::SQS::Queue`` resource creates an SQS standard or FIFO queue. Not served")

    function = bundle.entry("aws:AWS::Lambda::Function")
    schema = function["schema"]
    assert schema["properties"]["Environment"]["description"] == (
        "Environment variables that are accessible from function code during execution.")
    variables = schema["definitions"]["Environment"]["properties"]["Variables"]
    assert variables["description"] == "Environment variable key-value pairs."
    # curated text stays: a curated-only attribute and the type's notes
    assert schema["properties"]["CodeSha256"]["description"].startswith("base64 SHA-256 of the deployed package")
    assert function["description"].startswith("Native mapping (docs/plan/m2-lambda.md)")

    # a type of the archive (generated layer only): first sentences, type and properties
    instance = bundle.entry("aws:AWS::EC2::Instance")
    assert instance["description"] == "Resource Type definition for AWS::EC2::Instance"
    assert instance["schema"]["properties"]["InstanceType"]["description"] == "The instance type."
    assert all(node.get("description") for node in instance["schema"]["properties"].values())


def test_unserved_properties_are_data(tmp_path):
    """DX audit A4: what a native type's schema leaves out of CloudFormation's was
    prose written by hand in its description. It is computed by the build (every
    writable top-level upstream property the schema lacks), recorded in the report
    per type, and ends the type's description in the program's spelling: the
    front-end shows it when no spelling explains a name."""
    import pytest

    from buldoz import BuldozError
    from buldoz.testing import synth
    from buldoz_aws.registry import REPORT
    from buldoz_aws.registry.build import unserved, upstream_schemas

    bundle = Bundle.open(BUNDLE)
    recorded = json.loads(REPORT.read_text())["unserved"]
    for type_name in DRIVERS:
        entry = bundle.entry(type_name)
        props = unserved(entry["schema"], upstream_schemas()[type_name])
        assert recorded.get(type_name, []) == props, type_name
        if props:
            assert entry["description"].endswith("."), type_name
            assert "Not served by the native mapping: " in entry["description"], type_name
    # served since the audit: Lambda VpcConfig, IAM Role ManagedPolicyArns and Policies
    assert "VpcConfig" not in recorded["aws:AWS::Lambda::Function"]
    assert "aws:AWS::IAM::Role" not in recorded
    assert "Layers" in recorded["aws:AWS::Lambda::Function"]
    assert "SecretString" in recorded["aws:AWS::SecretsManager::Secret"]  # by design (out of band)

    program = tmp_path / "main.py"
    program.write_text("from buldoz.providers import aws\n"
                       "aws.sqs.Queue('q', sqs_managed_sse_enabled=True)\n")
    with pytest.raises(BuldozError) as raised:
        synth(program, config={"aws:region": "eu-west-1", "aws:account": "123456789012"}, registries={"aws": BUNDLE})
    assert "Not served by the native mapping: " in str(raised.value)
    assert "sqs_managed_sse_enabled" in str(raised.value).split("type notes:", 1)[1]
