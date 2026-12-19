"""One S3 bucket with force_destroy: an SDKv2 attribute that only lives in the
provider's state (no AWS API holds it). `case`: base | empty."""
from buldoz import Config
from buldoz.providers import tfaws

config = Config()
run = config.require("run")
tfaws_config = Config("tfaws")
tfaws.Provider("default", region=tfaws_config.require("region"), account=tfaws_config.require("account"))

if (config.get("case") or "base") != "empty":
    tfaws.aws_s3_bucket("data", bucket=f"fd-{run}", force_destroy=True)
