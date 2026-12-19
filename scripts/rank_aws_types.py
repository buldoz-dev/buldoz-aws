"""Rank AWS resource types by public usage (docs/plan/aws-coverage.md § Ranking).

Input of the coverage plan: which CloudFormation types to promote from the
generic Cloud Control tier to native mappings first. Usage is measured on
Terraform code, the largest public corpus of AWS infrastructure: for each
hashicorp/aws resource type, the number of HCL files on GitHub declaring it.

Four steps, each cached so the script resumes where it stopped:

1. ``types``: the hashicorp/aws resource type names, from the provider's docs
   index (``website/docs/r/*.markdown``, git tree API, one call).
2. ``prefilter``: a cheap signal to pick which types get a code search (code
   search allows 10 requests per minute): how many ``resource "aws_…"``
   blocks the community module repositories declare (terraform-aws-modules
   and cloudposse ``terraform-aws-*``, shallow clones, counted locally).
   Every type found there is searched, in that order; types no module uses
   are searched afterwards only with ``--all``.
3. ``search``: ``gh api search/code`` with ``"resource \"aws_x\"" language:HCL``,
   paced (6.5 s between requests), ``total_count`` cached per type with the
   date in ``docs/plan/aws-coverage/github-usage.json``.
4. ``csv``: map each aws_* type to its CloudFormation type (hand table, then a
   service + name heuristic checked against the CloudFormation schema archive),
   annotate (bundle, Cloud Control provisionable, Floci, native, cost class)
   and write ``docs/plan/aws-coverage/ranking.csv``.

    uv run python scripts/rank_aws_types.py types
    uv run python scripts/rank_aws_types.py prefilter
    uv run python scripts/rank_aws_types.py search [--limit 600] [--all]
    uv run python scripts/rank_aws_types.py csv

Requests carry no personal data: public code search queries through the
logged-in ``gh`` (its token never leaves ``gh``; nothing printed).
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import re
import subprocess
import sys
import time
import urllib.request
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "plan" / "aws-coverage"
TYPES_FILE = OUT / "tf-resource-types.json"
PREFILTER_FILE = OUT / "module-usage.json"
USAGE_FILE = OUT / "github-usage.json"
CSV_FILE = OUT / "ranking.csv"
ARCHIVE = ROOT / "registry" / "upstream" / "cloudformation-archive" / "CloudformationSchema.zip"
MAPPINGS = ROOT / "packages" / "buldoz-aws" / "src" / "buldoz_aws" / "mappings"
REPORT = ROOT / "registry" / "aws" / "generated-report.json"
FLOCI = "http://127.0.0.1:19566/_floci/health"
FLOCI_FILE = OUT / "floci-services.json"

TF_REPO = "hashicorp/terraform-provider-aws"
MODULE_ORGS = {"terraform-aws-modules": "", "cloudposse": "terraform-aws-"}
PACE = 6.5  # seconds between code searches (limit: 10 per minute)


def gh(*args: str) -> str:
    """Run ``gh api``; stderr kept for errors (gh never prints the token)."""
    res = subprocess.run(["gh", "api", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or res.stdout.strip())
    return res.stdout


def load(path: Path, default):
    return json.loads(path.read_text()) if path.exists() else default


def save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    tmp.replace(path)


# --- 1. resource type names ----------------------------------------------------


def cmd_types(_args) -> None:
    sha = gh(f"repos/{TF_REPO}/commits/main", "--jq", ".sha").strip()
    tree = sha
    for part in ("website", "docs", "r"):
        entries = json.loads(gh(f"repos/{TF_REPO}/git/trees/{tree}"))["tree"]
        tree = next(e["sha"] for e in entries if e["path"] == part)
    entries = json.loads(gh(f"repos/{TF_REPO}/git/trees/{tree}"))["tree"]
    names = sorted(
        "aws_" + re.sub(r"\.html\.markdown$|\.markdown$", "", e["path"])
        for e in entries
        if e["path"].endswith(".markdown")
    )
    save(TYPES_FILE, {"commit": sha, "retrieved": dt.date.today().isoformat(), "types": names})
    print(f"{len(names)} resource types at {TF_REPO}@{sha[:12]}")


# --- 2. pre-filter: community modules -------------------------------------------


def cmd_prefilter(args) -> None:
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    repos: list[str] = []
    for org, prefix in MODULE_ORGS.items():
        out = subprocess.run(
            ["gh", "repo", "list", org, "--limit", "1000", "--no-archived", "--source",
             "--json", "name", "--jq", ".[].name"],
            capture_output=True, text=True, check=True,
        ).stdout.split()
        repos += [f"{org}/{n}" for n in out if n.startswith(prefix)]

    def clone(repo: str) -> None:
        dest = work / repo.replace("/", "_")
        if not dest.exists():
            subprocess.run(
                ["git", "clone", "-q", "--depth", "1", "--filter=blob:limit=1m",
                 f"https://github.com/{repo}.git", str(dest)],
                capture_output=True,
            )

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(clone, repos))
    counts: Counter[str] = Counter()
    pat = re.compile(r'resource\s+"(aws_[a-z0-9_]+)"')
    for tf in work.rglob("*.tf"):
        try:
            counts.update(pat.findall(tf.read_text(errors="replace")))
        except OSError:
            continue
    save(PREFILTER_FILE, {
        "retrieved": dt.date.today().isoformat(),
        "repositories": len(repos),
        "counts": dict(counts),
    })
    print(f"{len(repos)} repositories, {len(counts)} resource types used")


# --- 3. code search ---------------------------------------------------------------


def candidates(all_types: bool) -> list[str]:
    names = load(TYPES_FILE, {}).get("types", [])
    mods = load(PREFILTER_FILE, {}).get("counts", {})
    # Module types even when the docs index lacks them (aws_alb, aws_alb_listener:
    # aliases documented on the aws_lb pages), then the hand table's types no
    # module uses (popular in application code, rare in modules), then the rest.
    used = sorted(mods, key=lambda t: (-mods[t], t))
    hand = [t for t in names if t in HAND and t not in mods]
    rest = [t for t in names if t not in mods and t not in HAND] if all_types else []
    return used + hand + rest


def search_one(tf_type: str) -> dict:
    q = f'"resource \\"{tf_type}\\"" language:HCL'
    for attempt in range(6):
        try:
            out = gh("-X", "GET", "search/code", "-f", f"q={q}", "-f", "per_page=1",
                     "--jq", "{count: .total_count, incomplete: .incomplete_results}")
            return json.loads(out)
        except RuntimeError as e:
            msg = str(e).lower()
            if "rate limit" in msg or "secondary" in msg or "abuse" in msg or "403" in msg or "429" in msg:
                wait = 60 * (attempt + 1)
                print(f"  rate limited, waiting {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            raise
    raise RuntimeError(f"{tf_type}: still rate limited")


def cmd_search(args) -> None:
    usage = load(USAGE_FILE, {})
    todo = [t for t in candidates(args.all)[: args.limit] if t not in usage]
    print(f"{len(todo)} searches to run (~{len(todo) * PACE / 60:.0f} min)")
    for i, t in enumerate(todo, 1):
        started = time.monotonic()
        res = search_one(t)
        res["date"] = dt.date.today().isoformat()
        usage[t] = res
        save(USAGE_FILE, usage)
        print(f"[{i}/{len(todo)}] {t}: {res['count']}", flush=True)
        time.sleep(max(0.0, PACE - (time.monotonic() - started)))


# --- 4. mapping to CloudFormation + annotations ---------------------------------------

# Terraform service prefix → CloudFormation service namespace, and an optional
# prefix CloudFormation puts before the resource name (cloudwatch_log_group →
# Logs::LogGroup). Longest prefix wins. EC2/VPC types have no prefix in
# Terraform (aws_vpc, aws_subnet): the empty prefix maps to EC2.
SERVICES: dict[str, tuple[str, str]] = {
    "": ("EC2", ""),
    "vpc": ("EC2", "VPC"),
    "ec2": ("EC2", ""),
    "ebs": ("EC2", ""),
    "acm": ("CertificateManager", ""),
    "acmpca": ("ACMPCA", ""),
    "alb": ("ElasticLoadBalancingV2", ""),
    "lb": ("ElasticLoadBalancingV2", ""),
    "elb": ("ElasticLoadBalancing", ""),
    "api_gateway": ("ApiGateway", ""),
    "apigatewayv2": ("ApiGatewayV2", ""),
    "appautoscaling": ("ApplicationAutoScaling", "Scaling"),
    "autoscaling": ("AutoScaling", ""),
    "cloudwatch_log": ("Logs", "Log"),
    "cloudwatch_event": ("Events", ""),
    "cloudwatch_metric": ("CloudWatch", ""),
    "cloudwatch_composite": ("CloudWatch", "Composite"),
    "cloudwatch": ("CloudWatch", ""),
    "cloudfront": ("CloudFront", ""),
    "cloudtrail": ("CloudTrail", ""),
    "codebuild": ("CodeBuild", ""),
    "codepipeline": ("CodePipeline", ""),
    "codedeploy": ("CodeDeploy", ""),
    "codecommit": ("CodeCommit", ""),
    "codestarconnections": ("CodeStarConnections", ""),
    "cognito": ("Cognito", ""),
    "db": ("RDS", "DB"),
    "rds": ("RDS", "DB"),
    "dms": ("DMS", ""),
    "docdb": ("DocDB", "DB"),
    "dynamodb": ("DynamoDB", ""),
    "ecr": ("ECR", ""),
    "ecrpublic": ("ECR", "Public"),
    "ecs": ("ECS", ""),
    "efs": ("EFS", ""),
    "eks": ("EKS", ""),
    "elasticache": ("ElastiCache", ""),
    "elasticsearch": ("Elasticsearch", ""),
    "opensearch": ("OpenSearchService", ""),
    "emr": ("EMR", ""),
    "glue": ("Glue", ""),
    "guardduty": ("GuardDuty", ""),
    "iam": ("IAM", ""),
    "kinesis": ("Kinesis", ""),
    "kinesis_firehose": ("KinesisFirehose", ""),
    "kms": ("KMS", ""),
    "lambda": ("Lambda", ""),
    "msk": ("MSK", ""),
    "mq": ("AmazonMQ", ""),
    "neptune": ("Neptune", "DB"),
    "networkfirewall": ("NetworkFirewall", ""),
    "redshift": ("Redshift", ""),
    "route53": ("Route53", ""),
    "route53_resolver": ("Route53Resolver", "Resolver"),
    "s3": ("S3", ""),
    "s3control": ("S3", ""),
    "sagemaker": ("SageMaker", ""),
    "secretsmanager": ("SecretsManager", ""),
    "securityhub": ("SecurityHub", ""),
    "servicediscovery": ("ServiceDiscovery", ""),
    "service_discovery": ("ServiceDiscovery", ""),
    "elastic_beanstalk": ("ElasticBeanstalk", ""),
    "ses": ("SES", ""),
    "sesv2": ("SES", ""),
    "sfn": ("StepFunctions", ""),
    "sns": ("SNS", ""),
    "sqs": ("SQS", ""),
    "ssm": ("SSM", ""),
    "ssoadmin": ("SSO", ""),
    "transfer": ("Transfer", ""),
    "wafv2": ("WAFv2", ""),
    "waf": ("WAF", ""),
    "wafregional": ("WAFRegional", ""),
    "xray": ("XRay", ""),
    "batch": ("Batch", ""),
    "athena": ("Athena", ""),
    "backup": ("Backup", ""),
    "budgets": ("Budgets", ""),
    "config": ("Config", ""),
    "datasync": ("DataSync", ""),
    "directory_service": ("DirectoryService", ""),
    "dx": ("DirectConnect", ""),
    "ec2_transit_gateway": ("EC2", "TransitGateway"),
    "fsx": ("FSx", ""),
    "globalaccelerator": ("GlobalAccelerator", ""),
    "grafana": ("Grafana", ""),
    "imagebuilder": ("ImageBuilder", ""),
    "inspector2": ("InspectorV2", ""),
    "iot": ("IoT", ""),
    "lakeformation": ("LakeFormation", ""),
    "lightsail": ("Lightsail", ""),
    "macie2": ("Macie", ""),
    "memorydb": ("MemoryDB", ""),
    "organizations": ("Organizations", ""),
    "pipes": ("Pipes", ""),
    "prometheus": ("APS", ""),
    "ram": ("RAM", ""),
    "scheduler": ("Scheduler", ""),
    "shield": ("Shield", ""),
    "signer": ("Signer", ""),
    "synthetics": ("Synthetics", ""),
    "appconfig": ("AppConfig", ""),
    "appsync": ("AppSync", ""),
    "amplify": ("Amplify", ""),
    "apprunner": ("AppRunner", ""),
    "bedrockagent": ("Bedrock", ""),
    "chatbot": ("Chatbot", ""),
    "connect": ("Connect", ""),
    "location": ("Location", ""),
    "quicksight": ("QuickSight", ""),
    "verifiedaccess": ("EC2", "VerifiedAccess"),
    "vpclattice": ("VpcLattice", ""),
    "networkmanager": ("NetworkManager", ""),
    "oam": ("Oam", ""),
    "rum": ("RUM", ""),
    "evidently": ("Evidently", ""),
    "kinesisanalyticsv2": ("KinesisAnalyticsV2", ""),
    "mwaa": ("MWAA", ""),
    "storagegateway": ("StorageGateway", ""),
    "efs_mount": ("EFS", ""),
}

# Hand table: Terraform type → (CloudFormation type, relation, note). Relation
# "same" = the same object; "property" = Terraform splits out what
# CloudFormation models as a property of that type (covered when the parent's
# property is); "none" = no CloudFormation equivalent (cfn type "-").
HAND: dict[str, tuple[str, str, str]] = {
    "aws_iam_role_policy_attachment": ("AWS::IAM::Role", "property", "ManagedPolicyArns"),
    "aws_iam_policy_attachment": ("AWS::IAM::ManagedPolicy", "property", "Roles/Users/Groups (exclusive)"),
    "aws_iam_user_policy_attachment": ("AWS::IAM::User", "property", "ManagedPolicyArns"),
    "aws_iam_group_policy_attachment": ("AWS::IAM::Group", "property", "ManagedPolicyArns"),
    "aws_iam_role_policy": ("AWS::IAM::RolePolicy", "same", ""),
    "aws_iam_user_policy": ("AWS::IAM::UserPolicy", "same", ""),
    "aws_iam_group_policy": ("AWS::IAM::GroupPolicy", "same", ""),
    "aws_iam_policy": ("AWS::IAM::ManagedPolicy", "same", ""),
    "aws_iam_role": ("AWS::IAM::Role", "same", ""),
    "aws_iam_user": ("AWS::IAM::User", "same", ""),
    "aws_iam_group": ("AWS::IAM::Group", "same", ""),
    "aws_iam_group_membership": ("AWS::IAM::UserToGroupAddition", "same", "exclusive in Terraform"),
    "aws_iam_user_group_membership": ("AWS::IAM::User", "property", "Groups"),
    "aws_iam_access_key": ("AWS::IAM::AccessKey", "same", ""),
    "aws_iam_openid_connect_provider": ("AWS::IAM::OIDCProvider", "same", ""),
    "aws_iam_saml_provider": ("AWS::IAM::SAMLProvider", "same", ""),
    "aws_iam_service_linked_role": ("AWS::IAM::ServiceLinkedRole", "same", ""),
    "aws_iam_user_login_profile": ("AWS::IAM::User", "property", "LoginProfile"),
    "aws_iam_account_password_policy": ("-", "none", "account setting"),
    "aws_iam_account_alias": ("-", "none", "account setting"),
    "aws_iam_server_certificate": ("AWS::IAM::ServerCertificate", "same", ""),
    "aws_iam_role_policies_exclusive": ("-", "none", "Terraform exclusivity marker"),
    "aws_iam_role_policy_attachments_exclusive": ("-", "none", "Terraform exclusivity marker"),
    "aws_security_group_rule": ("AWS::EC2::SecurityGroupIngress", "same", "or SecurityGroupEgress by type"),
    "aws_vpc_security_group_ingress_rule": ("AWS::EC2::SecurityGroupIngress", "same", ""),
    "aws_vpc_security_group_egress_rule": ("AWS::EC2::SecurityGroupEgress", "same", ""),
    "aws_default_security_group": ("-", "none", "adopts the default group"),
    "aws_default_vpc": ("-", "none", "adopts the default VPC"),
    "aws_default_subnet": ("-", "none", "adopts a default subnet"),
    "aws_default_route_table": ("-", "none", "adopts the main route table"),
    "aws_default_network_acl": ("-", "none", "adopts the default ACL"),
    "aws_default_vpc_dhcp_options": ("-", "none", "adopts the default options"),
    "aws_main_route_table_association": ("-", "none", "no CloudFormation equivalent"),
    "aws_route_table_association": ("AWS::EC2::SubnetRouteTableAssociation", "same", "or GatewayRouteTableAssociation"),
    "aws_network_acl_association": ("AWS::EC2::SubnetNetworkAclAssociation", "same", ""),
    "aws_network_acl_rule": ("AWS::EC2::NetworkAclEntry", "same", ""),
    "aws_eip": ("AWS::EC2::EIP", "same", ""),
    "aws_eip_association": ("AWS::EC2::EIPAssociation", "same", ""),
    "aws_instance": ("AWS::EC2::Instance", "same", ""),
    "aws_key_pair": ("AWS::EC2::KeyPair", "same", ""),
    "aws_launch_template": ("AWS::EC2::LaunchTemplate", "same", ""),
    "aws_launch_configuration": ("AWS::AutoScaling::LaunchConfiguration", "same", ""),
    "aws_autoscaling_group": ("AWS::AutoScaling::AutoScalingGroup", "same", ""),
    "aws_autoscaling_policy": ("AWS::AutoScaling::ScalingPolicy", "same", ""),
    "aws_autoscaling_schedule": ("AWS::AutoScaling::ScheduledAction", "same", ""),
    "aws_autoscaling_lifecycle_hook": ("AWS::AutoScaling::LifecycleHook", "same", ""),
    "aws_autoscaling_notification": ("AWS::AutoScaling::AutoScalingGroup", "property", "NotificationConfigurations"),
    "aws_autoscaling_attachment": ("AWS::AutoScaling::AutoScalingGroup", "property", "TargetGroupARNs/LoadBalancerNames"),
    "aws_appautoscaling_target": ("AWS::ApplicationAutoScaling::ScalableTarget", "same", ""),
    "aws_appautoscaling_policy": ("AWS::ApplicationAutoScaling::ScalingPolicy", "same", ""),
    "aws_appautoscaling_scheduled_action": ("AWS::ApplicationAutoScaling::ScalableTarget", "property", "ScheduledActions"),
    "aws_internet_gateway": ("AWS::EC2::InternetGateway", "same", ""),
    "aws_internet_gateway_attachment": ("AWS::EC2::VPCGatewayAttachment", "same", ""),
    "aws_egress_only_internet_gateway": ("AWS::EC2::EgressOnlyInternetGateway", "same", ""),
    "aws_nat_gateway": ("AWS::EC2::NatGateway", "same", ""),
    "aws_route": ("AWS::EC2::Route", "same", ""),
    "aws_route_table": ("AWS::EC2::RouteTable", "same", ""),
    "aws_network_acl": ("AWS::EC2::NetworkAcl", "same", ""),
    "aws_network_interface": ("AWS::EC2::NetworkInterface", "same", ""),
    "aws_network_interface_attachment": ("AWS::EC2::NetworkInterfaceAttachment", "same", ""),
    "aws_vpc_endpoint": ("AWS::EC2::VPCEndpoint", "same", ""),
    "aws_vpc_endpoint_service": ("AWS::EC2::VPCEndpointService", "same", ""),
    "aws_vpc_endpoint_route_table_association": ("AWS::EC2::VPCEndpoint", "property", "RouteTableIds"),
    "aws_vpc_endpoint_subnet_association": ("AWS::EC2::VPCEndpoint", "property", "SubnetIds"),
    "aws_vpc_peering_connection": ("AWS::EC2::VPCPeeringConnection", "same", ""),
    "aws_vpc_peering_connection_accepter": ("-", "none", "accepter side, no CloudFormation equivalent"),
    "aws_vpc_ipv4_cidr_block_association": ("AWS::EC2::VPCCidrBlock", "same", ""),
    "aws_vpc_ipv6_cidr_block_association": ("AWS::EC2::VPCCidrBlock", "same", ""),
    "aws_vpc_dhcp_options": ("AWS::EC2::DHCPOptions", "same", ""),
    "aws_vpc_dhcp_options_association": ("AWS::EC2::VPCDHCPOptionsAssociation", "same", ""),
    "aws_flow_log": ("AWS::EC2::FlowLog", "same", ""),
    "aws_customer_gateway": ("AWS::EC2::CustomerGateway", "same", ""),
    "aws_vpn_gateway": ("AWS::EC2::VPNGateway", "same", ""),
    "aws_vpn_gateway_attachment": ("AWS::EC2::VPCGatewayAttachment", "same", ""),
    "aws_vpn_gateway_route_propagation": ("AWS::EC2::VPNGatewayRoutePropagation", "same", ""),
    "aws_vpn_connection": ("AWS::EC2::VPNConnection", "same", ""),
    "aws_vpn_connection_route": ("AWS::EC2::VPNConnectionRoute", "same", ""),
    "aws_placement_group": ("AWS::EC2::PlacementGroup", "same", ""),
    "aws_ebs_volume": ("AWS::EC2::Volume", "same", ""),
    "aws_volume_attachment": ("AWS::EC2::VolumeAttachment", "same", ""),
    "aws_ami": ("-", "none", "no CloudFormation equivalent"),
    "aws_ami_copy": ("-", "none", "no CloudFormation equivalent"),
    "aws_ami_from_instance": ("-", "none", "no CloudFormation equivalent"),
    "aws_elastic_beanstalk_application": ("AWS::ElasticBeanstalk::Application", "same", ""),
    "aws_elastic_beanstalk_environment": ("AWS::ElasticBeanstalk::Environment", "same", ""),
    "aws_elastic_beanstalk_application_version": ("AWS::ElasticBeanstalk::ApplicationVersion", "same", ""),
    "aws_elastic_beanstalk_configuration_template": ("AWS::ElasticBeanstalk::ConfigurationTemplate", "same", ""),
    "aws_spot_instance_request": ("-", "none", "no CloudFormation equivalent"),
    "aws_spot_fleet_request": ("AWS::EC2::SpotFleet", "same", ""),
    "aws_ec2_fleet": ("AWS::EC2::EC2Fleet", "same", ""),
    "aws_ec2_transit_gateway": ("AWS::EC2::TransitGateway", "same", ""),
    "aws_ec2_transit_gateway_vpc_attachment": ("AWS::EC2::TransitGatewayVpcAttachment", "same", ""),
    "aws_ec2_transit_gateway_route": ("AWS::EC2::TransitGatewayRoute", "same", ""),
    "aws_ec2_transit_gateway_route_table": ("AWS::EC2::TransitGatewayRouteTable", "same", ""),
    "aws_ec2_transit_gateway_route_table_association": ("AWS::EC2::TransitGatewayRouteTableAssociation", "same", ""),
    "aws_ec2_transit_gateway_route_table_propagation": ("AWS::EC2::TransitGatewayRouteTablePropagation", "same", ""),
    "aws_ec2_tag": ("-", "none", "tags a foreign object"),
    "aws_ec2_managed_prefix_list": ("AWS::EC2::PrefixList", "same", ""),
    "aws_ec2_client_vpn_endpoint": ("AWS::EC2::ClientVpnEndpoint", "same", ""),
    "aws_lb": ("AWS::ElasticLoadBalancingV2::LoadBalancer", "same", ""),
    "aws_alb": ("AWS::ElasticLoadBalancingV2::LoadBalancer", "same", "alias of aws_lb"),
    "aws_lb_target_group": ("AWS::ElasticLoadBalancingV2::TargetGroup", "same", ""),
    "aws_alb_target_group": ("AWS::ElasticLoadBalancingV2::TargetGroup", "same", "alias"),
    "aws_lb_listener": ("AWS::ElasticLoadBalancingV2::Listener", "same", ""),
    "aws_alb_listener": ("AWS::ElasticLoadBalancingV2::Listener", "same", "alias"),
    "aws_lb_listener_rule": ("AWS::ElasticLoadBalancingV2::ListenerRule", "same", ""),
    "aws_alb_listener_rule": ("AWS::ElasticLoadBalancingV2::ListenerRule", "same", "alias"),
    "aws_lb_target_group_attachment": ("AWS::ElasticLoadBalancingV2::TargetGroup", "property", "Targets"),
    "aws_alb_target_group_attachment": ("AWS::ElasticLoadBalancingV2::TargetGroup", "property", "Targets"),
    "aws_lb_listener_certificate": ("AWS::ElasticLoadBalancingV2::ListenerCertificate", "same", ""),
    "aws_elb": ("AWS::ElasticLoadBalancing::LoadBalancer", "same", "classic"),
    "aws_s3_bucket_policy": ("AWS::S3::BucketPolicy", "same", ""),
    "aws_s3_bucket_versioning": ("AWS::S3::Bucket", "property", "VersioningConfiguration"),
    "aws_s3_bucket_public_access_block": ("AWS::S3::Bucket", "property", "PublicAccessBlockConfiguration"),
    "aws_s3_bucket_server_side_encryption_configuration": ("AWS::S3::Bucket", "property", "BucketEncryption"),
    "aws_s3_bucket_lifecycle_configuration": ("AWS::S3::Bucket", "property", "LifecycleConfiguration"),
    "aws_s3_bucket_acl": ("AWS::S3::Bucket", "property", "AccessControl"),
    "aws_s3_bucket_ownership_controls": ("AWS::S3::Bucket", "property", "OwnershipControls"),
    "aws_s3_bucket_notification": ("AWS::S3::Bucket", "property", "NotificationConfiguration"),
    "aws_s3_bucket_cors_configuration": ("AWS::S3::Bucket", "property", "CorsConfiguration"),
    "aws_s3_bucket_logging": ("AWS::S3::Bucket", "property", "LoggingConfiguration"),
    "aws_s3_bucket_website_configuration": ("AWS::S3::Bucket", "property", "WebsiteConfiguration"),
    "aws_s3_bucket_replication_configuration": ("AWS::S3::Bucket", "property", "ReplicationConfiguration"),
    "aws_s3_bucket_object_lock_configuration": ("AWS::S3::Bucket", "property", "ObjectLockConfiguration"),
    "aws_s3_bucket_intelligent_tiering_configuration": ("AWS::S3::Bucket", "property", "IntelligentTieringConfigurations"),
    "aws_s3_bucket_inventory": ("AWS::S3::Bucket", "property", "InventoryConfigurations"),
    "aws_s3_bucket_metric": ("AWS::S3::Bucket", "property", "MetricsConfigurations"),
    "aws_s3_bucket_analytics_configuration": ("AWS::S3::Bucket", "property", "AnalyticsConfigurations"),
    "aws_s3_bucket_accelerate_configuration": ("AWS::S3::Bucket", "property", "AccelerateConfiguration"),
    "aws_s3_bucket_request_payment_configuration": ("-", "none", "no CloudFormation property"),
    "aws_s3_bucket_object": ("-", "none", "objects are data, not CloudFormation resources"),
    "aws_s3_object": ("-", "none", "objects are data, not CloudFormation resources"),
    "aws_s3_object_copy": ("-", "none", "objects are data"),
    "aws_s3_account_public_access_block": ("-", "none", "account setting"),
    "aws_s3_access_point": ("AWS::S3::AccessPoint", "same", ""),
    "aws_s3_directory_bucket": ("AWS::S3Express::DirectoryBucket", "same", ""),
    "aws_s3control_bucket": ("AWS::S3Outposts::Bucket", "same", ""),
    "aws_cloudwatch_log_group": ("AWS::Logs::LogGroup", "same", ""),
    "aws_cloudwatch_log_stream": ("AWS::Logs::LogStream", "same", ""),
    "aws_cloudwatch_log_subscription_filter": ("AWS::Logs::SubscriptionFilter", "same", ""),
    "aws_cloudwatch_log_metric_filter": ("AWS::Logs::MetricFilter", "same", ""),
    "aws_cloudwatch_log_resource_policy": ("AWS::Logs::ResourcePolicy", "same", ""),
    "aws_cloudwatch_log_destination": ("AWS::Logs::Destination", "same", ""),
    "aws_cloudwatch_log_destination_policy": ("AWS::Logs::Destination", "property", "DestinationPolicy"),
    "aws_cloudwatch_query_definition": ("AWS::Logs::QueryDefinition", "same", ""),
    "aws_cloudwatch_log_data_protection_policy": ("AWS::Logs::LogGroup", "property", "DataProtectionPolicy"),
    "aws_cloudwatch_metric_alarm": ("AWS::CloudWatch::Alarm", "same", ""),
    "aws_cloudwatch_composite_alarm": ("AWS::CloudWatch::CompositeAlarm", "same", ""),
    "aws_cloudwatch_dashboard": ("AWS::CloudWatch::Dashboard", "same", ""),
    "aws_cloudwatch_metric_stream": ("AWS::CloudWatch::MetricStream", "same", ""),
    "aws_cloudwatch_event_rule": ("AWS::Events::Rule", "same", ""),
    "aws_cloudwatch_event_target": ("AWS::Events::Rule", "property", "Targets"),
    "aws_cloudwatch_event_bus": ("AWS::Events::EventBus", "same", ""),
    "aws_cloudwatch_event_bus_policy": ("AWS::Events::EventBusPolicy", "same", ""),
    "aws_cloudwatch_event_permission": ("AWS::Events::EventBusPolicy", "same", ""),
    "aws_cloudwatch_event_archive": ("AWS::Events::Archive", "same", ""),
    "aws_cloudwatch_event_connection": ("AWS::Events::Connection", "same", ""),
    "aws_cloudwatch_event_api_destination": ("AWS::Events::ApiDestination", "same", ""),
    "aws_lambda_function": ("AWS::Lambda::Function", "same", ""),
    "aws_lambda_permission": ("AWS::Lambda::Permission", "same", ""),
    "aws_lambda_event_source_mapping": ("AWS::Lambda::EventSourceMapping", "same", ""),
    "aws_lambda_alias": ("AWS::Lambda::Alias", "same", ""),
    "aws_lambda_layer_version": ("AWS::Lambda::LayerVersion", "same", ""),
    "aws_lambda_layer_version_permission": ("AWS::Lambda::LayerVersionPermission", "same", ""),
    "aws_lambda_function_url": ("AWS::Lambda::Url", "same", ""),
    "aws_lambda_function_event_invoke_config": ("AWS::Lambda::EventInvokeConfig", "same", ""),
    "aws_lambda_provisioned_concurrency_config": ("AWS::Lambda::Alias", "property", "ProvisionedConcurrencyConfig"),
    "aws_lambda_invocation": ("-", "none", "an invocation, not a resource"),
    "aws_lambda_code_signing_config": ("AWS::Lambda::CodeSigningConfig", "same", ""),
    "aws_kms_key": ("AWS::KMS::Key", "same", ""),
    "aws_kms_alias": ("AWS::KMS::Alias", "same", ""),
    "aws_kms_grant": ("-", "none", "no CloudFormation equivalent"),
    "aws_kms_key_policy": ("AWS::KMS::Key", "property", "KeyPolicy"),
    "aws_kms_replica_key": ("AWS::KMS::ReplicaKey", "same", ""),
    "aws_kms_external_key": ("AWS::KMS::Key", "same", "Origin EXTERNAL"),
    "aws_sns_topic": ("AWS::SNS::Topic", "same", ""),
    "aws_sns_topic_subscription": ("AWS::SNS::Subscription", "same", ""),
    "aws_sns_topic_policy": ("AWS::SNS::TopicPolicy", "same", ""),
    "aws_sqs_queue": ("AWS::SQS::Queue", "same", ""),
    "aws_sqs_queue_policy": ("AWS::SQS::QueuePolicy", "same", ""),
    "aws_sqs_queue_redrive_policy": ("AWS::SQS::Queue", "property", "RedrivePolicy"),
    "aws_sqs_queue_redrive_allow_policy": ("AWS::SQS::Queue", "property", "RedriveAllowPolicy"),
    "aws_ssm_parameter": ("AWS::SSM::Parameter", "same", ""),
    "aws_ssm_document": ("AWS::SSM::Document", "same", ""),
    "aws_ssm_association": ("AWS::SSM::Association", "same", ""),
    "aws_ssm_maintenance_window": ("AWS::SSM::MaintenanceWindow", "same", ""),
    "aws_ssm_maintenance_window_target": ("AWS::SSM::MaintenanceWindowTarget", "same", ""),
    "aws_ssm_maintenance_window_task": ("AWS::SSM::MaintenanceWindowTask", "same", ""),
    "aws_ssm_patch_baseline": ("AWS::SSM::PatchBaseline", "same", ""),
    "aws_ssm_resource_data_sync": ("AWS::SSM::ResourceDataSync", "same", ""),
    "aws_secretsmanager_secret": ("AWS::SecretsManager::Secret", "same", ""),
    "aws_secretsmanager_secret_version": ("AWS::SecretsManager::Secret", "property", "SecretString"),
    "aws_secretsmanager_secret_rotation": ("AWS::SecretsManager::RotationSchedule", "same", ""),
    "aws_secretsmanager_secret_policy": ("AWS::SecretsManager::ResourcePolicy", "same", ""),
    "aws_route53_record": ("AWS::Route53::RecordSet", "same", ""),
    "aws_route53_zone": ("AWS::Route53::HostedZone", "same", ""),
    "aws_route53_health_check": ("AWS::Route53::HealthCheck", "same", ""),
    "aws_route53_zone_association": ("AWS::Route53::HostedZone", "property", "VPCs"),
    "aws_route53_query_log": ("AWS::Route53::HostedZone", "property", "QueryLoggingConfig"),
    "aws_route53_delegation_set": ("-", "none", "no CloudFormation equivalent"),
    "aws_route53_key_signing_key": ("AWS::Route53::KeySigningKey", "same", ""),
    "aws_route53_hosted_zone_dnssec": ("AWS::Route53::DNSSEC", "same", ""),
    "aws_route53_vpc_association_authorization": ("-", "none", "no CloudFormation equivalent"),
    "aws_route53_resolver_endpoint": ("AWS::Route53Resolver::ResolverEndpoint", "same", ""),
    "aws_route53_resolver_rule": ("AWS::Route53Resolver::ResolverRule", "same", ""),
    "aws_route53_resolver_rule_association": ("AWS::Route53Resolver::ResolverRuleAssociation", "same", ""),
    "aws_acm_certificate": ("AWS::CertificateManager::Certificate", "same", ""),
    "aws_acm_certificate_validation": ("-", "none", "a wait, not a resource"),
    "aws_dynamodb_table": ("AWS::DynamoDB::Table", "same", "or GlobalTable with replicas"),
    "aws_dynamodb_table_item": ("-", "none", "data, not a resource"),
    "aws_dynamodb_global_table": ("AWS::DynamoDB::GlobalTable", "same", "legacy 2017 version"),
    "aws_dynamodb_table_replica": ("AWS::DynamoDB::GlobalTable", "property", "Replicas"),
    "aws_dynamodb_contributor_insights": ("AWS::DynamoDB::Table", "property", "ContributorInsightsSpecification"),
    "aws_dynamodb_kinesis_streaming_destination": ("AWS::DynamoDB::Table", "property", "KinesisStreamSpecification"),
    "aws_ecr_repository": ("AWS::ECR::Repository", "same", ""),
    "aws_ecr_repository_policy": ("AWS::ECR::Repository", "property", "RepositoryPolicyText"),
    "aws_ecr_lifecycle_policy": ("AWS::ECR::Repository", "property", "LifecyclePolicy"),
    "aws_ecr_replication_configuration": ("AWS::ECR::ReplicationConfiguration", "same", ""),
    "aws_ecr_registry_policy": ("AWS::ECR::RegistryPolicy", "same", ""),
    "aws_ecr_pull_through_cache_rule": ("AWS::ECR::PullThroughCacheRule", "same", ""),
    "aws_ecr_registry_scanning_configuration": ("AWS::ECR::RegistryScanningConfiguration", "same", ""),
    "aws_ecrpublic_repository": ("AWS::ECR::PublicRepository", "same", ""),
    "aws_ecs_cluster": ("AWS::ECS::Cluster", "same", ""),
    "aws_ecs_service": ("AWS::ECS::Service", "same", ""),
    "aws_ecs_task_definition": ("AWS::ECS::TaskDefinition", "same", ""),
    "aws_ecs_capacity_provider": ("AWS::ECS::CapacityProvider", "same", ""),
    "aws_ecs_cluster_capacity_providers": ("AWS::ECS::ClusterCapacityProviderAssociations", "same", ""),
    "aws_ecs_account_setting_default": ("-", "none", "account setting"),
    "aws_eks_cluster": ("AWS::EKS::Cluster", "same", ""),
    "aws_eks_node_group": ("AWS::EKS::Nodegroup", "same", ""),
    "aws_eks_addon": ("AWS::EKS::Addon", "same", ""),
    "aws_eks_fargate_profile": ("AWS::EKS::FargateProfile", "same", ""),
    "aws_eks_identity_provider_config": ("AWS::EKS::IdentityProviderConfig", "same", ""),
    "aws_eks_access_entry": ("AWS::EKS::AccessEntry", "same", ""),
    "aws_eks_access_policy_association": ("AWS::EKS::AccessEntry", "property", "AccessPolicies"),
    "aws_eks_pod_identity_association": ("AWS::EKS::PodIdentityAssociation", "same", ""),
    "aws_db_instance": ("AWS::RDS::DBInstance", "same", ""),
    "aws_db_subnet_group": ("AWS::RDS::DBSubnetGroup", "same", ""),
    "aws_db_parameter_group": ("AWS::RDS::DBParameterGroup", "same", ""),
    "aws_db_option_group": ("AWS::RDS::OptionGroup", "same", ""),
    "aws_db_proxy": ("AWS::RDS::DBProxy", "same", ""),
    "aws_db_proxy_endpoint": ("AWS::RDS::DBProxyEndpoint", "same", ""),
    "aws_db_proxy_default_target_group": ("AWS::RDS::DBProxyTargetGroup", "same", ""),
    "aws_db_proxy_target": ("AWS::RDS::DBProxyTargetGroup", "property", "DBInstanceIdentifiers"),
    "aws_db_event_subscription": ("AWS::RDS::EventSubscription", "same", ""),
    "aws_db_instance_role_association": ("AWS::RDS::DBInstance", "property", "AssociatedRoles"),
    "aws_db_snapshot": ("-", "none", "no CloudFormation equivalent"),
    "aws_rds_cluster": ("AWS::RDS::DBCluster", "same", ""),
    "aws_rds_cluster_instance": ("AWS::RDS::DBInstance", "same", "member of a cluster"),
    "aws_rds_cluster_parameter_group": ("AWS::RDS::DBClusterParameterGroup", "same", ""),
    "aws_rds_cluster_endpoint": ("-", "none", "no CloudFormation equivalent"),
    "aws_rds_global_cluster": ("AWS::RDS::GlobalCluster", "same", ""),
    "aws_rds_cluster_role_association": ("AWS::RDS::DBCluster", "property", "AssociatedRoles"),
    "aws_elasticache_cluster": ("AWS::ElastiCache::CacheCluster", "same", ""),
    "aws_elasticache_replication_group": ("AWS::ElastiCache::ReplicationGroup", "same", ""),
    "aws_elasticache_subnet_group": ("AWS::ElastiCache::SubnetGroup", "same", ""),
    "aws_elasticache_parameter_group": ("AWS::ElastiCache::ParameterGroup", "same", ""),
    "aws_elasticache_user": ("AWS::ElastiCache::User", "same", ""),
    "aws_elasticache_user_group": ("AWS::ElastiCache::UserGroup", "same", ""),
    "aws_elasticache_serverless_cache": ("AWS::ElastiCache::ServerlessCache", "same", ""),
    "aws_elasticache_global_replication_group": ("AWS::ElastiCache::GlobalReplicationGroup", "same", ""),
    "aws_api_gateway_rest_api": ("AWS::ApiGateway::RestApi", "same", ""),
    "aws_api_gateway_resource": ("AWS::ApiGateway::Resource", "same", ""),
    "aws_api_gateway_method": ("AWS::ApiGateway::Method", "same", ""),
    "aws_api_gateway_integration": ("AWS::ApiGateway::Method", "property", "Integration"),
    "aws_api_gateway_method_response": ("AWS::ApiGateway::Method", "property", "MethodResponses"),
    "aws_api_gateway_integration_response": ("AWS::ApiGateway::Method", "property", "Integration.IntegrationResponses"),
    "aws_api_gateway_deployment": ("AWS::ApiGateway::Deployment", "same", ""),
    "aws_api_gateway_stage": ("AWS::ApiGateway::Stage", "same", ""),
    "aws_api_gateway_method_settings": ("AWS::ApiGateway::Stage", "property", "MethodSettings"),
    "aws_api_gateway_domain_name": ("AWS::ApiGateway::DomainName", "same", ""),
    "aws_api_gateway_base_path_mapping": ("AWS::ApiGateway::BasePathMapping", "same", ""),
    "aws_api_gateway_api_key": ("AWS::ApiGateway::ApiKey", "same", ""),
    "aws_api_gateway_usage_plan": ("AWS::ApiGateway::UsagePlan", "same", ""),
    "aws_api_gateway_usage_plan_key": ("AWS::ApiGateway::UsagePlanKey", "same", ""),
    "aws_api_gateway_authorizer": ("AWS::ApiGateway::Authorizer", "same", ""),
    "aws_api_gateway_account": ("AWS::ApiGateway::Account", "same", ""),
    "aws_api_gateway_vpc_link": ("AWS::ApiGateway::VpcLink", "same", ""),
    "aws_api_gateway_gateway_response": ("AWS::ApiGateway::GatewayResponse", "same", ""),
    "aws_api_gateway_model": ("AWS::ApiGateway::Model", "same", ""),
    "aws_api_gateway_request_validator": ("AWS::ApiGateway::RequestValidator", "same", ""),
    "aws_api_gateway_rest_api_policy": ("AWS::ApiGateway::RestApi", "property", "Policy"),
    "aws_apigatewayv2_api": ("AWS::ApiGatewayV2::Api", "same", ""),
    "aws_apigatewayv2_stage": ("AWS::ApiGatewayV2::Stage", "same", ""),
    "aws_apigatewayv2_route": ("AWS::ApiGatewayV2::Route", "same", ""),
    "aws_apigatewayv2_integration": ("AWS::ApiGatewayV2::Integration", "same", ""),
    "aws_apigatewayv2_authorizer": ("AWS::ApiGatewayV2::Authorizer", "same", ""),
    "aws_apigatewayv2_domain_name": ("AWS::ApiGatewayV2::DomainName", "same", ""),
    "aws_apigatewayv2_api_mapping": ("AWS::ApiGatewayV2::ApiMapping", "same", ""),
    "aws_apigatewayv2_vpc_link": ("AWS::ApiGatewayV2::VpcLink", "same", ""),
    "aws_apigatewayv2_deployment": ("AWS::ApiGatewayV2::Deployment", "same", ""),
    "aws_cloudfront_distribution": ("AWS::CloudFront::Distribution", "same", ""),
    "aws_cloudfront_origin_access_identity": ("AWS::CloudFront::CloudFrontOriginAccessIdentity", "same", ""),
    "aws_cloudfront_origin_access_control": ("AWS::CloudFront::OriginAccessControl", "same", ""),
    "aws_cloudfront_function": ("AWS::CloudFront::Function", "same", ""),
    "aws_cloudfront_cache_policy": ("AWS::CloudFront::CachePolicy", "same", ""),
    "aws_cloudfront_origin_request_policy": ("AWS::CloudFront::OriginRequestPolicy", "same", ""),
    "aws_cloudfront_response_headers_policy": ("AWS::CloudFront::ResponseHeadersPolicy", "same", ""),
    "aws_cloudfront_public_key": ("AWS::CloudFront::PublicKey", "same", ""),
    "aws_cloudfront_key_group": ("AWS::CloudFront::KeyGroup", "same", ""),
    "aws_cloudfront_realtime_log_config": ("AWS::CloudFront::RealtimeLogConfig", "same", ""),
    "aws_cloudfront_monitoring_subscription": ("AWS::CloudFront::MonitoringSubscription", "same", ""),
    "aws_sfn_state_machine": ("AWS::StepFunctions::StateMachine", "same", ""),
    "aws_sfn_activity": ("AWS::StepFunctions::Activity", "same", ""),
    "aws_sfn_alias": ("AWS::StepFunctions::StateMachineAlias", "same", ""),
    "aws_cognito_user_pool": ("AWS::Cognito::UserPool", "same", ""),
    "aws_cognito_user_pool_client": ("AWS::Cognito::UserPoolClient", "same", ""),
    "aws_cognito_user_pool_domain": ("AWS::Cognito::UserPoolDomain", "same", ""),
    "aws_cognito_identity_pool": ("AWS::Cognito::IdentityPool", "same", ""),
    "aws_cognito_identity_pool_roles_attachment": ("AWS::Cognito::IdentityPoolRoleAttachment", "same", ""),
    "aws_cognito_user_group": ("AWS::Cognito::UserPoolGroup", "same", ""),
    "aws_cognito_user": ("AWS::Cognito::UserPoolUser", "same", ""),
    "aws_cognito_identity_provider": ("AWS::Cognito::UserPoolIdentityProvider", "same", ""),
    "aws_cognito_resource_server": ("AWS::Cognito::UserPoolResourceServer", "same", ""),
    "aws_cognito_user_in_group": ("AWS::Cognito::UserPoolUserToGroupAttachment", "same", ""),
    "aws_cognito_user_pool_ui_customization": ("AWS::Cognito::UserPoolUICustomizationAttachment", "same", ""),
    "aws_cognito_risk_configuration": ("AWS::Cognito::UserPoolRiskConfigurationAttachment", "same", ""),
    "aws_efs_file_system": ("AWS::EFS::FileSystem", "same", ""),
    "aws_efs_mount_target": ("AWS::EFS::MountTarget", "same", ""),
    "aws_efs_access_point": ("AWS::EFS::AccessPoint", "same", ""),
    "aws_efs_file_system_policy": ("AWS::EFS::FileSystem", "property", "FileSystemPolicy"),
    "aws_efs_backup_policy": ("AWS::EFS::FileSystem", "property", "BackupPolicy"),
    "aws_efs_replication_configuration": ("AWS::EFS::FileSystem", "property", "ReplicationConfiguration"),
    "aws_kinesis_stream": ("AWS::Kinesis::Stream", "same", ""),
    "aws_kinesis_firehose_delivery_stream": ("AWS::KinesisFirehose::DeliveryStream", "same", ""),
    "aws_kinesis_stream_consumer": ("AWS::Kinesis::StreamConsumer", "same", ""),
    "aws_wafv2_web_acl": ("AWS::WAFv2::WebACL", "same", ""),
    "aws_wafv2_web_acl_association": ("AWS::WAFv2::WebACLAssociation", "same", ""),
    "aws_wafv2_ip_set": ("AWS::WAFv2::IPSet", "same", ""),
    "aws_wafv2_rule_group": ("AWS::WAFv2::RuleGroup", "same", ""),
    "aws_wafv2_regex_pattern_set": ("AWS::WAFv2::RegexPatternSet", "same", ""),
    "aws_wafv2_web_acl_logging_configuration": ("AWS::WAFv2::LoggingConfiguration", "same", ""),
    "aws_cloudtrail": ("AWS::CloudTrail::Trail", "same", ""),
    "aws_cloudtrail_event_data_store": ("AWS::CloudTrail::EventDataStore", "same", ""),
    "aws_codebuild_project": ("AWS::CodeBuild::Project", "same", ""),
    "aws_codebuild_webhook": ("AWS::CodeBuild::Project", "property", "Triggers"),
    "aws_codebuild_source_credential": ("AWS::CodeBuild::SourceCredential", "same", ""),
    "aws_codebuild_report_group": ("AWS::CodeBuild::ReportGroup", "same", ""),
    "aws_codepipeline": ("AWS::CodePipeline::Pipeline", "same", ""),
    "aws_codepipeline_webhook": ("AWS::CodePipeline::Webhook", "same", ""),
    "aws_codestarconnections_connection": ("AWS::CodeStarConnections::Connection", "same", ""),
    "aws_codedeploy_app": ("AWS::CodeDeploy::Application", "same", ""),
    "aws_codedeploy_deployment_group": ("AWS::CodeDeploy::DeploymentGroup", "same", ""),
    "aws_codedeploy_deployment_config": ("AWS::CodeDeploy::DeploymentConfig", "same", ""),
    "aws_codecommit_repository": ("AWS::CodeCommit::Repository", "same", ""),
    "aws_iam_instance_profile": ("AWS::IAM::InstanceProfile", "same", ""),
    "aws_ses_domain_identity": ("AWS::SES::EmailIdentity", "same", ""),
    "aws_ses_email_identity": ("AWS::SES::EmailIdentity", "same", ""),
    "aws_ses_domain_dkim": ("AWS::SES::EmailIdentity", "property", "DkimAttributes"),
    "aws_ses_domain_identity_verification": ("-", "none", "a wait, not a resource"),
    "aws_ses_domain_mail_from": ("AWS::SES::EmailIdentity", "property", "MailFromAttributes"),
    "aws_ses_configuration_set": ("AWS::SES::ConfigurationSet", "same", ""),
    "aws_ses_receipt_rule": ("AWS::SES::ReceiptRule", "same", ""),
    "aws_ses_receipt_rule_set": ("AWS::SES::ReceiptRuleSet", "same", ""),
    "aws_ses_active_receipt_rule_set": ("-", "none", "account setting"),
    "aws_ses_template": ("AWS::SES::Template", "same", ""),
    "aws_ses_event_destination": ("AWS::SES::ConfigurationSetEventDestination", "same", ""),
    "aws_sesv2_email_identity": ("AWS::SES::EmailIdentity", "same", ""),
    "aws_sesv2_configuration_set": ("AWS::SES::ConfigurationSet", "same", ""),
    "aws_service_discovery_private_dns_namespace": ("AWS::ServiceDiscovery::PrivateDnsNamespace", "same", ""),
    "aws_service_discovery_service": ("AWS::ServiceDiscovery::Service", "same", ""),
    "aws_service_discovery_http_namespace": ("AWS::ServiceDiscovery::HttpNamespace", "same", ""),
    "aws_service_discovery_public_dns_namespace": ("AWS::ServiceDiscovery::PublicDnsNamespace", "same", ""),
    "aws_msk_cluster": ("AWS::MSK::Cluster", "same", ""),
    "aws_msk_configuration": ("AWS::MSK::Configuration", "same", ""),
    "aws_msk_serverless_cluster": ("AWS::MSK::ServerlessCluster", "same", ""),
    "aws_mq_broker": ("AWS::AmazonMQ::Broker", "same", ""),
    "aws_mq_configuration": ("AWS::AmazonMQ::Configuration", "same", ""),
    "aws_elasticsearch_domain": ("AWS::Elasticsearch::Domain", "same", ""),
    "aws_elasticsearch_domain_policy": ("AWS::Elasticsearch::Domain", "property", "AccessPolicies"),
    "aws_opensearch_domain": ("AWS::OpenSearchService::Domain", "same", ""),
    "aws_opensearch_domain_policy": ("AWS::OpenSearchService::Domain", "property", "AccessPolicies"),
    "aws_guardduty_detector": ("AWS::GuardDuty::Detector", "same", ""),
    "aws_guardduty_member": ("AWS::GuardDuty::Member", "same", ""),
    "aws_guardduty_filter": ("AWS::GuardDuty::Filter", "same", ""),
    "aws_guardduty_ipset": ("AWS::GuardDuty::IPSet", "same", ""),
    "aws_guardduty_threatintelset": ("AWS::GuardDuty::ThreatIntelSet", "same", ""),
    "aws_guardduty_publishing_destination": ("AWS::GuardDuty::PublishingDestination", "same", ""),
    "aws_guardduty_detector_feature": ("AWS::GuardDuty::Detector", "property", "Features"),
    "aws_guardduty_organization_admin_account": ("-", "none", "organization setting"),
    "aws_guardduty_organization_configuration": ("-", "none", "organization setting"),
    "aws_securityhub_account": ("AWS::SecurityHub::Hub", "same", ""),
    "aws_securityhub_standards_subscription": ("AWS::SecurityHub::Standard", "same", ""),
    "aws_config_config_rule": ("AWS::Config::ConfigRule", "same", ""),
    "aws_config_configuration_recorder": ("AWS::Config::ConfigurationRecorder", "same", ""),
    "aws_config_delivery_channel": ("AWS::Config::DeliveryChannel", "same", ""),
    "aws_config_configuration_recorder_status": ("-", "none", "recorder on/off"),
    "aws_config_aggregate_authorization": ("AWS::Config::AggregationAuthorization", "same", ""),
    "aws_config_configuration_aggregator": ("AWS::Config::ConfigurationAggregator", "same", ""),
    "aws_config_conformance_pack": ("AWS::Config::ConformancePack", "same", ""),
    "aws_config_organization_managed_rule": ("AWS::Config::OrganizationConfigRule", "same", ""),
    "aws_backup_vault": ("AWS::Backup::BackupVault", "same", ""),
    "aws_backup_plan": ("AWS::Backup::BackupPlan", "same", ""),
    "aws_backup_selection": ("AWS::Backup::BackupSelection", "same", ""),
    "aws_backup_vault_policy": ("AWS::Backup::BackupVault", "property", "AccessPolicy"),
    "aws_backup_vault_notifications": ("AWS::Backup::BackupVault", "property", "Notifications"),
    "aws_backup_vault_lock_configuration": ("AWS::Backup::BackupVault", "property", "LockConfiguration"),
    "aws_batch_compute_environment": ("AWS::Batch::ComputeEnvironment", "same", ""),
    "aws_batch_job_queue": ("AWS::Batch::JobQueue", "same", ""),
    "aws_batch_job_definition": ("AWS::Batch::JobDefinition", "same", ""),
    "aws_athena_workgroup": ("AWS::Athena::WorkGroup", "same", ""),
    "aws_athena_database": ("-", "none", "Glue database through Athena"),
    "aws_athena_named_query": ("AWS::Athena::NamedQuery", "same", ""),
    "aws_athena_data_catalog": ("AWS::Athena::DataCatalog", "same", ""),
    "aws_glue_catalog_database": ("AWS::Glue::Database", "same", ""),
    "aws_glue_catalog_table": ("AWS::Glue::Table", "same", ""),
    "aws_glue_crawler": ("AWS::Glue::Crawler", "same", ""),
    "aws_glue_job": ("AWS::Glue::Job", "same", ""),
    "aws_glue_trigger": ("AWS::Glue::Trigger", "same", ""),
    "aws_glue_connection": ("AWS::Glue::Connection", "same", ""),
    "aws_glue_security_configuration": ("AWS::Glue::SecurityConfiguration", "same", ""),
    "aws_glue_workflow": ("AWS::Glue::Workflow", "same", ""),
    "aws_glue_classifier": ("AWS::Glue::Classifier", "same", ""),
    "aws_glue_schema": ("AWS::Glue::Schema", "same", ""),
    "aws_glue_registry": ("AWS::Glue::Registry", "same", ""),
    "aws_redshift_cluster": ("AWS::Redshift::Cluster", "same", ""),
    "aws_redshift_subnet_group": ("AWS::Redshift::ClusterSubnetGroup", "same", ""),
    "aws_redshift_parameter_group": ("AWS::Redshift::ClusterParameterGroup", "same", ""),
    "aws_redshiftserverless_namespace": ("AWS::RedshiftServerless::Namespace", "same", ""),
    "aws_redshiftserverless_workgroup": ("AWS::RedshiftServerless::Workgroup", "same", ""),
    "aws_docdb_cluster": ("AWS::DocDB::DBCluster", "same", ""),
    "aws_docdb_cluster_instance": ("AWS::DocDB::DBInstance", "same", ""),
    "aws_docdb_subnet_group": ("AWS::DocDB::DBSubnetGroup", "same", ""),
    "aws_docdb_cluster_parameter_group": ("AWS::DocDB::DBClusterParameterGroup", "same", ""),
    "aws_neptune_cluster": ("AWS::Neptune::DBCluster", "same", ""),
    "aws_neptune_cluster_instance": ("AWS::Neptune::DBInstance", "same", ""),
    "aws_neptune_subnet_group": ("AWS::Neptune::DBSubnetGroup", "same", ""),
    "aws_neptune_cluster_parameter_group": ("AWS::Neptune::DBClusterParameterGroup", "same", ""),
    "aws_neptune_parameter_group": ("AWS::Neptune::DBParameterGroup", "same", ""),
    "aws_memorydb_cluster": ("AWS::MemoryDB::Cluster", "same", ""),
    "aws_memorydb_subnet_group": ("AWS::MemoryDB::SubnetGroup", "same", ""),
    "aws_memorydb_parameter_group": ("AWS::MemoryDB::ParameterGroup", "same", ""),
    "aws_memorydb_user": ("AWS::MemoryDB::User", "same", ""),
    "aws_memorydb_acl": ("AWS::MemoryDB::ACL", "same", ""),
    "aws_emr_cluster": ("AWS::EMR::Cluster", "same", ""),
    "aws_emr_security_configuration": ("AWS::EMR::SecurityConfiguration", "same", ""),
    "aws_emr_instance_group": ("AWS::EMR::InstanceGroupConfig", "same", ""),
    "aws_emrserverless_application": ("AWS::EMRServerless::Application", "same", ""),
    "aws_dms_replication_instance": ("AWS::DMS::ReplicationInstance", "same", ""),
    "aws_dms_endpoint": ("AWS::DMS::Endpoint", "same", ""),
    "aws_dms_replication_task": ("AWS::DMS::ReplicationTask", "same", ""),
    "aws_dms_replication_subnet_group": ("AWS::DMS::ReplicationSubnetGroup", "same", ""),
    "aws_transfer_server": ("AWS::Transfer::Server", "same", ""),
    "aws_transfer_user": ("AWS::Transfer::User", "same", ""),
    "aws_transfer_ssh_key": ("AWS::Transfer::User", "property", "SshPublicKeys"),
    "aws_organizations_organization": ("-", "none", "organization setting"),
    "aws_organizations_account": ("AWS::Organizations::Account", "same", ""),
    "aws_organizations_organizational_unit": ("AWS::Organizations::OrganizationalUnit", "same", ""),
    "aws_organizations_policy": ("AWS::Organizations::Policy", "same", ""),
    "aws_organizations_policy_attachment": ("AWS::Organizations::Policy", "property", "TargetIds"),
    "aws_organizations_delegated_administrator": ("-", "none", "organization setting"),
    "aws_ssoadmin_permission_set": ("AWS::SSO::PermissionSet", "same", ""),
    "aws_ssoadmin_account_assignment": ("AWS::SSO::Assignment", "same", ""),
    "aws_ssoadmin_managed_policy_attachment": ("AWS::SSO::PermissionSet", "property", "ManagedPolicies"),
    "aws_ssoadmin_permission_set_inline_policy": ("AWS::SSO::PermissionSet", "property", "InlinePolicy"),
    "aws_ssoadmin_customer_managed_policy_attachment": ("AWS::SSO::PermissionSet", "property", "CustomerManagedPolicyReferences"),
    "aws_ram_resource_share": ("AWS::RAM::ResourceShare", "same", ""),
    "aws_ram_principal_association": ("AWS::RAM::ResourceShare", "property", "Principals"),
    "aws_ram_resource_association": ("AWS::RAM::ResourceShare", "property", "ResourceArns"),
    "aws_ram_resource_share_accepter": ("-", "none", "accepter side"),
    "aws_xray_sampling_rule": ("AWS::XRay::SamplingRule", "same", ""),
    "aws_xray_group": ("AWS::XRay::Group", "same", ""),
    "aws_shield_protection": ("AWS::Shield::Protection", "same", ""),
    "aws_networkfirewall_firewall": ("AWS::NetworkFirewall::Firewall", "same", ""),
    "aws_networkfirewall_firewall_policy": ("AWS::NetworkFirewall::FirewallPolicy", "same", ""),
    "aws_networkfirewall_rule_group": ("AWS::NetworkFirewall::RuleGroup", "same", ""),
    "aws_networkfirewall_logging_configuration": ("AWS::NetworkFirewall::LoggingConfiguration", "same", ""),
    "aws_globalaccelerator_accelerator": ("AWS::GlobalAccelerator::Accelerator", "same", ""),
    "aws_globalaccelerator_listener": ("AWS::GlobalAccelerator::Listener", "same", ""),
    "aws_globalaccelerator_endpoint_group": ("AWS::GlobalAccelerator::EndpointGroup", "same", ""),
    "aws_scheduler_schedule": ("AWS::Scheduler::Schedule", "same", ""),
    "aws_scheduler_schedule_group": ("AWS::Scheduler::ScheduleGroup", "same", ""),
    "aws_pipes_pipe": ("AWS::Pipes::Pipe", "same", ""),
    "aws_budgets_budget": ("AWS::Budgets::Budget", "same", ""),
    "aws_budgets_budget_action": ("AWS::Budgets::BudgetsAction", "same", ""),
    "aws_ce_anomaly_monitor": ("AWS::CE::AnomalyMonitor", "same", ""),
    "aws_ce_anomaly_subscription": ("AWS::CE::AnomalySubscription", "same", ""),
    "aws_ce_cost_category": ("AWS::CE::CostCategory", "same", ""),
    "aws_cur_report_definition": ("AWS::CUR::ReportDefinition", "same", ""),
    "aws_sagemaker_domain": ("AWS::SageMaker::Domain", "same", ""),
    "aws_sagemaker_endpoint": ("AWS::SageMaker::Endpoint", "same", ""),
    "aws_sagemaker_endpoint_configuration": ("AWS::SageMaker::EndpointConfig", "same", ""),
    "aws_sagemaker_model": ("AWS::SageMaker::Model", "same", ""),
    "aws_sagemaker_notebook_instance": ("AWS::SageMaker::NotebookInstance", "same", ""),
    "aws_sagemaker_user_profile": ("AWS::SageMaker::UserProfile", "same", ""),
    "aws_appsync_graphql_api": ("AWS::AppSync::GraphQLApi", "same", ""),
    "aws_appsync_datasource": ("AWS::AppSync::DataSource", "same", ""),
    "aws_appsync_resolver": ("AWS::AppSync::Resolver", "same", ""),
    "aws_appsync_function": ("AWS::AppSync::FunctionConfiguration", "same", ""),
    "aws_appsync_api_key": ("AWS::AppSync::ApiKey", "same", ""),
    "aws_amplify_app": ("AWS::Amplify::App", "same", ""),
    "aws_amplify_branch": ("AWS::Amplify::Branch", "same", ""),
    "aws_amplify_domain_association": ("AWS::Amplify::Domain", "same", ""),
    "aws_apprunner_service": ("AWS::AppRunner::Service", "same", ""),
    "aws_apprunner_vpc_connector": ("AWS::AppRunner::VpcConnector", "same", ""),
    "aws_apprunner_auto_scaling_configuration_version": ("AWS::AppRunner::AutoScalingConfiguration", "same", ""),
    "aws_appconfig_application": ("AWS::AppConfig::Application", "same", ""),
    "aws_appconfig_environment": ("AWS::AppConfig::Environment", "same", ""),
    "aws_appconfig_configuration_profile": ("AWS::AppConfig::ConfigurationProfile", "same", ""),
    "aws_appconfig_hosted_configuration_version": ("AWS::AppConfig::HostedConfigurationVersion", "same", ""),
    "aws_appconfig_deployment": ("AWS::AppConfig::Deployment", "same", ""),
    "aws_appconfig_deployment_strategy": ("AWS::AppConfig::DeploymentStrategy", "same", ""),
    "aws_prometheus_workspace": ("AWS::APS::Workspace", "same", ""),
    "aws_prometheus_rule_group_namespace": ("AWS::APS::RuleGroupsNamespace", "same", ""),
    "aws_prometheus_alert_manager_definition": ("AWS::APS::Workspace", "property", "AlertManagerDefinition"),
    "aws_grafana_workspace": ("AWS::Grafana::Workspace", "same", ""),
    "aws_lightsail_instance": ("AWS::Lightsail::Instance", "same", ""),
    "aws_lightsail_static_ip": ("AWS::Lightsail::StaticIp", "same", ""),
    "aws_lightsail_static_ip_attachment": ("AWS::Lightsail::StaticIp", "property", "AttachedTo"),
    "aws_lightsail_key_pair": ("-", "none", "no CloudFormation equivalent"),
    "aws_iot_thing": ("AWS::IoT::Thing", "same", ""),
    "aws_iot_policy": ("AWS::IoT::Policy", "same", ""),
    "aws_iot_certificate": ("AWS::IoT::Certificate", "same", ""),
    "aws_iot_topic_rule": ("AWS::IoT::TopicRule", "same", ""),
    "aws_iot_policy_attachment": ("AWS::IoT::PolicyPrincipalAttachment", "same", ""),
    "aws_iot_thing_principal_attachment": ("AWS::IoT::ThingPrincipalAttachment", "same", ""),
    "aws_imagebuilder_image_pipeline": ("AWS::ImageBuilder::ImagePipeline", "same", ""),
    "aws_imagebuilder_image_recipe": ("AWS::ImageBuilder::ImageRecipe", "same", ""),
    "aws_imagebuilder_component": ("AWS::ImageBuilder::Component", "same", ""),
    "aws_imagebuilder_infrastructure_configuration": ("AWS::ImageBuilder::InfrastructureConfiguration", "same", ""),
    "aws_imagebuilder_distribution_configuration": ("AWS::ImageBuilder::DistributionConfiguration", "same", ""),
    "aws_fsx_lustre_file_system": ("AWS::FSx::FileSystem", "same", "Lustre"),
    "aws_fsx_windows_file_system": ("AWS::FSx::FileSystem", "same", "Windows"),
    "aws_fsx_ontap_file_system": ("AWS::FSx::FileSystem", "same", "ONTAP"),
    "aws_fsx_openzfs_file_system": ("AWS::FSx::FileSystem", "same", "OpenZFS"),
    "aws_directory_service_directory": ("AWS::DirectoryService::MicrosoftAD", "same", "or SimpleAD by type"),
    "aws_dx_connection": ("AWS::DirectConnect::Connection", "same", ""),
    "aws_dx_gateway": ("AWS::DirectConnect::DirectConnectGateway", "same", ""),
    "aws_lakeformation_permissions": ("AWS::LakeFormation::PrincipalPermissions", "same", ""),
    "aws_lakeformation_resource": ("AWS::LakeFormation::Resource", "same", ""),
    "aws_lakeformation_data_lake_settings": ("AWS::LakeFormation::DataLakeSettings", "same", ""),
    "aws_macie2_account": ("AWS::Macie::Session", "same", ""),
    "aws_inspector2_enabler": ("-", "none", "account setting"),
    "aws_accessanalyzer_analyzer": ("AWS::AccessAnalyzer::Analyzer", "same", ""),
    "aws_synthetics_canary": ("AWS::Synthetics::Canary", "same", ""),
    "aws_signer_signing_profile": ("AWS::Signer::SigningProfile", "same", ""),
    "aws_chatbot_slack_channel_configuration": ("AWS::Chatbot::SlackChannelConfiguration", "same", ""),
    "aws_kinesisanalyticsv2_application": ("AWS::KinesisAnalyticsV2::Application", "same", ""),
    "aws_mwaa_environment": ("AWS::MWAA::Environment", "same", ""),
    "aws_vpclattice_service_network": ("AWS::VpcLattice::ServiceNetwork", "same", ""),
    "aws_vpclattice_service": ("AWS::VpcLattice::Service", "same", ""),
    "aws_vpclattice_target_group": ("AWS::VpcLattice::TargetGroup", "same", ""),
    "aws_vpclattice_listener": ("AWS::VpcLattice::Listener", "same", ""),
    "aws_oam_sink": ("AWS::Oam::Sink", "same", ""),
    "aws_oam_link": ("AWS::Oam::Link", "same", ""),
    "aws_rum_app_monitor": ("AWS::RUM::AppMonitor", "same", ""),
    "aws_resourcegroups_group": ("AWS::ResourceGroups::Group", "same", ""),
    "aws_cloudformation_stack": ("AWS::CloudFormation::Stack", "same", ""),
    "aws_cloudformation_stack_set": ("AWS::CloudFormation::StackSet", "same", ""),
    "aws_cloudformation_stack_set_instance": ("AWS::CloudFormation::StackSet", "property", "StackInstancesGroup"),
    "aws_cloudformation_type": ("-", "none", "registry operation"),
    "aws_serverlessapplicationrepository_cloudformation_stack": ("-", "none", "no CloudFormation equivalent"),
    "aws_bedrockagent_agent": ("AWS::Bedrock::Agent", "same", ""),
    "aws_bedrockagent_knowledge_base": ("AWS::Bedrock::KnowledgeBase", "same", ""),
    "aws_bedrockagent_data_source": ("AWS::Bedrock::DataSource", "same", ""),
    "aws_bedrockagent_agent_alias": ("AWS::Bedrock::AgentAlias", "same", ""),
    "aws_bedrock_guardrail": ("AWS::Bedrock::Guardrail", "same", ""),
    "aws_vpc_ipam": ("AWS::EC2::IPAM", "same", ""),
    "aws_vpc_ipam_pool": ("AWS::EC2::IPAMPool", "same", ""),
    "aws_vpc_ipam_pool_cidr": ("AWS::EC2::IPAMPoolCidr", "same", ""),
    "aws_vpc_ipam_scope": ("AWS::EC2::IPAMScope", "same", ""),
    "aws_vpc_ipam_pool_cidr_allocation": ("AWS::EC2::IPAMAllocation", "same", ""),
    "aws_vpc_ipam_resource_discovery": ("AWS::EC2::IPAMResourceDiscovery", "same", ""),
    "aws_vpc_ipam_resource_discovery_association": ("AWS::EC2::IPAMResourceDiscoveryAssociation", "same", ""),
    "aws_vpc_block_public_access_options": ("-", "none", "account setting"),
    "aws_ec2_instance_connect_endpoint": ("AWS::EC2::InstanceConnectEndpoint", "same", ""),
    "aws_ec2_serial_console_access": ("-", "none", "account setting"),
    "aws_ebs_encryption_by_default": ("-", "none", "account setting"),
    "aws_ebs_default_kms_key": ("-", "none", "account setting"),
    "aws_ebs_snapshot": ("-", "none", "no CloudFormation equivalent"),
    "aws_ec2_capacity_reservation": ("AWS::EC2::CapacityReservation", "same", ""),
    "aws_ec2_traffic_mirror_session": ("AWS::EC2::TrafficMirrorSession", "same", ""),
    "aws_ec2_traffic_mirror_target": ("AWS::EC2::TrafficMirrorTarget", "same", ""),
    "aws_ec2_traffic_mirror_filter": ("AWS::EC2::TrafficMirrorFilter", "same", ""),
    "aws_ec2_traffic_mirror_filter_rule": ("AWS::EC2::TrafficMirrorFilterRule", "same", ""),
    "aws_ec2_subnet_cidr_reservation": ("AWS::EC2::SubnetCidrBlock", "same", ""),
    "aws_ec2_transit_gateway_peering_attachment": ("AWS::EC2::TransitGatewayPeeringAttachment", "same", ""),
    "aws_ec2_transit_gateway_peering_attachment_accepter": ("-", "none", "accepter side"),
    "aws_ec2_transit_gateway_vpc_attachment_accepter": ("-", "none", "accepter side"),
    "aws_ec2_transit_gateway_connect": ("AWS::EC2::TransitGatewayConnect", "same", ""),
    "aws_ec2_transit_gateway_multicast_domain": ("AWS::EC2::TransitGatewayMulticastDomain", "same", ""),
    "aws_ec2_transit_gateway_prefix_list_reference": ("-", "none", "no CloudFormation equivalent"),
    "aws_ec2_client_vpn_network_association": ("AWS::EC2::ClientVpnTargetNetworkAssociation", "same", ""),
    "aws_ec2_client_vpn_authorization_rule": ("AWS::EC2::ClientVpnAuthorizationRule", "same", ""),
    "aws_ec2_client_vpn_route": ("AWS::EC2::ClientVpnRoute", "same", ""),
    "aws_ec2_managed_prefix_list_entry": ("AWS::EC2::PrefixList", "property", "Entries"),
    "aws_ec2_local_gateway_route": ("AWS::EC2::LocalGatewayRoute", "same", ""),
    "aws_ec2_host": ("AWS::EC2::Host", "same", ""),
    "aws_vpc_endpoint_policy": ("AWS::EC2::VPCEndpoint", "property", "PolicyDocument"),
    "aws_vpc_endpoint_connection_notification": ("AWS::EC2::VPCEndpointConnectionNotification", "same", ""),
    "aws_vpc_endpoint_service_allowed_principal": ("AWS::EC2::VPCEndpointServicePermissions", "same", ""),
    "aws_vpc_peering_connection_options": ("-", "none", "no CloudFormation equivalent"),
    "aws_vpc_network_performance_metric_subscription": ("-", "none", "account setting"),
    "aws_route53_resolver_query_log_config": ("AWS::Route53Resolver::ResolverQueryLoggingConfig", "same", ""),
    "aws_route53_resolver_query_log_config_association": ("AWS::Route53Resolver::ResolverQueryLoggingConfigAssociation", "same", ""),
    "aws_route53_resolver_firewall_rule_group": ("AWS::Route53Resolver::FirewallRuleGroup", "same", ""),
    "aws_route53_resolver_firewall_rule_group_association": ("AWS::Route53Resolver::FirewallRuleGroupAssociation", "same", ""),
    "aws_route53_resolver_firewall_domain_list": ("AWS::Route53Resolver::FirewallDomainList", "same", ""),
    "aws_route53_resolver_firewall_rule": ("AWS::Route53Resolver::FirewallRuleGroup", "property", "FirewallRules"),
    "aws_route53_resolver_dnssec_config": ("AWS::Route53Resolver::ResolverDNSSECConfig", "same", ""),
    "aws_route53_resolver_config": ("AWS::Route53Resolver::ResolverConfig", "same", ""),
    "aws_route53recoverycontrolconfig_cluster": ("AWS::Route53RecoveryControl::Cluster", "same", ""),
    "aws_ssm_activation": ("-", "none", "no CloudFormation equivalent"),
    "aws_ssm_service_setting": ("-", "none", "account setting"),
    "aws_ssm_default_patch_baseline": ("-", "none", "account setting"),
    "aws_ssm_patch_group": ("AWS::SSM::PatchBaseline", "property", "PatchGroups"),
    "aws_ec2_availability_zone_group": ("-", "none", "account setting"),
    "aws_proxy_protocol_policy": ("AWS::ElasticLoadBalancing::LoadBalancer", "property", "Policies"),
    "aws_lb_cookie_stickiness_policy": ("AWS::ElasticLoadBalancing::LoadBalancer", "property", "LBCookieStickinessPolicy"),
    "aws_load_balancer_policy": ("AWS::ElasticLoadBalancing::LoadBalancer", "property", "Policies"),
    "aws_load_balancer_listener_policy": ("AWS::ElasticLoadBalancing::LoadBalancer", "property", "Listeners"),
    "aws_elb_attachment": ("AWS::ElasticLoadBalancing::LoadBalancer", "property", "Instances"),
    "aws_lb_trust_store": ("AWS::ElasticLoadBalancingV2::TrustStore", "same", ""),
    "aws_cloudwatch_log_account_policy": ("AWS::Logs::AccountPolicy", "same", ""),
    "aws_cloudwatch_log_delivery": ("AWS::Logs::Delivery", "same", ""),
    "aws_cloudwatch_log_delivery_source": ("AWS::Logs::DeliverySource", "same", ""),
    "aws_cloudwatch_log_delivery_destination": ("AWS::Logs::DeliveryDestination", "same", ""),
    "aws_cloudwatch_log_anomaly_detector": ("AWS::Logs::LogAnomalyDetector", "same", ""),
    "aws_cloudwatch_event_endpoint": ("AWS::Events::Endpoint", "same", ""),
    "aws_kms_ciphertext": ("-", "none", "an encryption, not a resource"),
    "aws_kms_custom_key_store": ("AWS::KMS::CustomKeyStore", "same", ""),
    "aws_sns_platform_application": ("-", "none", "no CloudFormation equivalent"),
    "aws_sns_sms_preferences": ("-", "none", "account setting"),
    "aws_sns_topic_data_protection_policy": ("AWS::SNS::Topic", "property", "DataProtectionPolicy"),
    "aws_lambda_runtime_management_config": ("AWS::Lambda::Function", "property", "RuntimeManagementConfig"),
    "aws_lambda_function_recursion_config": ("AWS::Lambda::Function", "property", "RecursiveLoop"),
    "aws_api_gateway_client_certificate": ("AWS::ApiGateway::ClientCertificate", "same", ""),
    "aws_api_gateway_documentation_part": ("AWS::ApiGateway::DocumentationPart", "same", ""),
    "aws_api_gateway_documentation_version": ("AWS::ApiGateway::DocumentationVersion", "same", ""),
    "aws_apigatewayv2_route_response": ("AWS::ApiGatewayV2::RouteResponse", "same", ""),
    "aws_apigatewayv2_integration_response": ("AWS::ApiGatewayV2::IntegrationResponse", "same", ""),
    "aws_apigatewayv2_model": ("AWS::ApiGatewayV2::Model", "same", ""),
    "aws_iam_virtual_mfa_device": ("AWS::IAM::VirtualMFADevice", "same", ""),
    "aws_iam_signing_certificate": ("-", "none", "no CloudFormation equivalent"),
    "aws_iam_user_ssh_key": ("-", "none", "no CloudFormation equivalent"),
    "aws_iam_service_specific_credential": ("-", "none", "no CloudFormation equivalent"),
    "aws_iam_security_token_service_preferences": ("-", "none", "account setting"),
    "aws_iam_group_policies_exclusive": ("-", "none", "Terraform exclusivity marker"),
    "aws_iam_user_policies_exclusive": ("-", "none", "Terraform exclusivity marker"),
    "aws_iam_group_policy_attachments_exclusive": ("-", "none", "Terraform exclusivity marker"),
    "aws_iam_user_policy_attachments_exclusive": ("-", "none", "Terraform exclusivity marker"),
    "aws_iam_organizations_features": ("-", "none", "organization setting"),
    "aws_ecs_tag": ("-", "none", "tags a foreign object"),
    "aws_autoscaling_group_tag": ("-", "none", "tags a foreign object"),
    "aws_autoscaling_traffic_source_attachment": ("AWS::AutoScaling::AutoScalingGroup", "property", "TrafficSources"),
    "aws_dynamodb_resource_policy": ("AWS::DynamoDB::Table", "property", "ResourcePolicy"),
    "aws_dynamodb_tag": ("-", "none", "tags a foreign object"),
    "aws_dynamodb_table_export": ("-", "none", "an export, not a resource"),
    "aws_kinesis_resource_policy": ("AWS::Kinesis::ResourcePolicy", "same", ""),
    "aws_kinesis_video_stream": ("AWS::KinesisVideo::Stream", "same", ""),
    "aws_ecr_repository_creation_template": ("AWS::ECR::RepositoryCreationTemplate", "same", ""),
    "aws_cloudfront_vpc_origin": ("AWS::CloudFront::VpcOrigin", "same", ""),
    "aws_cloudfront_key_value_store": ("AWS::CloudFront::KeyValueStore", "same", ""),
    "aws_cloudfront_field_level_encryption_config": ("-", "none", "no CloudFormation equivalent"),
    "aws_cloudfront_field_level_encryption_profile": ("-", "none", "no CloudFormation equivalent"),
    "aws_cloudfront_continuous_deployment_policy": ("AWS::CloudFront::ContinuousDeploymentPolicy", "same", ""),
    "aws_s3control_access_point_policy": ("AWS::S3::AccessPoint", "property", "Policy"),
    "aws_s3control_multi_region_access_point": ("AWS::S3::MultiRegionAccessPoint", "same", ""),
    "aws_s3control_storage_lens_configuration": ("AWS::S3::StorageLens", "same", ""),
    "aws_s3control_object_lambda_access_point": ("AWS::S3ObjectLambda::AccessPoint", "same", ""),
    "aws_s3control_bucket_policy": ("AWS::S3Outposts::BucketPolicy", "same", ""),
    "aws_s3control_bucket_lifecycle_configuration": ("AWS::S3Outposts::Bucket", "property", "LifecycleConfiguration"),
    "aws_s3control_access_grants_instance": ("AWS::S3::AccessGrantsInstance", "same", ""),
    "aws_s3_bucket_metadata_configuration": ("AWS::S3::Bucket", "property", "MetadataConfiguration"),
    "aws_s3tables_table_bucket": ("AWS::S3Tables::TableBucket", "same", ""),
    "aws_s3tables_table": ("AWS::S3Tables::Table", "same", ""),
    "aws_s3tables_namespace": ("AWS::S3Tables::Namespace", "same", ""),
    "aws_s3tables_table_bucket_policy": ("AWS::S3Tables::TableBucketPolicy", "same", ""),
    "aws_s3tables_table_policy": ("AWS::S3Tables::TablePolicy", "same", ""),
}

# Real-AWS cost class of a full matrix run (create, update, replace, drift,
# rebuild, destroy) in the test account:
# - "costly": billed by the hour while it exists (or a minimum charge), most
#   also slow; or it needs such a parent (a listener needs a load balancer);
# - "slow": cents, but one operation waits minutes (each stage multiplies it);
# - "cheap": free or cents, operations in seconds (IAM, S3, SQS, SNS, Logs,
#   Lambda, DynamoDB on demand, API Gateway, Events, SSM, KMS ≈ $1/month
#   prorated, Secrets ≈ $0.40/month prorated, an EIP $0.005/h).
COSTLY = re.compile(
    r"^AWS::(RDS::(DBInstance|DBCluster|GlobalCluster|DBProxy\w*|DBShardGroup|CustomDBEngineVersion)"
    r"|DocDB::DB(Cluster|Instance)|DocDBElastic::Cluster|Neptune::DB(Cluster|Instance)|NeptuneGraph::Graph"
    r"|ElastiCache::(CacheCluster|ReplicationGroup|ServerlessCache|GlobalReplicationGroup)|MemoryDB::Cluster"
    r"|Redshift::(Cluster|EndpointAccess)|RedshiftServerless::Workgroup|(OpenSearchService|Elasticsearch)::Domain"
    r"|OpenSearchServerless::Collection|MSK::\w*Cluster|EKS::\w+|EMR::(Cluster|InstanceGroupConfig|InstanceFleetConfig|Step)"
    r"|FSx::\w+|DirectoryService::\w+|DMS::Replication(Instance|Task|Config)|MWAA::Environment"
    r"|SageMaker::(Endpoint|NotebookInstance|Domain|UserProfile|Space|App|InferenceComponent)|AmazonMQ::Broker"
    r"|Transfer::(Server|User|Agreement)|DirectConnect::\w+|KinesisAnalyticsV2::Application|Grafana::Workspace"
    r"|Lightsail::(Instance|Database|LoadBalancer|Distribution|Container)|NetworkFirewall::Firewall"
    r"|GlobalAccelerator::\w+|Shield::\w+|WorkSpaces::\w+|AppStream::\w+"
    r"|ElasticLoadBalancingV2::(LoadBalancer|Listener|ListenerRule|ListenerCertificate)|ElasticLoadBalancing::LoadBalancer"
    r"|Route53Resolver::ResolverEndpoint|EC2::(NatGateway|TransitGateway\w*|VPNConnection\w*|ClientVpn\w+|Host"
    r"|CapacityReservation\w*|VerifiedAccess\w+|LocalGateway\w*))$"
)
SLOW = re.compile(
    r"^AWS::(CloudFront::(Distribution|StreamingDistribution)|CertificateManager::Certificate"
    r"|Route53::(HostedZone|RecordSet|RecordSetGroup|KeySigningKey|DNSSEC)|ECS::(Service|CapacityProvider)"
    r"|AutoScaling::(AutoScalingGroup|WarmPool|LifecycleHook|ScalingPolicy|ScheduledAction)"
    r"|EC2::(Instance|SpotFleet|EC2Fleet|VPNGateway|VPCPeeringConnection|InstanceConnectEndpoint|VPCEndpointService)"
    r"|EFS::(FileSystem|MountTarget|AccessPoint)|ApiGateway(V2)?::(DomainName|ApiMapping|BasePathMapping)"
    r"|DynamoDB::GlobalTable|Batch::\w+|AppRunner::Service|Amplify::\w+|Cognito::UserPoolDomain"
    r"|CloudFormation::(Stack|StackSet)|ImageBuilder::Image\w*|ServiceDiscovery::(Private|Public)DnsNamespace"
    r"|Synthetics::Canary|SES::EmailIdentity)$"
)
# What keeps a type from the real-AWS test account as it is (test-infra
# bootstrap.cfn.yaml, the ceiling) or from parallel tests (one per account).
CONSTRAINTS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^AWS::IAM::(User|AccessKey|UserPolicy|UserToGroupAddition|ServiceSpecificCredential)$"),
     "ceiling NoUsersNorKeys"),
    (re.compile(r"^AWS::(Organizations|SSO|IdentityStore|CE|CUR|BCMDataExports|Billing\w*)::"), "ceiling NotTheAccount"),
    (re.compile(r"^AWS::(S3::(BucketPolicy|AccessPointPolicy)|RAM::\w+|Lambda::LayerVersionPermission)$"),
     "ceiling NoSharing"),
    (re.compile(r"^AWS::(GuardDuty::Detector|SecurityHub::Hub|Config::(ConfigurationRecorder|DeliveryChannel)"
                r"|ApiGateway::Account|Macie::Session|Detective::Graph|Logs::AccountPolicy"
                r"|ECR::(RegistryPolicy|ReplicationConfiguration|RegistryScanningConfiguration)"
                r"|LakeFormation::DataLakeSettings|Inspector\w*::\w+|EC2::(EBSEncryptionByDefault|SnapshotBlockPublicAccess))$"),
     "account singleton"),
    (re.compile(r"^AWS::AutoScaling::LaunchConfiguration$"), "deprecated: accounts created since 2024 cannot create one"),
    (re.compile(r"^AWS::EC2::(VPC|InternetGateway|EgressOnlyInternetGateway|EIP|NatGateway)$"),
     "quota (5 per region by default)"),
]

# CloudFormation service namespace → botocore service (when the lower-cased
# namespace is not it); Floci is matched on the botocore endpoint prefix.
BOTO_SERVICE = {
    "CertificateManager": "acm", "ElasticLoadBalancingV2": "elbv2", "ElasticLoadBalancing": "elb",
    "ApplicationAutoScaling": "application-autoscaling", "Logs": "logs", "Events": "events",
    "CloudWatch": "cloudwatch", "StepFunctions": "stepfunctions", "Cognito": "cognito-idp",
    "OpenSearchService": "opensearch", "Elasticsearch": "es", "KinesisFirehose": "firehose",
    "AmazonMQ": "mq", "MSK": "kafka", "SES": "sesv2", "WAFv2": "wafv2", "SSO": "sso-admin",
    "APS": "amp", "InspectorV2": "inspector2", "Macie": "macie2", "DirectConnect": "directconnect",
    "DirectoryService": "ds", "RedshiftServerless": "redshift-serverless", "EMRServerless": "emr-serverless",
    "Route53Resolver": "route53resolver", "S3Express": "s3", "S3Outposts": "s3outposts",
    "S3ObjectLambda": "s3control", "S3Tables": "s3tables", "KinesisAnalyticsV2": "kinesisanalyticsv2",
    "Bedrock": "bedrock-agent", "VpcLattice": "vpc-lattice", "Oam": "oam", "CE": "ce", "CUR": "cur",
    "ResourceGroups": "resource-groups", "AccessAnalyzer": "accessanalyzer", "XRay": "xray",
    "CloudFormation": "cloudformation", "LakeFormation": "lakeformation", "CodeStarConnections": "codestar-connections",
    "KinesisVideo": "kinesisvideo", "Route53RecoveryControl": "route53-recovery-control-config",
    "SecretsManager": "secretsmanager", "ServiceDiscovery": "servicediscovery",
}


def snake(s: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", s).lower()


def cfn_types() -> dict[str, dict]:
    """CloudFormation types of the pinned archive with their handlers."""
    from buldoz_aws.registry.inputs import ensure_archive  # fetched by digest, not tracked

    out = {}
    with zipfile.ZipFile(ensure_archive(ARCHIVE)) as z:
        for name in z.namelist():
            if name.endswith(".json"):
                s = json.loads(z.read(name))
                out[s["typeName"]] = {"handlers": sorted(s.get("handlers", {}))}
    return out


def heuristic(tf_type: str, cfn: dict[str, dict]) -> str | None:
    """aws_<service>_<rest> → AWS::<Service>::<Rest>, checked against the archive."""
    body = tf_type.removeprefix("aws_")
    by_service: dict[str, dict[str, str]] = {}
    for t in cfn:
        _, svc, res = t.split("::")
        by_service.setdefault(svc, {})[res.lower()] = t
    prefixes = sorted(SERVICES, key=len, reverse=True)
    for p in prefixes:
        if p and not body.startswith(p + "_"):
            continue
        rest = body[len(p) + 1:] if p else body
        svc, res_prefix = SERVICES[p]
        names = by_service.get(svc, {})
        flat = rest.replace("_", "")
        for cand in (flat, res_prefix.lower() + flat, svc.lower() + flat):
            if cand in names:
                return names[cand]
        if p:  # a service prefix matched: don't fall back to EC2
            return None
    # aws_<svc>_<rest> with a service named like the CloudFormation namespace
    for svc, names in by_service.items():
        s = svc.lower()
        if body.startswith(s + "_") and body[len(s) + 1:].replace("_", "") in names:
            return names[body[len(s) + 1:].replace("_", "")]
    return None


def floci_services() -> set[str]:
    try:
        with urllib.request.urlopen(FLOCI, timeout=3) as r:
            health = json.load(r)
        save(FLOCI_FILE, {"retrieved": dt.date.today().isoformat(), "services": sorted(health["services"])})
    except OSError:
        print("Floci not reachable: using the cached service list", file=sys.stderr)
    return set(load(FLOCI_FILE, {}).get("services", []))


def floci_emulates(cfn_type: str, services: set[str]) -> bool:
    import botocore.session

    svc = cfn_type.split("::")[1]
    boto = BOTO_SERVICE.get(svc, svc.lower())
    session = botocore.session.get_session()
    try:
        meta = session.get_service_model(boto).metadata
    except Exception:
        return False
    names = {boto, meta.get("endpointPrefix", ""), meta.get("signingName", "")}
    if boto == "elbv2":
        names.add("elasticloadbalancing")
    return bool(names & services)


def cost_class(cfn_type: str) -> str:
    if COSTLY.match(cfn_type):
        return "costly"
    return "slow" if SLOW.match(cfn_type) else "cheap"


def constraint(cfn_type: str) -> str:
    return "; ".join(text for pat, text in CONSTRAINTS if pat.match(cfn_type))


def native_types() -> set[str]:
    return {f"AWS::{p.parent.name}::{p.stem}" for p in (MAPPINGS / "AWS").glob("*/*.yaml")}


def cmd_csv(_args) -> None:
    usage = load(USAGE_FILE, {})
    mods = load(PREFILTER_FILE, {}).get("counts", {})
    cfn = cfn_types()
    report = load(REPORT, {})
    skipped = report.get("skipped", {})
    bundle_index = ROOT / "packages" / "buldoz-aws" / "src" / "buldoz_aws" / "bundle" / "index.json"
    in_bundle_set = (
        {k.removeprefix("aws:") for k in json.loads(bundle_index.read_text())}
        if bundle_index.exists()
        else {t for t in cfn if f"aws:{t}" not in skipped}  # bundle = archive − skipped (report)
    )
    native = native_types()
    floci = floci_services()

    rows = []
    for tf_type, res in usage.items():
        if tf_type in HAND:
            cfn_type, relation, note = HAND[tf_type]
            how = "hand"
        else:
            cfn_type = heuristic(tf_type, cfn) or "-"
            relation, note, how = ("same", "", "heuristic") if cfn_type != "-" else ("none", "unmapped", "-")
        rows.append({
            "tf_type": tf_type, "usage": res["count"], "module_usage": mods.get(tf_type, 0),
            "cfn_type": cfn_type, "relation": relation, "mapped_by": how, "note": note,
        })
    total: Counter[str] = Counter()
    for r in rows:
        if r["relation"] == "same":
            total[r["cfn_type"]] += r["usage"]
    rows.sort(key=lambda r: (-r["usage"], r["tf_type"]))
    for i, r in enumerate(rows, 1):
        t = r["cfn_type"]
        known = t in cfn
        r["rank"] = i
        r["cfn_usage"] = total.get(t, "") if r["relation"] == "same" else ""
        r["in_bundle"] = "Y" if t in in_bundle_set else "N"
        r["cc_provisionable"] = (
            "Y" if known and {"create", "read", "delete"} <= set(cfn[t]["handlers"]) else ("N" if known else "")
        )
        r["cc_update"] = ("Y" if "update" in cfn[t]["handlers"] else "N") if known else ""
        r["floci"] = ("Y" if floci_emulates(t, floci) else "N") if known else ""
        r["native"] = "Y" if t in native else "N"
        r["cost"] = cost_class(t) if known else ""
        r["constraint"] = constraint(t)
        if r["relation"] == "same" and not known:
            r["note"] = (r["note"] + "; " if r["note"] else "") + "not in the eu-west-1 archive (other regions only)"
        elif r["relation"] == "same" and f"aws:{t}" in skipped:
            r["note"] = (r["note"] + "; " if r["note"] else "") + "not served today: " + ", ".join(skipped[f"aws:{t}"])
    cols = ["rank", "tf_type", "usage", "module_usage", "cfn_type", "relation", "mapped_by", "cfn_usage",
            "in_bundle", "cc_provisionable", "cc_update", "floci", "native", "cost", "constraint", "note"]
    with CSV_FILE.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        w.writerows({c: r[c] for c in cols} for r in rows)
    unmapped = [r["tf_type"] for r in rows[:150] if r["mapped_by"] == "-"]
    print(f"{len(rows)} rows → {CSV_FILE.relative_to(ROOT)}; unmapped in the top 150: {unmapped}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("types")
    p = sub.add_parser("prefilter")
    p.add_argument("--work", default="/tmp/buldoz-rank-aws/modules", help="clone directory")
    p = sub.add_parser("search")
    p.add_argument("--limit", type=int, default=800)
    p.add_argument("--all", action="store_true", help="also types no module uses")
    sub.add_parser("csv")
    args = ap.parse_args()
    {"types": cmd_types, "prefilter": cmd_prefilter, "search": cmd_search, "csv": cmd_csv}[args.cmd](args)


if __name__ == "__main__":
    main()
