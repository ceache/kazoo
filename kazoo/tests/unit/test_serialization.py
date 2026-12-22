from __future__ import annotations

import collections
import random
import struct
import threading

import pytest

from kazoo.exceptions import (
    ConnectionDropped,
    ConnectionLoss,
    MarshallingError,
    NodeExistsError,
    ReplyTooLargeError,
    ZookeeperError,
)
from kazoo.protocol import framing, serialization
from kazoo.protocol.states import ZnodeStat
from kazoo.security import ACL, Id, Permissions

_int_struct = struct.Struct("!i")
_int_int_struct = struct.Struct("!ii")
_int_int_long_struct = struct.Struct("!iiq")
_int_long_int_long_struct = struct.Struct("!iqiq")
_long_struct = struct.Struct("!q")
_multiheader_struct = struct.Struct("!iBi")
_reply_header_struct = struct.Struct("!iqi")
_stat_struct = struct.Struct("!qqqqiiiqiiq")


def _write_string(value: str | None) -> bytes:
    if value is None:
        return _int_struct.pack(-1)
    encoded = value.encode("utf-8")
    return _int_struct.pack(len(encoded)) + encoded


def _write_buffer(value: bytes | None) -> bytes:
    if value is None:
        return _int_struct.pack(-1)
    return _int_struct.pack(len(value)) + value


def _make_stat() -> ZnodeStat:
    return ZnodeStat(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)


def _make_acl_list() -> list[ACL]:
    return [ACL(1, Id("scheme", "identifier"))]


class TestUtils:
    def test_write_read_required_string_roundtrip(self) -> None:
        buf = bytearray()
        serialization._write_string_into(buf, "hello-\u03c0")
        decoded, offset = serialization._read_required_string(buf, 0)
        assert decoded == "hello-\u03c0"
        assert offset == len(buf)

    def test_write_empty_or_none_string_encodes_neg_one(self) -> None:
        b_none = bytearray()
        serialization._write_string_into(b_none, None)
        b_empty = bytearray()
        serialization._write_string_into(b_empty, "")
        assert bytes(b_none) == _int_struct.pack(-1)
        assert bytes(b_empty) == _int_struct.pack(-1)
        with pytest.raises(MarshallingError, match="Invalid string length"):
            serialization._read_required_string(_int_struct.pack(-1), 0)

    @pytest.mark.parametrize(
        ("data",),
        [
            pytest.param(b"\x00\xff\x01", id="non_empty_buffer"),
            pytest.param(b"", id="empty_buffer"),
            pytest.param(None, id="none_value"),
        ],
    )
    def test_write_read_buffer_roundtrip(self, data: bytes | None) -> None:
        buf = bytearray()
        serialization._write_buffer_into(buf, data)
        decoded, offset = serialization._read_buffer(buf, 0)
        assert decoded == data
        assert offset == len(buf)

    def test_read_acl(self) -> None:
        perms = 7
        scheme = "scheme-x"
        idv = "ident-y"
        # build bytes: perms + scheme + id
        b = (
            serialization.int_struct.pack(perms)
            + _write_string(scheme)
            + _write_string(idv)
        )
        acl_obj, offset = serialization._read_acl(b, 0)
        assert isinstance(acl_obj.perms, Permissions)
        assert acl_obj.perms == perms
        assert acl_obj.id.scheme == scheme
        assert acl_obj.id.id == idv
        assert offset == len(b)

    def test_read_acl_rejects_negative_perms(self) -> None:
        bad = (
            serialization.int_struct.pack(-1)
            + _write_string("world")
            + _write_string("anyone")
        )
        with pytest.raises(MarshallingError, match="Invalid ACL permissions"):
            serialization._read_acl(bad, 0)

    def test_read_required_string_rejects_truncated_payload(self) -> None:
        raw = _int_struct.pack(10) + b"abc"
        for buf in (raw, memoryview(raw)):
            with pytest.raises(MarshallingError, match="Truncated string"):
                serialization._read_required_string(buf, 0)
        prefixed = b"xx" + _int_struct.pack(4) + b"ab"
        with pytest.raises(MarshallingError, match="Truncated string"):
            serialization._read_required_string(prefixed, 2)

    def test_read_buffer_rejects_truncated_payload(self) -> None:
        raw = _int_struct.pack(10) + b"abc"
        for buf in (raw, memoryview(raw)):
            with pytest.raises(MarshallingError, match="Truncated buffer"):
                serialization._read_buffer(buf, 0)
        prefixed = b"xx" + _int_struct.pack(4) + b"ab"
        with pytest.raises(MarshallingError, match="Truncated buffer"):
            serialization._read_buffer(prefixed, 2)

    def test_removed_unused_structs(self) -> None:
        assert not hasattr(serialization, "bool_struct")
        assert not hasattr(serialization, "watch_header_struct")


class TestClose:
    def test_type(self) -> None:
        assert serialization.Close.type == -11

    def test_serialize(self) -> None:
        assert serialization.Close.serialize() == b""
        assert serialization.Close().serialize() == b""
        buf = bytearray(b"hdr")
        serialization.Close._serialize_into(buf)
        serialization.Close()._serialize_into(buf)
        assert bytes(buf) == b"hdr"


class TestPing:
    def test_type(self) -> None:
        assert serialization.Ping.type == 11

    def test_serialize(self) -> None:
        assert serialization.Ping.serialize() == b""
        assert serialization.Ping().serialize() == b""
        buf = bytearray(b"hdr")
        serialization.Ping._serialize_into(buf)
        serialization.Ping()._serialize_into(buf)
        assert bytes(buf) == b"hdr"


class TestConnect:
    def test_serialize(self) -> None:
        obj = serialization.Connect(1, 2, 3, 4, b"pwd", True)
        assert obj.serialize() == (
            _int_long_int_long_struct.pack(1, 2, 3, 4)
            + _write_buffer(b"pwd")
            + b"\x01"
        )

    def test_deserialize(self) -> None:
        data = (
            _int_int_long_struct.pack(1, 3, 4)
            + _write_buffer(b"pwd")
            + b"\x01"
        )
        decoded, offset = serialization.Connect.deserialize(data, 0)
        assert decoded == serialization.Connect(1, 0, 3, 4, b"pwd", True)
        assert offset == len(data)

    def test_deserialize_read_only_variants_and_validation(self) -> None:
        base = _int_int_long_struct.pack(0, 3, 4) + _write_buffer(b"pwd")

        decoded_absent, off_absent = serialization.Connect.deserialize(base, 0)
        assert decoded_absent.read_only is False
        assert off_absent == len(base)

        decoded_false, off_false = serialization.Connect.deserialize(
            memoryview(base + b"\x00"), 0
        )
        assert decoded_false.read_only is False
        assert off_false == len(base) + 1

        decoded_true, off_true = serialization.Connect.deserialize(
            memoryview(base + b"\x01"), 0
        )
        assert decoded_true.read_only is True
        assert off_true == len(base) + 1

        for bad_byte in (b"\x02", b"\xff"):
            with pytest.raises(
                MarshallingError, match="Invalid Connect read_only flag"
            ):
                serialization.Connect.deserialize(base + bad_byte, 0)

            dec = framing.FrameDecoder()
            frame = base + bad_byte
            dec._feed(_int_struct.pack(len(frame)) + frame)
            with pytest.raises(
                ConnectionDropped, match="invalid server connect response"
            ):
                dec.pop_packet()


class TestCreate:
    def test_type(self) -> None:
        assert serialization.Create.type == 1

    def test_serialize(self) -> None:
        obj = serialization.Create("/path", b"data", _make_acl_list(), 3)
        assert obj.serialize() == (
            _write_string("/path")
            + _write_buffer(b"data")
            + _int_struct.pack(1)
            + _int_struct.pack(1)
            + _write_string("scheme")
            + _write_string("identifier")
            + _int_struct.pack(3)
        )

    def test_deserialize(self) -> None:
        body = _write_string("/path")
        assert serialization.Create.deserialize(body, 0) == (
            "/path",
            len(body),
        )


class TestDelete:
    def test_type(self) -> None:
        assert serialization.Delete.type == 2

    def test_serialize(self) -> None:
        obj = serialization.Delete("/path", 42)
        assert obj.serialize() == _write_string("/path") + _int_struct.pack(42)

    def test_deserialize(self) -> None:
        assert serialization.Delete.deserialize(b"", 0) == (True, 0)


class TestExists:
    def test_type(self) -> None:
        assert serialization.Exists.type == 3

    def test_serialize(self) -> None:
        obj = serialization.Exists("/path", None)
        assert obj.serialize() == _write_string("/path") + b"\x00"

    def test_deserialize(self) -> None:
        response = _stat_struct.pack(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
        assert serialization.Exists.deserialize(response, 0) == (
            _make_stat(),
            len(response),
        )


class TestGetData:
    def test_type(self) -> None:
        assert serialization.GetData.type == 4

    def test_serialize(self) -> None:
        obj = serialization.GetData("/path", None)
        assert obj.serialize() == _write_string("/path") + b"\x00"

    def test_deserialize(self) -> None:
        response = _write_buffer(b"data") + _stat_struct.pack(
            1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11
        )
        (data, result_stat), end = serialization.GetData.deserialize(
            response, 0
        )
        assert data == b"data"
        assert result_stat == _make_stat()
        assert end == len(response)


class TestSetData:
    def test_type(self) -> None:
        assert serialization.SetData.type == 5

    def test_serialize(self) -> None:
        obj = serialization.SetData("/path", b"data", 7)
        assert obj.serialize() == (
            _write_string("/path")
            + _write_buffer(b"data")
            + _int_struct.pack(7)
        )

    def test_deserialize(self) -> None:
        assert serialization.SetData.deserialize(
            _stat_struct.pack(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11),
            0,
        ) == (_make_stat(), _stat_struct.size)


class TestGetACL:
    def test_type(self) -> None:
        assert serialization.GetACL.type == 6

    def test_serialize(self) -> None:
        obj = serialization.GetACL("/path")
        assert obj.serialize() == _write_string("/path")

    def test_deserialize(self) -> None:
        body = (
            _int_struct.pack(1)
            + _int_struct.pack(1)
            + _write_string("scheme")
            + _write_string("identifier")
            + _stat_struct.pack(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
        )
        (acls, stat), end = serialization.GetACL.deserialize(body, 0)
        assert acls == _make_acl_list()
        assert stat == _make_stat()
        assert end == len(body)


class TestSetACL:
    def test_type(self) -> None:
        assert serialization.SetACL.type == 7

    def test_serialize(self) -> None:
        obj = serialization.SetACL("/path", _make_acl_list(), 2)
        assert obj.serialize() == (
            _write_string("/path")
            + _int_struct.pack(1)
            + _int_struct.pack(1)
            + _write_string("scheme")
            + _write_string("identifier")
            + _int_struct.pack(2)
        )

    def test_deserialize(self) -> None:
        assert serialization.SetACL.deserialize(
            _stat_struct.pack(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11),
            0,
        ) == (_make_stat(), _stat_struct.size)


class TestGetChildren:
    def test_type(self) -> None:
        assert serialization.GetChildren.type == 8

    def test_serialize(self) -> None:
        obj = serialization.GetChildren("/path", None)
        assert obj.serialize() == _write_string("/path") + b"\x00"

    def test_deserialize(self) -> None:
        body = _int_struct.pack(2) + _write_string("a") + _write_string("b")
        assert serialization.GetChildren.deserialize(body, 0) == (
            ["a", "b"],
            len(body),
        )


class TestSync:
    def test_type(self) -> None:
        assert serialization.Sync.type == 9

    def test_serialize(self) -> None:
        obj = serialization.Sync("/path")
        assert obj.serialize() == _write_string("/path")

    def test_deserialize(self) -> None:
        body = _write_string("/path")
        assert serialization.Sync.deserialize(body, 0) == ("/path", len(body))


class TestGetChildren2:
    def test_type(self) -> None:
        assert serialization.GetChildren2.type == 12

    def test_serialize(self) -> None:
        obj = serialization.GetChildren2("/path", None)
        assert obj.serialize() == _write_string("/path") + b"\x00"

    def test_deserialize(self) -> None:
        body = (
            _int_struct.pack(2)
            + _write_string("a")
            + _write_string("b")
            + _stat_struct.pack(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
        )
        (children, stat), end = serialization.GetChildren2.deserialize(body, 0)
        assert children == ["a", "b"]
        assert stat == _make_stat()
        assert end == len(body)


class TestCheckVersion:
    def test_type(self) -> None:
        assert serialization.CheckVersion.type == 13

    def test_serialize(self) -> None:
        obj = serialization.CheckVersion("/path", 99)
        assert obj.serialize() == _write_string("/path") + _int_struct.pack(99)


class TestTransaction:
    def test_type(self) -> None:
        assert serialization.Transaction.type == 14

    def test_serialize(self) -> None:
        transaction = serialization.Transaction(
            [
                serialization.Create("/path", b"data", _make_acl_list(), 3),
                serialization.Delete("/path", 1),
            ]
        )
        serialized = transaction.serialize()
        assert serialized.startswith(
            _multiheader_struct.pack(serialization.Create.type, 0, -1)
        )
        assert serialized.endswith(_multiheader_struct.pack(-1, 1, -1))
        assert _write_string("/path") in serialized

    def test_deserialize(self) -> None:
        response = (
            _multiheader_struct.pack(serialization.Create.type, 0, -1)
            + _write_string("/path")
            + _multiheader_struct.pack(serialization.Delete.type, 0, -1)
            + _multiheader_struct.pack(-1, 1, -1)
        )
        assert serialization.Transaction.deserialize(response, 0) == (
            ["/path", True],
            len(response),
        )

    def test_deserialize_all_types(self) -> None:
        response = (
            _multiheader_struct.pack(serialization.Create.type, 0, -1)
            + _write_string("/path")
            + _multiheader_struct.pack(serialization.Delete.type, 0, -1)
            + _multiheader_struct.pack(serialization.SetData.type, 0, -1)
            + _stat_struct.pack(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
            + _multiheader_struct.pack(serialization.CheckVersion.type, 0, -1)
            + _multiheader_struct.pack(-1, 0, -1)
            + _int_struct.pack(-4)
            + _multiheader_struct.pack(-1, 1, -1)
        )
        result, end = serialization.Transaction.deserialize(response, 0)
        assert end == len(response)
        assert result[0] == "/path"
        assert result[1] is True
        assert result[2] == _make_stat()
        assert result[3] is True
        assert isinstance(result[4], ZookeeperError)
        assert result[4].__class__.__name__ == "ConnectionLoss"

    def test_unchroot(self) -> None:
        class DummyClient:
            def __init__(self, chroot: str) -> None:
                self.chroot = chroot

            def unchroot(self, path: str) -> str:
                if self.chroot == path:
                    return "/"
                if path.startswith(self.chroot):
                    return path[len(self.chroot) :]
                return path

        response = ["/a/b", True, "/a/c"]
        client = DummyClient("/a")
        result = serialization.Transaction.unchroot(
            client,  # type: ignore[arg-type]
            response,  # type: ignore[arg-type]
        )
        assert result == ["/b", True, "/c"]

    def test_serialize_container_and_ttl(self) -> None:
        transaction = serialization.Transaction(
            [
                serialization.CreateContainer(
                    "/cnt", b"data", _make_acl_list(), 4
                ),
                serialization.CreateTTL(
                    "/ttl", b"data", _make_acl_list(), 5, 5000
                ),
            ]
        )
        serialized = transaction.serialize()
        assert serialized.startswith(
            _multiheader_struct.pack(serialization.CreateContainer.type, 0, -1)
        )
        assert serialized.endswith(_multiheader_struct.pack(-1, 1, -1))
        assert _write_string("/cnt") in serialized
        assert _write_string("/ttl") in serialized

    def test_deserialize_container_and_ttl(self) -> None:
        stat_bytes = _stat_struct.pack(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)
        response = (
            _multiheader_struct.pack(serialization.CreateContainer.type, 0, -1)
            + _write_string("/cnt")
            + stat_bytes
            + _multiheader_struct.pack(serialization.CreateTTL.type, 0, -1)
            + _write_string("/ttl")
            + stat_bytes
            + _multiheader_struct.pack(-1, 0, -1)
            + _int_struct.pack(-6)
            + _multiheader_struct.pack(-1, 1, -1)
        )
        result, end = serialization.Transaction.deserialize(response, 0)
        assert end == len(response)
        assert result[0] == ("/cnt", _make_stat())
        assert result[1] == ("/ttl", _make_stat())
        assert isinstance(result[2], ZookeeperError)
        assert result[2].__class__.__name__ == "UnimplementedError"

    def test_unchroot_tuples(self) -> None:
        class DummyClient:
            def __init__(self, chroot: str) -> None:
                self.chroot = chroot

            def unchroot(self, path: str) -> str:
                if self.chroot == path:
                    return "/"
                if path.startswith(self.chroot):
                    return path[len(self.chroot) :]
                return path

        response = [("/a/cnt", _make_stat()), ("/a/ttl", _make_stat()), True]
        client = DummyClient("/a")
        result = serialization.Transaction.unchroot(
            client,  # type: ignore[arg-type]
            response,  # type: ignore[arg-type]
        )
        assert result == [("/cnt", _make_stat()), ("/ttl", _make_stat()), True]


class TestCreate2:
    def test_type(self) -> None:
        assert serialization.Create2.type == 15

    def test_serialize(self) -> None:
        obj = serialization.Create2("/path", b"data", _make_acl_list(), 4)
        assert obj.serialize() == (
            _write_string("/path")
            + _write_buffer(b"data")
            + _int_struct.pack(1)
            + _int_struct.pack(1)
            + _write_string("scheme")
            + _write_string("identifier")
            + _int_struct.pack(4)
        )

    def test_deserialize(self) -> None:
        body = _write_string("/path") + _stat_struct.pack(
            1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11
        )
        (path, stat), end = serialization.Create2.deserialize(body, 0)
        assert end == len(body)
        assert path == "/path"
        assert stat == _make_stat()


class TestReconfig:
    def test_type(self) -> None:
        assert serialization.Reconfig.type == 16

    def test_serialize(self) -> None:
        obj = serialization.Reconfig("join", "leave", "members", 37)
        assert obj.serialize() == (
            _write_string("join")
            + _write_string("leave")
            + _write_string("members")
            + _long_struct.pack(37)
        )

    def test_deserialize(self) -> None:
        body = _write_buffer(b"config-data") + _stat_struct.pack(
            1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11
        )
        (data, stat), end = serialization.Reconfig.deserialize(body, 0)
        assert end == len(body)
        assert data == b"config-data"
        assert stat == _make_stat()


class TestCreateContainer:
    def test_type(self) -> None:
        assert serialization.CreateContainer.type == 19

    def test_serialize(self) -> None:
        obj = serialization.CreateContainer(
            "/cnt", b"data", _make_acl_list(), 4
        )
        assert obj.serialize() == (
            _write_string("/cnt")
            + _write_buffer(b"data")
            + _int_struct.pack(1)
            + _int_struct.pack(1)
            + _write_string("scheme")
            + _write_string("identifier")
            + _int_struct.pack(4)
        )

    def test_serialize_none_data(self) -> None:
        obj = serialization.CreateContainer("/cnt", None, _make_acl_list(), 4)
        assert obj.serialize() == (
            _write_string("/cnt")
            + _write_buffer(None)
            + _int_struct.pack(1)
            + _int_struct.pack(1)
            + _write_string("scheme")
            + _write_string("identifier")
            + _int_struct.pack(4)
        )

    def test_deserialize(self) -> None:
        body = _write_string("/cnt") + _stat_struct.pack(
            1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11
        )
        (path, stat), end = serialization.CreateContainer.deserialize(body, 0)
        assert end == len(body)
        assert path == "/cnt"
        assert stat == _make_stat()


class TestCreateTTL:
    def test_type(self) -> None:
        assert serialization.CreateTTL.type == 21

    def test_serialize(self) -> None:
        obj = serialization.CreateTTL(
            "/ttl", b"data", _make_acl_list(), 5, 10000
        )
        assert obj.serialize() == (
            _write_string("/ttl")
            + _write_buffer(b"data")
            + _int_struct.pack(1)
            + _int_struct.pack(1)
            + _write_string("scheme")
            + _write_string("identifier")
            + _int_struct.pack(5)
            + _long_struct.pack(10000)
        )

    def test_serialize_none_data(self) -> None:
        obj = serialization.CreateTTL("/ttl", None, _make_acl_list(), 5, 10000)
        assert obj.serialize() == (
            _write_string("/ttl")
            + _write_buffer(None)
            + _int_struct.pack(1)
            + _int_struct.pack(1)
            + _write_string("scheme")
            + _write_string("identifier")
            + _int_struct.pack(5)
            + _long_struct.pack(10000)
        )

    def test_deserialize(self) -> None:
        body = _write_string("/ttl") + _stat_struct.pack(
            1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11
        )
        (path, stat), end = serialization.CreateTTL.deserialize(body, 0)
        assert end == len(body)
        assert path == "/ttl"
        assert stat == _make_stat()


class TestAuth:
    def test_type(self) -> None:
        assert serialization.Auth.type == 100

    def test_serialize(self) -> None:
        obj = serialization.Auth(1, "scheme", "auth")
        assert obj.serialize() == (
            _int_struct.pack(1)
            + _write_string("scheme")
            + _write_string("auth")
        )


class TestSASL:
    def test_type(self) -> None:
        assert serialization.SASL.type == 102

    def test_serialize(self) -> None:
        obj = serialization.SASL(b"challenge")
        assert obj.serialize() == _write_buffer(b"challenge")

    def test_deserialize(self) -> None:
        challenge, offset = serialization.SASL.deserialize(
            _write_buffer(b"challenge"), 0
        )
        assert challenge == b"challenge"
        assert offset == len(_write_buffer(b"challenge"))


class TestServerPacketDeserializers:
    def test_close_deserialize(self) -> None:
        assert serialization.Close.deserialize(b"", 0) == (None, 0)

    def test_ping_response_decode(self) -> None:
        dec = framing.FrameDecoder()
        data = _reply_header_struct.pack(-2, 42, 0)
        assert dec._decode_packet(data) == serialization.PingResponse(
            zxid=42, err=0
        )

    def test_auth_response_decode(self) -> None:
        dec = framing.FrameDecoder()
        data = _reply_header_struct.pack(-4, 99, -115)
        assert dec._decode_packet(data) == serialization.AuthResponse(
            zxid=99, err=-115
        )

    def test_watch_packet_decode(self) -> None:
        dec = framing.FrameDecoder()
        data = struct.Struct("!iqiii").pack(-1, 777, 0, 3, 3) + _write_string(
            "/watched/node"
        )
        assert dec._decode_packet(data) == serialization.WatchPacket(
            zxid=777,
            type=3,
            state=3,
            path="/watched/node",
        )


class TestRemoveWatches:
    def test_type(self) -> None:
        assert serialization.RemoveWatches.type == 18

    def test_serialize(self) -> None:
        obj = serialization.RemoveWatches("/path", 3)
        assert obj.serialize() == _write_string("/path") + _int_struct.pack(3)

    def test_deserialize(self) -> None:
        assert serialization.RemoveWatches.deserialize(b"", 0) == (None, 0)


class TestAddWatch:
    def test_type(self) -> None:
        assert serialization.AddWatch.type == 106

    def test_serialize(self) -> None:
        obj = serialization.AddWatch("/path", lambda event: None, 1)
        assert obj.serialize() == _write_string("/path") + _int_struct.pack(1)

    def test_deserialize(self) -> None:
        assert serialization.AddWatch.deserialize(_int_struct.pack(0), 0) == (
            None,
            4,
        )


class TestDataclassPacketsAndFrameDecoder:
    def test_all_packets_are_slotted_dataclasses(self) -> None:
        from dataclasses import is_dataclass

        packets = [
            serialization.Close(),
            serialization.Ping(),
            serialization.Connect(0, 0, 10000, 0, b"", False),
            serialization.Create("/p", b"", _make_acl_list(), 0),
            serialization.Delete("/p", -1),
            serialization.Exists("/p", None),
            serialization.GetData("/p", None),
            serialization.SetData("/p", b"", -1),
            serialization.GetACL("/p"),
            serialization.SetACL("/p", _make_acl_list(), -1),
            serialization.GetChildren("/p", None),
            serialization.Sync("/p"),
            serialization.GetChildren2("/p", None),
            serialization.CheckVersion("/p", 0),
            serialization.Create2("/p", b"", _make_acl_list(), 0),
            serialization.CreateContainer("/p", b"", _make_acl_list(), 4),
            serialization.CreateTTL("/p", b"", _make_acl_list(), 5, 1000),
            serialization.Transaction([]),
            serialization.Reconfig(None, None, "m", -1),
            serialization.RemoveWatches("/p", 1),
            serialization.Auth(0, "digest", "u:p"),
            serialization.SASL(b"tok"),
            serialization.AddWatch("/p", lambda ev: None, 0),
            serialization.ReplyHeader(1, 2, 0),
            serialization.PingResponse(10),
            serialization.AuthResponse(10),
            serialization.WatchPacket(10, 1, 3, "/p"),
            serialization.SASLResponse(1, 10, 0, b"tok"),
            serialization.ResponsePacket(
                serialization.ReplyHeader(1, 2, 0),
                serialization.Delete("/p", -1),
                None,
                True,
                None,
            ),
        ]
        for pkt in packets:
            assert is_dataclass(pkt)
            assert hasattr(type(pkt), "__slots__")
            assert not hasattr(pkt, "__dict__")

    def test_frame_decoder_encode_and_pop_watch_packet(self) -> None:
        decoder = framing.FrameDecoder()
        encoded_ping = framing.encode_request(
            serialization.Ping(), xid=serialization.ReservedXID.PING
        )
        assert encoded_ping == _int_struct.pack(8) + _int_int_struct.pack(
            serialization.ReservedXID.PING, 11
        )

        # Build a XID.WATCH (-1) server frame
        watch_payload = (
            _reply_header_struct.pack(serialization.ReservedXID.WATCH, 555, 0)
            + _int_int_struct.pack(3, 3)
            + _write_string("/watched")
        )
        decoder._feed(_int_struct.pack(len(watch_payload)) + watch_payload)
        pkt = decoder.pop_packet()
        assert pkt == serialization.WatchPacket(
            zxid=555,
            type=3,
            state=3,
            path="/watched",
        )

    def test_frame_decoder_buffer_resets_when_drained(self) -> None:
        decoder = framing.FrameDecoder()
        f_ping = _reply_header_struct.pack(
            serialization.ReservedXID.PING, 10, 0
        )
        frame_wire = _int_struct.pack(len(f_ping)) + f_ping

        # Feed and pop far more than one buffer's worth of frames
        for _ in range(4000):
            decoder._feed(frame_wire)
            p = decoder.pop_packet()
            assert p == serialization.PingResponse(zxid=10, err=0)

        # A fully consumed fixed buffer resets cursors without reallocating
        assert decoder._head == 0
        assert decoder._tail == 0
        assert decoder._scan == 0
        assert len(decoder._buf) == decoder._initial_capacity
        assert decoder.frame_ready is False

    def test_frame_decoder_large_payload_getdata(self) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque([(serialization.GetData("/k", None), None, 1)])
        )
        decoder = framing.FrameDecoder(pop_pending=pending.popleft)
        payload_max = b"x" * framing.JUTE_MAX_BUFFER
        stat_bytes = serialization.stat_struct.pack(
            1, 2, 1000, 2000, 1, 0, 0, 0, len(payload_max), 0, 10
        )
        body = (
            _reply_header_struct.pack(1, 100, 0)
            + _write_buffer(payload_max)
            + stat_bytes
        )
        wire = _int_struct.pack(len(body)) + body

        pos = 0
        while pos < len(wire):
            buf = decoder.get_buffer()
            take = min(len(buf), len(wire) - pos)
            buf[:take] = wire[pos : pos + take]
            decoder.buffer_updated(take)
            pos += take
        pkt = decoder.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert pkt.header.xid == 1
        assert pkt.header.zxid == 100
        assert pkt.error is None
        data, stat = pkt.response
        assert data == payload_max
        assert isinstance(data, bytes)
        assert stat.version == 1

    def test_frame_decoder_releases_view_between_replies(self) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque(
                [
                    (serialization.Delete("/1", -1), None, 1),
                    (serialization.Delete("/2", -1), None, 2),
                ]
            )
        )
        decoder = framing.FrameDecoder(pop_pending=pending.popleft)
        f1 = _reply_header_struct.pack(1, 100, 0)
        wire1 = _int_struct.pack(len(f1)) + f1
        f2 = _reply_header_struct.pack(2, 101, 0)
        wire2 = _int_struct.pack(len(f2)) + f2

        decoder._feed(wire1)
        p1 = decoder.pop_packet()
        assert isinstance(p1, serialization.ResponsePacket)
        assert p1.response is True

        decoder._feed(wire2)
        p2 = decoder.pop_packet()
        assert isinstance(p2, serialization.ResponsePacket)
        assert p1.header.xid == 1
        assert p2.header.xid == 2

    def test_frame_decoder_differential_against_decode_packet(self) -> None:
        stat_b = _stat_struct.pack(*range(11))

        def make_getdata(xid: int, n: int, rng: random.Random) -> bytes:
            return (
                _reply_header_struct.pack(xid, xid * 7, 0)
                + _int_struct.pack(n)
                + rng.randbytes(n)
                + stat_b
            )

        def make_watch(path: str) -> bytes:
            p = path.encode()
            return (
                _reply_header_struct.pack(-1, 9, 0)
                + _int_struct.pack(1)
                + _int_struct.pack(3)
                + _int_struct.pack(len(p))
                + p
            )

        def make_connect(read_only: bool | None) -> bytes:
            b = _int_int_long_struct.pack(0, 30_000, 12345) + _write_buffer(
                b"secret1234567890"
            )
            if read_only is not None:
                b += b"\x01" if read_only else b"\x00"
            return b

        def make_bodies(
            rng: random.Random,
            count: int,
            sizes: list[int],
            max_payload: int,
        ) -> tuple[list[bytes], list[tuple[object, object, int]]]:
            out: list[bytes] = []
            reqs: list[tuple[object, object, int]] = []
            xid_seq = 0
            for _ in range(count):
                k = rng.random()
                if k < 0.05:
                    out.append(make_connect(rng.choice([None, False, True])))
                elif k < 0.12:
                    out.append(_reply_header_struct.pack(-2, 5, 0))
                elif k < 0.17:
                    out.append(_reply_header_struct.pack(-4, 6, 0))
                elif k < 0.25:
                    out.append(make_watch("/a/" + "b" * rng.randrange(40)))
                elif k < 0.32:
                    xid_seq += 1
                    out.append(_reply_header_struct.pack(xid_seq, 1, 0))
                    reqs.append(
                        (serialization.Delete("/d", -1), None, xid_seq)
                    )
                elif k < 0.38:
                    xid_seq += 1
                    out.append(_reply_header_struct.pack(xid_seq, 1, -101))
                    reqs.append(
                        (serialization.Exists("/e", None), None, xid_seq)
                    )
                else:
                    xid_seq += 1
                    size = min(
                        rng.choice(sizes),
                        max(0, max_payload - framing.REPLY_OVERHEAD),
                    )
                    out.append(
                        make_getdata(xid_seq, rng.randrange(size + 1), rng)
                    )
                    reqs.append(
                        (serialization.GetData("/g", None), None, xid_seq)
                    )
            return out, reqs

        def reference_decode_stream(
            stream: bytes,
            reqs: list[tuple[object, object, int]],
        ) -> list[object]:
            pos = 0
            req_idx = 0
            out: list[object] = []
            while pos < len(stream):
                (msg_len,) = _int_struct.unpack_from(stream, pos)
                pos += 4
                frame = stream[pos : pos + msg_len]
                pos += msg_len
                xid, zxid, err = _reply_header_struct.unpack_from(frame, 0)
                if xid == 0:
                    pkt: serialization.ServerPacket = (
                        serialization.Connect.deserialize(frame, 0)[0]
                    )
                elif xid == -1:
                    wtype, wstate = struct.Struct("!ii").unpack_from(frame, 16)
                    wpath, _ = serialization._read_required_string(frame, 24)
                    pkt = serialization.WatchPacket(
                        zxid=zxid, type=wtype, state=wstate, path=wpath
                    )
                elif xid == -2:
                    pkt = serialization.PingResponse(zxid=zxid, err=err)
                elif xid == -4:
                    pkt = serialization.AuthResponse(zxid=zxid, err=err)
                else:
                    req, _, exp_xid = reqs[req_idx]
                    req_idx += 1
                    assert xid == exp_xid
                    resp = None if err else req.deserialize(frame, 16)[0]
                    pkt = serialization.ResponsePacket(
                        header=serialization.ReplyHeader(xid, zxid, err),
                        request=req,
                        async_object=None,
                        response=resp,
                    )
                out.append(norm(pkt))
            return out

        def norm(pkt: serialization.ServerPacket) -> object:
            if isinstance(pkt, serialization.ResponsePacket):
                return (
                    "response",
                    pkt.header,
                    pkt.request,
                    pkt.response,
                    type(pkt.error) if pkt.error is not None else None,
                )
            return pkt

        def assert_invariants(dec: framing.FrameDecoder) -> None:
            assert dec._tail <= dec._capacity
            pos = dec._head
            while pos < dec._tail:
                assert pos < framing.READ_WINDOW
                if dec._tail - pos < 4:
                    break
                msg_len = _int_struct.unpack_from(dec._buf, pos)[0]
                if pos + 4 + msg_len > dec._tail:
                    break
                pos += 4 + msg_len

        def drain(
            dec: framing.FrameDecoder,
            out: list[object],
            rng: random.Random,
            *,
            always: bool,
        ) -> None:
            while always or rng.random() < 0.7:
                pkt = dec.pop_packet()
                if pkt is None:
                    return
                out.append(norm(pkt))

        def via_recv_into(
            dec: framing.FrameDecoder,
            stream: bytes,
            rng: random.Random,
            *,
            lazy_pop: bool,
        ) -> list[object]:
            out: list[object] = []
            pos = 0
            src = memoryview(stream)
            main: bytearray | None = None
            while pos < len(src):
                if not lazy_pop:
                    assert not dec.frame_ready
                try:
                    buf = dec.get_buffer(4096)
                except BufferError:
                    assert lazy_pop and dec.frame_ready
                    drain(dec, out, rng, always=True)
                    continue
                if main is None:
                    main = dec._buf
                take = min(
                    len(buf),
                    len(src) - pos,
                    rng.choice([1, 3, 100, 5000, 1 << 22]),
                )
                buf[:take] = src[pos : pos + take]
                dec.buffer_updated(take)
                pos += take
                assert dec._initial_capacity <= len(dec._buf) <= dec._capacity
                assert_invariants(dec)
                drain(dec, out, rng, always=not lazy_pop)
            drain(dec, out, rng, always=True)
            assert not dec.frame_ready
            assert dec._head == 0 and dec._tail == 0 and dec._scan == 0
            return out

        def via_feed(
            dec: framing.FrameDecoder,
            stream: bytes,
            rng: random.Random,
            *,
            lazy_pop: bool,
        ) -> list[object]:
            out: list[object] = []
            pos = 0
            while pos < len(stream):
                avail = dec._tail - dec._scan
                if dec._scan >= framing.READ_WINDOW:
                    drain(dec, out, rng, always=True)
                    continue
                if avail >= 4:
                    msg_len = _int_struct.unpack_from(dec._buf, dec._scan)[0]
                    max_take = max(
                        framing.READ_WINDOW - dec._tail,
                        dec._scan + 4 + msg_len - dec._tail,
                    )
                else:
                    max_take = max(
                        framing.READ_WINDOW - dec._tail,
                        dec._scan + 4 - dec._tail,
                    )
                if max_take <= 0:
                    drain(dec, out, rng, always=True)
                    continue
                n = min(rng.choice([1, 7, 4096, 65536, 262144]), max_take)
                dec._feed(stream[pos : pos + n])
                pos += n
                assert_invariants(dec)
                drain(dec, out, rng, always=not lazy_pop)
            drain(dec, out, rng, always=True)
            assert dec._initial_capacity <= len(dec._buf) <= dec._capacity
            return out

        configs = [
            (0, [0, 1, 30, 1000], 30),
            (
                300_000,
                [0, 30, 16000, 70000, 299_900, 300_000],
                30,
            ),
            (
                framing.JUTE_MAX_BUFFER,
                [0, 30, 1000, 70000, 300000, framing.JUTE_MAX_BUFFER],
                30,
            ),
            # High-count stream that repeatedly crosses READ_WINDOW
            (4096, [0, 16, 200, 1000, 4096], 600),
        ]
        saw_straddle_L = False
        for max_buffer, sizes, max_count in configs:
            seeds = 15 if max_buffer == framing.JUTE_MAX_BUFFER else 40
            if max_count > 100:
                seeds = 8
            max_payload = max_buffer + framing.REPLY_OVERHEAD
            for seed in range(seeds):
                rng = random.Random(seed)
                count = (
                    rng.randrange(300, max_count)
                    if max_count > 100
                    else rng.randrange(1, max_count)
                )
                bodies, reqs = make_bodies(rng, count, sizes, max_payload)
                stream = b"".join(_int_struct.pack(len(b)) + b for b in bodies)
                want = reference_decode_stream(stream, reqs)
                # Detect streams with a frame straddling READ_WINDOW
                off = 0
                for b in bodies:
                    end = off + 4 + len(b)
                    if off < framing.READ_WINDOW < end:
                        saw_straddle_L = True
                    off = end
                for lazy in (False, True):
                    q1 = collections.deque(reqs)
                    dec = framing.FrameDecoder(
                        max_buffer=max_buffer, pop_pending=q1.popleft
                    )
                    assert (
                        via_recv_into(dec, stream, rng, lazy_pop=lazy) == want
                    )
                    dec.reset()
                    q1.extend(reqs)
                    assert (
                        via_recv_into(dec, stream, rng, lazy_pop=lazy) == want
                    )
                    q2 = collections.deque(reqs)
                    dec_feed = framing.FrameDecoder(
                        max_buffer=max_buffer, pop_pending=q2.popleft
                    )
                    assert (
                        via_feed(dec_feed, stream, rng, lazy_pop=lazy) == want
                    )
        assert saw_straddle_L is True

    def test_frame_decoder_boundary_splits_exact_fit_and_oversize(
        self,
    ) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque(
                [
                    (serialization.Delete("/11", -1), None, 11),
                    (serialization.GetData("/12", None), None, 12),
                    (serialization.GetData("/13", None), None, 13),
                    (serialization.Delete("/14", -1), None, 14),
                ]
            )
        )
        dec = framing.FrameDecoder(max_buffer=256, pop_pending=pending.popleft)
        assert (
            dec._capacity
            == framing.READ_WINDOW + 4 + 256 + framing.REPLY_OVERHEAD
        )

        # Split 4-byte frame header across 1-byte recv_into calls
        body = _reply_header_struct.pack(11, 22, 0)
        wire = _int_struct.pack(len(body)) + body
        for byte in wire:
            buf = dec.get_buffer()
            buf[0] = byte
            dec.buffer_updated(1)
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert pkt.header == serialization.ReplyHeader(xid=11, zxid=22, err=0)
        assert pkt.response is True

        # Exact fit (n == max_buffer + REPLY_OVERHEAD) succeeds
        exact_n = 256 + framing.REPLY_OVERHEAD
        stat_b = _stat_struct.pack(1, 2, 3, 4, 1, 0, 0, 0, 256, 0, 1)
        hdr_b = _reply_header_struct.pack(12, 23, 0)
        pad_len = exact_n - len(hdr_b) - 4 - len(stat_b)
        assert pad_len == 256
        exact_body = hdr_b + _write_buffer(b"a" * pad_len) + stat_b
        assert len(exact_body) == exact_n
        dec._feed(_int_struct.pack(len(exact_body)) + exact_body)
        assert dec.frame_ready is True
        exact_pkt = dec.pop_packet()
        assert isinstance(exact_pkt, serialization.ResponsePacket)
        data, _ = exact_pkt.response
        assert data == b"a" * pad_len

        # Oversize (n == max_buffer + REPLY_OVERHEAD + 1) reports
        # ReplyTooLargeError and skips remaining bytes across reads
        over_n = exact_n + 1
        over_hdr = _reply_header_struct.pack(13, 24, 0)
        over_body = over_hdr + b"b" * (over_n - len(over_hdr))
        next_body = _reply_header_struct.pack(14, 25, 0)
        over_wire = _int_struct.pack(len(over_body)) + over_body
        next_wire = _int_struct.pack(len(next_body)) + next_body

        # Feed just 20 bytes (4B len + 16B ReplyHeader) first
        dec._feed(over_wire[:20])
        assert dec.frame_ready is True
        over_pkt = dec.pop_packet()
        assert isinstance(over_pkt, serialization.ResponsePacket)
        assert isinstance(over_pkt.error, ReplyTooLargeError)
        assert "max_buffer" in str(over_pkt.error)
        assert over_pkt.header == serialization.ReplyHeader(
            xid=13, zxid=24, err=0
        )

        # Skip the rest across multiple chunks, then decode next_wire
        rest = over_wire[20:] + next_wire
        dec._feed(rest[:100])
        assert dec.pop_packet() is None
        dec._feed(rest[100:])
        next_pkt = dec.pop_packet()
        assert isinstance(next_pkt, serialization.ResponsePacket)
        assert next_pkt.header == serialization.ReplyHeader(
            xid=14, zxid=25, err=0
        )

    def test_frame_decoder_frame_length_does_not_outlive_its_frame(
        self,
    ) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque(
                [
                    (serialization.Delete("/1", -1), None, 1),
                    (serialization.Delete("/2", -1), None, 2),
                    (serialization.Delete("/2b", -1), None, 2),
                ]
            )
        )
        dec = framing.FrameDecoder(max_buffer=256, pop_pending=pending.popleft)

        def reply_wire(xid: int, size: int) -> bytes:
            body = _reply_header_struct.pack(xid, xid, 0)
            return _int_struct.pack(size) + body + b"\x00" * (size - len(body))

        def recv(data: bytes) -> None:
            buf = dec.get_buffer()
            buf[: len(data)] = data
            dec.buffer_updated(len(data))

        small = reply_wire(2, 16)

        # A large valid frame's length must not be applied to the next frame
        large = reply_wire(1, 256 + framing.REPLY_OVERHEAD)
        recv(large[:4])
        recv(large[4:])
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert pkt.header.xid == 1
        recv(small)
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert pkt.header.xid == 2

        # Neither must the length of a frame abandoned by reset()
        recv(reply_wire(3, 200)[:14])
        assert dec.frame_ready is False
        dec.reset()
        recv(small)
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert pkt.header.xid == 2
        assert dec.frame_ready is False

    def test_frame_decoder_feed_oversize_from_non_byte_view(self) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque(
                [
                    (serialization.GetData("/1", None), None, 1),
                    (serialization.Delete("/2", -1), None, 2),
                ]
            )
        )
        dec = framing.FrameDecoder(max_buffer=256, pop_pending=pending.popleft)
        hdr = _reply_header_struct.pack(1, 1, 0)
        n = framing.READ_WINDOW + 100
        payload = bytes(i % 251 for i in range(n - len(hdr)))
        small = _reply_header_struct.pack(2, 2, 0)
        wire = (
            _int_struct.pack(n)
            + hdr
            + payload
            + _int_struct.pack(len(small))
            + small
        )

        view = memoryview(wire).cast("b")
        dec._feed(view[:1000])
        assert dec.frame_ready is True
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert isinstance(pkt.error, ReplyTooLargeError)
        assert pkt.header.xid == 1

        # Feed remaining bytes (more than READ_WINDOW) in chunks
        pos = 1000
        while pos < len(view):
            chunk = view[pos : pos + 100_000]
            dec._feed(chunk)
            pos += len(chunk)

        pkt2 = dec.pop_packet()
        assert isinstance(pkt2, serialization.ResponsePacket)
        assert pkt2.header.xid == 2
        assert dec.pop_packet() is None

    def test_frame_decoder_move_rule_and_window_sizing(self) -> None:
        dec = framing.FrameDecoder()
        dec._ensure_buffer()
        L = framing.READ_WINDOW

        # Small partial frame near L (<= MOVE_MAX) is moved to 0
        dec._head = 262_000
        dec._scan = 262_000
        dec._tail = L
        dec._buf[262_000:262_004] = _int_struct.pack(188)
        dec._frame_len = 188
        win = dec.get_buffer()
        assert dec._head == 0
        assert dec._scan == 0
        assert dec._tail == L - 262_000
        assert len(win) == L - dec._tail

        # Large partial frame near L is compacted down to 0 when growing the
        # initial buffer, and stays in place when the buffer already fits.
        dec.reset()
        dec._head = 249_600
        dec._scan = 249_600
        dec._tail = L
        full_n = 1_000_088
        dec._buf[249_600:249_604] = _int_struct.pack(full_n)
        dec._frame_len = full_n
        win = dec.get_buffer()
        assert dec._head == 0
        assert len(win) == 249_600 + 4 + full_n - L

        # When buffer already has full capacity, large partial frame near L
        # is not moved; window ends at frame end.
        dec._grow_buffer(dec._capacity)
        dec._head = 249_600
        dec._scan = 249_600
        dec._tail = L
        dec._buf[249_600:249_604] = _int_struct.pack(full_n)
        dec._frame_len = full_n
        win = dec.get_buffer()
        assert dec._head == 249_600
        assert len(win) == 249_600 + 4 + full_n - L

        # Boundary at MOVE_MAX: p == MOVE_MAX moves, p == MOVE_MAX + 1 does not
        dec.reset()
        dec._head = L - framing.MOVE_MAX
        dec._scan = L - framing.MOVE_MAX
        dec._tail = L
        dec._buf[dec._head : dec._head + 4] = _int_struct.pack(
            framing.MOVE_MAX + 100
        )
        dec._frame_len = framing.MOVE_MAX + 100
        win = dec.get_buffer()
        assert dec._head == 0
        assert dec._tail == framing.MOVE_MAX
        assert len(win) == L - framing.MOVE_MAX

        dec.reset()
        p_over = framing.MOVE_MAX + 1
        dec._head = L - p_over
        dec._scan = L - p_over
        dec._tail = L
        dec._buf[dec._head : dec._head + 4] = _int_struct.pack(p_over + 100)
        dec._frame_len = p_over + 100
        win = dec.get_buffer()
        assert dec._head == L - p_over
        assert len(win) == 104

    def test_frame_decoder_boundaries_and_oversize_errors(self) -> None:
        from unittest.mock import Mock

        # 1) msg_len 15 rejected, 16 accepted
        dec = framing.FrameDecoder(max_buffer=0)
        dec._feed(_int_struct.pack(15))
        with pytest.raises(ConnectionDropped, match="Invalid frame length"):
            _ = dec.frame_ready
        with pytest.raises(ConnectionDropped, match="Invalid frame length"):
            dec.get_buffer()
        with pytest.raises(ConnectionDropped, match="Invalid frame length"):
            dec.pop_packet()
        dec.reset()

        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque([(serialization.Delete("/p", -1), None, 1)])
        )
        dec = framing.FrameDecoder(max_buffer=0, pop_pending=pending.popleft)
        dec._feed(_int_struct.pack(16) + _reply_header_struct.pack(1, 1, 0))
        pkt16 = dec.pop_packet()
        assert isinstance(pkt16, serialization.ResponsePacket)
        assert pkt16.response is True

        # 2) max_buffer + 88 accepted, max_buffer + 89 rejected
        exact_n = 0 + framing.REPLY_OVERHEAD  # 88
        stat_b = _stat_struct.pack(*range(11))
        exact_body = (
            _reply_header_struct.pack(2, 2, 0) + _write_buffer(b"") + stat_b
        )
        assert len(exact_body) == exact_n
        pending.append((serialization.GetData("/p", None), None, 2))
        dec._feed(_int_struct.pack(exact_n) + exact_body)
        pkt88 = dec.pop_packet()
        assert isinstance(pkt88, serialization.ResponsePacket)
        assert pkt88.error is None
        assert pkt88.response[0] == b""

        over_n = exact_n + 1  # 89
        over_body = _reply_header_struct.pack(3, 3, 0) + b"x" * (over_n - 16)
        next_body = _reply_header_struct.pack(4, 4, 0)
        pending.append((serialization.GetData("/p", None), None, 3))
        pending.append((serialization.Delete("/p", -1), None, 4))
        # Deliver oversize inside READ_WINDOW + next frame in one read
        dec._feed(
            _int_struct.pack(over_n)
            + over_body
            + _int_struct.pack(16)
            + next_body
        )
        pkt_over = dec.pop_packet()
        assert isinstance(pkt_over, serialization.ResponsePacket)
        assert isinstance(pkt_over.error, ReplyTooLargeError)
        assert "max_buffer" in str(pkt_over.error)
        assert dec._skip == 0
        pkt_next = dec.pop_packet()
        assert isinstance(pkt_next, serialization.ResponsePacket)
        assert pkt_next.header.xid == 4

        # 3) Oversize with xid mismatch fails async_object before raising
        async_obj = Mock()
        pending.append((serialization.GetData("/p", None), async_obj, 99))
        bad_xid_wire = (
            _int_struct.pack(over_n)
            + _reply_header_struct.pack(5, 5, 0)
            + b"x" * (over_n - 16)
        )
        dec._feed(bad_xid_wire[:24])
        with pytest.raises(
            ConnectionDropped,
            match="^xids do not match, expected 99 received 5$",
        ) as exc_info:
            dec.pop_packet()
        async_obj.set_exception.assert_called_once()
        err = async_obj.set_exception.call_args[0][0]
        assert isinstance(err, ConnectionLoss)
        assert exc_info.value.__cause__ is err

        # 4) Oversize with reserved or negative xids -> ConnectionDropped
        for bad_xid in (0, -1, -2, -4, -99):
            dec.reset()
            wire = (
                _int_struct.pack(over_n)
                + _reply_header_struct.pack(bad_xid, 1, 0)
                + b"x" * (over_n - 16)
            )
            dec._feed(wire[:20])
            with pytest.raises(ConnectionDropped, match="Oversize frame"):
                _ = dec.frame_ready
            with pytest.raises(ConnectionDropped, match="Oversize frame"):
                dec.get_buffer()
            with pytest.raises(ConnectionDropped, match="Oversize frame"):
                dec.pop_packet()
            dec.reset()
            # Split after 4 bytes so xid arrives in second read
            dec._feed(wire[:4])
            dec._feed(wire[4:20])
            with pytest.raises(ConnectionDropped, match="Oversize frame"):
                dec.pop_packet()

    def test_frame_decoder_dispatch_errors_and_connect_readonly(self) -> None:
        from unittest.mock import Mock

        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque()
        )
        dec = framing.FrameDecoder(pop_pending=pending.popleft)

        # Connect with readOnly=True, readOnly=False, and without readOnly
        for ro_bytes, expected_ro in (
            (b"\x01", True),
            (b"\x00", False),
            (b"", False),
        ):
            body = (
                _int_int_long_struct.pack(0, 30_000, 42)
                + _write_buffer(b"")
                + ro_bytes
            )
            dec._feed(_int_struct.pack(len(body)) + body)
            pkt = dec.pop_packet()
            assert isinstance(pkt, serialization.Connect)
            assert pkt.session_id == 42
            assert pkt.read_only is expected_ro

        # Corrupt 16-byte Connect response -> ConnectionDropped
        dec._feed(_int_struct.pack(16) + _int_int_long_struct.pack(0, 1, 2))
        with pytest.raises(
            ConnectionDropped, match="invalid server connect response"
        ):
            dec.pop_packet()

        # Unknown negative xid -> ConnectionDropped
        for unknown_xid in (-3, -99):
            body = _reply_header_struct.pack(unknown_xid, 1, 0)
            dec._feed(_int_struct.pack(len(body)) + body)
            with pytest.raises(
                ConnectionDropped, match="Unknown reserved xid"
            ):
                dec.pop_packet()

        # Empty pending on positive xid -> ConnectionDropped
        body_pos = _reply_header_struct.pack(1, 1, 0)
        dec._feed(_int_struct.pack(len(body_pos)) + body_pos)
        with pytest.raises(ConnectionDropped, match="empty pending"):
            dec.pop_packet()

        # pop_pending=None on positive xid -> ConnectionDropped
        dec_no_pending = framing.FrameDecoder()
        dec_no_pending._feed(_int_struct.pack(len(body_pos)) + body_pos)
        with pytest.raises(ConnectionDropped, match="no pending queue"):
            dec_no_pending.pop_packet()

        # xid mismatch -> async_object failed with ConnectionLoss before
        # ConnectionDropped raised
        async_obj = Mock()
        pending.append((serialization.Delete("/p", -1), async_obj, 10))
        dec._feed(_int_struct.pack(16) + _reply_header_struct.pack(11, 5, 0))
        with pytest.raises(
            ConnectionDropped,
            match="^xids do not match, expected 10 received 11$",
        ) as exc_info:
            dec.pop_packet()
        async_obj.set_exception.assert_called_once()
        err = async_obj.set_exception.call_args[0][0]
        assert isinstance(err, ConnectionLoss)
        assert exc_info.value.__cause__ is err

        # Deserialize failure -> ResponsePacket.error set, next frame decodes
        a_err = Mock()
        a_ok = Mock()
        pending.append((serialization.GetData("/bad", None), a_err, 20))
        pending.append((serialization.Delete("/ok", -1), a_ok, 21))
        bad_getdata = _reply_header_struct.pack(20, 100, 0)  # missing body
        good_del = _reply_header_struct.pack(21, 101, 0)
        dec._feed(
            _int_struct.pack(len(bad_getdata))
            + bad_getdata
            + _int_struct.pack(len(good_del))
            + good_del
        )
        p_err = dec.pop_packet()
        assert isinstance(p_err, serialization.ResponsePacket)
        assert isinstance(p_err.error, MarshallingError)
        assert isinstance(p_err.error.__cause__, struct.error)
        assert p_err.response is None
        assert p_err.async_object is a_err
        p_ok = dec.pop_packet()
        assert isinstance(p_ok, serialization.ResponsePacket)
        assert p_ok.error is None
        assert p_ok.response is True
        assert p_ok.async_object is a_ok

    def test_frame_decoder_buffer_identity_and_reset(self) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque()
        )
        dec = framing.FrameDecoder(pop_pending=pending.popleft)
        # Backing buffer is allocated lazily on first get_buffer()
        assert len(dec._buf) == 0
        assert dec._view is None
        assert dec.pop_packet() is None
        dec.get_buffer()
        assert len(dec._buf) == dec._initial_capacity
        buf_id = id(dec._buf)

        def make_reply_wire(xid: int) -> bytes:
            b = _reply_header_struct.pack(xid, xid, 0)
            return _int_struct.pack(len(b)) + b

        for trigger in ("pop", "get_buffer", "feed", "reset"):
            dec.reset()
            pending.append((serialization.Delete("/p", -1), None, 1))
            dec._feed(make_reply_wire(1))
            pkt = dec.pop_packet()
            assert isinstance(pkt, serialization.ResponsePacket)
            if trigger == "pop":
                assert dec.pop_packet() is None
            elif trigger == "get_buffer":
                dec.get_buffer()
            elif trigger == "feed":
                dec._feed(b"")
            else:
                dec.reset()
            assert id(dec._buf) == buf_id

        ping_b = _reply_header_struct.pack(
            serialization.ReservedXID.PING, 1, 0
        )
        dec._feed(_int_struct.pack(len(ping_b)) + ping_b)
        assert isinstance(dec.pop_packet(), serialization.PingResponse)
        assert id(dec._buf) == buf_id

        # release() frees the backing buffer and views; decoder remains usable
        dec.release()
        assert len(dec._buf) == 0
        assert dec._view is None
        assert not hasattr(dec, "_empty_view")
        dec._feed(_int_struct.pack(len(ping_b)) + ping_b)
        assert len(dec._buf) == dec._initial_capacity
        assert isinstance(dec.pop_packet(), serialization.PingResponse)

    def test_frame_decoder_lazy_growth_and_shrink_for_large_max_buffer(
        self,
    ) -> None:
        """Large max_buffer starts at initial cap, grows, and shrinks."""
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque()
        )
        dec = framing.FrameDecoder(
            max_buffer=64 * 1024 * 1024, pop_pending=pending.popleft
        )
        # First get_buffer only allocates READ_WINDOW + MOVE_MAX (320 KiB),
        # not 64 MiB.
        dec.get_buffer()
        assert len(dec._buf) == framing.READ_WINDOW + framing.MOVE_MAX
        assert len(dec._buf) < dec._capacity

        # A 512 KiB reply triggers on-demand growth up to fit the frame.
        big_data = b"z" * (512 * 1024)
        stat_b = serialization.stat_struct.pack(
            1, 2, 3, 4, 5, 6, 7, 8, len(big_data), 0, 1
        )
        ping_b = _reply_header_struct.pack(
            serialization.ReservedXID.PING, 11, 0
        )
        ping_wire = _int_struct.pack(len(ping_b)) + ping_b

        body = _reply_header_struct.pack(1, 10, 0) + _write_buffer(big_data)
        body += stat_b
        pending.append((serialization.GetData("/big", None), None, 1))
        dec._feed(_int_struct.pack(len(body)) + body)
        assert len(dec._buf) > dec._initial_capacity
        assert len(dec._buf) <= dec._capacity
        grown_buf_id = id(dec._buf)
        grown_cap = len(dec._buf)
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert pkt.response[0] == big_data

        # Alternating small frames (e.g. pings) and large replies must not
        # shrink/reallocate the buffer (hysteresis prevents thrashing).
        for xid in range(2, 6):
            dec._feed(ping_wire)
            assert isinstance(dec.pop_packet(), serialization.PingResponse)
            assert id(dec._buf) == grown_buf_id
            assert len(dec._buf) == grown_cap

            pending.append((serialization.GetData("/big", None), None, xid))
            b = _reply_header_struct.pack(xid, 10 + xid, 0)
            b += _write_buffer(big_data) + stat_b
            dec._feed(_int_struct.pack(len(b)) + b)
            p = dec.pop_packet()
            assert isinstance(p, serialization.ResponsePacket)
            assert p.response[0] == big_data
            assert id(dec._buf) == grown_buf_id
            assert len(dec._buf) == grown_cap

        # Steady replies between MOVE_MAX (64 KiB) and _initial_capacity
        # (320 KiB) reset shrink hysteresis and keep the grown buffer.
        med_data = b"m" * (100 * 1024)
        med_stat = serialization.stat_struct.pack(
            1, 2, 3, 4, 5, 6, 7, 8, len(med_data), 0, 1
        )
        for _ in range(dec._SHRINK_HYSTERESIS - 1):
            dec._feed(ping_wire)
            assert isinstance(dec.pop_packet(), serialization.PingResponse)
        pending.append((serialization.GetData("/med", None), None, 9))
        med_body = (
            _reply_header_struct.pack(9, 19, 0)
            + _write_buffer(med_data)
            + med_stat
        )
        dec._feed(_int_struct.pack(len(med_body)) + med_body)
        med_pkt = dec.pop_packet()
        assert isinstance(med_pkt, serialization.ResponsePacket)
        assert med_pkt.response[0] == med_data
        assert dec._small_frames_since_grow == 0
        assert id(dec._buf) == grown_buf_id
        assert len(dec._buf) == grown_cap

        # Consecutive small frames below the hysteresis threshold keep the
        # grown buffer; hitting _SHRINK_HYSTERESIS shrinks back to initial.
        for _ in range(dec._SHRINK_HYSTERESIS - 1):
            dec._feed(ping_wire)
            assert isinstance(dec.pop_packet(), serialization.PingResponse)
            assert len(dec._buf) == grown_cap
        dec._feed(ping_wire)
        assert isinstance(dec.pop_packet(), serialization.PingResponse)
        assert len(dec._buf) == dec._initial_capacity

        # Growing and calling reset() shrinks back to initial immediately.
        pending.append((serialization.GetData("/big2", None), None, 10))
        body2 = _reply_header_struct.pack(10, 20, 0) + _write_buffer(big_data)
        body2 += stat_b
        dec._feed(_int_struct.pack(len(body2)) + body2)
        assert len(dec._buf) > dec._initial_capacity
        dec.reset()
        assert len(dec._buf) == dec._initial_capacity

        # Growing and calling release() drops the backing buffer directly
        # without allocating an intermediate initial-capacity bytearray.
        from unittest import mock

        pending.append((serialization.GetData("/big3", None), None, 11))
        body3 = _reply_header_struct.pack(11, 21, 0) + _write_buffer(big_data)
        body3 += stat_b
        dec._feed(_int_struct.pack(len(body3)) + body3)
        assert len(dec._buf) > dec._initial_capacity
        with mock.patch.object(
            framing.FrameDecoder,
            "_shrink_to_initial",
            side_effect=AssertionError("must not shrink"),
        ):
            dec.release()
        assert len(dec._buf) == 0
        assert dec._view is None
        assert not hasattr(dec, "_empty_view")
        assert dec._small_frames_since_grow == 0

    def test_frame_decoder_short_or_negative_length_rejected(self) -> None:
        for bad_len in (-1, 0, 15):
            bad_hdr = _int_struct.pack(bad_len)
            d1 = framing.FrameDecoder()
            d1._feed(bad_hdr)
            with pytest.raises(
                ConnectionDropped, match="Invalid frame length"
            ):
                d1.pop_packet()

            d2 = framing.FrameDecoder()
            mv = d2.get_buffer()
            mv[:4] = bad_hdr
            # buffer_updated defers header validation until inspection
            d2.buffer_updated(4)
            with pytest.raises(
                ConnectionDropped, match="Invalid frame length"
            ):
                _ = d2.frame_ready
            with pytest.raises(
                ConnectionDropped, match="Invalid frame length"
            ):
                d2.get_buffer()
            with pytest.raises(
                ConnectionDropped, match="Invalid frame length"
            ):
                d2.pop_packet()

    def test_frame_decoder_coalesced_connect_sasl_reply_transitions(
        self,
    ) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque(
                [
                    (serialization.SASL(b"t"), None, 1),
                    (serialization.Delete("/p", -1), None, 2),
                ]
            )
        )
        dec = framing.FrameDecoder(pop_pending=pending.popleft)
        conn_body = (
            _int_int_long_struct.pack(0, 30_000, 999)
            + _write_buffer(b"secret1234567890")
            + b"\x00"
        )
        sasl_body = _reply_header_struct.pack(1, 10, 0) + _write_buffer(
            b"challenge"
        )
        rep_body = _reply_header_struct.pack(2, 11, 0)
        coalesced = (
            _int_struct.pack(len(conn_body))
            + conn_body
            + _int_struct.pack(len(sasl_body))
            + sasl_body
            + _int_struct.pack(len(rep_body))
            + rep_body
        )

        mv = dec.get_buffer()
        mv[: len(coalesced)] = coalesced
        dec.buffer_updated(len(coalesced))

        p1 = dec.pop_packet()
        assert isinstance(p1, serialization.Connect)
        assert p1.session_id == 999

        p2 = dec.pop_packet()
        assert isinstance(p2, serialization.SASLResponse)
        assert p2.challenge == b"challenge"

        p3 = dec.pop_packet()
        assert isinstance(p3, serialization.ResponsePacket)
        assert p3.header.xid == 2
        assert dec.frame_ready is False

    def test_frame_decoder_sizehint_and_buffer_updated_edges(self) -> None:
        dec = framing.FrameDecoder(max_buffer=256)
        buf = dec.get_buffer(8192)
        assert len(buf) == framing.READ_WINDOW

        # buffer_updated(0) is a no-op
        dec.buffer_updated(0)
        assert dec._tail == 0

        with pytest.raises(ValueError, match="non-negative"):
            dec.buffer_updated(-1)

        with pytest.raises(ValueError, match="main frame buffer capacity"):
            dec.buffer_updated(dec._capacity + 1)

    def test_frame_decoder_get_buffer_raises_when_full_unpopped(self) -> None:
        # 1) Complete frames filling up to READ_WINDOW
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque()
        )
        dec = framing.FrameDecoder(max_buffer=256, pop_pending=pending.popleft)
        hdr = _reply_header_struct.pack(1, 1, 0)
        n = 256
        frame = _int_struct.pack(n) + hdr + b"\x00" * (n - len(hdr))
        # Feed until READ_WINDOW is reached (frame size 260)
        while dec._tail + len(frame) <= framing.READ_WINDOW:
            pending.append((serialization.Delete("/p", -1), None, 1))
            dec._feed(frame)
        # Fill past READ_WINDOW with another frame straddling L
        rem = framing.READ_WINDOW - dec._tail
        if rem > 0:
            pending.append((serialization.Delete("/p", -1), None, 2))
            dec._feed(
                _int_struct.pack(256)
                + _reply_header_struct.pack(2, 2, 0)
                + b"\x00" * (256 - len(hdr))
            )
        assert dec.frame_ready is True
        with pytest.raises(BufferError, match="pop frames"):
            dec.get_buffer()
        while dec.pop_packet() is not None:
            pass

        # 2) Oversize frame with >= 20 bytes buffered must be popped first
        pending.append((serialization.GetData("/p", None), None, 1))
        over_n = 256 + framing.REPLY_OVERHEAD + 50
        over_wire = (
            _int_struct.pack(over_n) + hdr + b"\x00" * (over_n - len(hdr))
        )
        dec._feed(over_wire[:40])
        assert dec.frame_ready is True
        with pytest.raises(BufferError, match="pop frames"):
            dec.get_buffer()
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert isinstance(pkt.error, ReplyTooLargeError)

    def test_frame_decoder_oversize_waits_for_header(self) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque([(serialization.GetData("/p", None), None, 7)])
        )
        dec = framing.FrameDecoder(max_buffer=256, pop_pending=pending.popleft)
        over_n = 256 + framing.REPLY_OVERHEAD + 32
        buf = dec.get_buffer()
        buf[:4] = _int_struct.pack(over_n)
        dec.buffer_updated(4)
        assert dec.frame_ready is False

        buf2 = dec.get_buffer()
        hdr = _reply_header_struct.pack(7, 8, 0)
        buf2[: len(hdr)] = hdr
        dec.buffer_updated(len(hdr))
        assert dec.frame_ready is True
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert isinstance(pkt.error, ReplyTooLargeError)
        assert dec._skip == over_n - len(hdr)

    def test_frame_decoder_pop_packet_decode_error_releases_view(
        self,
    ) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque(
                [
                    (serialization.SASL(b"tok"), None, 1),
                    (serialization.Delete("/9", -1), None, 9),
                ]
            )
        )
        dec = framing.FrameDecoder(pop_pending=pending.popleft)
        # 16-byte SASL err=0 frame missing challenge triggers struct.error
        bad_body = _reply_header_struct.pack(1, 2, 0)
        bad_wire = _int_struct.pack(len(bad_body)) + bad_body
        good_body = _reply_header_struct.pack(9, 10, 0)
        good_wire = _int_struct.pack(len(good_body)) + good_body
        dec._feed(bad_wire + good_wire)

        with pytest.raises(
            ConnectionDropped, match="invalid server SASL response"
        ):
            dec.pop_packet()

        assert dec._frame_len == -1
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert pkt.header == serialization.ReplyHeader(xid=9, zxid=10, err=0)
        assert dec._head == 0 and dec._tail == 0

    def test_frame_decoder_malformed_watch_and_oversize_sasl(self) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque()
        )
        dec = framing.FrameDecoder(max_buffer=256, pop_pending=pending.popleft)

        # 1) Truncated WATCH frame (16 bytes < 24-byte watch header)
        short_watch = _reply_header_struct.pack(-1, 1, 0)
        dec._feed(_int_struct.pack(len(short_watch)) + short_watch)
        with pytest.raises(
            ConnectionDropped, match="invalid server watch packet"
        ):
            dec.pop_packet()

        # 2) WATCH frame with invalid UTF-8 path bytes -> ConnectionDropped
        bad_path = b"\xff\xfe"
        bad_watch = (
            _reply_header_struct.pack(-1, 2, 0)
            + _int_int_struct.pack(1, 3)
            + _int_struct.pack(len(bad_path))
            + bad_path
        )
        dec._feed(_int_struct.pack(len(bad_watch)) + bad_watch)
        with pytest.raises(
            ConnectionDropped, match="invalid server watch packet"
        ):
            dec.pop_packet()

        # 3) Oversize reply for pending SASL request -> ConnectionDropped
        over_n = 256 + framing.REPLY_OVERHEAD + 10
        pending.append((serialization.SASL(b"tok"), None, 12))
        over_sasl = (
            _int_struct.pack(over_n)
            + _reply_header_struct.pack(12, 3, 0)
            + b"x" * (over_n - 16)
        )
        dec._feed(over_sasl[:32])
        with pytest.raises(ConnectionDropped, match="Oversize SASL reply"):
            dec.pop_packet()

    def test_frame_decoder_rejects_frame_length_mismatch(self) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque()
        )
        dec = framing.FrameDecoder(
            max_buffer=4096, pop_pending=pending.popleft
        )
        stat = _stat_struct.pack(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11)

        def feed(body: bytes) -> None:
            dec._feed(_int_struct.pack(len(body)) + body)

        # Overstated field lengths fail immediately via bounds checks in
        # _read_required_string / _read_buffer; later frames still decode.
        overstated_replies = [
            (
                serialization.Create("/p", b"", [], 0),
                _int_struct.pack(10) + b"/p",
                "Truncated string",
            ),
            (
                serialization.GetChildren("/p", None),
                _int_struct.pack(2) + _write_string("a") + _int_struct.pack(5),
                "Truncated string",
            ),
            (
                serialization.GetData("/p", None),
                _int_struct.pack(10) + b"ab",
                "Truncated buffer",
            ),
        ]
        for xid, (request, body, match) in enumerate(
            overstated_replies, start=1
        ):
            pending.append((request, None, xid))
            feed(_reply_header_struct.pack(xid, 1, 0) + body)
            pkt = dec.pop_packet()
            assert isinstance(pkt, serialization.ResponsePacket)
            assert isinstance(pkt.error, MarshallingError)
            assert match in str(pkt.error)

        # Understated field lengths leave trailing bytes and fail only that
        # request; later frames still decode.
        understated_body = _int_struct.pack(1) + b"/p" + stat
        pending.append((serialization.Create2("/p", b"", [], 0), None, 4))
        feed(_reply_header_struct.pack(4, 1, 0) + understated_body)
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert isinstance(pkt.error, MarshallingError)
        assert f"of {16 + len(understated_body)} bytes" in str(pkt.error)

        pending.append((serialization.Exists("/p", None), None, 9))
        feed(_reply_header_struct.pack(9, 1, 0) + stat)
        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert pkt.error is None
        assert pkt.response == _make_stat()

        # Watch, SASL and connect frames have no request to fail: the
        # connection is dropped on both truncated and trailing-byte payloads.
        feed(
            _reply_header_struct.pack(-1, 1, 0)
            + _int_int_struct.pack(1, 3)
            + _int_struct.pack(10)
            + b"/p"
        )
        with pytest.raises(
            ConnectionDropped, match="invalid server watch packet"
        ):
            dec.pop_packet()

        feed(
            _reply_header_struct.pack(-1, 1, 0)
            + _int_int_struct.pack(1, 3)
            + _write_string("/p")
            + b"junk"
        )
        with pytest.raises(
            ConnectionDropped, match="invalid server watch packet: parsed"
        ):
            dec.pop_packet()

        pending.append((serialization.SASL(b"tok"), None, 10))
        feed(_reply_header_struct.pack(10, 1, 0) + _int_struct.pack(8) + b"ch")
        with pytest.raises(
            ConnectionDropped, match="invalid server SASL response"
        ):
            dec.pop_packet()

        pending.append((serialization.SASL(b"tok"), None, 11))
        feed(
            _reply_header_struct.pack(11, 1, 0)
            + _write_buffer(b"ch")
            + b"junk"
        )
        with pytest.raises(
            ConnectionDropped, match="invalid server SASL response: parsed"
        ):
            dec.pop_packet()

        connect = _int_int_long_struct.pack(0, 10000, 7) + _write_buffer(b"pw")
        feed(connect + b"\x01" + b"junk")
        with pytest.raises(
            ConnectionDropped, match="invalid server connect response: parsed"
        ):
            dec.pop_packet()

        # The optional trailing read-only byte may be absent.
        feed(connect)
        pkt = dec.pop_packet()
        assert pkt == serialization.Connect(0, 0, 10000, 7, b"pw", False)

    def test_frame_decoder_feed_never_grows_buffer(self) -> None:
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque(
                (serialization.Delete("/p", -1), None, 1) for _ in range(1500)
            )
        )
        dec = framing.FrameDecoder(max_buffer=256, pop_pending=pending.popleft)
        orig_cap = dec._capacity
        body = _reply_header_struct.pack(1, 2, 0) + b"x" * 200
        frame = _int_struct.pack(len(body)) + body
        burst = frame * 1500
        assert len(burst) > framing.READ_WINDOW

        with pytest.raises(BufferError, match="pop frames"):
            dec._feed(burst)
        assert len(dec._buf) == orig_cap

        while dec.pop_packet() is not None:
            pass
        dec.reset()
        assert len(dec._buf) == orig_cap

    def test_coalesced_valid_reply_preceding_corrupt_header_is_delivered(
        self,
    ) -> None:
        """Corrupt trailing header does not discard earlier valid reply."""
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque(
                [
                    (serialization.Create("/a", b"", [], 0), "res1", 1),
                    (serialization.Create("/b", b"", [], 0), "res2", 2),
                ]
            )
        )
        dec = framing.FrameDecoder(max_buffer=256, pop_pending=pending.popleft)

        # 1. Valid Create reply coalesced with msg_len < 16 corrupt header.
        valid_body = _reply_header_struct.pack(1, 10, 0) + _write_string("/a")
        valid_frame = _int_struct.pack(len(valid_body)) + valid_body
        corrupt_short = _int_struct.pack(4) + b"\x00" * 4

        buf = dec.get_buffer()
        coalesced = valid_frame + corrupt_short
        buf[: len(coalesced)] = coalesced
        dec.buffer_updated(len(coalesced))

        # Requesting a buffer before popping valid frames raises BufferError
        with pytest.raises(BufferError, match="pop frames"):
            dec.get_buffer()

        pkt = dec.pop_packet()
        assert isinstance(pkt, serialization.ResponsePacket)
        assert pkt.response == "/a"
        assert pkt.async_object == "res1"

        with pytest.raises(ConnectionDropped, match="Invalid frame length"):
            dec.pop_packet()

        # 2. Valid Create reply coalesced with oversize non-request xid (-1).
        dec.reset()
        valid_body2 = _reply_header_struct.pack(2, 11, 0) + _write_string("/b")
        valid_frame2 = _int_struct.pack(len(valid_body2)) + valid_body2
        oversize_watch = _int_struct.pack(1024) + _int_struct.pack(-1)

        buf = dec.get_buffer()
        coalesced2 = valid_frame2 + oversize_watch
        buf[: len(coalesced2)] = coalesced2
        dec.buffer_updated(len(coalesced2))

        pkt2 = dec.pop_packet()
        assert isinstance(pkt2, serialization.ResponsePacket)
        assert pkt2.response == "/b"
        assert pkt2.async_object == "res2"

        with pytest.raises(ConnectionDropped, match="Oversize frame length"):
            dec.pop_packet()

    def test_malformed_wire_fields_and_null_counts(self) -> None:
        """Negative lengths, null watch paths, counts, and bad multiheaders."""
        from kazoo.exceptions import MarshallingError, SystemZookeeperError

        stat_bytes = _stat_struct.pack(1, 2, 3, 4, 1, 0, 0, 0, 0, 0, 0)
        dec = framing.FrameDecoder(max_buffer=4096)

        # 1. WatchPacket with path length -1 or -2 -> ConnectionDropped
        for bad_len in (-1, -2):
            watch_body = (
                _reply_header_struct.pack(-1, 5, 0)
                + _int_int_struct.pack(1, 3)
                + _int_struct.pack(bad_len)
            )
            dec._feed(_int_struct.pack(len(watch_body)) + watch_body)
            with pytest.raises(
                ConnectionDropped, match="invalid server watch packet"
            ):
                dec.pop_packet()

        # 2. GetACL & GetChildren2 with count == -1 unpack stat -> ([], stat)
        acls_res, end = serialization.GetACL.deserialize(
            _int_struct.pack(-1) + stat_bytes, 0
        )
        assert isinstance(acls_res, tuple)
        assert acls_res[0] == []
        assert acls_res[1].czxid == 1
        assert end == 4 + len(stat_bytes)

        ch2_res, end2 = serialization.GetChildren2.deserialize(
            _int_struct.pack(-1) + stat_bytes, 0
        )
        assert isinstance(ch2_res, tuple)
        assert ch2_res[0] == []
        assert ch2_res[1].czxid == 1
        assert end2 == 4 + len(stat_bytes)

        # count == -2 raises MarshallingError
        for cls in (
            serialization.GetACL,
            serialization.GetChildren,
            serialization.GetChildren2,
        ):
            with pytest.raises(MarshallingError):
                cls.deserialize(_int_struct.pack(-2) + stat_bytes, 0)

        # 3. Transaction: "" path kept, unknown err -> SystemZookeeperError,
        # done=2 and unknown op_type -> MarshallingError
        tx_ok = (
            serialization.multiheader_struct.pack(
                serialization.Create.type, 0, -1
            )
            + _int_struct.pack(0)
            + serialization.multiheader_struct.pack(-1, 0, -1)
            + _int_struct.pack(-999)
            + serialization.multiheader_struct.pack(-1, 1, -1)
        )
        results, _ = serialization.Transaction.deserialize(tx_ok, 0)
        assert results[0] == ""
        assert isinstance(results[1], SystemZookeeperError)

        tx_bad_done = serialization.multiheader_struct.pack(-1, 2, -1)
        with pytest.raises(MarshallingError, match="done flag"):
            serialization.Transaction.deserialize(tx_bad_done, 0)

        tx_bad_op = serialization.multiheader_struct.pack(
            999, 0, -1
        ) + serialization.multiheader_struct.pack(-1, 1, -1)
        with pytest.raises(MarshallingError, match="Unknown transaction"):
            serialization.Transaction.deserialize(tx_bad_op, 0)

    def test_deferred_oversize_control_frame_flagged_immediately(self) -> None:
        """Coalesced oversize xid<=0 raises right after frame 1."""
        dec = framing.FrameDecoder(max_buffer=64)
        # Valid PingResponse (16-byte payload) followed by 8 bytes of an
        # oversize Watch frame (length > max_payload, xid = -1).
        frame1_body = _reply_header_struct.pack(-2, 1, 0)
        frame1 = _int_struct.pack(len(frame1_body)) + frame1_body
        oversize_partial = _int_int_struct.pack(1024, -1)

        dec._feed(frame1 + oversize_partial)
        pkt1 = dec.pop_packet()
        assert isinstance(pkt1, serialization.PingResponse)

        # Immediately after popping frame 1, only 8 bytes of frame 2 exist
        # (< 20), yet frame_ready, get_buffer, and pop_packet must reject it.
        with pytest.raises(ConnectionDropped, match="non-request xid -1"):
            _ = dec.frame_ready
        with pytest.raises(ConnectionDropped, match="non-request xid -1"):
            dec.get_buffer()
        with pytest.raises(ConnectionDropped, match="non-request xid -1"):
            dec.pop_packet()

    def test_add_watch_deserialize_rejects_short_buffer(self) -> None:
        """AddWatch.deserialize validates 4-byte response length."""
        with pytest.raises(struct.error):
            serialization.AddWatch.deserialize(b"", 0)
        with pytest.raises(struct.error):
            serialization.AddWatch.deserialize(b"\x00\x00", 0)
        res, offset = serialization.AddWatch.deserialize(
            _int_struct.pack(0), 0
        )
        assert res is None
        assert offset == 4
        with pytest.raises(serialization.MarshallingError):
            serialization.AddWatch.deserialize(_int_struct.pack(1), 0)

    def test_serialize_into_parity_with_serialize(self) -> None:
        """_serialize_into matches serialize() across all requests."""
        acls = _make_acl_list()
        requests = [
            serialization.Close(),
            serialization.Ping(),
            serialization.Connect(0, 1, 10000, 42, b"pw", True),
            serialization.Create("/a", b"data", acls, 1),
            serialization.Create2("/a", b"data", acls, 1),
            serialization.CreateContainer("/a", None, acls, 0),
            serialization.CreateTTL("/a", b"x", acls, 5, 5000),
            serialization.Delete("/a", 2),
            serialization.Exists("/a", None),
            serialization.GetData("/a", lambda ev: None),
            serialization.SetData("/a", b"new", 3),
            serialization.GetACL("/a"),
            serialization.SetACL("/a", acls, 1),
            serialization.GetChildren("/a", None),
            serialization.GetChildren2("/a", lambda ev: None),
            serialization.Sync("/a"),
            serialization.CheckVersion("/a", 4),
            serialization.Transaction(
                [
                    serialization.Create("/t", b"v", acls, 0),
                    serialization.SetData("/t", b"v2", -1),
                    serialization.CheckVersion("/t", 1),
                    serialization.Delete("/t", -1),
                ]
            ),
            serialization.Reconfig("j", "l", None, 9),
            serialization.RemoveWatches("/a", 1),
            serialization.Auth(0, "digest", "u:p"),
            serialization.SASL(b"tok"),
            serialization.AddWatch("/a", lambda ev: None, 0),
        ]
        for req in requests:
            buf = bytearray()
            req._serialize_into(buf)
            assert bytes(buf) == bytes(req.serialize()), type(req).__name__
            xid = None if req.type is None else 7
            encoded = framing.encode_request(req, xid)
            expected_body = (
                (_int_struct.pack(xid) if xid is not None else b"")
                + (_int_struct.pack(req.type) if req.type is not None else b"")
                + bytes(req.serialize())
            )
            assert (
                encoded == _int_struct.pack(len(expected_body)) + expected_body
            )
            direct_buf = bytearray()
            framing.encode_request_into(direct_buf, req, xid)
            assert bytes(direct_buf) == encoded

    def test_encode_request_into_rejects_mismatched_xid_and_type(self) -> None:
        """encode_request_into rejects mismatched xid and request.type."""
        buf = bytearray(b"prefix")
        connect = serialization.Connect(0, 0, 10000, 0, b"", False)
        with pytest.raises(ValueError, match="mismatched xid"):
            framing.encode_request_into(buf, connect, xid=1)
        assert bytes(buf) == b"prefix"

        getdata = serialization.GetData("/a", None)
        with pytest.raises(ValueError, match="mismatched xid"):
            framing.encode_request_into(buf, getdata, xid=None)
        assert bytes(buf) == b"prefix"

    def test_jute_max_buffer_defined_in_framing(self) -> None:
        assert framing.JUTE_MAX_BUFFER == 0xFFFFF
        assert not hasattr(serialization, "JUTE_MAX_BUFFER")
        assert not hasattr(framing.FrameDecoder, "encode_request")
        assert not hasattr(framing.FrameDecoder, "encode_request_into")

    def test_corrupt_huge_counts_rejected_upfront(self) -> None:
        """Huge corrupt list counts fail immediately without looping."""
        huge = _int_struct.pack(0x7FFFFFFF) + b"\x00" * 100
        with pytest.raises(MarshallingError, match="Truncated string list"):
            serialization.GetChildren.deserialize(huge, 0)
        with pytest.raises(MarshallingError, match="Truncated string list"):
            serialization.GetChildren2.deserialize(huge, 0)
        with pytest.raises(MarshallingError, match="Truncated ACL list"):
            serialization.GetACL.deserialize(huge, 0)

    def test_encode_request_into_rolls_back_partial_frame_on_error(
        self,
    ) -> None:
        """encode_request_into rolls back partial bytes on error."""
        good = serialization.GetData("/ok", None)
        bad = serialization.SetACL("/bad", [object()], -1)  # type: ignore[list-item]

        buf = bytearray()
        framing.encode_request_into(buf, good, xid=1)
        good_bytes = bytes(buf)
        assert len(good_bytes) > 0

        with pytest.raises(AttributeError):
            framing.encode_request_into(buf, bad, xid=2)

        assert bytes(buf) == good_bytes

    def test_protocol_credential_fields_omitted_from_repr(self) -> None:
        """Credential and challenge fields are hidden from repr()."""
        from kazoo.protocol.sasl import SASLConfig

        secret_str = "super-secret-password"
        secret_bytes = b"super-secret-bytes"

        sasl_cfg = SASLConfig(
            mechanism="DIGEST-MD5",
            username="alice",
            password=secret_str,
            extra_options=(("keytab_secret", secret_str),),
        )
        connect = serialization.Connect(0, 0, 10000, 1, secret_bytes, False)
        auth = serialization.Auth(0, "digest", f"alice:{secret_str}")
        sasl_req = serialization.SASL(secret_bytes)
        sasl_resp = serialization.SASLResponse(1, 2, 0, secret_bytes)

        for obj in (sasl_cfg, connect, auth, sasl_req, sasl_resp):
            rendered = repr(obj)
            assert secret_str not in rendered
            assert secret_bytes.decode() not in rendered

        assert "extra_options" not in repr(sasl_cfg)
        assert sasl_cfg.password == secret_str
        assert sasl_cfg.extra_options == (("keytab_secret", secret_str),)
        assert connect.passwd == secret_bytes
        assert auth.auth == f"alice:{secret_str}"
        assert sasl_req.challenge == secret_bytes
        assert sasl_resp.challenge == secret_bytes

    def test_frame_decoder_wraps_decode_errors_in_marshalling_error(
        self,
    ) -> None:
        """Malformed normal replies wrap struct/UnicodeDecode errors."""
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque()
        )
        dec = framing.FrameDecoder(pop_pending=pending.popleft)

        # Truncated reply -> MarshallingError caused by struct.error
        pending.append((serialization.GetData("/p", None), None, 1))
        trunc_body = _reply_header_struct.pack(1, 10, 0) + b"\x00\x00"
        dec._feed(_int_struct.pack(len(trunc_body)) + trunc_body)
        pkt_trunc = dec.pop_packet()
        assert isinstance(pkt_trunc, serialization.ResponsePacket)
        assert isinstance(pkt_trunc.error, MarshallingError)
        assert isinstance(pkt_trunc.error.__cause__, struct.error)

        # Invalid UTF-8 string in Create reply -> MarshallingError caused by
        # UnicodeDecodeError
        pending.append((serialization.Create("/p", b"", [], 0), None, 2))
        bad_utf8 = _reply_header_struct.pack(2, 11, 0) + _write_buffer(
            b"\xff\xfe"
        )
        dec._feed(_int_struct.pack(len(bad_utf8)) + bad_utf8)
        pkt_utf8 = dec.pop_packet()
        assert isinstance(pkt_utf8, serialization.ResponsePacket)
        assert isinstance(pkt_utf8.error, MarshallingError)
        assert isinstance(pkt_utf8.error.__cause__, UnicodeDecodeError)

    def test_frame_decoder_rejects_trailing_bytes_on_bodyless_frames(
        self,
    ) -> None:
        """Bodyless frames must be exactly 16 bytes."""
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque()
        )
        dec = framing.FrameDecoder(pop_pending=pending.popleft)

        # PingResponse with trailing byte -> ConnectionDropped
        bad_ping = (
            _reply_header_struct.pack(serialization.ReservedXID.PING, 1, 0)
            + b"\x00"
        )
        dec._feed(_int_struct.pack(len(bad_ping)) + bad_ping)
        with pytest.raises(
            ConnectionDropped, match="invalid server ping response"
        ):
            dec.pop_packet()

        # AuthResponse with trailing byte -> ConnectionDropped
        bad_auth = (
            _reply_header_struct.pack(serialization.ReservedXID.AUTH, 2, 0)
            + b"\x00"
        )
        dec._feed(_int_struct.pack(len(bad_auth)) + bad_auth)
        with pytest.raises(
            ConnectionDropped, match="invalid server auth response"
        ):
            dec.pop_packet()

        # Error SASLResponse with 20-byte SetSASLResponse(null) body (-1)
        # (emitted by Apache ZooKeeper 3.5-3.9+ processSasl() on SaslException)
        # must preserve the ZooKeeper error instead of dropping the connection.
        pending.append((serialization.SASL(b"tok"), None, 3))
        sasl_err_null = _reply_header_struct.pack(
            3, 3, -115
        ) + _int_struct.pack(-1)
        dec._feed(_int_struct.pack(len(sasl_err_null)) + sasl_err_null)
        pkt = dec.pop_packet()
        assert pkt == serialization.SASLResponse(
            xid=3, zxid=3, err=-115, challenge=None
        )

        # Also accept 20-byte SessionClosedRequireSaslError (-124) and bare
        # 16-byte SASL error replies.
        pending.append((serialization.SASL(b"tok"), None, 4))
        sasl_err_req = _reply_header_struct.pack(
            4, 4, -124
        ) + _int_struct.pack(-1)
        dec._feed(_int_struct.pack(len(sasl_err_req)) + sasl_err_req)
        assert dec.pop_packet() == serialization.SASLResponse(
            xid=4, zxid=4, err=-124, challenge=None
        )

        pending.append((serialization.SASL(b"tok"), None, 5))
        sasl_err_bare = _reply_header_struct.pack(5, 5, -115)
        dec._feed(_int_struct.pack(len(sasl_err_bare)) + sasl_err_bare)
        assert dec.pop_packet() == serialization.SASLResponse(
            xid=5, zxid=5, err=-115, challenge=None
        )

    def test_frame_decoder_normal_error_reply_with_trailing_body(self) -> None:
        """Normal err != 0 replies with trailing bytes keep the ZK error."""
        import logging
        from unittest.mock import Mock

        from kazoo.protocol.session import (
            PacketRouter,
            RequestManager,
            WatcherManager,
        )
        from kazoo.protocol.statemachine import Connected

        async_create = Mock()
        async_next = Mock()
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque(
                [
                    (
                        serialization.Create("/exists", b"v", [], 0),
                        async_create,
                        1,
                    ),
                    (serialization.Delete("/other", -1), async_next, 2),
                ]
            )
        )
        dec = framing.FrameDecoder(pop_pending=pending.popleft)

        # 16 + N byte Create reply carrying err = NodeExists (-110) and a
        # serialized CreateResponse body, followed by a normal Delete reply.
        err_body = _reply_header_struct.pack(
            1, 10, NodeExistsError.code
        ) + _write_string("/exists")
        next_body = _reply_header_struct.pack(2, 11, 0)
        dec._feed(
            _int_struct.pack(len(err_body))
            + err_body
            + _int_struct.pack(len(next_body))
            + next_body
        )

        pkt_err = dec.pop_packet()
        assert isinstance(pkt_err, serialization.ResponsePacket)
        assert pkt_err.error is None
        assert pkt_err.header == serialization.ReplyHeader(
            xid=1, zxid=10, err=NodeExistsError.code
        )
        assert pkt_err.response is None

        pkt_next = dec.pop_packet()
        assert isinstance(pkt_next, serialization.ResponsePacket)
        assert pkt_next.error is None
        assert pkt_next.header == serialization.ReplyHeader(
            xid=2, zxid=11, err=0
        )
        assert pkt_next.response is True

        # Route both packets through PacketRouter to confirm the first fails
        # with NodeExistsError and the second resolves cleanly.
        router = PacketRouter(
            requests=RequestManager(lock=threading.Lock()),
            watchers=WatcherManager(),
            logger=logging.getLogger(__name__),
            get_state=lambda: Connected(host="127.0.0.1", port=2181),
            set_last_zxid=lambda _: None,
            unchroot=lambda p: p,
            emit_event=lambda _: None,
            dispatch_watch=lambda _: None,
        )
        router.read_response(pkt_err)
        async_create.set_exception.assert_called_once()
        assert isinstance(
            async_create.set_exception.call_args[0][0], NodeExistsError
        )
        router.read_response(pkt_next)
        async_next.set.assert_called_once_with(True)

    def test_frame_decoder_feed_releases_pre_cast_memoryview(self) -> None:
        """_feed releases both raw and cast views for non-'B' buffers."""
        import array

        dec = framing.FrameDecoder()
        ping_body = _reply_header_struct.pack(
            serialization.ReservedXID.PING, 7, 0
        )
        wire = _int_struct.pack(len(ping_body)) + ping_body
        assert len(wire) % 2 == 0
        arr = array.array("H")
        arr.frombytes(wire)
        dec._feed(arr)  # type: ignore[arg-type]
        assert dec.pop_packet() == serialization.PingResponse(zxid=7, err=0)
        # Resizing fails with BufferError if the pre-cast memoryview leaked.
        arr.append(0)

    def test_frame_decoder_releasing_get_buffer_in_with_block_is_safe(
        self,
    ) -> None:
        """Releasing get_buffer() in a with-block does not break decoder."""
        pending: collections.deque[tuple[object, object, int]] = (
            collections.deque()
        )
        dec = framing.FrameDecoder(max_buffer=64, pop_pending=pending.popleft)
        ping_b = _reply_header_struct.pack(
            serialization.ReservedXID.PING, 1, 0
        )
        ping_wire = _int_struct.pack(len(ping_b)) + ping_b

        # Empty state: releasing returned buffer in `with` block must not
        # break subsequent calls.
        with dec.get_buffer() as buf:
            buf[: len(ping_wire)] = ping_wire
            dec.buffer_updated(len(ping_wire))
        assert isinstance(dec.pop_packet(), serialization.PingResponse)

        # Oversize skip state: releasing skip buffer in `with` block must also
        # leave decoder healthy.
        pending.append((serialization.GetData("/big", None), None, 1))
        over_n = dec._max_payload + 16
        over_hdr = (
            _int_struct.pack(over_n)
            + _reply_header_struct.pack(1, 2, 0)
            + b"x" * 4
        )
        with dec.get_buffer() as buf:
            buf[: len(over_hdr)] = over_hdr
            dec.buffer_updated(len(over_hdr))
        pkt_over = dec.pop_packet()
        assert isinstance(pkt_over, serialization.ResponsePacket)
        assert dec._skip > 0

        remaining = dec._skip
        with dec.get_buffer() as skip_buf:
            skip_buf[:remaining] = b"y" * remaining
            dec.buffer_updated(remaining)
        assert dec._skip == 0

        # Subsequent frame still decodes cleanly after both with-blocks.
        with dec.get_buffer() as buf2:
            buf2[: len(ping_wire)] = ping_wire
            dec.buffer_updated(len(ping_wire))
        assert isinstance(dec.pop_packet(), serialization.PingResponse)
