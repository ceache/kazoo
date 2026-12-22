"""Zookeeper Serializers and Deserializers"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from enum import IntEnum
from typing import TYPE_CHECKING, ClassVar, TypeVar

from typing_extensions import dataclass_transform

from kazoo.exceptions import (
    MarshallingError,
    ZookeeperError,
    _error_for_code,
)
from kazoo.protocol.states import ZnodeStat
from kazoo.security import ACL, Id, Permissions

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Any, TypeAlias

    from kazoo.interfaces import HasUnchroot, ICompletion, WatchFunc

    _TransOpsTypes: TypeAlias = (
        "Create"
        " | Create2"
        " | CreateContainer"
        " | CreateTTL"
        " | Delete"
        " | SetData"
        " | CheckVersion"
    )
    _TransOpsResponse: TypeAlias = (
        str | bool | ZnodeStat | tuple[str, ZnodeStat] | ZookeeperError | None
    )

    ServerPacket: TypeAlias = (
        "Connect"
        " | PingResponse"
        " | AuthResponse"
        " | WatchPacket"
        " | SASLResponse"
        " | ResponsePacket"
    )


_T = TypeVar("_T")


@dataclass_transform(frozen_default=True, field_specifiers=(field,))
def _packet(cls: type[_T]) -> type[_T]:
    """Slotted dataclass that type checkers treat as frozen.

    Packets are immutable by contract. Immutability is enforced by mypy,
    not at runtime: frozen dataclasses set each field through
    object.__setattr__, which roughly triples construction cost.

    Note: ``frozen_default=True`` causes static type checkers to treat
    instances as ``Hashable``, even though runtime instances define
    ``__hash__ = None`` and are not hashable.
    """
    return dataclass(slots=True)(cls)


class _RequestPacket:
    """Shared ``serialize()`` implementation for request packet dataclasses."""

    __slots__ = ()

    def _serialize_into(self, buf: bytearray) -> None:
        raise NotImplementedError

    def serialize(self) -> bytearray:
        b = bytearray()
        self._serialize_into(b)
        return b


class ReservedXID(IntEnum):
    """Reserved ZooKeeper wire protocol XIDs."""

    CONNECT = 0
    WATCH = -1
    PING = -2
    AUTH = -4


# Struct objects with formats compiled
int_struct = struct.Struct("!i")
int_int_struct = struct.Struct("!ii")
int_int_long_struct = struct.Struct("!iiq")

int_long_int_long_struct = struct.Struct("!iqiq")
long_struct = struct.Struct("!q")
multiheader_struct = struct.Struct("!iBi")
reply_header_struct = struct.Struct("!iqi")
stat_struct = struct.Struct("!qqqqiiiqiiq")


def _read_required_string(
    buffer: bytes | memoryview, offset: int
) -> tuple[str, int]:
    """Read a non-null length-prefixed UTF-8 string from ``buffer``."""
    length = int_struct.unpack_from(buffer, offset)[0]
    offset += int_struct.size
    if length < 0:
        raise MarshallingError(f"Invalid string length: {length}")
    if length > len(buffer) - offset:
        raise MarshallingError(
            f"Truncated string: need {length} bytes, "
            f"only {len(buffer) - offset} available"
        )
    index = offset
    offset += length
    return str(buffer[index : index + length], "utf-8"), offset


def _read_acl(buffer: bytes | memoryview, offset: int) -> tuple[ACL, int]:
    perms = int_struct.unpack_from(buffer, offset)[0]
    if perms < 0:
        raise MarshallingError(f"Invalid ACL permissions: {perms}")
    offset += int_struct.size
    scheme, offset = _read_required_string(buffer, offset)
    acl_id, offset = _read_required_string(buffer, offset)
    return ACL(Permissions(perms), Id(scheme, acl_id)), offset


_NEG_ONE_INT = int_struct.pack(-1)
_MULTI_DONE = multiheader_struct.pack(-1, True, -1)
_stat_unpack = stat_struct.unpack_from
_stat_size = stat_struct.size


def _write_string_into(buf: bytearray, value: str | None) -> None:
    """Append a length-prefixed UTF-8 string directly into ``buf``."""
    if not value:
        buf.extend(_NEG_ONE_INT)
    else:
        utf8_str = value.encode("utf-8")
        buf.extend(int_struct.pack(len(utf8_str)))
        buf.extend(utf8_str)


def _write_buffer_into(buf: bytearray, value: bytes | None) -> None:
    """Append a length-prefixed bytes buffer directly into ``buf``."""
    if value is None:
        buf.extend(_NEG_ONE_INT)
    else:
        buf.extend(int_struct.pack(len(value)))
        buf.extend(value)


def _write_acls(buf: bytearray, acls: Sequence[ACL]) -> None:
    """Append a length-prefixed ACL sequence to ``buf``."""
    buf.extend(int_struct.pack(len(acls)))
    for acl in acls:
        buf.extend(int_struct.pack(acl.perms))
        _write_string_into(buf, acl.id.scheme)
        _write_string_into(buf, acl.id.id)


def _read_buffer(
    buffer: bytes | memoryview, offset: int
) -> tuple[bytes | None, int]:
    length = int_struct.unpack_from(buffer, offset)[0]
    offset += int_struct.size
    if length < -1:
        raise MarshallingError(f"Invalid buffer length: {length}")
    if length == -1:
        return None, offset
    if length > len(buffer) - offset:
        raise MarshallingError(
            f"Truncated buffer: need {length} bytes, "
            f"only {len(buffer) - offset} available"
        )
    index = offset
    offset += length
    return bytes(buffer[index : index + length]), offset


def _read_stat(
    buffer: bytes | memoryview, offset: int
) -> tuple[ZnodeStat, int]:
    """Read a ``ZnodeStat`` struct from ``buffer`` at ``offset``."""
    stat: ZnodeStat = tuple.__new__(ZnodeStat, _stat_unpack(buffer, offset))
    return stat, offset + _stat_size


def _read_buffer_stat(
    buffer: bytes | memoryview, offset: int
) -> tuple[tuple[bytes | None, ZnodeStat], int]:
    """Read a length-prefixed buffer followed by a ``ZnodeStat``."""
    data, offset = _read_buffer(buffer, offset)
    stat, offset = _read_stat(buffer, offset)
    return (data, stat), offset


def _read_path_stat(
    buffer: bytes | memoryview, offset: int
) -> tuple[tuple[str, ZnodeStat], int]:
    """Read a required path string followed by a ``ZnodeStat``."""
    path, offset = _read_required_string(buffer, offset)
    stat, offset = _read_stat(buffer, offset)
    return (path, stat), offset


def _read_string_list(
    buffer: bytes | memoryview, offset: int
) -> tuple[list[str], int]:
    """Read a length-prefixed list of required UTF-8 strings."""
    count = int_struct.unpack_from(buffer, offset)[0]
    offset += int_struct.size
    if count < -1:
        raise MarshallingError(f"Invalid children count: {count}")
    if count <= 0:
        return [], offset
    if count * int_struct.size > len(buffer) - offset:
        raise MarshallingError(
            f"Truncated string list: need at least "
            f"{count * int_struct.size} bytes for {count} items, "
            f"only {len(buffer) - offset} available"
        )
    items: list[str] = []
    append = items.append
    for _ in range(count):
        item, offset = _read_required_string(buffer, offset)
        append(item)
    return items, offset


@_packet
class _PathWatchRequest(_RequestPacket):
    """Shared base for ``(path, watcher)`` request packets."""

    path: str
    watcher: WatchFunc | None

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.path)
        buf.append(1 if self.watcher else 0)


@_packet
class _CreateBase(_RequestPacket):
    """Shared base for Create-family request packets."""

    path: str
    data: bytes | None
    acl: Sequence[ACL]
    flags: int

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.path)
        _write_buffer_into(buf, self.data)
        _write_acls(buf, self.acl)
        buf.extend(int_struct.pack(self.flags))


@_packet
class Close:
    type: ClassVar[int] = -11

    @classmethod
    def _serialize_into(cls, buf: bytearray) -> None:
        pass

    @classmethod
    def serialize(cls) -> bytes:
        return b""

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[None, int]:
        return None, offset


@_packet
class Ping:
    type: ClassVar[int] = 11

    @classmethod
    def _serialize_into(cls, buf: bytearray) -> None:
        pass

    @classmethod
    def serialize(cls) -> bytes:
        return b""


@_packet
class Connect(_RequestPacket):
    protocol_version: int
    last_zxid_seen: int
    time_out: int
    session_id: int
    passwd: bytes = field(repr=False)
    read_only: bool

    type: ClassVar[int | None] = None

    def _serialize_into(self, buf: bytearray) -> None:
        buf.extend(
            int_long_int_long_struct.pack(
                self.protocol_version,
                self.last_zxid_seen,
                self.time_out,
                self.session_id,
            )
        )
        _write_buffer_into(buf, self.passwd)
        buf.append(1 if self.read_only else 0)

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[Connect, int]:
        proto_version, timeout, session_id = int_int_long_struct.unpack_from(
            buffer, offset
        )
        offset += int_int_long_struct.size
        password, offset = _read_buffer(buffer, offset)

        if offset < len(buffer):
            ro_byte = buffer[offset]
            if ro_byte not in (0, 1):
                raise MarshallingError(
                    f"Invalid Connect read_only flag: {ro_byte}"
                )
            read_only = ro_byte == 1
            offset += 1
        else:
            read_only = False
        return (
            cls(
                proto_version,
                0,
                timeout,
                session_id,
                password or b"",
                read_only,
            ),
            offset,
        )


@_packet
class Create(_CreateBase):
    type: ClassVar[int] = 1

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[str, int]:
        return _read_required_string(buffer, offset)


@_packet
class Delete(_RequestPacket):
    path: str
    version: int

    type: ClassVar[int] = 2

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.path)
        buf.extend(int_struct.pack(self.version))

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[bool, int]:
        return True, offset


@_packet
class Exists(_PathWatchRequest):
    type: ClassVar[int] = 3

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[ZnodeStat | None, int]:
        stat, offset = _read_stat(buffer, offset)
        return (stat if stat.czxid != -1 else None), offset


@_packet
class GetData(_PathWatchRequest):
    type: ClassVar[int] = 4

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[tuple[bytes | None, ZnodeStat], int]:
        return _read_buffer_stat(buffer, offset)


@_packet
class SetData(_RequestPacket):
    path: str
    data: bytes | None
    version: int

    type: ClassVar[int] = 5

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.path)
        _write_buffer_into(buf, self.data)
        buf.extend(int_struct.pack(self.version))

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[ZnodeStat, int]:
        return _read_stat(buffer, offset)


@_packet
class GetACL(_RequestPacket):
    path: str

    type: ClassVar[int] = 6

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.path)

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[tuple[list[ACL], ZnodeStat], int]:
        count = int_struct.unpack_from(buffer, offset)[0]
        offset += int_struct.size
        if count < -1:
            raise MarshallingError(f"Invalid ACL count: {count}")
        acls: list[ACL] = []
        if count > 0:
            if count * 12 > len(buffer) - offset - _stat_size:
                raise MarshallingError(
                    f"Truncated ACL list: count {count} exceeds remaining "
                    f"buffer ({len(buffer) - offset} bytes)"
                )
            append = acls.append
            for _ in range(count):
                acl, offset = _read_acl(buffer, offset)
                append(acl)
        stat, offset = _read_stat(buffer, offset)
        return (acls, stat), offset


@_packet
class SetACL(_RequestPacket):
    path: str
    acls: Sequence[ACL]
    version: int

    type: ClassVar[int] = 7

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.path)
        _write_acls(buf, self.acls)
        buf.extend(int_struct.pack(self.version))

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[ZnodeStat, int]:
        return _read_stat(buffer, offset)


@_packet
class GetChildren(_PathWatchRequest):
    type: ClassVar[int] = 8

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[list[str], int]:
        return _read_string_list(buffer, offset)


@_packet
class Sync(_RequestPacket):
    path: str

    type: ClassVar[int] = 9

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.path)

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[str, int]:
        return _read_required_string(buffer, offset)


@_packet
class GetChildren2(_PathWatchRequest):
    type: ClassVar[int] = 12

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[tuple[list[str], ZnodeStat], int]:
        children, offset = _read_string_list(buffer, offset)
        stat, offset = _read_stat(buffer, offset)
        return (children, stat), offset


@_packet
class CheckVersion(_RequestPacket):
    path: str
    version: int

    type: ClassVar[int] = 13

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.path)
        buf.extend(int_struct.pack(self.version))


@_packet
class Create2(_CreateBase):
    type: ClassVar[int] = 15

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[tuple[str, ZnodeStat], int]:
        return _read_path_stat(buffer, offset)


@_packet
class CreateContainer(_CreateBase):
    type: ClassVar[int] = 19

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[tuple[str, ZnodeStat], int]:
        return _read_path_stat(buffer, offset)


@_packet
class CreateTTL(_CreateBase):
    ttl: int

    type: ClassVar[int] = 21

    def _serialize_into(self, buf: bytearray) -> None:
        _CreateBase._serialize_into(self, buf)
        buf.extend(long_struct.pack(self.ttl))

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[tuple[str, ZnodeStat], int]:
        return _read_path_stat(buffer, offset)


@_packet
class Transaction(_RequestPacket):
    operations: list[_TransOpsTypes]

    type: ClassVar[int] = 14

    def _serialize_into(self, buf: bytearray) -> None:
        for op in self.operations:
            buf.extend(multiheader_struct.pack(op.type, False, -1))
            op._serialize_into(buf)
        buf.extend(_MULTI_DONE)

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[list[_TransOpsResponse], int]:
        results: list[_TransOpsResponse] = []
        unpack_hdr = multiheader_struct.unpack_from
        hdr_size = multiheader_struct.size
        unpack_int = int_struct.unpack_from
        int_size = int_struct.size

        while True:
            op_type, done, _ = unpack_hdr(buffer, offset)
            offset += hdr_size
            if done not in (0, 1):
                raise MarshallingError(
                    f"Invalid MultiHeader done flag: {done}"
                )
            if done:
                break
            response: _TransOpsResponse = None
            if op_type == Create.type:
                response, offset = _read_required_string(buffer, offset)
            elif op_type in (
                Create2.type,
                CreateContainer.type,
                CreateTTL.type,
            ):
                response, offset = _read_path_stat(buffer, offset)
            elif op_type == Delete.type or op_type == CheckVersion.type:
                response = True
            elif op_type == SetData.type:
                response, offset = _read_stat(buffer, offset)
            elif op_type == -1:
                err = unpack_int(buffer, offset)[0]
                offset += int_size
                response = _error_for_code(err)
            else:
                raise MarshallingError(
                    f"Unknown transaction op_type: {op_type}"
                )
            results.append(response)
        return results, offset

    @staticmethod
    def unchroot(
        client: HasUnchroot, response: list[_TransOpsResponse]
    ) -> list[_TransOpsResponse]:
        resp: list[_TransOpsResponse] = []
        for result in response:
            if isinstance(result, str):
                resp.append(client.unchroot(result))
            elif isinstance(result, ZnodeStat):  # Need to test before tuple
                resp.append(result)
            elif isinstance(result, tuple):
                resp.append((client.unchroot(result[0]), result[1]))
            else:
                resp.append(result)
        return resp


@_packet
class Reconfig(_RequestPacket):
    joining: str | None
    leaving: str | None
    new_members: str | None
    config_id: int

    type: ClassVar[int] = 16

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.joining)
        _write_string_into(buf, self.leaving)
        _write_string_into(buf, self.new_members)
        buf.extend(long_struct.pack(self.config_id))

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[tuple[bytes | None, ZnodeStat], int]:
        return _read_buffer_stat(buffer, offset)


@_packet
class RemoveWatches(_RequestPacket):
    path: str
    watcher_type: int

    type: ClassVar[int] = 18

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.path)
        buf.extend(int_struct.pack(self.watcher_type))

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[None, int]:
        return None, offset


@_packet
class Auth(_RequestPacket):
    auth_type: int
    scheme: str
    auth: str = field(repr=False)

    type: ClassVar[int] = 100

    def _serialize_into(self, buf: bytearray) -> None:
        buf.extend(int_struct.pack(self.auth_type))
        _write_string_into(buf, self.scheme)
        _write_string_into(buf, self.auth)


@_packet
class SASL(_RequestPacket):
    challenge: bytes | None = field(repr=False)

    type: ClassVar[int] = 102

    def _serialize_into(self, buf: bytearray) -> None:
        _write_buffer_into(buf, self.challenge)

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[bytes | None, int]:
        challenge, offset = _read_buffer(buffer, offset)
        return challenge, offset


@_packet
class AddWatch(_RequestPacket):
    path: str
    watcher: WatchFunc
    mode: int

    type: ClassVar[int] = 106

    def _serialize_into(self, buf: bytearray) -> None:
        _write_string_into(buf, self.path)
        buf.extend(int_struct.pack(self.mode))

    @classmethod
    def deserialize(
        cls, buffer: bytes | memoryview, offset: int
    ) -> tuple[None, int]:
        # The server replies with an ErrorResponse: a single int (always 0).
        (err,) = int_struct.unpack_from(buffer, offset)
        if err != 0:
            raise MarshallingError(
                f"Unexpected non-zero AddWatch response code: {err}"
            )
        return None, offset + int_struct.size


@_packet
class ReplyHeader:
    xid: int
    zxid: int
    err: int


# =====================================================================
# Decoded Server-to-Client Protocol Packets
# =====================================================================


@_packet
class PingResponse:
    """Decoded server heartbeat PING reply (xid == ReservedXID.PING)."""

    zxid: int
    err: int = 0


@_packet
class AuthResponse:
    """Decoded server AUTH reply (xid == ReservedXID.AUTH)."""

    zxid: int
    err: int = 0


@_packet
class WatchPacket:
    """Decoded server WATCH notification packet (xid == ReservedXID.WATCH)."""

    zxid: int
    type: int
    state: int
    path: str

    @classmethod
    def deserialize(
        cls, zxid: int, buffer: bytes | memoryview, offset: int
    ) -> tuple[WatchPacket, int]:
        watch_type, state = int_int_struct.unpack_from(buffer, offset)
        path, offset = _read_required_string(
            buffer, offset + int_int_struct.size
        )
        return cls(zxid=zxid, type=watch_type, state=state, path=path), offset


@_packet
class SASLResponse:
    """Decoded server SASL challenge/response packet."""

    xid: int
    zxid: int
    err: int
    challenge: bytes | None = field(default=None, repr=False)


@_packet
class ResponsePacket:
    """Reply to an in-flight request, correlated and deserialized."""

    header: ReplyHeader
    request: Any
    async_object: ICompletion[Any] | None
    response: Any = None
    error: Exception | None = None


__all__ = (
    "AddWatch",
    "Auth",
    "AuthResponse",
    "CheckVersion",
    "Close",
    "Connect",
    "Create",
    "Create2",
    "CreateContainer",
    "CreateTTL",
    "Delete",
    "Exists",
    "GetACL",
    "GetChildren",
    "GetChildren2",
    "GetData",
    "Ping",
    "PingResponse",
    "Reconfig",
    "RemoveWatches",
    "ReplyHeader",
    "ResponsePacket",
    "SASL",
    "SASLResponse",
    "SetACL",
    "SetData",
    "Sync",
    "Transaction",
    "WatchPacket",
    "ReservedXID",
)
