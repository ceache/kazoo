from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from kazoo.client import KazooClient
from kazoo.exceptions import (
    AuthFailedError,
    BadVersionError,
    ConnectionClosedError,
    InvalidACLError,
    NoNodeError,
    NotEmptyError,
    NoWatcherError,
    SessionExpiredError,
    UnimplementedError,
)
from kazoo.interfaces import IAsyncResult
from kazoo.protocol.serialization import (
    AddWatch,
    Auth,
    CheckVersion,
    Create,
    Create2,
    CreateContainer,
    CreateTTL,
    Delete,
    Exists,
    GetACL,
    GetChildren,
    GetChildren2,
    GetData,
    Reconfig,
    RemoveWatches,
    SetACL,
    SetData,
    Sync,
    Transaction,
)
from kazoo.protocol.statemachine import (
    AuthFailed,
    Connected,
    ExpiredSession,
    Inactive,
)
from kazoo.protocol.states import (
    AddWatchMode,
    WatchedEvent,
    WatcherType,
    ZnodeStat,
)
from kazoo.security import ACL, OPEN_ACL_UNSAFE, READ_ACL_UNSAFE, Id

DUMMY_STAT = ZnodeStat(
    czxid=1,
    mzxid=2,
    ctime=1000,
    mtime=2000,
    version=3,
    cversion=4,
    aversion=5,
    ephemeralOwner=0,
    dataLength=6,
    numChildren=7,
    pzxid=8,
)


def _dummy_watch(event: WatchedEvent) -> None:
    return None


def _make_client_with_mock_call(
    responder: Callable[[object], Any],
    *,
    hosts: str = "127.0.0.1:2181",
    default_acl: list[ACL] | None = None,
) -> tuple[KazooClient, list[object]]:
    """Build a KazooClient whose ``_call`` records requests and resolves them.

    ``responder(request)`` returns the result value, or raises an ``Exception``
    to fail the ``async_result``.
    """
    client = KazooClient(hosts=hosts, default_acl=default_acl)
    sent: list[object] = []

    def fake_call(
        request: object, async_object: IAsyncResult | None
    ) -> bool | None:
        sent.append(request)
        if async_object is not None:
            try:
                value = responder(request)
            except Exception as exc:
                async_object.set_exception(exc)
            else:
                async_object.set(value)
        return None

    client._call = fake_call  # type: ignore[method-assign]
    return client, sent


class TestGetAndExists:
    def test_get_returns_data_and_stat_with_chroot_and_watch(self) -> None:
        client, sent = _make_client_with_mock_call(
            lambda _req: (b"payload", DUMMY_STAT),
            hosts="127.0.0.1:2181/app",
        )

        data, stat = client.get("/node", watch=_dummy_watch)

        assert data == b"payload"
        assert stat == DUMMY_STAT
        assert sent == [GetData("/app/node", _dummy_watch)]

    def test_get_async_propagates_server_error(self) -> None:
        def fail(_req: object) -> None:
            raise NoNodeError()

        client, _ = _make_client_with_mock_call(fail)

        with pytest.raises(NoNodeError):
            client.get("/missing")

    def test_get_validation(self) -> None:
        client = KazooClient()
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.get(123)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'watch'"):
            client.get("/a", watch="not_callable")  # type: ignore[arg-type]

    def test_exists_present_and_absent(self) -> None:
        client, sent = _make_client_with_mock_call(
            lambda req: (
                DUMMY_STAT
                if isinstance(req, Exists) and req.path == "/root/here"
                else None
            ),
            hosts="127.0.0.1:2181/root",
        )

        assert client.exists("/here", watch=_dummy_watch) == DUMMY_STAT
        assert client.exists("/gone") is None
        assert sent == [
            Exists("/root/here", _dummy_watch),
            Exists("/root/gone", None),
        ]

    def test_exists_validation(self) -> None:
        client = KazooClient()
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.exists(None)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'watch'"):
            client.exists("/a", watch=42)  # type: ignore[arg-type]

    def test_sync_with_chroot_and_validation(self) -> None:
        client, sent = _make_client_with_mock_call(
            lambda _req: "/node",
            hosts="127.0.0.1:2181/app",
        )

        assert client.sync("/node") == "/node"
        assert sent == [Sync("/app/node")]

        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.sync(123)  # type: ignore[arg-type]


class TestSet:
    def test_set_default_and_explicit_version_and_none_value(self) -> None:
        client, sent = _make_client_with_mock_call(
            lambda _req: DUMMY_STAT,
            hosts="127.0.0.1:2181/ns",
        )

        assert client.set("/k", b"v1") == DUMMY_STAT
        assert client.set("/k", None, version=7) == DUMMY_STAT
        assert sent == [
            SetData("/ns/k", b"v1", -1),
            SetData("/ns/k", None, 7),
        ]

    def test_set_propagates_bad_version(self) -> None:
        def fail(_req: object) -> None:
            raise BadVersionError()

        client, _ = _make_client_with_mock_call(fail)

        with pytest.raises(BadVersionError):
            client.set("/k", b"v", version=2)

    def test_set_validation(self) -> None:
        client = KazooClient()
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.set(1, b"v")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'value'"):
            client.set("/k", "str-not-bytes")  # type: ignore[arg-type]
        for bad_version in ("1", True, False):
            with pytest.raises(TypeError, match="Invalid type for 'version'"):
                client.set("/k", b"v", version=bad_version)  # type: ignore[arg-type]


class TestDelete:
    def test_delete_single_node(self) -> None:
        client, sent = _make_client_with_mock_call(
            lambda _req: True,
            hosts="127.0.0.1:2181/env",
        )

        assert client.delete("/item") is True
        assert client.delete("/item", version=4) is True
        assert sent == [
            Delete("/env/item", -1),
            Delete("/env/item", 4),
        ]

    def test_delete_propagates_errors(self) -> None:
        def fail(_req: object) -> None:
            raise NotEmptyError()

        client, _ = _make_client_with_mock_call(fail)
        with pytest.raises(NotEmptyError):
            client.delete("/parent")

    def test_delete_validation(self) -> None:
        client = KazooClient()
        with pytest.raises(TypeError, match="Invalid type for 'recursive'"):
            client.delete("/a", recursive="yes")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.delete(b"/a")  # type: ignore[arg-type]
        for bad_version in ("0", True, False):
            with pytest.raises(TypeError, match="Invalid type for 'version'"):
                client.delete("/a", version=bad_version)  # type: ignore[arg-type]

    def test_delete_recursive_post_order_with_chroot(self) -> None:
        tree: dict[str, list[str]] = {
            "/app/root": ["a", "b"],
            "/app/root/a": ["a1"],
            "/app/root/a/a1": [],
            "/app/root/b": [],
        }

        def responder(req: object) -> Any:
            if isinstance(req, GetChildren):
                return list(tree[req.path])
            if isinstance(req, Delete):
                return True
            raise AssertionError(f"Unexpected request: {req!r}")

        client, sent = _make_client_with_mock_call(
            responder, hosts="127.0.0.1:2181/app"
        )

        result = client.delete("/root", recursive=True)

        assert result is None
        deleted_paths = [req.path for req in sent if isinstance(req, Delete)]
        assert deleted_paths == [
            "/app/root/a/a1",
            "/app/root/a",
            "/app/root/b",
            "/app/root",
        ]

    def test_delete_recursive_from_root_avoids_double_slash(self) -> None:
        tree: dict[str, list[str]] = {
            "/": ["c1"],
            "/c1": [],
        }

        def responder(req: object) -> Any:
            if isinstance(req, GetChildren):
                return list(tree[req.path])
            if isinstance(req, Delete):
                return True
            raise AssertionError(f"Unexpected request: {req!r}")

        client, sent = _make_client_with_mock_call(responder)

        client.delete("/", recursive=True)

        assert [req.path for req in sent if isinstance(req, GetChildren)] == [
            "/",
            "/c1",
        ]
        assert [req.path for req in sent if isinstance(req, Delete)] == [
            "/c1",
            "/",
        ]

    def test_delete_recursive_missing_node_returns_true(self) -> None:
        def responder(req: object) -> Any:
            if isinstance(req, GetChildren):
                raise NoNodeError()
            raise AssertionError(f"Unexpected request: {req!r}")

        client, sent = _make_client_with_mock_call(responder)

        assert client.delete("/nonexistent", recursive=True) is True
        assert sent == [GetChildren("/nonexistent", None)]

    def test_delete_recursive_swallows_racing_no_node_on_delete(self) -> None:
        def responder(req: object) -> Any:
            if isinstance(req, GetChildren):
                return []
            if isinstance(req, Delete):
                raise NoNodeError()
            raise AssertionError(f"Unexpected request: {req!r}")

        client, sent = _make_client_with_mock_call(responder)

        assert client.delete("/raced", recursive=True) is None
        assert sent == [GetChildren("/raced", None), Delete("/raced", -1)]

    def test_delete_recursive_normalizes_trailing_slash_and_deep_tree(
        self,
    ) -> None:
        depth = 1200
        tree: dict[str, list[str]] = {}
        cur = "/root"
        for i in range(depth):
            nxt = f"{cur}/n{i}"
            tree[cur] = [f"n{i}"]
            cur = nxt
        tree[cur] = []

        def responder(req: object) -> Any:
            if isinstance(req, GetChildren):
                return list(tree[req.path])
            if isinstance(req, Delete):
                return True
            raise AssertionError(f"Unexpected request: {req!r}")

        client, sent = _make_client_with_mock_call(responder)
        client.delete("/root/", recursive=True)
        deleted = [req.path for req in sent if isinstance(req, Delete)]
        assert len(deleted) == depth + 1
        assert deleted[0] == cur
        assert deleted[-1] == "/root"
        assert all("//" not in p for p in deleted)


class TestGetChildren:
    def test_get_children_default_and_include_data(self) -> None:
        def responder(req: object) -> Any:
            if isinstance(req, GetChildren):
                return ["b", "a"]
            if isinstance(req, GetChildren2):
                return (["b", "a"], DUMMY_STAT)
            raise AssertionError(f"Unexpected request: {req!r}")

        client, sent = _make_client_with_mock_call(
            responder, hosts="127.0.0.1:2181/c"
        )

        assert client.get_children("/dir", watch=_dummy_watch) == ["b", "a"]
        assert client.get_children(
            "/dir", watch=_dummy_watch, include_data=True
        ) == (["b", "a"], DUMMY_STAT)
        assert sent == [
            GetChildren("/c/dir", _dummy_watch),
            GetChildren2("/c/dir", _dummy_watch),
        ]

    def test_get_children_validation(self) -> None:
        client = KazooClient()
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.get_children(123)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'watch'"):
            client.get_children("/a", watch=123)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'include_data'"):
            client.get_children("/a", include_data=1)  # type: ignore[arg-type]


class TestACLs:
    def test_get_acls_and_set_acls(self) -> None:
        def responder(req: object) -> Any:
            if isinstance(req, GetACL):
                return (list(READ_ACL_UNSAFE), DUMMY_STAT)
            if isinstance(req, SetACL):
                return DUMMY_STAT
            raise AssertionError(f"Unexpected request: {req!r}")

        client, sent = _make_client_with_mock_call(
            responder, hosts="127.0.0.1:2181/sec"
        )

        acls, stat = client.get_acls("/secret")
        assert acls == list(READ_ACL_UNSAFE)
        assert stat == DUMMY_STAT

        new_acls = (ACL(1, Id("world", "anyone")),)
        assert client.set_acls("/secret", new_acls, version=2) == DUMMY_STAT

        assert sent == [
            GetACL("/sec/secret"),
            SetACL("/sec/secret", new_acls, 2),
        ]

    def test_set_acls_propagates_invalid_acl_error(self) -> None:
        def fail(_req: object) -> None:
            raise InvalidACLError()

        client, _ = _make_client_with_mock_call(fail)
        with pytest.raises(InvalidACLError):
            client.set_acls("/secret", OPEN_ACL_UNSAFE)

    def test_acls_validation(self) -> None:
        client = KazooClient()
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.get_acls(123)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.set_acls(123, OPEN_ACL_UNSAFE)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'acl'"):
            client.set_acls("/a", OPEN_ACL_UNSAFE[0])  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'acl'"):
            client.set_acls("/a", "bad")  # type: ignore[arg-type]
        for bad_version in ("1", True, False):
            with pytest.raises(TypeError, match="Invalid type for 'version'"):
                client.set_acls(
                    "/a",
                    OPEN_ACL_UNSAFE,
                    version=bad_version,  # type: ignore[arg-type]
                )


class TestAddAuth:
    def test_add_auth_records_credentials_and_sends_request(self) -> None:
        client, sent = _make_client_with_mock_call(lambda _req: True)

        assert client.add_auth("digest", "user:pass") is True
        assert ("digest", "user:pass") in client.auth_data
        assert sent == [Auth(0, "digest", "user:pass")]

    def test_add_auth_propagates_auth_failed(self) -> None:
        def fail(_req: object) -> None:
            raise AuthFailedError()

        client, _ = _make_client_with_mock_call(fail)
        with pytest.raises(AuthFailedError):
            client.add_auth("digest", "bad:creds")

    def test_add_auth_validation(self) -> None:
        client = KazooClient()
        with pytest.raises(TypeError, match="Invalid type for 'scheme'"):
            client.add_auth(b"digest", "u:p")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'credential'"):
            client.add_auth("digest", b"u:p")  # type: ignore[arg-type]

    def test_snapshot_auth_data_concurrent_with_add_auth_and_direct_mutation(
        self,
    ) -> None:
        import threading

        client, _ = _make_client_with_mock_call(lambda _req: True)
        errors: list[BaseException] = []
        stop = threading.Event()

        def writer() -> None:
            try:
                for i in range(400):
                    client.add_auth_async("digest", f"u{i}:p{i}")
            except BaseException as exc:
                errors.append(exc)
            finally:
                stop.set()

        t = threading.Thread(target=writer)
        t.start()
        try:
            while not stop.is_set():
                snap = client._snapshot_auth_data()
                assert isinstance(snap, tuple)
        finally:
            t.join(timeout=5.0)
        assert not errors
        assert len(client._snapshot_auth_data()) == 400

        # Direct external mutation causing RuntimeError retries cleanly.
        class _RacySet(set[tuple[str, str]]):
            def __init__(self) -> None:
                super().__init__([("digest", "a:b")])
                self.failed_once = False

            def __iter__(self) -> Any:
                if not self.failed_once:
                    self.failed_once = True
                    raise RuntimeError("Set changed size during iteration")
                return super().__iter__()

        client.auth_data = _RacySet()
        assert client._snapshot_auth_data() == (("digest", "a:b"),)


class TestReconfig:
    def test_reconfig_incremental_and_full(self) -> None:
        client, sent = _make_client_with_mock_call(
            lambda _req: (b"server.1=127.0.0.1:2888:3888;2181", DUMMY_STAT)
        )

        data, stat = client.reconfig(
            joining="server.4=10.0.0.4:2888:3888;2181",
            leaving="2",
            new_members=None,
            from_config=42,
        )
        assert data == b"server.1=127.0.0.1:2888:3888;2181"
        assert stat == DUMMY_STAT

        client.reconfig(
            joining=None,
            leaving=None,
            new_members="server.1=10.0.0.1:2888:3888;2181",
        )
        assert sent == [
            Reconfig(
                "server.4=10.0.0.4:2888:3888;2181",
                "2",
                None,
                42,
            ),
            Reconfig(
                None,
                None,
                "server.1=10.0.0.1:2888:3888;2181",
                -1,
            ),
        ]

    def test_reconfig_propagates_error(self) -> None:
        def fail(_req: object) -> None:
            raise UnimplementedError()

        client, _ = _make_client_with_mock_call(fail)
        with pytest.raises(UnimplementedError):
            client.reconfig(None, None, "server.1=a:1:2;3")


class TestTransaction:
    def test_transaction_ops_and_commit_with_chroot(self) -> None:
        expected_results = [
            "/tx/a",
            ("/tx/b", DUMMY_STAT),
            "/tx/c",
            "/tx/t",
            DUMMY_STAT,
            True,
            True,
        ]
        client, sent = _make_client_with_mock_call(
            lambda _req: expected_results,
            hosts="127.0.0.1:2181/tx",
            default_acl=READ_ACL_UNSAFE,
        )

        tx = client.transaction()
        tx.create("/a", b"one")
        tx.create("/b", b"two", acl=OPEN_ACL_UNSAFE, include_data=True)
        tx.create("/c", b"", container=True)
        tx.create("/t", b"ttl", ttl=5000, sequence=True)
        tx.set_data("/a", b"updated", version=1)
        tx.set_data("/a", None)
        tx.check("/a", version=2)
        tx.delete("/old", version=3)

        assert tx.committed is False
        results = tx.commit()

        assert tx.committed is True
        assert results == expected_results
        assert len(sent) == 1
        req = sent[0]
        assert isinstance(req, Transaction)
        assert req.operations == [
            Create("/tx/a", b"one", READ_ACL_UNSAFE, 0),
            Create2("/tx/b", b"two", OPEN_ACL_UNSAFE, 0),
            CreateContainer("/tx/c", b"", READ_ACL_UNSAFE, 4),
            CreateTTL("/tx/t", b"ttl", READ_ACL_UNSAFE, 6, 5000),
            SetData("/tx/a", b"updated", 1),
            SetData("/tx/a", None, -1),
            CheckVersion("/tx/a", 2),
            Delete("/tx/old", 3),
        ]

    def test_transaction_context_manager_commits_on_success(self) -> None:
        client, sent = _make_client_with_mock_call(lambda _req: [True])

        with client.transaction() as tx:
            tx.delete("/tmp")

        assert tx.committed is True
        assert sent == [Transaction([Delete("/tmp", -1)])]

    def test_transaction_context_manager_skips_commit_on_exception(
        self,
    ) -> None:
        client, sent = _make_client_with_mock_call(lambda _req: [])

        with pytest.raises(RuntimeError, match="boom"):
            with client.transaction() as tx:
                tx.delete("/tmp")
                raise RuntimeError("boom")

        assert tx.committed is False
        assert sent == []

    def test_transaction_rejects_reuse_after_commit(self) -> None:
        client, _ = _make_client_with_mock_call(lambda _req: [])
        tx = client.transaction()
        tx.commit()

        with pytest.raises(ValueError, match="Transaction already committed"):
            tx.commit()
        with pytest.raises(ValueError, match="Transaction already committed"):
            tx.delete("/a")
        with pytest.raises(ValueError, match="Transaction already committed"):
            tx.set_data("/a", b"x")
        with pytest.raises(ValueError, match="Transaction already committed"):
            tx.check("/a", 0)
        with pytest.raises(ValueError, match="Transaction already committed"):
            tx.create("/a")

    def test_transaction_op_validation(self) -> None:
        client = KazooClient()
        tx = client.transaction()

        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            tx.delete(1)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'version'"):
            tx.delete("/a", version=True)
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            tx.set_data(1, b"x")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'value'"):
            tx.set_data("/a", "str")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'version'"):
            tx.set_data("/a", b"x", version=False)
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            tx.check(1, 0)  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="Invalid type for 'version'"):
            tx.check("/a", True)

    def test_transaction_create_return_shape_and_chroot(self) -> None:
        from kazoo.protocol.serialization import ReplyHeader, ResponsePacket

        client = KazooClient(hosts="127.0.0.1:2181/app")

        def mock_call(
            op: object, async_result: IAsyncResult | None
        ) -> bool | None:
            assert isinstance(op, Transaction)
            assert async_result is not None
            raw_resp = [
                "/app/plain",
                ("/app/create2", DUMMY_STAT),
                ("/app/cont_str", DUMMY_STAT),
                ("/app/cont_data", DUMMY_STAT),
                ("/app/ttl_str", DUMMY_STAT),
                ("/app/ttl_data", DUMMY_STAT),
                DUMMY_STAT,
                True,
            ]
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

        tx = client.transaction()
        tx.create("/plain", b"1")
        tx.create("/create2", b"2", include_data=True)
        tx.create("/cont_str", b"3", container=True, include_data=False)
        tx.create("/cont_data", b"4", container=True, include_data=True)
        tx.create("/ttl_str", b"5", ttl=5000, include_data=False)
        tx.create("/ttl_data", b"6", ttl=5000, include_data=True)
        tx.set_data("/plain", b"updated")
        tx.delete("/plain")

        results = tx.commit()
        assert results == [
            "/plain",
            ("/create2", DUMMY_STAT),
            "/cont_str",
            ("/cont_data", DUMMY_STAT),
            "/ttl_str",
            ("/ttl_data", DUMMY_STAT),
            DUMMY_STAT,
            True,
        ]
        assert isinstance(results[2], str)
        assert isinstance(results[4], str)

    def test_transaction_failed_results_untouched_with_strip_stat(
        self,
    ) -> None:
        from kazoo.exceptions import NodeExistsError, RuntimeInconsistency
        from kazoo.protocol.serialization import ReplyHeader, ResponsePacket

        client = KazooClient(hosts="127.0.0.1:2181/app")
        err_results = [
            RuntimeInconsistency(),
            NodeExistsError(),
            RuntimeInconsistency(),
        ]

        def mock_call(
            op: object, async_result: IAsyncResult | None
        ) -> bool | None:
            assert isinstance(op, Transaction)
            assert async_result is not None
            client._connection._packet_router.read_response(
                ResponsePacket(
                    header=ReplyHeader(xid=1, zxid=1, err=0),
                    request=op,
                    async_object=async_result,
                    response=err_results,
                )
            )
            return None

        client._call = mock_call  # type: ignore[method-assign]

        tx = client.transaction()
        tx.create("/cont", b"", container=True, include_data=False)
        tx.create("/ttl", b"", ttl=5000, include_data=False)
        tx.delete("/other")

        results = tx.commit()
        assert len(results) == 3
        assert isinstance(results[0], RuntimeInconsistency)
        assert isinstance(results[1], NodeExistsError)
        assert isinstance(results[2], RuntimeInconsistency)

    def test_transaction_strip_stat_fast_fails_when_inactive(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Inactive()

        tx = client.transaction()
        tx.create("/cont", b"", container=True, include_data=False)
        res = tx.commit_async()
        assert res.ready()
        with pytest.raises(ConnectionClosedError):
            res.get()


class TestPersistentWatches:
    @pytest.mark.parametrize(
        "mode",
        [
            AddWatchMode.PERSISTENT,
            AddWatchMode.PERSISTENT_RECURSIVE,
            0,
            1,
        ],
    )
    def test_add_watch_modes_and_chroot(
        self, mode: AddWatchMode | int
    ) -> None:
        client, sent = _make_client_with_mock_call(
            lambda _req: True, hosts="127.0.0.1:2181/w"
        )

        assert client.add_watch("/node", _dummy_watch, mode) is None
        assert sent == [AddWatch("/w/node", _dummy_watch, mode)]

    def test_add_watch_propagates_unimplemented(self) -> None:
        def fail(_req: object) -> None:
            raise UnimplementedError()

        client, _ = _make_client_with_mock_call(fail)
        with pytest.raises(UnimplementedError):
            client.add_watch("/node", _dummy_watch, AddWatchMode.PERSISTENT)

    def test_add_watch_validation(self) -> None:
        client = KazooClient()
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.add_watch(123, _dummy_watch, AddWatchMode.PERSISTENT)  # type: ignore[arg-type]
        for bad_watch in (None, "not_callable"):
            with pytest.raises(TypeError, match="Invalid type for 'watch'"):
                client.add_watch("/a", bad_watch, AddWatchMode.PERSISTENT)  # type: ignore[arg-type]
        for bad_mode in ("0", True, False):
            with pytest.raises(TypeError, match="Invalid type for 'mode'"):
                client.add_watch("/a", _dummy_watch, bad_mode)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="Invalid value for 'mode'"):
            client.add_watch("/a", _dummy_watch, 99)

    @pytest.mark.parametrize(
        "watcher_type",
        [WatcherType.CHILDREN, WatcherType.DATA, WatcherType.ANY, 1, 2, 3],
    )
    def test_remove_all_watches_types_and_chroot(
        self, watcher_type: WatcherType | int
    ) -> None:
        client, sent = _make_client_with_mock_call(
            lambda _req: None, hosts="127.0.0.1:2181/w"
        )

        assert client.remove_all_watches("/node", watcher_type) is None
        assert sent == [RemoveWatches("/w/node", watcher_type)]

    @pytest.mark.parametrize("exc_cls", [NoWatcherError, UnimplementedError])
    def test_remove_all_watches_propagates_errors(
        self, exc_cls: type[Exception]
    ) -> None:
        def fail(_req: object) -> None:
            raise exc_cls()

        client, _ = _make_client_with_mock_call(fail)
        with pytest.raises(exc_cls):
            client.remove_all_watches("/node", WatcherType.ANY)

    def test_remove_all_watches_validation(self) -> None:
        client = KazooClient()
        with pytest.raises(TypeError, match="Invalid type for 'path'"):
            client.remove_all_watches(123, WatcherType.ANY)  # type: ignore[arg-type]
        for bad_type in ("any", True, False):
            with pytest.raises(
                TypeError, match="Invalid type for 'watcher_type'"
            ):
                client.remove_all_watches("/a", bad_type)  # type: ignore[arg-type]
        with pytest.raises(
            ValueError, match="Invalid value for 'watcher_type'"
        ):
            client.remove_all_watches("/a", 99)


class TestRequestManagerIntegration:
    """Verify real KazooClient._call + RequestManager enqueue & fast-fail."""

    def test_ops_enqueue_into_request_manager_and_resolve(self) -> None:
        from unittest.mock import patch

        from kazoo.protocol.connection import ConnectionHandler

        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Connected()
        wakes = 0

        def fake_wake() -> bool:
            nonlocal wakes
            wakes += 1
            return True

        with patch.object(ConnectionHandler, "wake", side_effect=fake_wake):
            async_results = [
                client.get_async("/a"),
                client.set_async("/a", b"v"),
                client.exists_async("/a"),
                client.delete_async("/a"),
                client.get_children_async("/a"),
                client.get_acls_async("/a"),
                client.set_acls_async("/a", OPEN_ACL_UNSAFE),
                client.add_auth_async("digest", "u:p"),
                client.reconfig_async(None, None, "server.1=h:1:2;3"),
                client.add_watch_async(
                    "/a", _dummy_watch, AddWatchMode.PERSISTENT
                ),
                client.remove_all_watches_async("/a", WatcherType.ANY),
            ]
            tx = client.transaction()
            tx.create("/a", b"x")
            async_results.append(tx.commit_async())

        queue = client._request_manager.queue
        assert len(queue) == len(async_results)
        assert wakes == len(async_results)

        expected_types = [
            GetData,
            SetData,
            Exists,
            Delete,
            GetChildren,
            GetACL,
            SetACL,
            Auth,
            Reconfig,
            AddWatch,
            RemoveWatches,
            Transaction,
        ]
        for idx, (expected_cls, res) in enumerate(
            zip(expected_types, async_results)
        ):
            req, queued_res = queue.popleft()
            assert isinstance(req, expected_cls)
            assert queued_res is res
            assert not res.ready()
            res.set(f"ok-{idx}")
            assert res.get() == f"ok-{idx}"

    @pytest.mark.parametrize(
        ("state", "expected_exc"),
        [
            (Inactive(), ConnectionClosedError),
            (AuthFailed(), AuthFailedError),
            (ExpiredSession(), SessionExpiredError),
        ],
    )
    def test_ops_fast_fail_in_non_accepting_states(
        self,
        state: Any,
        expected_exc: type[Exception],
    ) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = state

        with pytest.raises(expected_exc):
            client.get("/a")
        with pytest.raises(expected_exc):
            client.set("/a", b"v")
        with pytest.raises(expected_exc):
            client.exists("/a")
        with pytest.raises(expected_exc):
            client.delete("/a")
        with pytest.raises(expected_exc):
            client.get_children("/a")
        with pytest.raises(expected_exc):
            client.get_acls("/a")
        with pytest.raises(expected_exc):
            client.set_acls("/a", OPEN_ACL_UNSAFE)
        with pytest.raises(expected_exc):
            client.add_auth("digest", "u:p")
        with pytest.raises(expected_exc):
            client.reconfig(None, None, "server.1=h:1:2;3")
        with pytest.raises(expected_exc):
            client.add_watch("/a", _dummy_watch, AddWatchMode.PERSISTENT)
        with pytest.raises(expected_exc):
            client.remove_all_watches("/a", WatcherType.ANY)
        tx = client.transaction()
        tx.delete("/a")
        with pytest.raises(expected_exc):
            tx.commit()

        assert len(client._request_manager.queue) == 0
