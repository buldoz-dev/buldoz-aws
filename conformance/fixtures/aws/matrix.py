"""The per-type matrix's program (conformance/aws/test_matrix.py): declares the
resources the test wrote into ``matrix.json`` next to this file for the `case`
config key (base | update | replace | empty). Properties are registry-shaped;
``{"$ref": [address, Prop]}`` is a reference to another resource's property;
``depends_on`` lists the addresses a resource comes after."""
import json
from pathlib import Path

from buldoz import Config, ResourceOptions
from buldoz.providers import aws

config = Config()
case = config.get("case") or "base"
aws_config = Config("aws")
aws.Provider("default", region=aws_config.require("region"), account=aws_config.require("account"))

spec = json.loads((Path(__file__).parent / "matrix.json").read_text("utf-8"))
made = {}


def value(v):
    if isinstance(v, dict):
        if set(v) == {"$ref"}:
            address, prop = v["$ref"]
            return getattr(made[address], prop)
        return {k: value(x) for k, x in v.items()}
    if isinstance(v, list):
        return [value(x) for x in v]
    return v


for resource in spec["cases"][case]:
    service = getattr(aws, resource["service"]) if resource["service"] else aws
    cls = getattr(service, resource["class"])
    after = [made[a] for a in resource.get("depends_on", [])]
    opts = ResourceOptions(depends_on=after) if after else None
    made[resource["address"]] = cls(resource["address"], opts=opts, **value(resource["properties"]))
