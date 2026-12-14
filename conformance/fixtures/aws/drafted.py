"""Types drafted as native mappings from the CloudFormation handlers
(docs/plan/m2-native-mapping.md): an SNS topic and a KMS key.
`case` = base | update | empty; names carry the `run` config key."""
from buldoz import Config
from buldoz.providers import aws

config = Config()
case = config.get("case") or "base"
run = config.require("run")
aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))

if case != "empty":
    update = case == "update"
    key = aws.kms.Key("key", description=f"drafted {run}" + (" v2" if update else ""), enabled=True,
                      enable_key_rotation=update, tags={"team": "drafted"})
    extra = {"kms_master_key_id": key.key_id, "tracing_config": "Active"} if update else {}
    aws.sns.Topic("events", topic_name=f"events-{run}", display_name="Events v2" if update else "Events", **extra)
