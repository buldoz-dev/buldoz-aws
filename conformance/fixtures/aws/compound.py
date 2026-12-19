"""Engine 12 § A9: an S3 bucket configured through the front-end's compound
property methods (set_versioning, add_lifecycle_rule, add_cors_rule) rather
than constructor arguments. `case` = base | update (a rule added from a helper,
the CORS rule's max age changed) | removed (lifecycle and CORS rules taken out of
the program: their steps' resets) | empty. Names carry the `run` config key."""
from buldoz import Config
from buldoz.providers import aws

config = Config()
case = config.get("case") or "base"
run = config.require("run")
aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))


def expire(bucket, rule_id: str, prefix: str, days: int):
    """Anywhere in the program: a helper given the bucket adds its own rule."""
    return bucket.add_lifecycle_rule(id=rule_id, status="Enabled", prefix=prefix, expiration_in_days=days)


if case == "removed":
    aws.s3.Bucket("site", bucket_name=f"site-{run}").set_versioning(status="Enabled")
elif case != "empty":
    site = aws.s3.Bucket("site", bucket_name=f"site-{run}")
    site.set_versioning(status="Enabled")
    expire(site, "logs", "logs/", 30)
    site.add_lifecycle_rule(id="uploads", status="Enabled",
                            abort_incomplete_multipart_upload={"days_after_initiation": 2},
                            noncurrent_version_expiration={"noncurrent_days": 7})
    if case == "update":
        expire(site, "tmp", "tmp/", 1)
    site.add_cors_rule(allowed_methods=["GET", "HEAD"], allowed_origins=["https://example.com"],
                       max_age=600 if case == "update" else 300)
