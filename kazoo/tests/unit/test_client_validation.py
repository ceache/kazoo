from __future__ import annotations

from typing import Any

import pytest

from kazoo.client import KazooClient, _create_opcode
from kazoo.protocol.serialization import (
    Create,
    Exists,
    GetData,
    Reconfig,
    SetData,
)
from kazoo.protocol.statemachine import Connected, Inactive
from kazoo.security import OPEN_ACL_UNSAFE, READ_ACL_UNSAFE


class TestClientValidation:
    """Targeted unit tests for KazooClient & TransactionRequest validation."""

    def test_delete_recursive_rejects_version_and_bool(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")

        with pytest.raises(ValueError, match="Cannot specify 'version'"):
            client.delete("/a", version=0, recursive=True)

        with pytest.raises(ValueError, match="Cannot specify 'version'"):
            client.delete("/a", version=3, recursive=True)

        for bad_ver in (True, False):
            with pytest.raises(TypeError, match="Invalid type for 'version'"):
                client.delete("/a", version=bad_ver, recursive=True)

        # Default version=-1 with recursive=True proceeds to _delete_recursive.
        called: list[str] = []
        client._delete_recursive = called.append  # type: ignore[method-assign]
        client.delete("/a", version=-1, recursive=True)
        assert called == ["/a"]

    def test_call_accepts_none_async_object(self) -> None:
        from unittest.mock import patch

        from kazoo.protocol.connection import ConnectionHandler

        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Inactive()
        assert client._call(GetData("/a", None), None) is False

        client._state_machine.state = Connected()
        with patch.object(ConnectionHandler, "wake", return_value=True):
            assert client._call(GetData("/a", None), None) is None
        assert len(client._request_manager.queue) == 1
        client._request_manager.queue.clear()

        # Post-enqueue wake failure removes the request and returns False.
        with patch.object(ConnectionHandler, "wake", return_value=False):
            assert client._call(GetData("/b", None), None) is False
        assert len(client._request_manager.queue) == 0

    @pytest.mark.parametrize(
        "bad_acl", ["", 0, False, {}, set(), OPEN_ACL_UNSAFE[0]]
    )
    def test_create_falsy_non_none_acl_rejected(self, bad_acl: Any) -> None:
        client = KazooClient(
            hosts="127.0.0.1:2181", default_acl=OPEN_ACL_UNSAFE
        )
        expected = (
            r"Invalid type for 'acl' \(acl must be a tuple/list of ACL's\)"
        )
        with pytest.raises(TypeError, match=expected):
            _create_opcode(
                "/test",
                b"data",
                bad_acl,
                None,
                False,
                False,
                False,
                False,
                0,
            )

        # create(), create_async(), ensure_path_async(), and
        # TransactionRequest.create() must all validate acl synchronously
        # before any default_acl fallback.
        with pytest.raises(TypeError, match=expected):
            client.create("/test", b"data", acl=bad_acl)

        with pytest.raises(TypeError, match=expected):
            client.create_async("/test", b"data", acl=bad_acl)

        with pytest.raises(TypeError, match=expected):
            client.ensure_path_async("/test", acl=bad_acl)

        tx = client.transaction()
        with pytest.raises(TypeError, match=expected):
            tx.create("/test", b"data", acl=bad_acl)

    @pytest.mark.parametrize("empty_acl", [None, [], ()])
    @pytest.mark.parametrize("default_acl", [READ_ACL_UNSAFE, None])
    def test_empty_acl_uses_default_across_all_create_paths(
        self, empty_acl: Any, default_acl: Any
    ) -> None:
        expected_acl = (
            default_acl if default_acl is not None else OPEN_ACL_UNSAFE
        )
        client = KazooClient(hosts="127.0.0.1:2181", default_acl=default_acl)
        sent_creates: list[Create] = []

        def mock_call(op: object, async_result: Any) -> None:
            if isinstance(op, Exists):
                async_result.set(True if op.path == "/" else None)
            elif isinstance(op, Create):
                sent_creates.append(op)
                async_result.set(op.path)
            else:
                raise AssertionError(f"Unexpected op: {op!r}")

        client._call = mock_call  # type: ignore[method-assign]

        # 1. sync create()
        assert client.create("/a", b"v", acl=empty_acl) == "/a"
        assert sent_creates[-1].acl == expected_acl

        # 2. create_async()
        assert client.create_async("/b", b"v", acl=empty_acl).get() == "/b"
        assert sent_creates[-1].acl == expected_acl

        # 3. ensure_path_async()
        assert client.ensure_path_async("/c", acl=empty_acl).get() == "/c"
        assert sent_creates[-1].acl == expected_acl

        # 4. TransactionRequest.create()
        tx = client.transaction()
        tx.create("/d", b"v", acl=empty_acl)
        assert isinstance(tx.operations[0], Create)
        assert tx.operations[0].acl == expected_acl

        # 5. _create_opcode() direct fallback to OPEN_ACL_UNSAFE
        op = _create_opcode(
            "/e", b"v", empty_acl, None, False, False, False, False, 0
        )
        assert op.acl == OPEN_ACL_UNSAFE

    def test_add_listener_checks_callable_only(self) -> None:
        from kazoo.exceptions import ConfigurationError

        class FalsyCallable:
            def __bool__(self) -> bool:
                return False

            def __call__(self, _state: Any) -> None:
                return None

        client = KazooClient(hosts="127.0.0.1:2181")
        falsy_cb = FalsyCallable()
        client.add_listener(falsy_cb)
        assert falsy_cb in client.state_listeners

        for bad_listener in (None, 123, "not-callable"):
            with pytest.raises(
                ConfigurationError, match="listener must be callable"
            ):
                client.add_listener(bad_listener)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_watch", ["", 0, False, [], {}])
    def test_falsy_non_none_watch_rejected(self, bad_watch: Any) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")

        with pytest.raises(TypeError, match="Invalid type for 'watch'"):
            client.exists_async("/a", watch=bad_watch)

        with pytest.raises(TypeError, match="Invalid type for 'watch'"):
            client.get_async("/a", watch=bad_watch)

        with pytest.raises(TypeError, match="Invalid type for 'watch'"):
            client.get_children_async("/a", watch=bad_watch)

    @pytest.mark.parametrize("bad_arg", [0, False, [], {}])
    def test_reconfig_async_falsy_non_none_and_default_from_config(
        self, bad_arg: Any
    ) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")

        with pytest.raises(TypeError, match="Invalid type for 'joining'"):
            client.reconfig_async(bad_arg, None, None)

        with pytest.raises(TypeError, match="Invalid type for 'leaving'"):
            client.reconfig_async(None, bad_arg, None)

        with pytest.raises(TypeError, match="Invalid type for 'new_members'"):
            client.reconfig_async(None, None, bad_arg)

    def test_reconfig_async_from_config_default_and_bool_rejection(
        self,
    ) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        sent: list[object] = []

        def mock_call(op: object, async_result: Any) -> bool:
            sent.append(op)
            async_result.set((b"", None))
            return True

        client._call = mock_call  # type: ignore[method-assign]
        client.reconfig_async(None, "1", None)
        assert len(sent) == 1
        assert isinstance(sent[0], Reconfig)
        assert sent[0].config_id == -1

        for bad_val in (True, False):
            with pytest.raises(
                TypeError, match="Invalid type for 'from_config'"
            ):
                client.reconfig_async(None, "1", None, from_config=bad_val)

    @pytest.mark.parametrize("bad_int", [True, False])
    def test_bool_rejected_for_int_parameters(self, bad_int: bool) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")

        with pytest.raises(TypeError, match="Invalid type for 'version'"):
            client.set_acls_async("/a", OPEN_ACL_UNSAFE, version=bad_int)

        with pytest.raises(TypeError, match="Invalid type for 'version'"):
            client.set_async("/a", b"v", version=bad_int)

        with pytest.raises(TypeError, match="Invalid type for 'version'"):
            client.delete_async("/a", version=bad_int)

        with pytest.raises(TypeError, match="Invalid type for 'mode'"):
            client.add_watch_async("/a", lambda _ev: None, bad_int)

        with pytest.raises(TypeError, match="Invalid type for 'watcher_type'"):
            client.remove_all_watches_async("/a", bad_int)

        tx = client.transaction()
        with pytest.raises(TypeError, match="Invalid type for 'version'"):
            tx.delete("/a", version=bad_int)
        with pytest.raises(TypeError, match="Invalid type for 'version'"):
            tx.set_data("/a", b"v", version=bad_int)
        with pytest.raises(TypeError, match="Invalid type for 'version'"):
            tx.check("/a", version=bad_int)

    def test_sync_async_validates_path_type(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.sync_async(123)  # type: ignore[arg-type]

    def test_transaction_set_data_allows_none_and_add_signature(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181/app")
        tx = client.transaction()
        tx.set_data("/node", None)
        assert len(tx.operations) == 1
        op = tx.operations[0]
        assert isinstance(op, SetData)
        assert op.path == "/app/node"
        assert op.data is None
        assert op.version == -1

        with pytest.raises(TypeError, match="Invalid type for 'value'"):
            tx.set_data("/node", "not_bytes")  # type: ignore[arg-type]

        # _add no longer accepts a dead post_processor argument.
        with pytest.raises(TypeError):
            tx._add(op, None)  # type: ignore[call-arg]

    def test_default_acl_and_acl_element_validation(self) -> None:
        with pytest.raises(TypeError, match="Invalid type for 'default_acl'"):
            KazooClient(
                hosts="127.0.0.1:2181",
                default_acl=["not_an_acl"],  # type: ignore[list-item]
            )

        client = KazooClient(hosts="127.0.0.1:2181")
        with pytest.raises(TypeError, match="Invalid type for 'acl'"):
            client.create_async("/a", acl=["not_an_acl"])  # type: ignore[list-item]
        with pytest.raises(TypeError, match="Invalid type for 'acl'"):
            client.set_acls_async("/a", ["not_an_acl"])  # type: ignore[list-item]
