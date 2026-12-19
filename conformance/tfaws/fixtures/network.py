"""The M2 program of conformance/fixtures/aws/network.py with hashicorp/aws's
types (tfaws): VPC, subnet, security group, ingress rule, SQS queue, IAM
role, S3 bucket. `case`: base | update | empty. `queue`: "no" leaves the
queue out (its provider waits: 25 s create and update, 42 s delete). Names
carry the `run` config key so runs against one shared Floci never collide."""
import json

from buldoz import Config
from buldoz.providers import tfaws

config = Config()
case = config.get("case") or "base"
run = config.require("run")
with_queue = (config.get("queue") or "yes") == "yes"
tfaws_config = Config("tfaws")
tfaws.Provider("default", region=tfaws_config.require("region"), account=tfaws_config.require("account"))

if case != "empty":
    vpc = tfaws.aws_vpc("vpc", cidr_block="10.42.0.0/16", enable_dns_hostnames=(case == "update"),
                        tags={"team": "net"})
    tfaws.aws_subnet("subnet", vpc_id=vpc.id, cidr_block="10.42.1.0/24")
    sg = tfaws.aws_security_group("web", name=f"web-{run}", description="web tier", vpc_id=vpc.id)
    tfaws.aws_vpc_security_group_ingress_rule("https", security_group_id=sg.id, ip_protocol="tcp", from_port=443,
                                              to_port=443, cidr_ipv4="10.0.0.0/8")
    if case == "update":
        tfaws.aws_vpc_security_group_ingress_rule("ssh", security_group_id=sg.id, ip_protocol="tcp", from_port=22,
                                                  to_port=22, cidr_ipv4="10.1.0.0/16")
    if with_queue:
        tfaws.aws_sqs_queue("jobs", name=f"jobs-{run}", visibility_timeout_seconds=60 if case == "update" else 30)
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                      "Principal": {"Service": "lambda.amazonaws.com"}}]}
    tfaws.aws_iam_role("worker", name=f"worker-{run}", path="/", assume_role_policy=json.dumps(trust),
                       description="worker v2" if case == "update" else "worker")
    tfaws.aws_s3_bucket("data", bucket=f"data-{run}", tags={"tier": "gold" if case == "update" else "silver"})
