"""Type drivers of the native AWS provider, by registry type name."""

from __future__ import annotations

from .base import Driver
from .budgets import Budget
from .codebuild import Project
from .ec2 import SecurityGroup, SecurityGroupIngress, Subnet, Vpc
from .iam import ManagedPolicy, Role
from .logs import LogGroup
from .s3 import Bucket
from .scheduler import Schedule
from .secretsmanager import Secret
from .sqs import Queue

DRIVERS: dict[str, Driver] = {d.type_name: d for d in (
    Queue(), Vpc(), Subnet(), SecurityGroup(), SecurityGroupIngress(), Role(), Bucket(),
    # M4 infrastructure types (docs/plan/m4-infra-types.md)
    ManagedPolicy(), LogGroup(), Project(), Schedule(), Secret(), Budget(),
)}
