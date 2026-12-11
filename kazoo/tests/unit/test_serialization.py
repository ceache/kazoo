from __future__ import annotations

import struct

import pytest

from kazoo.exceptions import (
    MarshallingError,
    ZookeeperError,
)
from kazoo.protocol import serialization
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
