"""The native AWS provider: a go-plugin process serving ``buldoz.v1.Extension``
and the plain tfplugin6 surface (05 § Wire protocol), on botocore.

    AWS_ENDPOINT_URL=http://127.0.0.1:4566 python -m buldoz_aws.provider    # Floci
    python -m buldoz_aws.provider                                             # AWS, ambient credentials

Both surfaces are the provider SDK's registry-driven implementations
(buldoz-python's ``buldoz_provider.extension`` and ``buldoz_provider.plain``):
the AWS provider supplies ``AwsCloud`` (their cloud operation API over
botocore, cloud.py), its own Describe, AWS pids and Terraform type names. All
type knowledge comes from the registry bundle (buldoz_aws/bundle); a type is
served by its native driver (types/) or, without one, by the generic Cloud
Control tier (generic.py). See docs/plan/m2-aws.md, m2-cloudcontrol-generic.md.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import grpc

from buldoz_provider import cty
from buldoz_provider.errors import CloudError
from buldoz_provider.extension import CloudSession, error_pb, from_jv, instance_of, jv
from buldoz_provider.extension import Extension as RegistryExtension
from buldoz_provider.gen.buldoz.v1 import extension_pb2 as pb
from buldoz_provider.gen.buldoz.v1 import extension_pb2_grpc as pb_grpc
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2_grpc
from buldoz_provider.goplugin import serve
from buldoz_provider.permissions import CONDITION_KINDS_PB, Call, Query
from buldoz_provider.plain import Provider as PlainProvider
from buldoz_provider.plain import from_dv
from buldoz_provider.registry import Registry, TypeSpec
from buldoz_provider.tags import tag_map

from . import types as drivers
from .cloud import MAX_INFLIGHT, AwsCloud, identifier_from_pid, pid_for
from .native.driver import call_deadline
from .registry import stale as registry_stale
from .types.base import Ctx

BUNDLE = Path(__file__).resolve().parent / "bundle"
REGISTRY_ENV = "BULDOZ_AWS_REGISTRY"

# Starting rates per op family (requests/s); the engine's AIMD limiter adapts
# on Throttled (05 § concurrency). Conservative against default account quotas.
# Cloud Control types share one family: its API quotas are per account and region.
# Rebuild's owner sweep counts one by-owner listing as one request of the type's
# observe family, though a Cloud Control listing pages ListResources and reads up
# to READ_CONCURRENCY objects at once (generic.py): 20/s is a start the AIMD
# limiter halves on Throttled; with the tag index (tagindex.py) a sweep makes
# tens of listings, not ~1,000.
RATES = {"ec2:mutate": 20.0, "ec2:read": 50.0, "iam:mutate": 10.0, "iam:read": 20.0,
         "sqs:mutate": 50.0, "sqs:read": 100.0, "s3:mutate": 20.0, "s3:read": 50.0,
         "cloudcontrol:mutate": 5.0, "cloudcontrol:read": 20.0}


def request_deadline(request: Any) -> float | None:
    """The request's ``deadline`` (a wall-clock Timestamp) as ``time.monotonic()``
    seconds, None when the engine sent none."""
    if not request.HasField("deadline"):
        return None
    left = (request.deadline.ToDatetime(tzinfo=dt.UTC) - dt.datetime.now(dt.UTC)).total_seconds()
    return time.monotonic() + left


def tf_name(type_name: str) -> str:
    """``aws:AWS::SQS::Queue`` → ``aws_sqs_queue``; ``aws:AWS::EC2::SecurityGroupIngress``
    → ``aws_ec2_security_group_ingress`` (provider local name ``aws``). The service is
    lowercased whole, as Terraform names it: ``aws_codebuild_project``,
    ``aws_secretsmanager_secret``."""
    service, *parts = type_name.split(":", 1)[1].split("::")[1:]
    snake = [service.lower()]
    for part in parts:
        word = ""
        for i, c in enumerate(part):
            prev_lower = i > 0 and (part[i - 1].islower() or part[i - 1].isdigit())
            next_lower = i + 1 < len(part) and part[i + 1].islower()
            if c.isupper() and i > 0 and (prev_lower or (next_lower and part[i - 1].isupper())):
                word += "_"
            word += c.lower()
        snake.append(word)
    return "aws_" + "_".join(snake)


def _inline_tags(spec: TypeSpec) -> TypeSpec:
    """``spec`` with ``tag_api: inline``: a Cloud Control type's tags are a
    property like the others, patched in the same ``UpdateResource``."""
    if spec.tag_api == "inline":
        return spec
    return dataclasses.replace(spec, entry={**spec.entry, "ownership": {**spec.ownership, "tag_api": "inline"}})


class Extension(RegistryExtension):
    """The SDK's registry-driven Extension over ``AwsCloud``, with AWS's Describe, pids and children."""

    def __init__(self, registry: Registry, index: dict[str, str], cloud: AwsCloud):
        super().__init__(registry, index)
        self._aws = cloud

    def _client(self) -> AwsCloud:
        """``AwsCloud``; the SDK adds the credentials of each request's
        (backend, phase) to every call (10: one identity per phase, step 12)."""
        return self._aws

    def _instance(self, backend) -> dict[str, Any]:
        """The SDK's instance (identity keys) plus the backend's ``api``
        choice (tier selection, cloudcontrol.mode), for every operation."""
        instance = instance_of(backend)
        api = (from_jv(backend.config) or {}).get("api") if backend.config.json else None
        if api:
            instance["api"] = api
        return instance

    def Describe(self, request, context):  # noqa: N802
        families = {}
        for name in self._index:
            service = drivers.DRIVERS[name].service if name in drivers.DRIVERS else "cloudcontrol"
            families[name] = pb.OpFamilies(by_op={"create": f"{service}:mutate", "update": f"{service}:mutate",
                                                  "delete": f"{service}:mutate", "observe": f"{service}:read"})
        return pb.DescribeResponse(
            kind="aws",
            contract=1,
            config_schema=jv({
                "type": "object", "required": ["account", "region"], "additionalProperties": False,
                "properties": {"partition": {"type": "string", "enum": ["aws", "aws-cn", "aws-us-gov"]},
                               "account": {"type": "string", "pattern": "^[0-9]{12}$"},
                               "region": {"type": "string"},
                               # proposal: which tier serves a type (CloudFormation name, or "*" for
                               # every type); default native when the provider has a driver, else
                               # cloudcontrol (cloudcontrol.mode)
                               "api": {"type": "object",
                                       "additionalProperties": {"enum": ["native", "cloudcontrol"]}}},
            }),
            identity_config=["partition", "account", "region"],
            types={name: pb.TypeInfo(registry_entry_hash=h) for name, h in sorted(self._index.items())},
            # owned_types: the Tagging API index (tagindex.py), off on an emulator by default;
            # observe_progress: every AWS call and page is a step (cloud._Guarded, 05 § observe)
            capabilities=pb.Capabilities(events=False, lro=True, unowned_since=True, put_secret=True,
                                         sink_schemes=["ssm"], owned_types=self._aws.owned_types_mode is not None,
                                         observe_progress=True,
                                         permissions=self.permissions_capability()),
            ownership_codec=self._codec(None),
            pid_format="aws/<partition>/<account>/<region|->/<type>/<url-encoded primary values, keys sorted, joined by |>",
            concurrency=pb.Concurrency(max_inflight=MAX_INFLIGHT, rates_per_second=RATES, op_family=families),
        )

    def Apply(self, request, context):  # noqa: N802
        """The SDK's, under the engine's deadline (05 § apply): a mapping's wait
        stops at it instead of outliving the engine's call."""
        with call_deadline(request_deadline(request)):
            return super().Apply(request, context)

    def _apply(self, spec: TypeSpec, instance: dict[str, Any], request, cloud: CloudSession) -> pb.OperationResult:
        """The SDK's, except for tagged types of the Cloud Control tier:
        tags are patched inline, and a create without tag-on-create hands its
        tags to the create (``late_tags``: written once it succeeded, even when
        it ends long after this call, through ``Poll``)."""
        if not spec.tag_property or self._aws.tier(instance, spec) != "cloudcontrol":
            return super()._apply(spec, instance, request, cloud)
        if request.op == pb.ApplyRequest.CREATE and not spec.tag_on_create:
            desired = from_jv(request.desired) or {}
            wanted = {**tag_map(desired.get(spec.tag_property)), **dict(request.ownership_tags)}
            return self._result(spec, cloud.cloud("create", instance=instance, type=spec.name,
                                                  properties=self._writable(spec, desired),
                                                  client_token=request.client_token or None,
                                                  late_tags=wanted or None))
        return super()._apply(_inline_tags(spec), instance, request, cloud)

    # -- permissions (engine 18, M7.4: permissions/, docs/plan/m7-aws-permissions.md) -----------

    def permissions_capability(self, instance: dict[str, Any] | None = None) -> pb.PermissionsCapability:
        from .permissions import render

        return pb.PermissionsCapability(requirements=True, render_formats=[render.FORMAT], check=True,
                                        condition_kinds=list(CONDITION_KINDS_PB.values()))

    def call_requirements(self, spec: TypeSpec | None, call: Call, query: Query,
                          instance: dict[str, Any]) -> list[dict[str, Any]] | None:
        """Pure: derived.json and the query's values (permissions/runtime.py)."""
        from .permissions.runtime import answers

        tier = self._aws.tier(instance, spec) if spec is not None else None
        return answers().requirements(spec, call, query, instance, tier)

    def render_permission_documents(self, requirements: list[dict[str, Any]],
                                    request: pb.RenderPermissionDocumentsRequest
                                    ) -> pb.RenderPermissionDocumentsResponse:
        from .permissions import render

        out = render.render(requirements, name_prefix=request.name_prefix, scope_tags=request.scope_tags,
                            guard_markers=request.guard_markers, compact=request.compact,
                            max_size=request.max_document_size)
        return pb.RenderPermissionDocumentsResponse(
            documents=[pb.PermissionDocument(name=d["name"], media_type=d["media_type"],
                                             content=d["content"].encode("utf-8"),
                                             requirement_indexes=d["requirement_indexes"])
                       for d in out["documents"]],
            not_rendered=[pb.RenderPermissionDocumentsResponse.NotRendered(**n) for n in out["not_rendered"]],
            warnings=[pb.RenderPermissionDocumentsResponse.Warning(**w) for w in out["warnings"]])

    def check_permissions(self, principal: str, requirements: list[dict[str, Any]], cloud: CloudSession,
                          request: pb.CheckPermissionsRequest) -> pb.CheckPermissionsResponse:
        """``iam:SimulatePrincipalPolicy`` under the request phase's credentials
        (permissions/check.py)."""
        from .permissions import check

        planned = check.batches(requirements)
        out = cloud.cloud("check_permissions", instance=self._instance(request.backend), principal=principal,
                          batches=planned)
        result = pb.CheckPermissionsResponse.Result
        decisions = {"allowed": result.ALLOWED, "denied": result.DENIED, "unknown": result.UNKNOWN}
        denied_by = {"not_granted": result.NOT_GRANTED, "explicit_deny": result.EXPLICIT_DENY,
                     "boundary": result.BOUNDARY, "organization": result.ORGANIZATION,
                     "resource_policy": result.RESOURCE_POLICY}
        return pb.CheckPermissionsResponse(evaluated_principal=out["principal"], results=[
            result(requirement_index=r["index"], decision=decisions[r["decision"]],
                   denied_by=denied_by.get(r.get("denied_by") or "", result.DENIED_BY_UNSPECIFIED),
                   reason=r.get("reason", ""), matched=r.get("matched", ""),
                   missing_context=r.get("missing_context") or [])
            for r in check.results(requirements, planned, out["answers"])])

    def pid_for(self, spec, instance: dict[str, Any], identifier: dict[str, Any]) -> str:
        return pid_for(spec, instance, identifier)

    def identifier_from_pid(self, spec, pid: str) -> dict[str, Any]:
        return identifier_from_pid(spec, pid)

    def Identify(self, request, context):  # noqa: N802
        if request.mode != pb.IdentifyRequest.PLAN:
            return super().Identify(request, context)
        spec = self._spec(request.type, context)
        desired = from_jv(request.desired) or {}
        instance = self._instance(request.backend)
        driver = drivers.DRIVERS.get(spec.name)
        identifier = driver.plan_identifier(instance, desired) if driver and spec.assigned == "derived" else None
        if identifier is None:
            if spec.assigned != "derived" or not all(k in desired for k in spec.primary):
                return pb.IdentifyResponse(unknown_until_create=pb.IdentifyResponse.UnknownUntilCreate())
            identifier = {k: desired[k] for k in spec.primary}
        return pb.IdentifyResponse(found=pb.IdentifyResponse.Found(
            pid=pid_for(spec, instance, identifier), identifier=jv(identifier)))

    def _observe_one(self, rid: int, spec, instance: dict[str, Any], req, cloud=None) -> Iterator:
        cloud = cloud or self._cloud()
        if req.WhichOneof("selector") != "children_of":
            yield from super()._observe_one(rid, spec, instance, req, cloud)
            return
        parent_pid = req.children_of.parent_pid
        parent_spec = self._registry.get("aws:" + parent_pid.split("/")[4])
        parent_id = next(iter(identifier_from_pid(parent_spec, parent_pid).values()))
        found = cloud.cloud("list", instance=instance, type=spec.name,
                                selector={"children_of": {"parent_id": parent_id, "parent_type": parent_spec.name}})
        for view in found["items"]:
            yield pb.ObserveBatchResponse(request_id=rid,
                                          observation=self._observation(spec, view, pb.Observation.BULK))

    def Events(self, request, context):  # noqa: N802
        context.abort(grpc.StatusCode.UNIMPLEMENTED, "change events are not served yet (capabilities.events=false)")

    def PutSecret(self, request, context):  # noqa: N802
        tags = {**dict(request.ownership_tags), "buldoz:pid": request.pid,
                "buldoz:generation": str(request.generation)}
        try:
            out = self._cloud(request).cloud("put_secret", uri=request.uri, value=request.value.decode("utf-8"), tags=tags,
                                  instance=instance_of(request.backend))
        except CloudError as exc:
            return pb.PutSecretResponse(error=error_pb(exc))
        return pb.PutSecretResponse(version=str(out["version"]))

    def SecretMeta(self, request, context):  # noqa: N802
        try:
            out = self._cloud(request).cloud("secret_meta", uri=request.uri, instance=instance_of(request.backend))
        except CloudError as exc:
            return pb.SecretMetaResponse(error=error_pb(exc))
        if not out.get("exists"):
            return pb.SecretMetaResponse(exists=False)
        tags = out.get("tags") or {}
        return pb.SecretMetaResponse(exists=True, pid=tags.get("buldoz:pid", ""),
                                     generation=int(tags.get("buldoz:generation") or 0),
                                     version=str(out.get("version", "")))

    def GetSecret(self, request, context):  # noqa: N802
        """10 § Phases (`secrets`): read with the backend's region and the secrets-phase credentials."""
        try:
            out = self._cloud(request).cloud("get_secret", uri=request.uri, instance=instance_of(request.backend))
        except CloudError as exc:
            return pb.GetSecretResponse(error=error_pb(exc))
        return pb.GetSecretResponse(value=str(out["value"]).encode("utf-8"), version=str(out.get("version", "")))


class Plain(PlainProvider):
    """The SDK's tfplugin6 surface over ``AwsCloud`` (OpenTofu/Terraform can drive it)."""

    identity_data_source = "aws_caller_identity"
    default_partition = "aws"
    tf_name = staticmethod(tf_name)

    def __init__(self, registry: Registry, cloud: AwsCloud):
        self._aws = cloud
        super().__init__(registry)

    def _cloud(self) -> AwsCloud:  # type: ignore[override]
        return self._aws

    # -- an equivalent answer keeps the known spelling ------------------------------------
    # AWS answers some values in its own spelling: IAM returned the sample role's three
    # trust principals in another order from one GetRole to the next (night of 12-18,
    # plain lifecycle: "read after create differs"). The engine compares through the
    # registry's normalizers; Terraform compares values as they are, so a state that
    # changes spelling is drift on every refresh, and an apply answering other than the
    # plan is an inconsistent result. A value equal to the known one once normalized
    # (normalize.py, the engine's catalog) keeps the known spelling: the current state
    # on a read or after an update, the plan after a create or an update.

    def _state(self, spec: TypeSpec, view: dict[str, Any], carry: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._equivalent(spec, super()._state(spec, view, carry), carry)

    def _create(self, spec, instance, planned, config, wire):  # type: ignore[no-untyped-def]
        return self._planned_spelling(spec, super()._create(spec, instance, planned, config, wire), planned, wire)

    def _update(self, spec, instance, prior, planned, config, wire):  # type: ignore[no-untyped-def]
        response = super()._update(spec, instance, prior, planned, config, wire)
        return self._planned_spelling(spec, self._settled(spec, instance, prior, planned, response, wire), planned,
                                      wire)

    def _settled(self, spec: TypeSpec, instance: dict[str, Any], prior: dict[str, Any], planned: dict[str, Any],
                 response: Any, wire: str) -> Any:
        """The SDK answers an update with one more read after its calls, not with the
        update's own read-back, which waited for the values just set: that read may
        still answer the old ones (eventual consistency; cloud.py ``read_after_update``).
        It is read again while a value the update set (not a tag: those have their own
        calls) does not show yet."""
        if not (response.new_state.msgpack or response.new_state.json):
            return response
        t = self._resource_types[self.tf_name(spec.name)]
        state = cty.plain(from_dv(response.new_state, t))
        sent = {n: v for n, v in planned.items()
                if v is not None and n not in spec.read_only and n != spec.tag_property and prior.get(n) != v}
        if not isinstance(state, dict) or not sent:
            return response
        view = self._aws.read_after_update(instance, spec.name, {k: prior.get(k) for k in spec.primary}, sent, state)
        if view is None:
            return response
        settled = self._respond(spec, view, prior, wire)
        settled.diagnostics.extend(response.diagnostics)
        return settled

    def _planned_spelling(self, spec: TypeSpec, response: Any, planned: dict[str, Any], wire: str) -> Any:
        if not (response.new_state.msgpack or response.new_state.json):
            return response
        t = self._resource_types[self.tf_name(spec.name)]
        state = cty.plain(from_dv(response.new_state, t))
        if isinstance(state, dict):
            kept = self._equivalent(spec, state, planned)
            if kept != state:
                response.new_state.CopyFrom(self._out(kept, t, wire))
        return response

    def _equivalent(self, spec: TypeSpec, state: dict[str, Any], known: dict[str, Any] | None) -> dict[str, Any]:
        """``state`` where a normalized property, or one with nested defaults, equals
        ``known``'s once normalized (null members left out, the nested defaults filled
        in: a program spelling CodeBuild's ``PrivilegedMode: false``, which the read
        leaves out): ``known``'s value."""
        if not known or not self._instance:
            return state
        ctx = Ctx(None, self._instance, spec)
        nested = {p.split("/")[1] for p, meta in (spec.entry.get("properties") or {}).items()
                  if p.count("/") > 1 and "default" in (meta or {})}
        out = dict(state)
        for name, value in state.items():
            have = known.get(name)
            if value is None or have is None or value == have or not (
                    spec.meta(name).get("normalize") or name in nested):
                continue
            if self._aws._normal(ctx, name, _set_members(have)) == self._aws._normal(ctx, name, _set_members(value)):
                out[name] = have
        return out


def _set_members(value: Any) -> Any:
    """``value`` without its null object members: Terraform's objects carry every
    attribute, null when unset; the registry's values leave them out."""
    if isinstance(value, dict):
        return {k: _set_members(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_set_members(v) for v in value]
    return value


def main() -> int:
    bundle = Path(os.environ.get(REGISTRY_ENV) or BUNDLE)
    if not os.environ.get(REGISTRY_ENV):
        # a checkout's bundle must be the build its report records (registry/__init__.py);
        # a bundle named by BULDOZ_AWS_REGISTRY is taken as it is
        why = registry_stale(bundle)
        if why:
            print(f"buldoz-aws: {why}", file=sys.stderr)
            return 1
    registry = Registry(bundle)
    index = json.loads((bundle / "index.json").read_text("utf-8"))
    index = index.get("types", index)
    cloud = AwsCloud(registry)
    # botocore and the mappings load while the engine connects (DX audit A6): the
    # handshake does not wait for them, the first call that needs them may
    threading.Thread(target=cloud.warm_up, name="warm-up", daemon=True).start()

    def register(server: grpc.Server) -> None:
        pb_grpc.add_ExtensionServicer_to_server(Extension(registry, index, cloud), server)
        tfplugin6_pb2_grpc.add_ProviderServicer_to_server(Plain(registry, cloud), server)

    return serve(register)


if __name__ == "__main__":
    sys.exit(main())
