"""tfplugin6 calls over a tfplugin5 provider, for the contract kit's plain mode.

``buldoz_provider.contract_kit.PlainKit`` speaks tfplugin6; hashicorp/aws
serves protocol 5 only (as almost every Terraform provider). The two
protocols carry the same operations under other names (``GetSchema``,
``Configure``, ``PrepareProviderConfig``…) with messages that differ in a
few field numbers (``Schema.Attribute``: v6 ``nested_type`` = 10 where v5 has
``write_only``), so bytes cannot be relayed: ``V5Channel`` converts each
message field by field, by name, both ways (a field the other side lacks is
dropped: v5 ``prepared_config``, v6 ``nested_type``). The engine has its own
facade for this (``buldoz_engine.plain._TF``); this one serves the kit, which
takes a channel.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from google.protobuf.message_factory import GetMessageClass

from buldoz_provider.gen.tfplugin5 import tfplugin5_pb2 as tf5
from buldoz_provider.gen.tfplugin6 import tfplugin6_pb2 as tf6

# tfplugin6 method → tfplugin5 method, where the name differs
RENAMED = {
    "GetProviderSchema": "GetSchema",
    "ValidateProviderConfig": "PrepareProviderConfig",
    "ValidateResourceConfig": "ValidateResourceTypeConfig",
    "ValidateDataResourceConfig": "ValidateDataSourceConfig",
    "ConfigureProvider": "Configure",
    "StopProvider": "Stop",
}
_V5 = tf5.DESCRIPTOR.services_by_name["Provider"]
_V6 = tf6.DESCRIPTOR.services_by_name["Provider"]


def convert(message: Any, target: type) -> Any:
    """``message`` as an instance of ``target`` (the other protocol's message of the same name)."""
    out = target()
    fields = out.DESCRIPTOR.fields_by_name
    for field, value in message.ListFields():
        mine = fields.get(field.name)
        if mine is None:
            continue
        holder = getattr(out, field.name)
        if mine.message_type is not None and mine.message_type.GetOptions().map_entry:
            value_field = mine.message_type.fields_by_name["value"]
            for key, item in value.items():
                if value_field.message_type is not None:
                    holder[key].CopyFrom(convert(item, GetMessageClass(value_field.message_type)))
                else:
                    holder[key] = item
        elif mine.is_repeated:
            if mine.message_type is not None:
                cls = GetMessageClass(mine.message_type)
                for item in value:
                    holder.add().CopyFrom(convert(item, cls))
            else:
                holder.extend(value)
        elif mine.message_type is not None:
            holder.CopyFrom(convert(value, GetMessageClass(mine.message_type)))
        else:
            setattr(out, field.name, value)  # scalars, and enums (same numbers in both protocols)
    return out


class V5Channel:
    """What ``tfplugin6_pb2_grpc.ProviderStub`` needs of a channel, over a tfplugin5 channel."""

    def __init__(self, channel: Any):
        self._channel = channel

    def _method(self, path: str, streaming: bool) -> Callable[..., Any]:
        name = path.rsplit("/", 1)[-1]
        v6, v5 = _V6.methods_by_name[name], _V5.methods_by_name.get(RENAMED.get(name, name))
        if v5 is None:  # a v6-only RPC (state stores): the stub binds every method, the kit never calls these
            def missing(*_: Any, **__: Any) -> Any:
                raise NotImplementedError(f"tfplugin5 has no {name}")
            return missing
        req5, resp5 = GetMessageClass(v5.input_type), GetMessageClass(v5.output_type)
        resp6 = GetMessageClass(v6.output_type)
        make = self._channel.unary_stream if streaming else self._channel.unary_unary
        call = make(f"/tfplugin5.Provider/{v5.name}", request_serializer=req5.SerializeToString,
                    response_deserializer=resp5.FromString)
        if streaming:
            def stream(request: Any, timeout: float | None = None, **kwargs: Any) -> Iterator[Any]:
                for item in call(convert(request, req5), timeout=timeout, **kwargs):
                    yield convert(item, resp6)
            return stream

        def unary(request: Any, timeout: float | None = None, **kwargs: Any) -> Any:
            return convert(call(convert(request, req5), timeout=timeout, **kwargs), resp6)
        return unary

    def unary_unary(self, path: str, request_serializer: Any = None, response_deserializer: Any = None,
                    **_: Any) -> Callable[..., Any]:
        return self._method(path, streaming=False)

    def unary_stream(self, path: str, request_serializer: Any = None, response_deserializer: Any = None,
                     **_: Any) -> Callable[..., Any]:
        return self._method(path, streaming=True)

    def stream_unary(self, path: str, *_: Any, **__: Any) -> Callable[..., Any]:
        """Client-streaming RPCs (v6 state-store uploads): bound by the stub, never called by the kit."""
        def missing(*_: Any, **__: Any) -> Any:
            raise NotImplementedError(f"tfplugin5 has no {path.rsplit('/', 1)[-1]}")
        return missing

    stream_stream = stream_unary
