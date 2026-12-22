"""Cloud Control API: tier selection, LRO tokens and error classes.

Every type the bundle carries is served by one of two tiers
(docs/plan/m2-cloudcontrol-generic.md):

- **native**: the type's native code — a declarative mapping
  (``mappings/``, run by ``native/``) or a hand-written driver (``types/``);
- **cloudcontrol**: the generic handler (``generic.py``) over the Cloud
  Control API — ``CreateResource``, ``GetResource``, ``UpdateResource`` (JSON
  Patch), ``DeleteResource``, ``ListResources`` — for every other type.

Default (owner decision): native whenever the type has native code (a
mapping or a hand-written driver: ``types.DRIVERS``), Cloud Control only as
the fallback for the others. The backend config
overrides it per type (05 § AWS backend config, proposal)::

    {"partition": "aws", "account": "…", "region": "…",
     "api": {"AWS::SQS::Queue": "cloudcontrol"}}      # "*" = every type

An explicit choice the provider cannot serve is refused (``native`` for a type
without a driver, ``cloudcontrol`` for a composite type or a type Cloud Control
cannot provision, ``NATIVE_ONLY``); ``"*"`` skips those.

A mutation still running comes back to the engine as ``Pending`` with an LRO
token, which the engine journals and polls (``GetResourceRequestStatus``) —
after a crash, ``recover`` polls the same token. The token is self-contained
(the engine's ``Poll`` carries no backend instance to the operation): ``cc1:``
+ base64url(JSON) of the instance (partition, account, region), the
operation, the type, the request token, for a delete the identifier, and for
a create the ownership markers sent (``mk``, to refuse a create that landed on
a foreign object) or the tags still to write after it (``lt``, types without
tag-on-create), and how many times a retryable failure was resubmitted (``n``).
"""

from __future__ import annotations

import base64
import json
from typing import Any

from buldoz_provider.errors import CloudError

from .errors import cloud_error

TOKEN_PREFIX = "cc1:"
IN_PROGRESS = frozenset({"PENDING", "IN_PROGRESS", "CANCEL_IN_PROGRESS"})

# Native types whose CloudFormation schema Cloud Control cannot provision or read back
# (no create or no read handler): the native mapping is their only tier
# (docs/plan/aws-coverage.md § Types not served at all today). registry/build.py ``native_only``
# computes the same set from the pinned schemas (test_aws_registry.py checks they agree).
NATIVE_ONLY = frozenset({
    "aws:AWS::DocDB::DBCluster",
    "aws:AWS::EC2::NetworkAclEntry",
    "aws:AWS::IAM::AccessKey",
    "aws:AWS::IAM::UserToGroupAddition",
    "aws:AWS::SES::ReceiptRule",
    "aws:AWS::SNS::TopicPolicy",
    "aws:AWS::SQS::QueuePolicy",
})

# ProgressEvent.ErrorCode (HandlerErrorCode) → 05 class.
ERROR_CLASSES: dict[str, str] = {
    "AlreadyExists": "AlreadyExists",
    "NotFound": "NotFound",
    "Throttling": "Throttled",
    "ServiceLimitExceeded": "QuotaExceeded",
    "InvalidRequest": "Invalid",
    "InvalidCredentials": "Forbidden",
    "AccessDenied": "Forbidden",
    "NotUpdatable": "Invalid",
    "ResourceConflict": "OperationInProgress",
    "NotStabilized": "Transient",
    "NetworkFailure": "Transient",
    "ServiceInternalError": "Transient",
    "InternalFailure": "Transient",
    "ServiceTimeout": "Transient",
    "GeneralServiceException": "Fatal",
    "UnauthorizedTaggingOperation": "Forbidden",
    "NonCompliant": "Invalid",
    "Unknown": "Fatal",
}


def mode(instance: dict[str, Any], type_name: str, *, native: bool, composite: bool = False) -> str:
    """``native`` or ``cloudcontrol`` for this backend instance and type.
    ``native``: the provider has a driver for the type; ``composite``: the
    entry has composite steps (served natively only); a ``NATIVE_ONLY`` type
    is served natively only too."""
    api = instance.get("api") or {}
    local = type_name.split(":", 1)[1]
    explicit = api.get(local)
    chosen = explicit or api.get("*") or ("native" if native else "cloudcontrol")
    if chosen not in ("native", "cloudcontrol"):
        raise cloud_error("Invalid", "BadApiMode", f"api.{local if explicit else '*'}: native or cloudcontrol, "
                                                   f"got {chosen!r}")
    if chosen == "native" and not native:
        if explicit:
            raise cloud_error("Invalid", "NoNativeDriver",
                              f"{local} has no native implementation in this provider: use cloudcontrol")
        return "cloudcontrol"
    if chosen == "cloudcontrol" and (composite or (native and type_name in NATIVE_ONLY)):
        if explicit:
            why = "is composite (steps)" if composite else "has no Cloud Control handler to provision it"
            raise cloud_error("Invalid", "CloudControlUnsupported", f"{local} {why}: it is served natively only")
        return "native"
    return chosen


def encode_token(instance: dict[str, Any], op: str, type_name: str, request_token: str,
                 identifier: dict[str, Any] | None = None, *, markers: dict[str, str] | None = None,
                 late_tags: dict[str, str] | None = None, attempt: int = 0) -> str:
    body: dict[str, Any] = {"p": instance.get("partition", "aws"), "a": instance["account"],
                            "r": instance.get("region", ""), "op": op, "t": type_name, "rt": request_token}
    if identifier is not None:
        body["id"] = identifier
    if markers:
        body["mk"] = markers
    if late_tags:
        body["lt"] = late_tags
    if attempt:
        body["n"] = attempt  # resubmissions after a retryable failure (AwsCloud._cc_resubmit)
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return TOKEN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_token(token: str) -> dict[str, Any]:
    if not token.startswith(TOKEN_PREFIX):
        raise cloud_error("Invalid", "BadLroToken", "not a Cloud Control LRO token of this provider")
    data = token[len(TOKEN_PREFIX):]
    try:
        body = json.loads(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
        instance = {"partition": body["p"], "account": body["a"], "region": body["r"]}
        return {"instance": instance, "op": body["op"], "type": body["t"], "request_token": body["rt"],
                "identifier": body.get("id"), "markers": body.get("mk") or {}, "late_tags": body.get("lt") or {},
                "attempt": int(body.get("n") or 0)}
    except (ValueError, KeyError, TypeError) as exc:
        raise cloud_error("Invalid", "BadLroToken", f"malformed Cloud Control LRO token: {exc}") from None


# Classes of a FAILED request worth sending again: the request token stays FAILED,
# so a poll never sees it succeed (AwsCloud resubmits it under a new client token).
RESUBMIT = frozenset({"Throttled", "Transient", "OperationInProgress"})
MAX_RESUBMITS = 4


def failure(event: dict[str, Any]) -> CloudError:
    """A FAILED ProgressEvent as a 05 error. Without an ErrorCode (Floci) the
    class is ``Fatal``: never guessed retryable."""
    code = event.get("ErrorCode") or "Unknown"
    cls = ERROR_CLASSES.get(code, "Fatal")
    message = event.get("StatusMessage") or f"Cloud Control {event.get('Operation', '')} failed"
    return cloud_error(cls, code, f"{message} (request {event.get('RequestToken', '?')})")


def identifier_of(primary: list[str], cc_identifier: str) -> dict[str, Any]:
    """Cloud Control's identifier string → the registry's primary identifier
    (compound primaries are joined by ``|``)."""
    keys = list(primary)
    values = cc_identifier.split("|") if len(keys) > 1 else [cc_identifier]
    if len(values) != len(keys):
        raise cloud_error("Fatal", "BadIdentifier", f"identifier {cc_identifier!r} does not match {keys}")
    return dict(zip(keys, values, strict=True))


def cc_identifier(primary: list[str], identifier: dict[str, Any]) -> str:
    return "|".join(str(identifier[k]) for k in primary)
