from __future__ import annotations

import pytest

from kazoo.client import KazooClient, _create_opcode
from kazoo.exceptions import NodeExistsError, NoNodeError, UnimplementedError
from kazoo.protocol.serialization import (
    Create,
    Create2,
    CreateContainer,
    CreateTTL,
    Exists,
    ReplyHeader,
    ResponsePacket,
    Sync,
)
from kazoo.protocol.states import ZnodeStat
from kazoo.security import ACL, OPEN_ACL_UNSAFE, Id


class TestCreateOpcode:
    """Unit tests for _create_opcode helper."""

    def test_standard_create(self) -> None:
        op = _create_opcode(
            "/test",
            b"data",
            OPEN_ACL_UNSAFE,
            None,
            ephemeral=False,
            sequence=False,
            include_data=False,
            container=False,
            ttl=0,
        )
        assert isinstance(op, Create)
        assert op.path == "/test"
        assert op.data == b"data"
        assert op.flags == 0

    def test_ephemeral_create(self) -> None:
        op = _create_opcode(
            "/test",
            b"data",
            OPEN_ACL_UNSAFE,
            None,
            ephemeral=True,
            sequence=False,
            include_data=False,
            container=False,
            ttl=0,
        )
        assert isinstance(op, Create)
        assert op.flags == 1

    def test_sequence_create(self) -> None:
        op = _create_opcode(
            "/test",
            b"data",
            OPEN_ACL_UNSAFE,
            None,
            ephemeral=False,
            sequence=True,
            include_data=False,
            container=False,
            ttl=0,
        )
        assert isinstance(op, Create)
        assert op.flags == 2

    def test_include_data_create2(self) -> None:
        op = _create_opcode(
            "/test",
            b"data",
            OPEN_ACL_UNSAFE,
            None,
            ephemeral=False,
            sequence=False,
            include_data=True,
            container=False,
            ttl=0,
        )
        assert isinstance(op, Create2)
        assert op.flags == 0

    def test_container_create(self) -> None:
        op = _create_opcode(
            "/test",
            b"data",
            OPEN_ACL_UNSAFE,
            None,
            ephemeral=False,
            sequence=False,
            include_data=False,
            container=True,
            ttl=0,
        )
        assert isinstance(op, CreateContainer)
        assert op.path == "/test"
        assert op.data == b"data"
        assert op.flags == 4

    def test_ttl_create(self) -> None:
        op = _create_opcode(
            "/test",
            b"data",
            OPEN_ACL_UNSAFE,
            None,
            ephemeral=False,
            sequence=False,
            include_data=False,
            container=False,
            ttl=5000,
        )
        assert isinstance(op, CreateTTL)
        assert op.path == "/test"
        assert op.data == b"data"
        assert op.flags == 5
        assert op.ttl == 5000

    def test_ttl_sequence_create(self) -> None:
        op = _create_opcode(
            "/test",
            b"data",
            OPEN_ACL_UNSAFE,
            None,
            ephemeral=False,
            sequence=True,
            include_data=False,
            container=False,
            ttl=5000,
        )
        assert isinstance(op, CreateTTL)
        assert op.flags == 6
        assert op.ttl == 5000

    def test_chroot_prefixing(self) -> None:
        op = _create_opcode(
            "/test",
            b"data",
            OPEN_ACL_UNSAFE,
            "/chroot",
            ephemeral=False,
            sequence=False,
            include_data=False,
            container=True,
            ttl=0,
        )
        assert op.path == "/chroot/test"

    def test_default_acl_applied_when_none(self) -> None:
        op = _create_opcode(
            "/test",
            b"data",
            None,
            None,
            ephemeral=False,
            sequence=False,
            include_data=False,
            container=False,
            ttl=0,
        )
        assert op.acl == OPEN_ACL_UNSAFE

    def test_invalid_path_type(self) -> None:
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            _create_opcode(
                123,  # type: ignore[arg-type]
                b"data",
                OPEN_ACL_UNSAFE,
                None,
                False,
                False,
                False,
                False,
                0,
            )

    def test_invalid_acl_type(self) -> None:
        with pytest.raises(TypeError, match="Invalid type for 'acl'"):
            _create_opcode(
                "/test",
                b"data",
                OPEN_ACL_UNSAFE[0],  # type: ignore[arg-type]
                None,
                False,
                False,
                False,
                False,
                0,
            )

    def test_invalid_value_type(self) -> None:
        with pytest.raises(TypeError, match="Invalid type for 'value'"):
            _create_opcode(
                "/test",
                "not_bytes",  # type: ignore[arg-type]
                OPEN_ACL_UNSAFE,
                None,
                False,
                False,
                False,
                False,
                0,
            )

    def test_invalid_ephemeral_type(self) -> None:
        with pytest.raises(TypeError, match="Invalid type for 'ephemeral'"):
            _create_opcode(
                "/test",
                b"",
                OPEN_ACL_UNSAFE,
                None,
                "yes",  # type: ignore[arg-type]
                False,
                False,
                False,
                0,
            )

    def test_invalid_sequence_type(self) -> None:
        with pytest.raises(TypeError, match="Invalid type for 'sequence'"):
            _create_opcode(
                "/test",
                b"",
                OPEN_ACL_UNSAFE,
                None,
                False,
                "yes",  # type: ignore[arg-type]
                False,
                False,
                0,
            )

    def test_invalid_include_data_type(self) -> None:
        with pytest.raises(TypeError, match="Invalid type for 'include_data'"):
            _create_opcode(
                "/test",
                b"",
                OPEN_ACL_UNSAFE,
                None,
                False,
                False,
                "yes",  # type: ignore[arg-type]
                False,
                0,
            )

    def test_invalid_container_type(self) -> None:
        with pytest.raises(TypeError, match="Invalid type for 'container'"):
            _create_opcode(
                "/test",
                b"",
                OPEN_ACL_UNSAFE,
                None,
                False,
                False,
                False,
                "yes",  # type: ignore[arg-type]
                0,
            )

    def test_invalid_ttl_type_and_value(self) -> None:
        for bad_ttl in (-1, "1000", True, False):
            with pytest.raises(TypeError, match="Invalid 'ttl'"):
                _create_opcode(
                    "/test",
                    b"",
                    OPEN_ACL_UNSAFE,
                    None,
                    False,
                    False,
                    False,
                    False,
                    bad_ttl,  # type: ignore[arg-type]
                )

    @pytest.mark.parametrize(
        (
            "ephemeral",
            "sequence",
            "include_data",
            "container",
            "ttl",
            "expected_cls",
            "expected_flags",
        ),
        [
            (False, False, False, False, 0, Create, 0),
            (False, False, True, False, 0, Create2, 0),
            (True, False, False, False, 0, Create, 1),
            (True, False, True, False, 0, Create2, 1),
            (False, True, False, False, 0, Create, 2),
            (False, True, True, False, 0, Create2, 2),
            (True, True, False, False, 0, Create, 3),
            (True, True, True, False, 0, Create2, 3),
            (False, False, False, True, 0, CreateContainer, 4),
            (False, False, True, True, 0, CreateContainer, 4),
            (False, False, False, False, 5000, CreateTTL, 5),
            (False, False, True, False, 5000, CreateTTL, 5),
            (False, True, False, False, 5000, CreateTTL, 6),
            (False, True, True, False, 5000, CreateTTL, 6),
        ],
    )
    def test_create_opcode_mode_matrix(
        self,
        ephemeral: bool,
        sequence: bool,
        include_data: bool,
        container: bool,
        ttl: int,
        expected_cls: type[Create | Create2 | CreateContainer | CreateTTL],
        expected_flags: int,
    ) -> None:
        op = _create_opcode(
            "/test",
            b"data",
            OPEN_ACL_UNSAFE,
            None,
            ephemeral=ephemeral,
            sequence=sequence,
            include_data=include_data,
            container=container,
            ttl=ttl,
        )
        assert type(op) is expected_cls
        assert op.flags == expected_flags
        if isinstance(op, CreateTTL):
            assert op.ttl == ttl

    def test_container_conflicts(self) -> None:
        with pytest.raises(
            TypeError, match="container & ephemeral/sequence/ttl"
        ):
            _create_opcode(
                "/test",
                b"",
                OPEN_ACL_UNSAFE,
                None,
                ephemeral=True,
                sequence=False,
                include_data=False,
                container=True,
                ttl=0,
            )
        with pytest.raises(
            TypeError, match="container & ephemeral/sequence/ttl"
        ):
            _create_opcode(
                "/test",
                b"",
                OPEN_ACL_UNSAFE,
                None,
                ephemeral=False,
                sequence=True,
                include_data=False,
                container=True,
                ttl=0,
            )
        with pytest.raises(
            TypeError, match="container & ephemeral/sequence/ttl"
        ):
            _create_opcode(
                "/test",
                b"",
                OPEN_ACL_UNSAFE,
                None,
                ephemeral=False,
                sequence=False,
                include_data=False,
                container=True,
                ttl=1000,
            )

    def test_ttl_ephemeral_conflict(self) -> None:
        with pytest.raises(TypeError, match="ephemeral & ttl"):
            _create_opcode(
                "/test",
                b"",
                OPEN_ACL_UNSAFE,
                None,
                ephemeral=True,
                sequence=False,
                include_data=False,
                container=False,
                ttl=1000,
            )


class TestClientCreateAsync:
    """Unit tests for client create/create_async validation."""

    def test_makepath_type_check(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        with pytest.raises(TypeError, match="Invalid type for 'makepath'"):
            client.create_async("/test", makepath="yes")  # type: ignore[arg-type]

    def test_default_acl_in_create_async(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        custom_acl = [ACL(31, Id("world", "anyone"))]
        client.default_acl = custom_acl

        # Intercept _call to verify opcode acl
        called_op = []

        def mock_call(op, async_result):  # type: ignore[no-untyped-def]
            called_op.append(op)
            return True

        client._call = mock_call  # type: ignore[method-assign]
        client.create_async("/test")
        assert len(called_op) == 1
        assert called_op[0].acl == custom_acl

    def test_bool_ttl_rejected_in_create_async(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        with pytest.raises(TypeError, match="Invalid 'ttl'"):
            client.create_async("/test", ttl=True)
        with pytest.raises(TypeError, match="Invalid 'ttl'"):
            client.create_async("/test", ttl=False)

    @pytest.mark.parametrize(
        ("ephemeral", "sequence", "container", "ttl"),
        [
            (False, False, False, 0),
            (True, False, False, 0),
            (False, True, False, 0),
            (True, True, False, 0),
            (False, False, True, 0),
            (False, False, False, 5000),
            (False, True, False, 5000),
        ],
    )
    @pytest.mark.parametrize("include_data", [False, True])
    def test_create_return_shape_driven_by_include_data(
        self,
        ephemeral: bool,
        sequence: bool,
        container: bool,
        ttl: int,
        include_data: bool,
    ) -> None:
        client = KazooClient(hosts="127.0.0.1:2181/app")
        stat = ZnodeStat(1, 2, 3, 4, 0, 0, 0, 0, 4, 0, 1)
        sent_ops: list[object] = []

        def mock_call(op, async_result):  # type: ignore[no-untyped-def]
            sent_ops.append(op)
            raw_resp: object = (
                "/app/node" if op.type == Create.type else ("/app/node", stat)
            )
            client._connection._packet_router.read_response(
                ResponsePacket(
                    header=ReplyHeader(xid=1, zxid=1, err=0),
                    request=op,
                    async_object=async_result,
                    response=raw_resp,
                )
            )
            return None

        client._call = mock_call  # type: ignore[method-assign]
        result = client.create(
            "/node",
            b"data",
            ephemeral=ephemeral,
            sequence=sequence,
            include_data=include_data,
            container=container,
            ttl=ttl,
        )
        assert len(sent_ops) == 1
        if container:
            assert isinstance(sent_ops[0], CreateContainer)
        elif ttl:
            assert isinstance(sent_ops[0], CreateTTL)
        elif include_data:
            assert isinstance(sent_ops[0], Create2)
        else:
            assert isinstance(sent_ops[0], Create)

        if include_data:
            assert result == ("/node", stat)
        else:
            assert result == "/node"
            assert isinstance(result, str)

    def test_sync_async_and_create_async_direct_call_without_double_result(
        self,
    ) -> None:
        """sync_async and create_async(makepath=False) use direct _call."""
        client = KazooClient(hosts="127.0.0.1:2181/app")
        stat = ZnodeStat(1, 2, 3, 4, 0, 0, 0, 0, 4, 0, 1)
        captured: list[tuple[object, object]] = []

        def mock_call(op, async_result):  # type: ignore[no-untyped-def]
            captured.append((op, async_result))
            raw_resp: object = (
                op.path
                if op.type in (Sync.type, Create.type)
                else (op.path, stat)
            )
            client._connection._packet_router.read_response(
                ResponsePacket(
                    header=ReplyHeader(xid=1, zxid=1, err=0),
                    request=op,
                    async_object=async_result,
                    response=raw_resp,
                )
            )
            return None

        client._call = mock_call  # type: ignore[method-assign]

        # sync_async passes its returned AsyncResult directly to _call.
        sync_ar = client.sync_async("/sub/node")
        assert captured[-1][1] is sync_ar
        assert isinstance(captured[-1][0], Sync)
        assert sync_ar.get() == "/sub/node"

        # create_async(makepath=False) uses direct _call when shape matches.
        create_ar = client.create_async("/sub/c1")
        assert captured[-1][1] is create_ar
        assert create_ar.get() == "/sub/c1"

        create2_ar = client.create_async("/sub/c2", include_data=True)
        assert captured[-1][1] is create2_ar
        assert create2_ar.get() == ("/sub/c2", stat)

        cont_data_ar = client.create_async(
            "/sub/cc", container=True, include_data=True
        )
        assert captured[-1][1] is cont_data_ar
        assert cont_data_ar.get() == ("/sub/cc", stat)

        # container/ttl with include_data=False still returns str (not tuple).
        cont_str_ar = client.create_async(
            "/sub/cc2", container=True, include_data=False
        )
        assert cont_str_ar.get() == "/sub/cc2"
        assert isinstance(cont_str_ar.get(), str)

    @pytest.mark.parametrize("include_data", [False, True])
    def test_create_async_makepath_true_with_chroot(
        self, include_data: bool
    ) -> None:
        """makepath=True unchroots via PacketRouter and obeys include_data."""
        import posixpath

        client = KazooClient(hosts="127.0.0.1:2181/app")
        nodes: set[str] = {"/", "/app"}
        stat = ZnodeStat(1, 2, 3, 4, 0, 0, 0, 0, 4, 0, 1)

        def mock_call(op, async_result):  # type: ignore[no-untyped-def]
            if isinstance(op, Exists):
                async_result.set(stat if op.path in nodes else None)
                return None
            if isinstance(op, (Create, Create2)):
                parent = posixpath.dirname(op.path) or "/"
                if parent not in nodes:
                    async_result.set_exception(NoNodeError())
                    return None
                nodes.add(op.path)
                raw_resp: object = (
                    op.path if isinstance(op, Create) else (op.path, stat)
                )
                client._connection._packet_router.read_response(
                    ResponsePacket(
                        header=ReplyHeader(xid=1, zxid=1, err=0),
                        request=op,
                        async_object=async_result,
                        response=raw_resp,
                    )
                )
                return None
            raise AssertionError(f"Unexpected op: {op!r}")

        client._call = mock_call  # type: ignore[method-assign]
        res = client.create(
            "/a/b", b"data", makepath=True, include_data=include_data
        )
        assert "/app/a" in nodes
        assert "/app/a/b" in nodes
        if include_data:
            assert res == ("/a/b", stat)
        else:
            assert res == "/a/b"

    @pytest.mark.parametrize("backend", ["threading", "gevent", "eventlet"])
    @pytest.mark.parametrize(
        "scenario", ["inactive", "auth_failed", "expired", "wake_failed"]
    )
    def test_create_async_short_circuit_fires_callback_once(
        self, backend: str, scenario: str
    ) -> None:
        """Short-circuit create_async() fires rawlink callbacks once."""
        from kazoo.exceptions import (
            AuthFailedError,
            ConnectionClosedError,
            SessionExpiredError,
        )
        from kazoo.protocol.statemachine import (
            AuthFailed,
            Connected,
            ExpiredSession,
            Inactive,
        )

        if backend == "threading":
            from kazoo.handlers.threading import SequentialThreadingHandler

            handler: object = SequentialThreadingHandler()
        elif backend == "gevent":
            pytest.importorskip("gevent")
            from kazoo.handlers.gevent import SequentialGeventHandler

            handler = SequentialGeventHandler()
        else:
            pytest.importorskip("eventlet")
            from kazoo.handlers.eventlet import SequentialEventletHandler

            handler = SequentialEventletHandler()

        handler.start()  # type: ignore[attr-defined]
        try:
            client = KazooClient(
                hosts="127.0.0.1:2181",
                handler=handler,  # type: ignore[arg-type]
            )
            if scenario == "inactive":
                client._state_machine.state = Inactive()
                expected_exc: type[Exception] = ConnectionClosedError
            elif scenario == "auth_failed":
                client._state_machine.state = AuthFailed()
                expected_exc = AuthFailedError
            elif scenario == "expired":
                client._state_machine.state = ExpiredSession()
                expected_exc = SessionExpiredError
            else:
                client._state_machine.state = Connected()
                client._connection._transport.write_sock = None
                expected_exc = ConnectionClosedError

            calls: list[object] = []
            res = client.create_async("/test")
            assert res.ready()
            assert isinstance(res.exception, expected_exc)
            res.rawlink(calls.append)

            # Drain completion worker so any duplicate scheduled callback runs.
            done = handler.event_object()  # type: ignore[attr-defined]
            handler.completion_queue.put(done.set)  # type: ignore[attr-defined]
            assert done.wait(timeout=2.0)
            assert len(calls) == 1
        finally:
            handler.stop()  # type: ignore[attr-defined]


class TestClientCreateErrorHandling:
    """Unit tests verifying error handling when server lacks support for
    container or TTL.
    """

    def test_create_container_unimplemented_error(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")

        def mock_call(op, async_result):  # type: ignore[no-untyped-def]
            async_result.set_exception(UnimplementedError("unimplemented"))
            return True

        client._call = mock_call  # type: ignore[method-assign]

        with pytest.raises(UnimplementedError):
            client.create("/container_path", container=True)

    def test_create_ttl_unimplemented_error(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")

        def mock_call(op, async_result):  # type: ignore[no-untyped-def]
            async_result.set_exception(UnimplementedError("unimplemented"))
            return True

        client._call = mock_call  # type: ignore[method-assign]

        with pytest.raises(UnimplementedError):
            client.create("/ttl_path", ttl=1000)

    def test_transaction_container_unimplemented_error(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")

        def mock_call(op, async_result):  # type: ignore[no-untyped-def]
            async_result.set([UnimplementedError("unimplemented")])
            return True

        client._call = mock_call  # type: ignore[method-assign]

        t = client.transaction()
        t.create("/container_path", container=True)
        results = t.commit()
        assert len(results) == 1
        assert isinstance(results[0], UnimplementedError)

    def test_transaction_ttl_unimplemented_error(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")

        def mock_call(op, async_result):  # type: ignore[no-untyped-def]
            async_result.set([UnimplementedError("unimplemented")])
            return True

        client._call = mock_call  # type: ignore[method-assign]

        t = client.transaction()
        t.create("/ttl_path", ttl=5000)
        results = t.commit()
        assert len(results) == 1
        assert isinstance(results[0], UnimplementedError)


def _install_memory_tree(
    client: KazooClient,
) -> dict[str, bytes | None]:
    """Wire ``client._call`` to an in-memory ZooKeeper node tree."""
    import posixpath

    nodes: dict[str, bytes | None] = {"/": b""}
    seq_counter = 0
    stat = ZnodeStat(1, 2, 3, 4, 0, 0, 0, 0, 0, 0, 1)

    def mock_call(op, async_result):  # type: ignore[no-untyped-def]
        nonlocal seq_counter
        if isinstance(op, Exists):
            async_result.set(stat if op.path in nodes else None)
            return True
        if isinstance(op, Create):
            if op.flags & 2:
                # Sequence node: trailing slash creates child under that dir.
                parent = (
                    op.path.rstrip("/")
                    if op.path.endswith("/")
                    else posixpath.dirname(op.path)
                ) or "/"
                if parent not in nodes:
                    async_result.set_exception(NoNodeError())
                    return True
                full_path = f"{op.path}{seq_counter:010d}"
                seq_counter += 1
                nodes[full_path] = op.data
                async_result.set(full_path)
                return True
            parent = posixpath.dirname(op.path) or "/"
            if parent not in nodes:
                async_result.set_exception(NoNodeError())
                return True
            if op.path in nodes:
                async_result.set_exception(NodeExistsError())
                return True
            nodes[op.path] = op.data
            async_result.set(op.path)
            return True
        raise AssertionError(f"Unexpected op: {op!r}")

    client._call = mock_call  # type: ignore[method-assign]
    return nodes


class TestCreateMakepathAndEnsurePath:
    """Unit tests for trailing-slash handling in create/ensure_path."""

    def test_create_makepath_trailing_slash_preserves_data(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        nodes = _install_memory_tree(client)

        created = client.create("/a/b/", b"hello", makepath=True)
        assert created == "/a/b"
        assert nodes["/a"] == b""
        assert nodes["/a/b"] == b"hello"

        created_multi = client.create("/x/y///", b"world", makepath=True)
        assert created_multi == "/x/y"
        assert nodes["/x"] == b""
        assert nodes["/x/y"] == b"world"

    def test_create_sequence_makepath_trailing_slash(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        nodes = _install_memory_tree(client)

        created = client.create("/a/b/", b"seq", sequence=True, makepath=True)
        assert created == "/a/b/0000000000"
        assert nodes["/a"] == b""
        assert nodes["/a/b"] == b""
        assert nodes["/a/b/0000000000"] == b"seq"

    def test_ensure_path_async_trailing_slash_and_return_contract(
        self,
    ) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        nodes = _install_memory_tree(client)

        # Creating a missing path with trailing slash succeeds and returns str.
        created = client.ensure_path_async("/a/b/").get()
        assert created == "/a/b"
        assert isinstance(created, str)
        assert "/a" in nodes
        assert "/a/b" in nodes

        # Calling again on an existing path returns literal True.
        existing = client.ensure_path("/a/b/")
        assert existing is True

    def test_ensure_path_async_node_exists_race_returns_true(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")

        def mock_call(op, async_result):  # type: ignore[no-untyped-def]
            if isinstance(op, Exists):
                # Parent "/" exists; target "/a" reports missing before race.
                stat = ZnodeStat(1, 2, 3, 4, 0, 0, 0, 0, 0, 0, 1)
                async_result.set(stat if op.path == "/" else None)
                return True
            if isinstance(op, Create):
                async_result.set_exception(NodeExistsError())
                return True
            raise AssertionError(f"Unexpected op: {op!r}")

        client._call = mock_call  # type: ignore[method-assign]
        result = client.ensure_path_async("/a/").get()
        assert result is True

    def test_ensure_path_async_invalid_path_type(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.ensure_path_async(123)  # type: ignore[arg-type]
