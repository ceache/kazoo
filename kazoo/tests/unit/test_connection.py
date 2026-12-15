from __future__ import annotations

import collections
import logging
import selectors
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from kazoo.client import KazooClient
from kazoo.exceptions import (
    ConfigurationError,
    ConnectionDropped,
    ConnectionLoss,
    KazooException,
    KazooTimeoutError,
    ReplyTooLargeError,
    SASLException,
    SessionClosedRequireSaslError,
    ZookeeperError,
)
from kazoo.loggingsupport import BLATHER
from kazoo.protocol import connection as connection_mod
from kazoo.protocol.connection import (
    ConnectionHandler,
    RWPinger,
)
from kazoo.protocol.framing import (
    JUTE_MAX_BUFFER,
    encode_request,
)
from kazoo.protocol.sasl import SASLConfig
from kazoo.protocol.serialization import (
    SASL,
    Close,
    Connect,
    GetData,
    Ping,
    ReplyHeader,
    ResponsePacket,
    WatchPacket,
    int_int_long_struct,
    int_struct,
    reply_header_struct,
    stat_struct,
)
from kazoo.protocol.session import (
    STOP_CONNECTING,
    RequestManager,
    RWServerAvailable,
    WatcherManager,
    _exception_to_event,
)
from kazoo.protocol.statemachine import (
    Authenticating,
    AuthFailed,
    AuthFailedEvent,
    AuthStage,
    CloseRequested,
    Closing,
    ConnectAttemptStarted,
    Connected,
    Connecting,
    ConnectionLostEvent,
    ConnectResponseReceived,
    EnqueueCloseRequest,
    Handshaking,
    Inactive,
    InvalidStateTransitionError,
    ResetSessionData,
    SendConnectPacket,
    SessionClosedEvent,
)
from kazoo.protocol.states import KeeperState
from kazoo.retry import KazooRetry, RetryFailedError
from kazoo.tests.unit._helpers import patch_module_time


def _write_buffer(data: bytes | None) -> bytes:
    if data is None:
        return int_struct.pack(-1)
    return int_struct.pack(len(data)) + data


def _make_mock_client(**kwargs: Any) -> Mock:
    client = Mock()
    handler = Mock()
    handler.lock_object = threading.Lock
    client.handler = handler
    client.hosts = [("127.0.0.1", 2181)]
    client._session_timeout = 10000
    client._session_id = None
    client._session_passwd = b""
    client.last_zxid = 0
    client.read_only = False
    client.auth_data = set()
    client._snapshot_auth_data = lambda: tuple(client.auth_data)
    client.use_ssl = False
    client.keyfile = None
    client.certfile = None
    client.ca = None
    client.keyfile_password = None
    client.verify_certs = True
    client.check_hostname = False
    client.client_state = KeeperState.CONNECTING
    client.concurrent_request_limit = None
    sm = Mock()
    sm.state = Connecting()
    client._state_machine = sm
    client._request_manager = RequestManager(lock=threading.Lock())
    client._watcher_manager = WatcherManager()
    for key, value in kwargs.items():
        setattr(client, key, value)
    return client


@contextmanager
def _patch_connection_monotonic(
    values: float | Iterable[float],
) -> Iterator[None]:
    """Patch connection.time.monotonic locally for the current thread."""
    with patch_module_time(connection_mod, monotonic=values):
        yield


@pytest.fixture
def patch_connection_random(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[int], Mock]:
    """Patch ``kazoo.protocol.connection.random`` locally for the test thread.

    Replaces only the module binding on ``kazoo.protocol.connection`` (leaving
    the global ``random`` module untouched) and counts ``randint`` calls only
    on the test thread so background threads from other tests cannot interfere.
    """
    real_random = connection_mod.random
    test_tid = threading.get_ident()

    def _install(value: int) -> Mock:
        recorded = Mock(return_value=value)

        def _randint(a: int, b: int) -> int:
            if threading.get_ident() == test_tid:
                return int(recorded(a, b))
            return real_random.randint(a, b)

        proxy = SimpleNamespace(
            randint=_randint,
            shuffle=real_random.shuffle,
        )
        monkeypatch.setattr(connection_mod, "random", proxy)
        return recorded

    return _install


def _attach_fake_selector(
    conn: ConnectionHandler,
    sock: Any,
    *,
    ready: bool = True,
    read_sock: Any = None,
) -> Any:
    """Attach a stateful fake BaseSelector mirroring _setup_selector()."""

    class _FakeSelector:
        def __init__(self) -> None:
            self.keys: dict[Any, selectors.SelectorKey] = {}
            self.modifies: list[tuple[Any, int, Any]] = []
            self.select_calls: list[tuple[float | None, int]] = []
            self.ready = ready

        def register(
            self, fileobj: Any, events: int, data: Any = None
        ) -> selectors.SelectorKey:
            if fileobj in self.keys:
                raise KeyError(fileobj)
            key = selectors.SelectorKey(fileobj, 0, events, data)
            self.keys[fileobj] = key
            return key

        def modify(
            self, fileobj: Any, events: int, data: Any = None
        ) -> selectors.SelectorKey:
            if fileobj not in self.keys:
                raise KeyError(fileobj)
            self.modifies.append((fileobj, events, data))
            key = selectors.SelectorKey(fileobj, 0, events, data)
            self.keys[fileobj] = key
            return key

        def unregister(self, fileobj: Any) -> selectors.SelectorKey:
            return self.keys.pop(fileobj)

        def get_key(self, fileobj: Any) -> selectors.SelectorKey:
            return self.keys[fileobj]

        def select(
            self, timeout: float | None = None
        ) -> list[tuple[selectors.SelectorKey, int]]:
            zk_key = self.keys[sock]
            self.select_calls.append((timeout, zk_key.events))
            if not self.ready:
                return []
            return [(zk_key, zk_key.events)]

        def close(self) -> None:
            self.keys.clear()

    sel = _FakeSelector()
    conn._transport.selector = sel  # type: ignore[assignment]
    conn._transport.socket = sock
    if read_sock is not None:
        conn._transport.read_sock = read_sock
    conn._setup_selector()
    return sel


class TestConnectionAuthExceptions:
    def test_connect_attempt_sasl_exception(self) -> None:
        client = _make_mock_client()
        retry = KazooRetry()
        connection = ConnectionHandler(client, retry)

        with patch.object(
            client.handler,
            "create_connection",
            side_effect=SASLException("library error"),
        ):
            result = connection._connect_attempt(
                "127.0.0.1", "127.0.0.1", 2181, retry
            )
            assert result is STOP_CONNECTING
            assert client.send_event.call_count == 2
            assert client.send_event.call_args_list[0][0][0] == (
                ConnectAttemptStarted(host="127.0.0.1", port=2181)
            )
            event = client.send_event.call_args_list[1][0][0]
            assert isinstance(event, AuthFailedEvent)
            assert isinstance(event.error, SASLException)

    def test_connect_attempt_session_closed_require_sasl(self) -> None:
        client = _make_mock_client()
        retry = KazooRetry()
        connection = ConnectionHandler(client, retry)

        with patch.object(
            client.handler,
            "create_connection",
            side_effect=SessionClosedRequireSaslError(
                "session closed require sasl"
            ),
        ):
            result = connection._connect_attempt(
                "127.0.0.1", "127.0.0.1", 2181, retry
            )
            assert result is STOP_CONNECTING
            assert client.send_event.call_count == 2
            assert client.send_event.call_args_list[0][0][0] == (
                ConnectAttemptStarted(host="127.0.0.1", port=2181)
            )
            event = client.send_event.call_args_list[1][0][0]
            assert isinstance(event, AuthFailedEvent)
            assert isinstance(event.error, SessionClosedRequireSaslError)

    def test_connection_handler_with_typed_sasl_config(self) -> None:
        client = _make_mock_client()
        retry = KazooRetry()
        cfg = SASLConfig(
            mechanism="DIGEST-MD5", username="user", password="pwd"
        )
        connection = ConnectionHandler(client, retry, sasl_config=cfg)
        assert connection.sasl_config == cfg
        assert not hasattr(connection, "sasl_options")

    def test_step_sasl_appends_pending_and_fail_all_skips_none(self) -> None:
        client = _make_mock_client()
        connection = ConnectionHandler(client, KazooRetry())
        exchange = Mock()
        exchange.is_complete = False
        exchange.next_token.return_value = b"init-token"
        connection._loop.sasl_exchange = exchange

        with patch.object(ConnectionHandler, "_submit") as mock_submit:
            connection._step_sasl(challenge=None)

        assert len(connection._requests.pending) == 1
        req, async_obj, xid = connection._requests.pending[0]
        assert isinstance(req, SASL)
        assert req.challenge == b"init-token"
        assert async_obj is None
        assert xid == 1
        mock_submit.assert_called_once_with(
            req, connection._timers.connect_timeout, 1
        )
        connection._requests.fail_all(KeeperState.CONNECTING)
        assert len(connection._requests.pending) == 0


class TestConnectionXidMismatch:
    def test_decode_packet_xid_mismatch_sets_exception_and_raises(
        self,
    ) -> None:
        client = _make_mock_client()
        async_obj = Mock()
        request = Mock()
        expected_xid = 1

        connection = ConnectionHandler(client, KazooRetry())
        connection._requests.pending = collections.deque(
            [(request, async_obj, expected_xid)]
        )
        wire = reply_header_struct.pack(2, 100, 0)

        with pytest.raises(ConnectionDropped) as exc_info:
            connection._frame_decoder._decode_packet(wire)

        assert exc_info.value.args == (
            "xids do not match, expected 1 received 2",
        )
        async_obj.set_exception.assert_called_once()
        err = async_obj.set_exception.call_args[0][0]
        assert isinstance(err, ConnectionLoss)
        assert err.args == ("xids do not match, expected 1 received 2",)
        assert exc_info.value.__cause__ is err

    def test_execute_effect_send_connect_packet(self) -> None:
        client = _make_mock_client()
        connection = ConnectionHandler(client, KazooRetry())
        connect_packet = Connect(0, 0, 10000, 0, b"", False)
        with patch.object(ConnectionHandler, "_submit") as mock_submit:
            connection.execute_effect(
                SendConnectPacket(connect=connect_packet, timeout=5.0)
            )
            mock_submit.assert_called_once_with(connect_packet, 5.0)

    def test_execute_effect_read_connect_response_packet(self) -> None:
        from kazoo.protocol.statemachine import Handshaking

        client = _make_mock_client()
        client._state_machine.state = Handshaking(host="127.0.0.1", port=2181)
        connection = ConnectionHandler(client, KazooRetry())
        body = bytearray()
        body.extend(int_int_long_struct.pack(0, 30000, 12345))
        body.extend(_write_buffer(b"password12345678"))
        body.extend([0])
        chunks = [int_struct.pack(len(body)), bytes(body)]
        sock = Mock()

        def fake_recv_into(buf: memoryview) -> int:
            chunk = chunks.pop(0)
            buf[: len(chunk)] = chunk
            return len(chunk)

        sock.recv_into.side_effect = fake_recv_into
        connection._transport.socket = sock
        connection._read_handshake_packet()
        assert client.send_event.call_count == 1
        event = client.send_event.call_args[0][0]
        assert isinstance(event, ConnectResponseReceived)
        assert event.connect_result.session_id == 12345
        assert event.connect_result.time_out == 30000
        assert event.connect_result.passwd == b"password12345678"
        assert event.connect_result.read_only is False

    def test_execute_effect_reset_session_data(self) -> None:
        client = _make_mock_client()
        retry = Mock()
        connection = ConnectionHandler(client, KazooRetry())
        connection._loop.current_retry = retry
        connection.execute_effect(ResetSessionData(KeeperState.CLOSED))
        retry.reset.assert_called_once()

    def test_read_socket_dispatches_to_decoder_on_mismatch(
        self,
    ) -> None:
        client = _make_mock_client()
        async_obj = Mock()
        request = Mock()

        connection = ConnectionHandler(client, KazooRetry())
        connection._requests.pending = collections.deque(
            [(request, async_obj, 5)]
        )
        body = reply_header_struct.pack(6, 200, 0)
        wire = int_struct.pack(len(body)) + body
        sock = Mock()

        def fake_recv_into(buf: memoryview) -> int:
            buf[: len(wire)] = wire
            return len(wire)

        sock.recv_into.side_effect = fake_recv_into
        connection._transport.socket = sock

        with pytest.raises(ConnectionDropped) as exc_info:
            connection._read_socket(read_timeout=1.0)

        assert exc_info.value.args == (
            "xids do not match, expected 5 received 6",
        )
        async_obj.set_exception.assert_called_once()
        err = async_obj.set_exception.call_args[0][0]
        assert isinstance(err, ConnectionLoss)
        assert err.args == ("xids do not match, expected 5 received 6",)
        assert exc_info.value.__cause__ is err

    def test_connect_attempt_xid_mismatch_reconnects_and_fails_all_pending(
        self,
    ) -> None:
        """XID mismatch triggers ConnectionLostEvent without killing loop."""
        from kazoo.protocol.statemachine import (
            Connected,
            ConnectionLostEvent,
        )

        client = _make_mock_client()
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        connection = ConnectionHandler(client, KazooRetry())

        a1, a2 = Mock(), Mock()
        connection._requests.record_pending(GetData("/a", None), a1, 1)
        connection._requests.record_pending(GetData("/b", None), a2, 2)

        body = reply_header_struct.pack(99, 200, 0)
        wire = int_struct.pack(len(body)) + body
        sock = Mock()
        sock.recv_into.side_effect = lambda buf: (
            buf.__setitem__(slice(0, len(wire)), wire),
            len(wire),
        )[1]

        def fail_pending_on_lost(event: Any) -> None:
            if isinstance(event, ConnectionLostEvent):
                connection._requests.fail_in_flight(ConnectionLoss())

        client.send_event.side_effect = fail_pending_on_lost

        with (
            patch.object(ConnectionHandler, "_open_socket", return_value=sock),
            patch.object(ConnectionHandler, "_setup_selector"),
            patch.object(
                ConnectionHandler,
                "_run_io_loop",
                side_effect=lambda: connection._read_socket(read_timeout=1.0),
            ),
        ):
            result = connection._connect_attempt(
                "127.0.0.1", "127.0.0.1", 2181, KazooRetry()
            )

        assert result is None
        events = [call.args[0] for call in client.send_event.call_args_list]
        lost_events = [e for e in events if isinstance(e, ConnectionLostEvent)]
        assert len(lost_events) == 1
        assert "xids do not match" in lost_events[0].reason
        a1.set_exception.assert_called_once()
        assert isinstance(a1.set_exception.call_args[0][0], ConnectionLoss)
        a2.set_exception.assert_called_once()
        assert isinstance(a2.set_exception.call_args[0][0], ConnectionLoss)
        assert len(connection._requests.pending) == 0


class TestPersistentWatchEvents:
    def test_find_persistent_recursive_watchers(self) -> None:
        client = _make_mock_client()
        w_root = Mock()
        w_a = Mock()
        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.persistent_recursive_watchers = {
            "/": [w_root],
            "/a": [w_a],
        }

        assert connection._watchers.find_persistent_recursive("/") == [w_root]
        assert connection._watchers.find_persistent_recursive("/b") == [w_root]
        assert connection._watchers.find_persistent_recursive("/a") == [
            w_root,
            w_a,
        ]
        assert connection._watchers.find_persistent_recursive("/a/b") == [
            w_root,
            w_a,
        ]
        assert connection._watchers.find_persistent_recursive("/a/b/c") == [
            w_root,
            w_a,
        ]

    def test_child_event_triggers_persistent_watcher(self) -> None:
        client = _make_mock_client()
        client._state_machine.state = Connected()
        client.unchroot.side_effect = lambda p: p
        w_child = Mock()
        w_pers = Mock()

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.child_watchers = {"/a": {w_child}}
        connection._watchers.persistent_watchers = {"/a": {w_pers}}
        connection._watchers.persistent_recursive_watchers = {}

        connection._packet_router.read_watch_event(
            WatchPacket(zxid=-1, type=4, state=3, path="/a")
        )

        # Both child watch and persistent watch should be dispatched
        assert client.handler.dispatch_callback.call_count == 2
        callbacks = [
            call.args[0]
            for call in client.handler.dispatch_callback.call_args_list
        ]
        called_funcs = {cb.func for cb in callbacks}
        assert called_funcs == {w_child, w_pers}
        # One-time child watcher should be popped
        assert "/a" not in connection._watchers.child_watchers
        # Persistent watcher should remain
        assert connection._watchers.persistent_watchers["/a"] == {w_pers}

    def test_created_event_triggers_persistent_and_recursive_watchers(
        self,
    ) -> None:
        client = _make_mock_client()
        client._state_machine.state = Connected()
        client.unchroot.side_effect = lambda p: p
        w_data = Mock()
        w_pers = Mock()
        w_rec = Mock()

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.data_watchers = {"/a/b": {w_data}}
        connection._watchers.persistent_watchers = {"/a/b": {w_pers}}
        connection._watchers.persistent_recursive_watchers = {"/a": [w_rec]}

        connection._packet_router.read_watch_event(
            WatchPacket(zxid=-1, type=1, state=3, path="/a/b")
        )

        assert client.handler.dispatch_callback.call_count == 3
        callbacks = [
            call.args[0]
            for call in client.handler.dispatch_callback.call_args_list
        ]
        called_funcs = {cb.func for cb in callbacks}
        assert called_funcs == {w_data, w_pers, w_rec}
        # One-time data watcher should be popped
        assert "/a/b" not in connection._watchers.data_watchers
        # Persistent and recursive watchers remain
        assert connection._watchers.persistent_watchers["/a/b"] == {w_pers}
        assert connection._watchers.persistent_recursive_watchers["/a"] == [
            w_rec
        ]

    def test_changed_event_triggers_persistent_and_recursive_watchers(
        self,
    ) -> None:
        client = _make_mock_client()
        client._state_machine.state = Connected()
        client.unchroot.side_effect = lambda p: p
        w_data = Mock()
        w_pers = Mock()
        w_rec = Mock()

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.data_watchers = {"/a/b": {w_data}}
        connection._watchers.persistent_watchers = {"/a/b": {w_pers}}
        connection._watchers.persistent_recursive_watchers = {"/a": [w_rec]}

        connection._packet_router.read_watch_event(
            WatchPacket(zxid=-1, type=3, state=3, path="/a/b")
        )

        assert client.handler.dispatch_callback.call_count == 3
        # One-time data watcher should be popped
        assert "/a/b" not in connection._watchers.data_watchers
        # Persistent and recursive watchers remain
        assert connection._watchers.persistent_watchers["/a/b"] == {w_pers}
        assert connection._watchers.persistent_recursive_watchers["/a"] == [
            w_rec
        ]

    def test_deleted_event_triggers_all_watchers(self) -> None:
        client = _make_mock_client()
        client._state_machine.state = Connected()
        client.unchroot.side_effect = lambda p: p
        w_data = Mock()
        w_child = Mock()
        w_pers = Mock()
        w_rec = Mock()

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.data_watchers = {"/a": {w_data}}
        connection._watchers.child_watchers = {"/a": {w_child}}
        connection._watchers.persistent_watchers = {"/a": {w_pers}}
        connection._watchers.persistent_recursive_watchers = {"/": [w_rec]}

        connection._packet_router.read_watch_event(
            WatchPacket(zxid=-1, type=2, state=3, path="/a")
        )

        assert client.handler.dispatch_callback.call_count == 4
        # Data and child watchers should be popped
        assert "/a" not in connection._watchers.data_watchers
        assert "/a" not in connection._watchers.child_watchers
        # Persistent and recursive watchers remain
        assert connection._watchers.persistent_watchers["/a"] == {w_pers}
        assert connection._watchers.persistent_recursive_watchers["/"] == [
            w_rec
        ]

    def test_watch_event_dispatches_zxid(self) -> None:
        """Test that watch events dispatched via ConnectionHandler include the
        zxid.
        """
        client = _make_mock_client()
        client._state_machine.state = Connected()
        client.unchroot.side_effect = lambda p: p
        watcher = Mock()

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.data_watchers = {"/node": {watcher}}
        connection._watchers.persistent_watchers = {}
        connection._watchers.persistent_recursive_watchers = {}

        connection._packet_router.read_watch_event(
            WatchPacket(zxid=99999, type=1, state=3, path="/node")
        )

        assert client.handler.dispatch_callback.call_count == 1
        cb = client.handler.dispatch_callback.call_args[0][0]
        ev = cb.args[0]
        assert ev.path == "/node"
        assert ev.zxid == 99999

    def test_watch_event_dispatches_zxid_to_persistent_and_recursive_watchers(
        self,
    ) -> None:
        """Test that ConnectionHandler dispatches zxid to persistent and
        persistent recursive watchers.
        """
        client = _make_mock_client()
        client._state_machine.state = Connected()
        client.unchroot.side_effect = lambda p: p
        w_pers = Mock()
        w_rec = Mock()

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.data_watchers = {}
        connection._watchers.persistent_watchers = {"/node": {w_pers}}
        connection._watchers.persistent_recursive_watchers = {"/": [w_rec]}

        connection._packet_router.read_watch_event(
            WatchPacket(zxid=88888, type=3, state=3, path="/node")
        )

        assert client.handler.dispatch_callback.call_count == 2
        callbacks = [
            call.args[0]
            for call in client.handler.dispatch_callback.call_args_list
        ]
        assert {cb.func for cb in callbacks} == {w_pers, w_rec}
        for cb in callbacks:
            ev = cb.args[0]
            assert ev.path == "/node"
            assert ev.zxid == 88888

    def test_watched_event_no_zxid_default(self) -> None:
        """Test that WatchedEvent defaults zxid to NO_ZXID (-1)."""
        from kazoo.protocol.states import EventType, WatchedEvent

        ev = WatchedEvent(EventType.NONE, KeeperState.CONNECTED, None)
        assert ev.zxid == WatchedEvent.NO_ZXID
        assert ev.zxid == -1

    def test_watched_event_immutability(self) -> None:
        """Test that WatchedEvent instances are immutable."""
        from kazoo.protocol.states import EventType, WatchedEvent

        ev = WatchedEvent(EventType.CREATED, KeeperState.CONNECTED, "/a", 100)
        with pytest.raises(AttributeError):
            ev.zxid = 200  # type: ignore[misc]

    def test_watched_event_properties_and_defaults(self) -> None:
        """Test WatchedEvent attributes, defaults, and tuple unpacking."""
        from kazoo.protocol.states import EventType, WatchedEvent

        ev = WatchedEvent(EventType.CREATED, KeeperState.CONNECTED, "/a")
        assert ev.type == EventType.CREATED
        assert ev.state == KeeperState.CONNECTED
        assert ev.path == "/a"
        assert ev.zxid == WatchedEvent.NO_ZXID
        assert ev.zxid == -1

        ev_with_zxid = WatchedEvent(
            EventType.CHANGED, KeeperState.CONNECTED, "/b", 42
        )
        assert ev_with_zxid.zxid == 42
        assert ev_with_zxid[0] == EventType.CHANGED
        assert ev_with_zxid[1] == KeeperState.CONNECTED
        assert ev_with_zxid[2] == "/b"
        assert ev_with_zxid[3] == 42
        assert ev_with_zxid == (
            EventType.CHANGED,
            KeeperState.CONNECTED,
            "/b",
            42,
        )


class TestConnectionHandlerWatchRegistration:
    """Unit tests for ConnectionHandler registering and removing watchers in
    read_response.
    """

    def test_read_response_add_watch_persistent(self) -> None:
        from collections import defaultdict

        from kazoo.protocol.serialization import AddWatch
        from kazoo.protocol.states import AddWatchMode

        client = _make_mock_client()
        w = Mock()
        async_obj = Mock()
        request = AddWatch("/a", w, AddWatchMode.PERSISTENT)

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.persistent_watchers = defaultdict(set)
        connection._watchers.persistent_recursive_watchers = defaultdict(set)

        header = ReplyHeader(xid=1, zxid=10, err=0)
        connection._packet_router.read_response(
            ResponsePacket(
                header=header, request=request, async_object=async_obj
            )
        )

        assert connection._watchers.persistent_watchers["/a"] == {w}
        assert len(connection._watchers.persistent_recursive_watchers) == 0
        async_obj.set.assert_called_once_with(None)

    def test_read_response_add_watch_persistent_recursive(self) -> None:
        from collections import defaultdict

        from kazoo.protocol.serialization import AddWatch
        from kazoo.protocol.states import AddWatchMode

        client = _make_mock_client()
        w = Mock()
        async_obj = Mock()
        request = AddWatch("/a", w, AddWatchMode.PERSISTENT_RECURSIVE)

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.persistent_watchers = defaultdict(set)
        connection._watchers.persistent_recursive_watchers = defaultdict(set)

        header = ReplyHeader(xid=1, zxid=10, err=0)
        connection._packet_router.read_response(
            ResponsePacket(
                header=header, request=request, async_object=async_obj
            )
        )

        assert connection._watchers.persistent_recursive_watchers["/a"] == {w}
        assert len(connection._watchers.persistent_watchers) == 0

    def test_read_response_remove_watches_children(self) -> None:
        from kazoo.protocol.serialization import RemoveWatches
        from kazoo.protocol.states import WatcherType

        client = _make_mock_client()
        w1, w2 = Mock(), Mock()
        async_obj = Mock()
        request = RemoveWatches("/a", WatcherType.CHILDREN)

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.child_watchers = {"/a": {w1}}
        connection._watchers.data_watchers = {"/a": {w2}}

        header = ReplyHeader(xid=1, zxid=10, err=0)
        connection._packet_router.read_response(
            ResponsePacket(
                header=header, request=request, async_object=async_obj
            )
        )

        assert "/a" not in connection._watchers.child_watchers
        assert connection._watchers.data_watchers["/a"] == {w2}

    def test_read_response_remove_watches_data(self) -> None:
        from kazoo.protocol.serialization import RemoveWatches
        from kazoo.protocol.states import WatcherType

        client = _make_mock_client()
        w1, w2 = Mock(), Mock()
        async_obj = Mock()
        request = RemoveWatches("/a", WatcherType.DATA)

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.child_watchers = {"/a": {w1}}
        connection._watchers.data_watchers = {"/a": {w2}}

        header = ReplyHeader(xid=1, zxid=10, err=0)
        connection._packet_router.read_response(
            ResponsePacket(
                header=header, request=request, async_object=async_obj
            )
        )

        assert "/a" not in connection._watchers.data_watchers
        assert connection._watchers.child_watchers["/a"] == {w1}

    def test_read_response_remove_watches_any(self) -> None:
        from kazoo.protocol.serialization import RemoveWatches
        from kazoo.protocol.states import WatcherType

        client = _make_mock_client()
        w1, w2, w3, w4 = Mock(), Mock(), Mock(), Mock()
        async_obj = Mock()
        request = RemoveWatches("/a", WatcherType.ANY)

        connection = ConnectionHandler(client, KazooRetry())
        connection._watchers.child_watchers = {"/a": {w1}}
        connection._watchers.data_watchers = {"/a": {w2}}
        connection._watchers.persistent_watchers = {"/a": {w3}}
        connection._watchers.persistent_recursive_watchers = {"/a": {w4}}

        header = ReplyHeader(xid=1, zxid=10, err=0)
        connection._packet_router.read_response(
            ResponsePacket(
                header=header, request=request, async_object=async_obj
            )
        )

        assert "/a" not in connection._watchers.child_watchers
        assert "/a" not in connection._watchers.data_watchers
        assert "/a" not in connection._watchers.persistent_watchers
        assert "/a" not in connection._watchers.persistent_recursive_watchers

    def test_read_response_add_watch_unexpected_mode(self) -> None:
        from kazoo.protocol.serialization import AddWatch

        client = _make_mock_client()
        w = Mock()
        async_obj = Mock()
        request = AddWatch("/a", w, 999)  # invalid mode

        connection = ConnectionHandler(client, KazooRetry())
        header = ReplyHeader(xid=1, zxid=10, err=0)
        with pytest.raises(ValueError, match="Unexpected AddWatchMode: 999"):
            connection._packet_router.read_response(
                ResponsePacket(
                    header=header, request=request, async_object=async_obj
                )
            )

    def test_read_response_remove_watches_unexpected_type(self) -> None:
        from kazoo.protocol.serialization import RemoveWatches

        client = _make_mock_client()
        async_obj = Mock()
        request = RemoveWatches("/a", 999)  # invalid type

        connection = ConnectionHandler(client, KazooRetry())
        header = ReplyHeader(xid=1, zxid=10, err=0)
        with pytest.raises(ValueError, match="Unexpected WatcherType: 999"):
            connection._packet_router.read_response(
                ResponsePacket(
                    header=header, request=request, async_object=async_obj
                )
            )


class TestRWServerSelection:
    def test_rw_pinger_skips_down_and_ro_hosts_and_returns_hostip(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        send_fail_sock = Mock()
        send_fail_sock.sendall.side_effect = OSError("broken pipe")
        ro_sock = Mock()
        ro_sock.recv.return_value = b"ro"
        rw_sock = Mock()
        rw_sock.recv.return_value = b"rw"

        conns = {
            "10.0.0.1": send_fail_sock,
            "10.0.0.2": ro_sock,
            "10.0.0.3": rw_sock,
        }
        dialed: list[tuple[str, str, int, float | None]] = []

        def fake_connect(
            host: str, hostip: str, port: int, timeout: float | None
        ) -> Mock:
            dialed.append((host, hostip, port, timeout))
            if hostip == "10.0.0.0":
                raise OSError("connection refused")
            return conns[hostip]

        logger = logging.getLogger("kazoo.test.rwpinger")
        pinger = RWPinger(
            [
                ("refused.example", "10.0.0.0", 2180),
                ("sendfail.example", "10.0.0.1", 2181),
                ("ro.example", "10.0.0.2", 2182),
                ("rw.example", "10.0.0.3", 2183),
            ],
            fake_connect,
            timeout=0.75,
            logger=logger,
        )

        with caplog.at_level(logging.DEBUG, logger="kazoo.test.rwpinger"):
            # Each probe_next() probes at most one endpoint
            assert pinger.probe_next() is None
            assert len(dialed) == 1
            assert pinger.probe_next() is None
            assert len(dialed) == 2
            assert pinger.probe_next() is None
            assert len(dialed) == 3
            result = pinger.probe_next()

        assert result == ("rw.example", "10.0.0.3", 2183)
        assert pinger.delay == 0.5
        assert dialed == [
            ("refused.example", "10.0.0.0", 2180, 0.75),
            ("sendfail.example", "10.0.0.1", 2181, 0.75),
            ("ro.example", "10.0.0.2", 2182, 0.75),
            ("rw.example", "10.0.0.3", 2183, 0.75),
        ]
        for s in (send_fail_sock, ro_sock, rw_sock):
            assert s.settimeout.call_count >= 1
            for call_args in s.settimeout.call_args_list:
                assert 0.0 < call_args.args[0] <= 0.75
        send_fail_sock.close.assert_called_once()
        ro_sock.close.assert_called_once()
        rw_sock.close.assert_called_once()
        assert (
            "Pinging server for r/w: rw.example(10.0.0.3):2183" in caplog.text
        )

    def test_rw_pinger_empty_hosts_returns_none(self) -> None:
        pinger = RWPinger([], Mock())
        assert pinger.probe_next(now=10.0, jitter_fn=lambda: 0.0) is None

    def test_rw_pinger_last_attempt_setter_invalidates_backoff_until(
        self, patch_connection_random: Callable[[int], Mock]
    ) -> None:
        """Mutating RWPinger.last_attempt clears cached backoff."""
        ro_sock = Mock()
        ro_sock.recv.return_value = b"ro"
        dialed: list[str] = []

        def fake_connect(
            host: str, hostip: str, port: int, timeout: float | None
        ) -> Mock:
            dialed.append(host)
            return ro_sock

        pinger = RWPinger([("ro1.example", "10.0.0.1", 2181)], fake_connect)
        patch_connection_random(0)
        with _patch_connection_monotonic(100.0):
            assert pinger.probe_next() is None
            assert len(dialed) == 1
            # Enter backoff window, caching _backoff_until = 100.5.
            assert pinger.probe_next() is None
            assert len(dialed) == 1
            assert pinger._backoff_until == pytest.approx(100.5)

            # Backdating last_attempt must invalidate cached _backoff_until.
            pinger.last_attempt = 99.0
            assert pinger._backoff_until is None
            assert pinger.probe_next() is None
            assert len(dialed) == 2

    def test_rw_pinger_exponential_backoff(
        self, patch_connection_random: Callable[[int], Mock]
    ) -> None:
        ro_sock = Mock()
        ro_sock.recv.return_value = b"ro"
        dialed: list[tuple[str, str, int, float | None]] = []

        def fake_connect(
            host: str, hostip: str, port: int, timeout: float | None
        ) -> Mock:
            dialed.append((host, hostip, port, timeout))
            return ro_sock

        now = 100.0
        pinger = RWPinger(
            [
                ("ro1.example", "10.0.0.1", 2181),
                ("ro2.example", "10.0.0.2", 2182),
            ],
            fake_connect,
        )

        patch_connection_random(0)
        with patch(
            "kazoo.protocol.connection.time.monotonic",
            side_effect=lambda: now,
        ):
            # First run-through steps one host per probe_next() before back-off
            assert pinger.probe_next() is None
            assert len(dialed) == 1
            assert pinger.probe_next() is None
            assert len(dialed) == 2

            # Within initial 0.5s backoff -> skips without dialing
            now = 100.4
            assert pinger.probe_next() is None
            assert len(dialed) == 2

            # Past 0.5s -> second pass starts, next backoff doubles to 1.0s
            now = 100.5
            assert pinger.probe_next() is None
            assert len(dialed) == 3
            assert pinger.delay == 1.0
            assert pinger.probe_next() is None
            assert len(dialed) == 4

            now = 101.4
            assert pinger.probe_next() is None
            assert len(dialed) == 4

            # Past 1.0s -> third pass starts
            now = 101.5
            assert pinger.probe_next() is None
            assert len(dialed) == 5
            assert pinger.delay == 2.0

    def test_server_pinger_reuses_host_ports_and_shares_open_socket(
        self,
    ) -> None:
        sock = Mock()
        sock.recv.return_value = b"rw"
        client = _make_mock_client(
            use_ssl=True,
            keyfile="k",
            certfile="c",
            ca="ca",
            keyfile_password="pw",
            verify_certs=True,
            check_hostname=True,
        )
        fake_ctx = Mock()
        client._get_ssl_context = Mock(return_value=fake_ctx)
        client.handler.create_connection.return_value = sock
        connection = ConnectionHandler(client, KazooRetry())
        connection._loop.host_ports = [("rw.example", "10.0.0.2", 2182)]

        pinger = connection._server_pinger()
        result = pinger.probe_next()

        assert result == ("rw.example", "10.0.0.2", 2182)
        client.handler.create_connection.assert_called_once_with(
            address=("10.0.0.2", 2182),
            timeout=1.0,
            ssl_context=fake_ctx,
            server_hostname="rw.example",
        )
        assert sock.settimeout.call_count == 2
        for call_args in sock.settimeout.call_args_list:
            assert 0.0 < call_args.args[0] <= 1.0
        sock.close.assert_called_once()

    def test_connect_loop_rw_server_uses_host_hostip_port_and_logs(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = _make_mock_client()
        sock = Mock()
        client.handler.create_connection.return_value = sock
        retry = KazooRetry()
        logger = logging.getLogger("kazoo.test.rw_attempt")
        connection = ConnectionHandler(client, retry, logger=logger)
        calls = 0

        def fake_io_loop() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                connection._loop.rw_server = ("rw.example", "10.0.0.2", 2182)
                raise RWServerAvailable()
            client._state_machine.state = Inactive()

        with (
            caplog.at_level(BLATHER, logger="kazoo.test.rw_attempt"),
            patch.object(
                ConnectionHandler,
                "_expand_client_hosts",
                return_value=[("ro.example", "10.0.0.1", 2181)],
            ),
            patch.object(ConnectionHandler, "_setup_selector"),
            patch.object(ConnectionHandler, "_close_socket"),
            patch.object(
                ConnectionHandler, "_run_io_loop", side_effect=fake_io_loop
            ),
        ):
            result = connection._connect_loop(retry)

        assert result is STOP_CONNECTING
        assert connection._loop.rw_server is None
        assert client.handler.create_connection.call_args.kwargs == {
            "address": ("10.0.0.2", 2182),
            "timeout": 10.0,
            "ssl_context": None,
            "server_hostname": "rw.example",
        }
        assert (
            "Found r/w server to use, rw.example(10.0.0.2):2182" in caplog.text
        )
        assert "Closing connection to rw.example(10.0.0.2):2182" in caplog.text

    def test_expand_client_hosts_uses_handler_getaddrinfo(self) -> None:
        import socket

        client = _make_mock_client(
            hosts=[("zk.example", 2181)], randomize_hosts=False
        )
        client.handler.getaddrinfo.return_value = [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("10.0.0.5", 2181),
            )
        ]
        connection = ConnectionHandler(client, KazooRetry())
        with patch.object(
            socket,
            "getaddrinfo",
            side_effect=AssertionError("stdlib getaddrinfo must not be used"),
        ):
            resolved = connection._expand_client_hosts()

        assert resolved == [("zk.example", "10.0.0.5", 2181)]
        client.handler.getaddrinfo.assert_called_once_with(
            "zk.example", 2181, 0, 0, socket.IPPROTO_TCP
        )

    def test_connect_loop_failover_uses_rw_server_hostip(self) -> None:
        client = _make_mock_client(
            hosts=[
                ("ro.example", 2181),
                ("other.example", 2183),
            ]
        )
        retry = KazooRetry()
        connection = ConnectionHandler(client, retry)

        expanded = [
            ("ro.example", "10.0.0.1", 2181),
            ("other.example", "10.0.0.3", 2183),
        ]
        open_calls: list[tuple[str, str, int]] = []

        def fake_open_socket(
            host: str, hostip: str, port: int, timeout: float | None = None
        ) -> Mock:
            open_calls.append((host, hostip, port))
            return Mock()

        def fake_io_loop() -> None:
            if len(open_calls) == 1:
                connection._loop.rw_server = ("rw.example", "10.0.0.2", 2182)
                raise RWServerAvailable()
            client._state_machine.state = Inactive()

        with (
            patch.object(
                ConnectionHandler,
                "_expand_client_hosts",
                return_value=expanded,
            ),
            patch.object(
                ConnectionHandler, "_open_socket", side_effect=fake_open_socket
            ),
            patch.object(ConnectionHandler, "_setup_selector"),
            patch.object(ConnectionHandler, "_close_socket"),
            patch.object(
                ConnectionHandler, "_run_io_loop", side_effect=fake_io_loop
            ),
        ):
            result = connection._connect_loop(retry)

        assert result is STOP_CONNECTING
        assert open_calls == [
            ("ro.example", "10.0.0.1", 2181),
            ("rw.example", "10.0.0.2", 2182),
        ]
        assert connection._loop.rw_server is None

    def test_connect_loop_retries_rw_server_on_last_host_max_tries_1(
        self,
    ) -> None:
        """Discovering an RW server on the last host connects without retry."""
        client = _make_mock_client(
            hosts=[
                ("ro.example", 2181),
            ]
        )
        retry = KazooRetry(max_tries=1, sleep_func=lambda _s: None)
        connection = ConnectionHandler(client, retry)

        expanded = [("ro.example", "10.0.0.1", 2181)]
        open_calls: list[tuple[str, str, int]] = []

        def fake_open_socket(
            host: str, hostip: str, port: int, timeout: float | None = None
        ) -> Mock:
            open_calls.append((host, hostip, port))
            return Mock()

        def fake_io_loop() -> None:
            if len(open_calls) == 1:
                connection._loop.rw_server = ("rw.example", "10.0.0.2", 2182)
                raise RWServerAvailable()
            client._state_machine.state = Inactive()

        with (
            patch.object(
                ConnectionHandler,
                "_expand_client_hosts",
                return_value=expanded,
            ),
            patch.object(
                ConnectionHandler, "_open_socket", side_effect=fake_open_socket
            ),
            patch.object(ConnectionHandler, "_setup_selector"),
            patch.object(ConnectionHandler, "_close_socket"),
            patch.object(
                ConnectionHandler, "_run_io_loop", side_effect=fake_io_loop
            ),
        ):
            result = retry(connection._connect_loop, retry)

        assert result is STOP_CONNECTING
        assert open_calls == [
            ("ro.example", "10.0.0.1", 2181),
            ("rw.example", "10.0.0.2", 2182),
        ]
        assert connection._loop.rw_server is None

    def test_zk_loop_finally_clears_stale_rw_server(self) -> None:
        """zk_loop clears stale _rw_server on exit across restarts."""
        client = _make_mock_client()
        client._state_machine.state = Inactive()
        connection = ConnectionHandler(client, KazooRetry())
        connection._loop.rw_server = ("stale-rw.example", "10.0.0.9", 2181)

        connection.zk_loop()

        assert connection._loop.rw_server is None
        assert connection.connection_stopped.is_set()

    def test_zk_loop_catches_retry_interrupted_silently(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Stopping during retry backoff must not log retry-failure warning."""
        from kazoo.retry import InterruptedError as RetryInterruptedError

        client = _make_mock_client()
        client._state_machine.state = Connecting()
        logger = logging.getLogger("kazoo.test.retry_interrupt")
        retry = KazooRetry(max_tries=5, sleep_func=lambda _s: None)
        connection = ConnectionHandler(client, retry, logger=logger)

        def interrupt_connect(_retry: KazooRetry) -> object:
            raise RetryInterruptedError("Interrupted")

        with (
            caplog.at_level(
                logging.WARNING, logger="kazoo.test.retry_interrupt"
            ),
            patch.object(
                ConnectionHandler,
                "_connect_loop",
                side_effect=interrupt_connect,
            ),
        ):
            connection.zk_loop()

        assert not caplog.records
        assert connection.connection_stopped.is_set()

    def test_rw_pinger_handles_fragmented_recv_and_eof(self) -> None:
        """RWPinger loops recv until >= 2 bytes or EOF."""
        frag_rw_sock = Mock()
        frag_rw_sock.recv.side_effect = [b"r", b"w"]
        eof_partial_sock = Mock()
        eof_partial_sock.recv.side_effect = [b"r", b""]
        eof_empty_sock = Mock()
        eof_empty_sock.recv.side_effect = [b""]

        sockets = {
            "10.0.0.1": eof_empty_sock,
            "10.0.0.2": eof_partial_sock,
            "10.0.0.3": frag_rw_sock,
        }

        pinger = RWPinger(
            [
                ("empty.example", "10.0.0.1", 2181),
                ("partial.example", "10.0.0.2", 2181),
                ("frag.example", "10.0.0.3", 2181),
            ],
            lambda _h, ip, _p, _t: sockets[ip],
        )
        assert pinger.probe_next() is None
        assert pinger.probe_next() is None
        assert pinger.probe_next() == ("frag.example", "10.0.0.3", 2181)
        assert frag_rw_sock.recv.call_count == 2
        assert eof_partial_sock.recv.call_count == 2
        assert eof_empty_sock.recv.call_count == 1

    def test_read_packet_none_socket_raises_connection_dropped(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = None
        with pytest.raises(ConnectionDropped, match="socket closed"):
            conn._read_packet(timeout=1.0)


class TestConnectionIOLoopDecomposition:
    def test_is_terminal_property(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())

        # Initially non-terminal
        assert conn._is_terminal is False

        # When state machine state is Connecting (non-terminal)
        client._state_machine.state = Connecting()
        assert conn._is_terminal is False

        # When state machine state is Inactive (terminal for connecting)
        client._state_machine.state = Inactive()
        assert conn._is_terminal is True

        # When state machine state is AuthFailed (terminal)
        client._state_machine.state = AuthFailed()
        assert conn._is_terminal is True

        client._state_machine.state = Connected()
        assert conn._is_terminal is False

    def test_compute_poll_timeout_non_session(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        conn._timers.connect_timeout = 5.0
        timeout = conn._compute_poll_timeout()
        assert timeout == 5.0

    def test_compute_poll_timeout_session_active(self) -> None:
        client = _make_mock_client()
        client._state_machine = Mock()
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        conn._timers.read_timeout = 10.0
        conn._timers.last_send = 100.0

        with _patch_connection_monotonic(102.0):
            timeout = conn._compute_poll_timeout()
            assert timeout > 0

        # Near-due and overdue non-ping deadlines must not be floored to
        # jitter_time (0.4s); they return the exact remaining time or 0.0.
        conn._timers.heartbeat_jitter = 0.4
        # deadline = 100.0 + 10.0 / 2.0 - 0.4 = 104.6
        assert conn._compute_poll_timeout(now=104.55) == pytest.approx(0.05)
        assert conn._compute_poll_timeout(now=104.6) == 0.0
        assert conn._compute_poll_timeout(now=105.0) == 0.0

    def test_dispatch_ready_events(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        events: list[Any] = []

        with patch.object(
            ConnectionHandler, "_emit_event", side_effect=events.append
        ):
            # 1. Empty ready set during Handshaking respects _phase_deadline
            client._state_machine.state = Handshaking(
                host="127.0.0.1", port=2181
            )
            conn._timers.phase_deadline = 100.0
            with _patch_connection_monotonic(99.9):
                conn._dispatch_ready_events(set())
            assert events == []
            with _patch_connection_monotonic(100.0):
                conn._dispatch_ready_events(set())
            assert len(events) == 1
            assert isinstance(events[0], ConnectionLostEvent)
            conn._timers.phase_deadline = None

            # 2. zk_socket ready during Handshaking -> _read_handshake_packet
            events.clear()
            handshake_called = False

            def fake_handshake() -> None:
                nonlocal handshake_called
                handshake_called = True

            with patch.object(
                ConnectionHandler,
                "_read_handshake_packet",
                side_effect=fake_handshake,
            ):
                conn._dispatch_ready_events({"zk_socket"})
            assert handshake_called is True
            assert len(events) == 0

            # 3. wakeup ready during non-connected state drains wakeup directly
            events.clear()
            conn._transport.selector = Mock()
            conn._transport.read_sock = Mock()
            conn._transport.read_sock.recv.side_effect = [
                b"\0",
                BlockingIOError(),
            ]
            conn._transport.selector.get_key.return_value = Mock(events=1)
            conn._dispatch_ready_events({"wakeup"})
            assert conn._transport.read_sock.recv.call_count == 1
            assert len(events) == 0

            # 4. deadline expired while session active -> sends ping directly
            events.clear()
            client._state_machine.state = Connected()
            conn._timers.read_timeout = 10.0
            conn._timers.last_send = 95.0
            conn._timers.last_recv = 95.0
            pings: list[float] = []
            with (
                patch.object(
                    ConnectionHandler, "_send_ping", side_effect=pings.append
                ),
                _patch_connection_monotonic(105.0),
            ):
                conn._dispatch_ready_events(set())
            assert len(pings) == 1
            assert conn._timers.ping_outstanding is True
            assert len(events) == 0

            # 5. Fast-path: zk_socket with active session bypasses SM
            events.clear()
            conn._timers.ping_outstanding = False
            read_called = False

            def fake_read_socket(*args: Any, **kwargs: Any) -> None:
                nonlocal read_called
                read_called = True

            conn._timers.last_send = 105.0
            conn._timers.last_recv = 105.0
            with (
                patch.object(
                    ConnectionHandler,
                    "_read_socket",
                    side_effect=fake_read_socket,
                ),
                _patch_connection_monotonic(105.0),
            ):
                conn._dispatch_ready_events({"zk_socket"})
            assert read_called is True
            assert len(events) == 0

            # 6. Fast-path: wakeup with active session calls _send_request
            events.clear()
            send_called = False

            def fake_send_request(*args: Any, **kwargs: Any) -> None:
                nonlocal send_called
                send_called = True

            with (
                patch.object(
                    ConnectionHandler,
                    "_send_request",
                    side_effect=fake_send_request,
                ),
                _patch_connection_monotonic(105.0),
            ):
                conn._dispatch_ready_events({"wakeup"})
            assert send_called is True
            assert len(events) == 0

    def test_run_io_loop_terminates_when_is_terminal(self) -> None:
        from kazoo.protocol.statemachine import Handshaking

        client = _make_mock_client()
        client._state_machine = Mock()
        client._state_machine.state = Handshaking(host="127.0.0.1", port=2181)
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()

        steps = 0

        def fake_poll_step() -> None:
            nonlocal steps
            steps += 1
            if steps == 3:
                client._state_machine.state = Inactive()

        with patch.object(
            ConnectionHandler, "_poll_step", side_effect=fake_poll_step
        ):
            conn._run_io_loop()
        assert steps == 3

    def test_run_io_loop_exits_without_spin_on_direct_teardown_events(
        self,
    ) -> None:
        """Direct ConnectionLost/SessionExpired closes socket without spin."""
        import socket

        from kazoo.protocol.statemachine import (
            ConnectionLostEvent,
            SessionExpiredEvent,
            Suspended,
        )

        for ev in (
            ConnectionLostEvent(reason="direct drop"),
            SessionExpiredEvent(session_id=42),
        ):
            client = KazooClient(hosts="127.0.0.1:2181")
            conn = client._connection
            s_a, s_b = socket.socketpair()
            try:
                s_a.setblocking(False)
                s_b.sendall(b"unread bytes")
                conn._transport.selector = client.handler.create_selector()
                conn._transport.socket = s_a
                conn._setup_selector()
                client._state_machine.state = Connected(
                    host="127.0.0.1", port=2181, session_id=42
                )
                client.send_event(ev)
                assert conn._transport.socket is None
                # Even if a socket were still set in a non-active state,
                # _run_io_loop exits immediately without spinning.
                conn._transport.socket = s_b
                if isinstance(ev, ConnectionLostEvent):
                    assert isinstance(client.state_machine, Suspended)
                conn._run_io_loop()
                conn._transport.socket = None
            finally:
                conn._close_selector()
                s_a.close()
                s_b.close()

    def test_run_io_loop_terminates_when_socket_closed(self) -> None:
        client = _make_mock_client()
        client._state_machine = Mock()
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()

        steps = 0

        def fake_poll_step() -> None:
            nonlocal steps
            steps += 1
            if steps == 2:
                conn._transport.socket = None

        with patch.object(
            ConnectionHandler, "_poll_step", side_effect=fake_poll_step
        ):
            conn._run_io_loop()
        assert steps == 2

    def test_wake_sends_byte_on_write_sock(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())

        # When write_sock is None, returns False
        assert conn.wake() is False

        # When write_sock is present, sends byte and returns True
        mock_sock = Mock()
        conn._transport.write_sock = mock_sock
        assert conn.wake() is True
        mock_sock.send.assert_called_once_with(b"\0")

        # When write_sock raises OSError, returns False
        mock_sock.send.side_effect = OSError("broken pipe")
        assert conn.wake() is False

    def test_write_partial_send_drains_remaining_bytes(
        self,
    ) -> None:
        client = _make_mock_client()
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        mock_sock = Mock()
        mock_wakeup = Mock()
        sel = _attach_fake_selector(
            conn, mock_sock, ready=True, read_sock=mock_wakeup
        )

        # Send 10 of 20 bytes initially, then remaining 10 on EVENT_WRITE
        mock_sock.send.side_effect = [10, 10]
        payload = b"0123456789abcdefghij"
        conn._write(payload)

        assert mock_sock.send.call_count == 1
        assert sel.get_key(mock_sock).events == (
            selectors.EVENT_READ | selectors.EVENT_WRITE
        )
        assert conn._wakeup_registered is True
        assert conn._has_pending_write is True

        # Next selector write readiness flushes tail and restores EVENT_READ
        conn._dispatch_ready_events({"zk_write"})
        assert mock_sock.send.call_count == 2
        assert conn._has_pending_write is False
        assert sel.get_key(mock_sock).events == selectors.EVENT_READ
        assert conn._wakeup_registered is True

    def test_write_timeout_during_drain(self) -> None:
        client = _make_mock_client()
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        mock_sock = Mock()
        mock_wakeup = Mock()
        sel = _attach_fake_selector(
            conn, mock_sock, ready=False, read_sock=mock_wakeup
        )

        # Send 10 of 20 bytes initially, then select times out past deadline
        conn._timers.heartbeat_jitter = 0.25
        mock_sock.send.return_value = 10
        payload = b"0123456789abcdefghij"
        with patch(
            "kazoo.protocol.connection.time.monotonic", return_value=10.0
        ):
            conn._write(payload, timeout=0.1)
            assert conn._compute_poll_timeout(now=10.0) == pytest.approx(0.1)
        assert sel.get_key(mock_sock).events == (
            selectors.EVENT_READ | selectors.EVENT_WRITE
        )
        assert conn._wakeup_registered is True

        with (
            patch(
                "kazoo.protocol.connection.time.monotonic", return_value=10.2
            ),
            pytest.raises(KazooTimeoutError, match="time-out during write"),
        ):
            conn._dispatch_ready_events(set())
        conn._close_socket()
        assert conn._has_pending_write is False
        assert conn._wakeup_registered is True

    def test_write_raises_connection_dropped_when_socket_is_none(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = None
        with pytest.raises(ConnectionDropped, match="socket closed"):
            conn._write(b"data", timeout=0.1)

    def test_unconditional_enqueue_and_wake(self) -> None:
        client = _make_mock_client()
        client._connection = Mock()
        client._connection.wake.return_value = True
        client._state_machine = Mock()
        client._state_machine.state = Connected()
        client._request_manager = RequestManager(lock=threading.Lock())

        r1, a1 = Mock(), Mock()
        r2, a2 = Mock(), Mock()

        # First request on empty queue triggers wake
        KazooClient._call(client, r1, a1)
        client._connection.wake.assert_called_once()

        # Second request on non-empty queue also triggers wake
        KazooClient._call(client, r2, a2)
        assert client._connection.wake.call_count == 2

    def test_send_request_batches_multiple_queued_requests(self) -> None:
        client = _make_mock_client()
        client.concurrent_request_limit = 10
        conn = ConnectionHandler(client, KazooRetry())
        sent_chunks: list[bytes] = []
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda v: (
            sent_chunks.append(bytes(v)) or len(v)
        )

        r1, a1 = Ping(), Mock()
        r2, a2 = Ping(), Mock()
        conn._requests.enqueue(r1, a1)
        conn._requests.enqueue(r2, a2)

        conn._send_request(10.0)

        # Both requests should have been dequeued, coalesced into 1 send()
        assert len(conn._requests.queue) == 0
        assert len(conn._requests.pending) == 2
        assert sent_chunks == [encode_request(r1, 1) + encode_request(r2, 2)]

    def test_poll_step_dispatches_queued_requests_when_session_active(
        self,
    ) -> None:
        client = _make_mock_client()
        client.concurrent_request_limit = 10
        client._state_machine = Mock()
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda v: len(v)

        r1, a1 = Ping(), Mock()
        conn._requests.enqueue(r1, a1)
        assert len(conn._requests.queue) == 1

        with patch.object(ConnectionHandler, "_select", return_value=set()):
            conn._poll_step()

        # Request should have been sent directly before/during poll step
        assert len(conn._requests.queue) == 0
        assert len(conn._requests.pending) == 1

    def test_session_established_wakes_selector_when_requests_queued(
        self,
    ) -> None:
        from kazoo.protocol.statemachine import SessionEstablished

        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())

        r1, a1 = Ping(), Mock()
        conn._requests.enqueue(r1, a1)

        with patch.object(ConnectionHandler, "wake") as mock_wake:
            conn.execute_effect(SessionEstablished())
            mock_wake.assert_called_once()

    def test_execute_effect_enqueue_close_request(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())

        with patch.object(ConnectionHandler, "wake") as mock_wake:
            conn.execute_effect(EnqueueCloseRequest())
            assert len(conn._requests.queue) == 1
            req, async_obj = conn._requests.queue[0]
            assert isinstance(req, Close)
            assert async_obj is None
            mock_wake.assert_called_once()

    def test_emit_event_unexpected_event_raises_connection_dropped(
        self,
    ) -> None:
        client = _make_mock_client()
        client.send_event.side_effect = InvalidStateTransitionError(
            state=Connecting(), event=Mock()
        )
        conn = ConnectionHandler(client, KazooRetry())

        with pytest.raises(ConnectionDropped) as exc_info:
            conn._emit_event(Mock())
        assert "unexpected event" in str(exc_info.value)

    def test_send_request_bypasses_limit_when_terminal(self) -> None:
        client = _make_mock_client()
        client.concurrent_request_limit = 1
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda v: len(v)

        # Enqueue 1 request that fills capacity
        r1, a1 = Ping(), Mock()
        conn._requests.enqueue(r1, a1)
        conn._send_request(10.0)
        assert len(conn._requests.pending) == 1
        assert not conn._requests.has_send_capacity(1)

        # Enqueue Close request
        r2, a2 = Close(), None
        conn._requests.enqueue(r2, a2)

        # When not terminal, _send_request cannot send r2
        conn._send_request(10.0)
        assert len(conn._requests.queue) == 1

        # When terminal, _send_request bypasses capacity and sends Close
        client._state_machine.state = Inactive()
        conn._send_request(10.0)
        assert len(conn._requests.queue) == 0
        assert len(conn._requests.pending) == 2

    def test_send_request_fails_requeued_tail_if_terminal(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()

        # Enqueue two requests; simulate _write transitioning state to
        # Inactive and raising ConnectionDropped after the first large frame
        # triggers a flush, leaving the second popped item unconsumed.
        big_req = GetData(
            "/" + "a" * (connection_mod._SEND_BATCH_MAX + 16), None
        )
        tail_req = Ping()
        a1 = Mock()
        a2 = Mock()
        conn._requests.enqueue(big_req, a1)
        conn._requests.enqueue(tail_req, a2)

        def fail_and_close(data: bytes | bytearray) -> int:
            client._state_machine.state = Inactive()
            raise OSError("closed mid-batch")

        conn._transport.socket.send.side_effect = fail_and_close

        with pytest.raises(ConnectionDropped):
            conn._send_request(10.0)

        assert len(conn._requests.queue) == 0
        assert len(conn._requests.pending) == 0
        a2.set_exception.assert_called_once()
        assert isinstance(a2.set_exception.call_args[0][0], ConnectionLoss)

    def test_send_request_and_health_checks_amortize_queue_lock(self) -> None:
        class _CountingLock:
            def __init__(self) -> None:
                self.acquires = 0

            def __enter__(self) -> None:
                self.acquires += 1

            def __exit__(self, *args: Any) -> None:
                pass

        lock = _CountingLock()
        client = _make_mock_client()
        client.concurrent_request_limit = 70
        client._request_manager = RequestManager(lock=lock)  # type: ignore[arg-type]
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda v: len(v)

        # Enqueue 80 requests (> max_batch=64 and > limit=70).
        for _ in range(80):
            conn._requests.enqueue(Ping(), Mock())

        lock.acquires = 0
        conn._send_request(10.0)
        # Exactly 70 sent (respecting limit across 2 batches) with
        # O(batches) lock acquisitions instead of O(requests).
        assert len(conn._requests.pending) == 70
        assert len(conn._requests.queue) == 10
        assert lock.acquires <= 6

        # Healthy steady-state poll timeout & health check skip _queue_lock.
        conn._timers.read_timeout = 10.0
        conn._timers.heartbeat_jitter = 0.5
        conn._timers.last_send = 100.0
        conn._timers.last_recv = 100.0
        lock.acquires = 0
        timeout = conn._compute_poll_timeout(now=101.0)
        assert timeout == pytest.approx(3.5)
        conn._check_session_health(now=101.0)
        assert lock.acquires == 0

    def test_stop_when_non_connected_leaves_queue_empty(self) -> None:
        from kazoo.exceptions import AuthFailedError
        from kazoo.protocol.statemachine import (
            AuthFailedEvent,
            SessionExpiredEvent,
            StartRequested,
        )

        for ev in (
            AuthFailedEvent(error=AuthFailedError("auth err")),
            SessionExpiredEvent(session_id=123),
        ):
            client = KazooClient(hosts="127.0.0.1:2181")
            client.send_event(StartRequested())
            client.send_event(ev)
            assert not client.state_machine.is_connected
            client.stop()
            assert isinstance(client.state_machine, Inactive)
            assert len(client._request_manager.queue) == 0

    def test_connected_close_requested_enqueues_close_and_wakes(self) -> None:
        from kazoo.protocol.statemachine import (
            CloseRequested,
            Connected,
            ConnectResponseReceived,
            Handshaking,
        )

        client = KazooClient(hosts="127.0.0.1:2181")
        sock = Mock()
        sock.send.side_effect = lambda v: len(v)
        client._connection._transport.socket = sock
        client._state_machine.state = Handshaking(host="127.0.0.1", port=2181)
        client.send_event(
            ConnectResponseReceived(Connect(0, 0, 10000, 42, b"pwd", False))
        )
        assert isinstance(client.state_machine, Connected)
        with patch.object(ConnectionHandler, "wake") as mock_wake:
            client.send_event(CloseRequested())
            assert len(client._request_manager.queue) == 1
            req, async_obj = client._request_manager.queue[0]
            assert isinstance(req, Close)
            assert async_obj is None
            mock_wake.assert_called_once()

            # Second CloseRequested while closing must be a no-op
            client.send_event(CloseRequested())
            assert len(client._request_manager.queue) == 1
            mock_wake.assert_called_once()

    def test_emit_event_driver_e2e_reconnects(self) -> None:
        from kazoo.protocol.statemachine import (
            Connecting,
            SASLChallengeReceived,
            StartRequested,
        )

        client = KazooClient(hosts="127.0.0.1:2181")
        client.send_event(StartRequested())
        assert isinstance(client.state_machine, Connecting)

        conn = ConnectionHandler(client, client._conn_retry)
        with pytest.raises(ConnectionDropped) as exc_info:
            conn._emit_event(SASLChallengeReceived(challenge=b"token"))
        assert "unexpected event" in str(exc_info.value)
        # State machine remains in Connecting (drop is handled cleanly
        # by transport)
        assert isinstance(client.state_machine, Connecting)

    def test_exception_to_event_mapping(self) -> None:
        import logging

        from kazoo.exceptions import AuthFailedError, SessionExpiredError
        from kazoo.protocol.statemachine import (
            ConnectionLostEvent,
            RWServerFoundEvent,
            SessionExpiredEvent,
        )

        logger = logging.getLogger("kazoo.tests.connection")

        # 1. Timeout exception
        mapped = _exception_to_event(
            KazooTimeoutError("timed out"), 99, None, logger
        )
        assert mapped == (
            ConnectionLostEvent(reason="timed out"),
            False,
            False,
        )

        # 2. OSError / ConnectionDropped
        mapped = _exception_to_event(
            ConnectionDropped("eof"), 99, None, logger
        )
        assert mapped == (ConnectionLostEvent(reason="eof"), False, False)

        # 3. Auth failure variants
        for err in (
            AuthFailedError("bad"),
            SASLException("sasl"),
            SessionClosedRequireSaslError("require sasl"),
        ):
            mapped = _exception_to_event(err, 99, None, logger)
            assert mapped == (AuthFailedEvent(error=err), True, True)

        # 4. Session expired
        mapped = _exception_to_event(
            SessionExpiredError("expired"), 99, None, logger
        )
        assert mapped == (SessionExpiredEvent(session_id=99), True, False)

        # 5. RWServerAvailable
        mapped = _exception_to_event(
            RWServerAvailable(), 99, ("10.0.0.2", 2181), logger
        )
        assert mapped == (
            RWServerFoundEvent(server=("10.0.0.2", 2181)),
            True,
            False,
        )

        # 6. Unhandled
        assert (
            _exception_to_event(RuntimeError("boom"), 99, None, logger) is None
        )

    def test_persistent_selector_lifecycle(self) -> None:
        import socket

        from kazoo.protocol.statemachine import CloseSocket

        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        try:
            with patch.object(client.handler, "spawn", return_value=Mock()):
                conn.start()

            sel = conn._transport.selector
            assert sel is not None
            # Registered per connection attempt, not by start()
            assert conn._wakeup_registered is False

            # Register both sockets via _setup_selector
            s_a, s_b = socket.socketpair()
            try:
                fd_a = s_a.fileno()
                conn._transport.socket = s_a
                conn._setup_selector()
                assert fd_a in sel.get_map()
                assert len(sel.get_map()) == 2

                # Off-routine CloseSocket while loop is active defers to wake
                from kazoo.protocol.connection import _ACTIVE_CONNECTION_LOOP

                conn.execute_effect(CloseSocket())
                assert conn._transport.socket is s_a
                assert s_a.fileno() == fd_a
                conn._drain_wakeup()

                # On-routine CloseSocket unregisters _socket, keeping sel open
                token = _ACTIVE_CONNECTION_LOOP.set(
                    (conn, threading.get_ident())
                )
                try:
                    conn.execute_effect(CloseSocket())
                finally:
                    _ACTIVE_CONNECTION_LOOP.reset(token)
                assert conn._transport.selector is sel
                assert conn._transport.socket is None
                assert s_a.fileno() == -1
                assert fd_a not in sel.get_map()
                assert len(sel.get_map()) == 1
                assert conn._wakeup_registered is True
            finally:
                s_a.close()
                s_b.close()

            # close() shuts down the selector cleanly
            conn.connection_stopped.set()
            conn._loop.routine = None
            conn.close()
            assert conn._transport.selector is None
        finally:
            conn.connection_stopped.set()
            conn._loop.routine = None
            if not conn.connection_closed.is_set():
                conn.close()


class TestConnectionRecvIntoAndBurstScheduling:
    @staticmethod
    def _make_getdata_wire(xid: int, payload: bytes) -> bytes:
        st = stat_struct.pack(1, 2, 3, 4, 1, 0, 0, 0, len(payload), 0, 5)
        body = (
            reply_header_struct.pack(xid, xid * 10, 0)
            + _write_buffer(payload)
            + st
        )
        return int_struct.pack(len(body)) + body

    def test_coalesced_burst_replies_bypass_select(self) -> None:
        client = _make_mock_client(concurrent_request_limit=10)
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()

        frames: list[bytes] = []
        results: list[Mock] = []
        for xid in range(1, 6):
            req = GetData(f"/k{xid}", None)
            async_obj = Mock()
            results.append(async_obj)
            conn._requests.pending.append((req, async_obj, xid))
            frames.append(self._make_getdata_wire(xid, f"v{xid}".encode()))

        burst = b"".join(frames)
        called = False

        def fake_recv_into(buf: memoryview) -> int:
            nonlocal called
            if not called:
                called = True
                buf[: len(burst)] = burst
                return len(burst)
            raise BlockingIOError

        conn._transport.socket.recv_into.side_effect = fake_recv_into

        with patch.object(
            ConnectionHandler, "_select", return_value={"zk_socket"}
        ) as mock_select:
            for _ in range(5):
                conn._poll_step()
            assert mock_select.call_count == 1
            for i, async_obj in enumerate(results, start=1):
                async_obj.set.assert_called_once()
                assert async_obj.set.call_args[0][0][0] == f"v{i}".encode()

            # Once all buffered replies are drained, the next cycle selects
            mock_select.return_value = set()
            conn._poll_step()
            assert mock_select.call_count == 2

    def test_queued_requests_interleaved_between_buffered_replies(
        self,
    ) -> None:
        client = _make_mock_client(concurrent_request_limit=10)
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()

        frames: list[bytes] = []
        for xid in (1, 2, 3):
            conn._requests.pending.append(
                (GetData(f"/n{xid}", None), Mock(), xid)
            )
            frames.append(self._make_getdata_wire(xid, f"d{xid}".encode()))
        burst = b"".join(frames)

        def fake_recv_into(buf: memoryview) -> int:
            buf[: len(burst)] = burst
            return len(burst)

        conn._transport.socket.recv_into.side_effect = fake_recv_into

        with (
            patch.object(
                ConnectionHandler, "_select", return_value={"zk_socket"}
            ),
            patch.object(
                ConnectionHandler,
                "_send_request",
                side_effect=lambda *_: conn._requests.queue.popleft(),
            ) as mock_send,
        ):
            # Step 1: reads all 3 frames in one recv_into and processes #1
            conn._poll_step()
            assert mock_send.call_count == 0
            assert conn._frame_decoder.frame_ready is True

            # Queue a new request while frames #2 and #3 remain buffered
            conn._requests.queue.append((Ping(), Mock()))
            conn._poll_step()
            assert mock_send.call_count == 1
            assert conn._frame_decoder.frame_ready is True

            conn._poll_step()
            assert mock_send.call_count == 1
            assert conn._frame_decoder.frame_ready is False

    def test_fast_path_send_drains_wakeup_and_unblocks_close(self) -> None:
        """Fast-path send drains wakeup pipe and bypasses limit for Close."""
        import socket

        client = KazooClient(
            hosts="127.0.0.1:2181", concurrent_request_limit=1
        )
        conn = client._connection
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        s_a, s_b = socket.socketpair()
        try:
            s_a.setblocking(False)
            s_b.setblocking(False)
            conn._transport.read_sock, conn._transport.write_sock = (
                client.handler.create_socket_pair()
            )
            conn._transport.read_sock.setblocking(False)
            conn._transport.write_sock.setblocking(False)
            conn._transport.selector = client.handler.create_selector()
            conn._transport.socket = s_a
            conn._timers.last_send = time.monotonic()
            conn._setup_selector()

            # 1. Enqueue + wake(), then _poll_step() must drain wakeup so
            # _select(0.0) does NOT wake spuriously with {"wakeup"}.
            conn._requests.enqueue(Ping(), None)
            conn.wake()
            conn._timers.connect_timeout = 10.0
            conn._timers.read_timeout = 10.0
            with patch.object(
                ConnectionHandler, "_select", return_value=set()
            ) as mock_select:
                conn._poll_step()
                # The wakeup byte written before _poll_step was already drained
                assert mock_select.call_count == 1
                assert len(conn._requests.pending) == 1
            assert conn._select(0.0) == set()

            # 2. Saturated pipeline (pending == limit=1): CloseRequested sets
            # is_connecting_allowed=False and enqueues Close(); _poll_step()
            # must send Close() immediately despite being at limit.
            client.send_event(CloseRequested())
            assert len(conn._requests.queue) == 1
            with patch.object(
                ConnectionHandler, "_select", return_value=set()
            ):
                conn._poll_step()
            assert len(conn._requests.queue) == 0
            assert len(conn._requests.pending) == 2
            assert conn._select(0.0) == set()
        finally:
            conn._close_selector()
            s_a.close()
            s_b.close()
            if conn._transport.read_sock is not None:
                conn._transport.read_sock.close()
            if conn._transport.write_sock is not None:
                conn._transport.write_sock.close()

    def test_replies_per_yield_triggers_yield_control_and_resets(
        self, patch_connection_random: Callable[[int], Mock]
    ) -> None:
        client = _make_mock_client(concurrent_request_limit=200)
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()

        count = conn._REPLIES_PER_YIELD + 2
        frames: list[bytes] = []
        for xid in range(1, count + 1):
            conn._requests.pending.append(
                (GetData(f"/r{xid}", None), Mock(), xid)
            )
            frames.append(self._make_getdata_wire(xid, b"ok"))
        burst = b"".join(frames)

        def fake_recv_into(buf: memoryview) -> int:
            buf[: len(burst)] = burst
            return len(burst)

        conn._transport.socket.recv_into.side_effect = fake_recv_into

        mock_randint = patch_connection_random(20)
        with patch.object(
            ConnectionHandler, "_select", return_value={"zk_socket"}
        ):
            for _ in range(count):
                conn._poll_step()

        # Burst drain skips _compute_poll_timeout and caches heartbeat jitter.
        assert mock_randint.call_count == 1
        assert client.handler.yield_control.call_count == 1
        assert conn._io.replies_since_select == 1

        # Next empty _poll_step selects and resets _replies_since_select
        with patch.object(ConnectionHandler, "_select", return_value=set()):
            conn._poll_step()
        assert conn._io.replies_since_select == 0

        # _close_socket also resets _replies_since_select
        conn._io.replies_since_select = 17
        conn._close_socket()
        assert conn._io.replies_since_select == 0

    def test_write_reuses_persistent_selector_and_preserves_wakeup(
        self,
    ) -> None:
        """_write() reuses self._selector with 0 extra selectors."""
        import socket

        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        s_a, s_b = socket.socketpair()
        try:
            s_a.setblocking(False)
            s_b.setblocking(False)
            conn._transport.read_sock, conn._transport.write_sock = (
                client.handler.create_socket_pair()
            )
            conn._transport.read_sock.setblocking(False)
            conn._transport.write_sock.setblocking(False)
            conn._transport.selector = client.handler.create_selector()
            conn._transport.socket = s_a
            conn._setup_selector()

            # Write a wake byte BEFORE entering _write() slow path: must NOT
            # cause busy-spin and must remain readable after _write() exits.
            conn.wake()
            create_spy = Mock(wraps=client.handler.create_selector)
            client.handler.create_selector = create_spy  # type: ignore[method-assign]

            real_sel = conn._transport.selector
            modifies: list[int] = []
            orig_modify = real_sel.modify

            def spy_modify(
                fileobj: Any, events: int, data: Any = None
            ) -> selectors.SelectorKey:
                modifies.append(events)
                return orig_modify(fileobj, events, data)

            mock_sock = Mock(wraps=s_a)
            # 3 chunks -> 1 modify to READ|WRITE, 0 between chunks, 1 restore
            mock_sock.send.side_effect = [3, 3, 4]
            conn._transport.socket = mock_sock
            real_sel.unregister(s_a)
            real_sel.register(
                mock_sock, selectors.EVENT_READ, data="zk_socket"
            )

            with patch.object(real_sel, "modify", side_effect=spy_modify):
                conn._write(b"0123456789", timeout=1.0)
                assert conn._has_pending_write is True
                ready = conn._select(0.5)
                assert "zk_write" in ready
                assert "wakeup" in ready
                conn._flush_write_buf()

            create_spy.assert_not_called()
            assert modifies == [
                selectors.EVENT_READ | selectors.EVENT_WRITE,
                selectors.EVENT_READ,
            ]
            assert conn._wakeup_registered is True
            # Wake byte was left intact and immediately visible to _select().
            assert "wakeup" in conn._select(0.0)
        finally:
            conn._close_socket()
            conn._close_selector()
            if conn._transport.read_sock is not None:
                conn._transport.read_sock.close()
                conn._transport.read_sock = None
            if conn._transport.write_sock is not None:
                conn._transport.write_sock.close()
                conn._transport.write_sock = None
            s_a.close()
            s_b.close()

    def test_frame_decoder_buffer_lazy_init_and_released_on_close(
        self,
    ) -> None:
        """KazooClient does not allocate FrameDecoder._buf until I/O."""
        client = KazooClient(hosts="127.0.0.1:2181")
        dec = client._connection._frame_decoder
        assert len(dec._buf) == 0
        assert dec._view is None

        # First get_buffer allocates initial capacity; close() frees it.
        dec.get_buffer()
        assert len(dec._buf) == dec._initial_capacity
        assert dec._initial_capacity < dec._capacity
        client.close()
        assert len(dec._buf) == 0
        assert dec._view is None

        # Decoder reallocates cleanly on subsequent use (e.g., restart).
        dec.get_buffer()
        assert len(dec._buf) == dec._initial_capacity
        client.close()
        assert len(dec._buf) == 0

    def test_eof_with_partial_frame_resets_decoder(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()

        partial_hdr = int_struct.pack(64)[:2]
        calls = 0

        def fake_recv_into(buf: memoryview) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                buf[: len(partial_hdr)] = partial_hdr
                return len(partial_hdr)
            return 0

        conn._transport.socket.recv_into.side_effect = fake_recv_into

        with pytest.raises(
            ConnectionDropped, match="socket connection broken"
        ):
            conn._read_packet(timeout=1.0)

        # Teardown via _close_socket() resets any buffered partial frame.
        conn._close_socket()
        assert conn._frame_decoder._head == 0
        assert conn._frame_decoder._tail == 0
        assert conn._frame_decoder._scan == 0
        assert conn._frame_decoder.frame_ready is False

    def test_missing_yield_control_fails_at_construction(self) -> None:
        class MinimalHandler:
            def lock_object(self) -> threading.Lock:
                return threading.Lock()

            def event_object(self) -> threading.Event:
                return threading.Event()

        client = _make_mock_client()
        client.handler = MinimalHandler()
        with pytest.raises(AttributeError, match="yield_control"):
            ConnectionHandler(client, KazooRetry())

    def test_read_packet_returns_none_on_partial_read(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()
        conn._requests.pending.append((GetData("/x", None), Mock(), 7))

        wire = self._make_getdata_wire(7, b"x" * 100)
        pieces = [wire[:10], wire[10:50], wire[50:]]
        script: list[bytes | None] = [
            pieces[0],
            None,
            pieces[1],
            None,
            pieces[2],
        ]

        def fake_recv_into(buf: memoryview) -> int:
            piece = script.pop(0)
            if piece is None:
                raise BlockingIOError()
            buf[: len(piece)] = piece
            return len(piece)

        conn._transport.socket.recv_into.side_effect = fake_recv_into

        assert conn._read_packet(timeout=2.5) is None
        assert conn._read_packet(timeout=2.5) is None
        pkt = conn._read_packet(timeout=2.5)

        assert isinstance(pkt, ResponsePacket)
        assert pkt.header.xid == 7
        assert pkt.response[0] == b"x" * 100

    def test_read_packet_ssl_want_read_returns_none(self) -> None:
        import ssl

        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()
        conn._transport.ssl_socket = conn._transport.socket
        conn._transport.socket.pending.return_value = 0
        conn._transport.socket.recv_into.side_effect = ssl.SSLWantReadError(
            ssl.SSL_ERROR_WANT_READ, "want read"
        )

        assert conn._read_packet(timeout=2.5) is None

    def test_oversize_reply_over_read_window_drains_without_blocking(
        self,
    ) -> None:
        """Oversize reply > READ_WINDOW drains _skip across _poll_step()."""
        import socket

        from kazoo.protocol.framing import READ_WINDOW

        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        client._state_machine.state = Connected(
            host="127.0.0.1", port=2181, session_id=123
        )
        s_client, s_server = socket.socketpair()
        try:
            s_client.setblocking(False)
            s_server.setblocking(False)
            conn._transport.selector = client.handler.create_selector()
            conn._transport.read_sock, conn._transport.write_sock = (
                client.handler.create_socket_pair()
            )
            conn._transport.read_sock.setblocking(False)
            conn._transport.write_sock.setblocking(False)
            conn._transport.socket = s_client
            conn._timers.read_timeout = 1.0
            conn._timers.last_send = time.monotonic()
            conn._setup_selector()

            # Oversize reply larger than default max_buffer + REPLY_OVERHEAD
            # AND larger than READ_WINDOW (256 KiB), with no trailing frame.
            oversize_payload = b"A" * (JUTE_MAX_BUFFER + 1024)
            oversize_wire = self._make_getdata_wire(1, oversize_payload)
            assert len(oversize_wire) > READ_WINDOW

            res1 = client.handler.async_result()
            conn._requests.pending.append((GetData("/big", None), res1, 1))

            # Stream oversize_wire from a background thread while _poll_step
            # drains the socket without ever blocking in _read_packet().
            sent_all = threading.Event()

            def send_all() -> None:
                s_server.setblocking(True)
                s_server.sendall(oversize_wire)
                sent_all.set()

            sender = threading.Thread(target=send_all, daemon=True)
            sender.start()

            deadline = time.monotonic() + 5.0
            while not (sent_all.is_set() and conn._frame_decoder._skip == 0):
                assert time.monotonic() < deadline
                conn._poll_step()
            sender.join(timeout=2.0)

            assert res1.ready()
            assert isinstance(res1.exception, ReplyTooLargeError)
            assert isinstance(client.state_machine, Connected)

            # Follow-up reply succeeds on the same session without stall.
            res2 = client.handler.async_result()
            conn._requests.pending.append((GetData("/ok", None), res2, 2))
            s_server.sendall(self._make_getdata_wire(2, b"ok"))
            conn._poll_step()
            assert res2.ready()
            assert res2.get_nowait()[0] == b"ok"
            assert isinstance(client.state_machine, Connected)
        finally:
            conn._close_selector()
            s_client.close()
            s_server.close()
            if conn._transport.read_sock is not None:
                conn._transport.read_sock.close()
            if conn._transport.write_sock is not None:
                conn._transport.write_sock.close()

    def test_read_response_error_and_max_buffer_plumbing(self) -> None:
        assert issubclass(ReplyTooLargeError, KazooException)
        assert not issubclass(ReplyTooLargeError, ZookeeperError)

        retry = KazooRetry(max_tries=3, delay=0)
        attempts = 0

        def fail_too_large() -> None:
            nonlocal attempts
            attempts += 1
            raise ReplyTooLargeError("too large: max_buffer")

        with pytest.raises(ReplyTooLargeError):
            retry(fail_too_large)
        assert attempts == 1

        c_default = KazooClient(hosts="127.0.0.1:2181")
        assert c_default.max_buffer == JUTE_MAX_BUFFER
        assert c_default._connection._frame_decoder._max_buffer == (
            JUTE_MAX_BUFFER
        )

        c_custom = KazooClient(hosts="127.0.0.1:2181", max_buffer=4096)
        assert c_custom.max_buffer == 4096
        assert c_custom._connection._frame_decoder._max_buffer == 4096

        with pytest.raises(ConfigurationError):
            KazooClient(hosts="127.0.0.1:2181", max_buffer=0)
        with pytest.raises(ConfigurationError):
            KazooClient(hosts="127.0.0.1:2181", max_buffer=-5)

        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        watcher = Mock()
        async_obj = Mock()
        req = GetData("/z", watcher)
        err = ReplyTooLargeError("exceeds max_buffer")
        pkt = ResponsePacket(
            header=ReplyHeader(xid=1, zxid=55, err=0),
            request=req,
            async_object=async_obj,
            error=err,
        )
        conn._packet_router.read_response(pkt)
        assert client.last_zxid == 55
        async_obj.set_exception.assert_called_once_with(err)
        assert "/z" not in conn._watchers.data_watchers

        close_pkt = ResponsePacket(
            header=ReplyHeader(xid=2, zxid=56, err=0),
            request=Close(),
            async_object=None,
            error=ValueError("bad close"),
        )
        conn._packet_router.read_response(close_pkt)
        assert client.last_zxid == 56
        assert client.send_event.call_count == 1
        assert isinstance(
            client.send_event.call_args[0][0], SessionClosedEvent
        )


class TestWakeupOutsideSelect:
    @staticmethod
    def _assert_wakeup_released(conn: ConnectionHandler) -> None:
        assert conn._wakeup_registered is False
        assert conn._transport.read_sock is not None
        with pytest.raises(BlockingIOError):
            conn._transport.read_sock.recv(1)

    def test_routine_exit_releases_wakeup(self) -> None:
        """Nothing is left registered or unread when retries run out."""
        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        try:
            with patch.object(client.handler, "spawn", return_value=Mock()):
                conn.start()
            with patch.object(
                ConnectionHandler,
                "_connect_loop",
                side_effect=RetryFailedError("done"),
            ):
                conn.zk_loop()

            assert isinstance(client.state_machine, Inactive)
            self._assert_wakeup_released(conn)
        finally:
            conn._loop.routine = None
            conn.close()

    def test_stop_after_routine_exit_releases_wakeup(self) -> None:
        """stop() cleans up the wake-up it sent to a finished routine."""
        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        try:
            with patch.object(client.handler, "spawn", return_value=Mock()):
                conn.start()
            # The routine returned on its own: authentication failed.
            client._state_machine.state = AuthFailed()
            conn.connection_stopped.set()

            client.stop()

            assert isinstance(client.state_machine, Inactive)
            self._assert_wakeup_released(conn)
        finally:
            conn.connection_stopped.set()
            conn._loop.routine = None
            conn.close()

    def test_gevent_wake_during_backoff_does_not_spin_hub(self) -> None:
        """A wake byte sent while the routine backs off costs no CPU.

        gevent's selector keeps watching registered sockets between
        select() calls, so a readable wakeup socket that nobody selects
        on would make the hub loop spin.
        """
        gevent = pytest.importorskip("gevent")
        gevent_event = pytest.importorskip("gevent.event")
        gevent_server = pytest.importorskip("gevent.server")

        from kazoo.handlers.gevent import SequentialGeventHandler

        def read_request_then_drop(sock: Any, address: Any) -> None:
            # Reading first makes the client fail in select(), with the
            # wakeup socket registered, and not in connect() or send().
            sock.recv(4096)
            sock.close()

        server = gevent_server.StreamServer(
            ("127.0.0.1", 0), read_request_then_drop
        )
        server.start()
        backing_off = gevent_event.Event()

        def backoff_sleep(seconds: float) -> None:
            backing_off.set()
            gevent.sleep(seconds)

        class Handler(SequentialGeventHandler):
            sleep_func = staticmethod(backoff_sleep)

        handler = Handler()
        client = KazooClient(
            hosts=f"127.0.0.1:{server.server_port}",
            handler=handler,
            connection_retry={
                "max_tries": -1,
                "delay": 30,
                "max_jitter": 0.0,
                "sleep_func": handler.sleep_func,
            },
        )
        try:
            client.start_async()
            assert backing_off.wait(5)

            # What submitting a request during an outage does.
            assert client._connection.wake() is True
            sel = client._connection._transport.selector
            read_sock = client._connection._transport.read_sock
            if sel is not None and read_sock is not None:
                assert read_sock not in sel.get_map()
            hub = gevent.get_hub()
            iter_before = hub.loop.iteration
            gevent.sleep(0.1)
            assert hub.loop.iteration - iter_before < 50
        finally:
            client.stop()
            client.close()
            server.stop()

    def test_stop_timeout_does_not_block_on_unbounded_join(self) -> None:
        """stop(timeout) returns False without hanging on a stuck routine."""
        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        release = threading.Event()
        stuck_thread = threading.Thread(target=release.wait, daemon=True)
        stuck_thread.start()
        try:
            conn.connection_stopped.clear()
            conn._loop.routine = stuck_thread

            start = time.monotonic()
            stopped = conn.stop(timeout=0.05)
            elapsed = time.monotonic() - start

            assert stopped is False
            assert elapsed < 0.5
            assert conn._loop.routine is stuck_thread
        finally:
            release.set()
            stuck_thread.join(timeout=2.0)
            conn.connection_stopped.set()
            conn._loop.routine = None

    @pytest.mark.parametrize("backend", ["gevent", "eventlet"])
    @pytest.mark.parametrize(
        "phase", ["handshaking", "authenticating", "connected_backpressured"]
    )
    def test_greenlet_stop_wakes_in_flight_select(
        self, backend: str, phase: str
    ) -> None:
        """stop() wakes an in-flight select() in <0.5s across greenlets."""
        from kazoo.protocol.statemachine import (
            Authenticating,
            AuthStage,
            Handshaking,
        )

        if backend == "gevent":
            mod = pytest.importorskip("gevent")
            from kazoo.handlers.gevent import SequentialGeventHandler

            handler: Any = SequentialGeventHandler()
        else:
            mod = pytest.importorskip("eventlet")
            from kazoo.handlers.eventlet import SequentialEventletHandler

            handler = SequentialEventletHandler()

        client = KazooClient(
            hosts="127.0.0.1:2181",
            handler=handler,
            concurrent_request_limit=1,
            timeout=30.0,
        )
        conn = client._connection
        s_a, s_b = handler.create_socket_pair()
        try:
            s_a.setblocking(False)
            s_b.setblocking(False)
            conn._transport.read_sock, conn._transport.write_sock = (
                handler.create_socket_pair()
            )
            conn._transport.read_sock.setblocking(False)
            conn._transport.write_sock.setblocking(False)
            conn._transport.selector = handler.create_selector()
            conn._transport.socket = s_a
            conn._timers.connect_timeout = 30.0
            conn._timers.read_timeout = 30.0
            conn._timers.last_send = time.monotonic()
            conn._setup_selector()
            conn.connection_closed.clear()
            conn.connection_stopped.clear()

            if phase == "handshaking":
                client._state_machine.state = Handshaking(
                    host="127.0.0.1", port=2181
                )
                # Stray wake during handshaking must drain without
                # unregistering the wakeup pipe.
                conn.wake()
                conn._poll_step()
                assert conn._wakeup_registered is True
            elif phase == "authenticating":
                client._state_machine.state = Authenticating(
                    stage=AuthStage.SASL, host="127.0.0.1", port=2181
                )
            else:
                client._state_machine.state = Connected(
                    host="127.0.0.1", port=2181
                )
                conn._requests.pending.append((Ping(), None, 1))

            in_select = handler.event_object()
            loop_done = handler.event_object()
            orig_select = conn._select

            def tracked_select(timeout: float) -> set[str]:
                in_select.set()
                return orig_select(timeout)

            def run_loop() -> None:
                try:
                    conn._run_io_loop()
                finally:
                    conn._close_socket()
                    conn._release_wakeup()
                    conn.connection_stopped.set()
                    loop_done.set()

            with patch.object(
                ConnectionHandler, "_select", side_effect=tracked_select
            ):
                conn._loop.routine = handler.spawn(run_loop)
                assert in_select.wait(timeout=2.0)
                # Let the spawned greenlet enter the blocking select() call.
                mod.sleep(0.02)

                start = time.monotonic()
                client.send_event(CloseRequested())
                if phase == "connected_backpressured":
                    # Connected CloseRequested enqueues Close and wakes the
                    # loop; simulate server closing the socket right after
                    # receiving it.
                    mod.sleep(0.02)
                    s_b.close()
                assert loop_done.wait(timeout=1.0)
                elapsed = time.monotonic() - start
                assert elapsed < 0.5
        finally:
            conn.connection_stopped.set()
            conn._loop.routine = None
            conn._close_socket()
            conn._release_wakeup()
            conn.close()
            try:
                s_a.close()
            except Exception:
                pass
            try:
                s_b.close()
            except Exception:
                pass

    def test_sasl_init_and_response_error_normalization(self) -> None:
        """SASLExchange.__init__ errors and SASLResponse codes never crash."""
        from kazoo.exceptions import (
            AuthFailedError,
            ConnectionLoss,
            MarshallingError,
            SessionExpiredError,
            SessionMovedError,
            UnimplementedError,
        )
        from kazoo.protocol.sasl import SASLConfig, SASLExchange
        from kazoo.protocol.serialization import SASLResponse

        cfg = SASLConfig(mechanism="GSSAPI")

        def failing_factory(**kwargs: Any) -> Any:
            raise OSError("kerberos GSSError init failed")

        with pytest.raises(SASLException, match="SASL init failed"):
            SASLExchange(cfg, "127.0.0.1", client_factory=failing_factory)

        from kazoo.protocol.statemachine import Authenticating, AuthStage

        client = _make_mock_client()
        client._state_machine.state = Authenticating(
            stage=AuthStage.SASL, host="127.0.0.1", port=2181
        )
        conn = ConnectionHandler(client, KazooRetry())

        # Permanent/unknown codes raise AuthFailedError
        for code in (UnimplementedError.code, MarshallingError.code, -999):
            with pytest.raises(AuthFailedError):
                conn._packet_router.process_packet(
                    SASLResponse(xid=1, zxid=10, err=code)
                )

        # Transient transport/session codes raise ConnectionDropped
        for code in (ConnectionLoss.code, SessionMovedError.code):
            with pytest.raises(ConnectionDropped):
                conn._packet_router.process_packet(
                    SASLResponse(xid=1, zxid=11, err=code)
                )

        # SessionExpiredError propagates for reconnect handling
        with pytest.raises(SessionExpiredError):
            conn._packet_router.process_packet(
                SASLResponse(xid=1, zxid=12, err=SessionExpiredError.code)
            )

    def test_pre_session_frames_rejected_and_handshake_deadline_bounded(
        self,
    ) -> None:
        """Pre-session Watch/Ping/Auth frames raise ConnectionDropped."""
        from kazoo.protocol.serialization import (
            AuthResponse,
            PingResponse,
            WatchPacket,
        )
        from kazoo.protocol.statemachine import (
            Authenticating,
            AuthStage,
            Handshaking,
        )

        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        watcher = Mock()
        conn._watchers.data_watchers["/z"].add(watcher)
        client.last_zxid = 5

        # 1. During Handshaking: WatchPacket, PingResponse, AuthResponse fail
        # with ConnectionDropped without popping watchers or mutating zxid.
        client._state_machine.state = Handshaking(host="127.0.0.1", port=2181)
        for bad_pkt in (
            WatchPacket(zxid=10, type=1, state=3, path="/z"),
            PingResponse(zxid=10, err=0),
            AuthResponse(zxid=99, err=-115),
            AuthResponse(zxid=99, err=0),
        ):
            with patch.object(
                ConnectionHandler, "_read_packet", return_value=bad_pkt
            ):
                with pytest.raises(ConnectionDropped):
                    conn._read_handshake_packet()
        assert watcher in conn._watchers.data_watchers["/z"]
        assert client.last_zxid == 5
        assert isinstance(client.state_machine, Handshaking)

        # 2. During Authenticating(SASL): Watch/Ping/Auth are rejected.
        client._state_machine.state = Authenticating(
            stage=AuthStage.SASL, host="127.0.0.1", port=2181
        )
        for bad_pkt in (
            WatchPacket(zxid=10, type=1, state=3, path="/z"),
            PingResponse(zxid=10, err=0),
            AuthResponse(zxid=99, err=-115),
        ):
            with pytest.raises(ConnectionDropped):
                conn._packet_router.process_packet(bad_pkt)
        assert watcher in conn._watchers.data_watchers["/z"]
        assert client.last_zxid == 5
        assert isinstance(client.state_machine, Authenticating)

        # 3. Handshaking monotonic deadline expires even when trickle reads
        # return None on ready socket.
        client._state_machine.state = Handshaking(host="127.0.0.1", port=2181)
        conn._timers.connect_timeout = 5.0
        conn._timers.phase_deadline = 100.0
        with _patch_connection_monotonic(98.0):
            timeout = conn._compute_poll_timeout()
            assert timeout == pytest.approx(2.0)

        with (
            _patch_connection_monotonic(101.0),
            patch.object(ConnectionHandler, "_read_packet", return_value=None),
        ):
            conn._dispatch_ready_events({"zk_socket"})
        assert isinstance(client.state_machine, Connecting)

    def test_unknown_header_error_resolves_async_result_without_crashing(
        self,
    ) -> None:
        """Unknown wire error codes fail request with SystemZookeeperError."""
        from kazoo.exceptions import SystemZookeeperError

        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        async_obj = Mock()
        pkt = ResponsePacket(
            header=ReplyHeader(xid=1, zxid=42, err=-999),
            request=GetData("/x", None),
            async_object=async_obj,
        )
        conn._packet_router.read_response(pkt)
        async_obj.set_exception.assert_called_once()
        err = async_obj.set_exception.call_args[0][0]
        assert isinstance(err, SystemZookeeperError)
        assert "-999" in str(err)

    def test_runtime_auth_pending_isolated_from_positive_xid_fifo(
        self,
    ) -> None:
        """Out-of-order GetData reply before AuthResponse does not mismatch."""
        from kazoo.protocol.serialization import Auth

        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda v: len(v)
        conn._requests.reset_xid(0)

        auth_res = client.handler.async_result()
        get_res = client.handler.async_result()
        conn._requests.enqueue(Auth(0, "digest", "u:p"), auth_res)
        conn._requests.enqueue(GetData("/k", None), get_res)

        conn._send_request(10.0)
        assert len(conn._requests.auth_pending) == 1
        assert len(conn._requests.pending) == 1

        # Server answers GetData (xid=1) BEFORE AuthResponse (xid=-4).
        getdata_wire = (
            TestConnectionRecvIntoAndBurstScheduling._make_getdata_wire(
                1, b"val"
            )
        )
        auth_body = reply_header_struct.pack(-4, 20, 0)
        auth_wire = int_struct.pack(len(auth_body)) + auth_body

        conn._frame_decoder._feed(getdata_wire + auth_wire)
        conn._read_socket()
        conn._read_socket()

        assert get_res.get_nowait()[0] == b"val"
        assert auth_res.get_nowait() is True
        assert len(conn._requests.pending) == 0
        assert len(conn._requests.auth_pending) == 0

    def test_outbound_wakeups_do_not_starve_heartbeat_or_dead_peer_timeout(
        self,
    ) -> None:
        """Continuous outbound requests still ping and time out silent peer."""
        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda v: len(v)
        conn._timers.read_timeout = 10.0
        conn._timers.last_send = 100.0
        conn._timers.last_recv = 100.0

        # At t=106 (past read_timeout/2) with continuous wakeup sends advancing
        # _last_send, heartbeat ping must still be emitted.
        conn._requests.enqueue(GetData("/a", None), Mock())
        with _patch_connection_monotonic(106.0):
            conn._compute_poll_timeout()
            conn._dispatch_ready_events({"wakeup"})
        assert isinstance(client.state_machine, Connected)
        assert conn._timers.ping_outstanding is True

        # At t=111 (past read_timeout since _last_recv=100) even with wakeup
        # ready, connection must raise KazooTimeoutError.
        conn._requests.enqueue(GetData("/b", None), Mock())
        with _patch_connection_monotonic(111.0):
            conn._compute_poll_timeout()
            with pytest.raises(KazooTimeoutError):
                conn._dispatch_ready_events({"wakeup"})

    def test_auth_response_transient_vs_permanent_errors(self) -> None:
        """AuthResponse separates transient drops from permanent AuthFailed."""
        from kazoo.exceptions import (
            AuthFailedError,
            SessionExpiredError,
            SessionMovedError,
        )
        from kazoo.protocol.serialization import AuthResponse

        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)

        # Transient SessionExpiredError -> raises SessionExpiredError
        res_exp = client.handler.async_result()
        conn._requests.auth_pending.append(res_exp)
        with pytest.raises(SessionExpiredError):
            conn._packet_router.process_packet(
                AuthResponse(zxid=1, err=SessionExpiredError.code)
            )
        assert isinstance(res_exp.exception, SessionExpiredError)
        assert isinstance(client.state_machine, Connected)

        # Transient SessionMovedError -> raises ConnectionDropped (reconnects)
        res_moved = client.handler.async_result()
        conn._requests.auth_pending.append(res_moved)
        with pytest.raises(ConnectionDropped):
            conn._packet_router.process_packet(
                AuthResponse(zxid=2, err=SessionMovedError.code)
            )
        assert isinstance(res_moved.exception, SessionMovedError)
        assert isinstance(client.state_machine, Connected)

        # Permanent AuthFailedError -> raises AuthFailedError
        res_fail = client.handler.async_result()
        conn._requests.auth_pending.append(res_fail)
        with pytest.raises(AuthFailedError) as fail_info:
            conn._packet_router.process_packet(
                AuthResponse(zxid=3, err=AuthFailedError.code)
            )
        assert isinstance(res_fail.exception, AuthFailedError)
        mapped = _exception_to_event(
            fail_info.value, client._session_id, None, conn.logger
        )
        assert mapped is not None
        assert isinstance(mapped[0], AuthFailedEvent)
        assert mapped[1:] == (True, True)
        client.send_event(mapped[0])
        assert isinstance(client.state_machine, AuthFailed)

    def test_zk_loop_sets_connection_stopped_after_teardown(self) -> None:
        """connection_stopped is set only after SessionClosed & release."""
        from kazoo.protocol.states import KazooState

        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        observed: list[tuple[Any, bool]] = []
        orig_release = conn._release_wakeup

        def spy_release() -> None:
            observed.append(("release", conn.connection_stopped.is_set()))
            orig_release()

        client.add_listener(
            lambda s: observed.append((s, conn.connection_stopped.is_set()))
        )
        try:
            with patch.object(client.handler, "spawn", return_value=Mock()):
                conn.start()
            client._state_machine.state = Connected(
                host="127.0.0.1", port=2181
            )
            client._last_notified_state = KazooState.CONNECTED
            with (
                patch.object(
                    ConnectionHandler,
                    "_connect_loop",
                    side_effect=RetryFailedError("done"),
                ),
                patch.object(
                    ConnectionHandler,
                    "_release_wakeup",
                    side_effect=spy_release,
                ),
            ):
                conn.zk_loop()
            assert conn.connection_stopped.is_set() is True
            assert (KazooState.LOST, False) in observed
            assert ("release", False) in observed
        finally:
            conn.connection_stopped.set()
            conn._loop.routine = None
            conn.close()

    def test_outstanding_ping_deadline_follows_receives_not_sends(
        self, patch_connection_random: Callable[[int], Mock]
    ) -> None:
        """Bytes arriving keep an outstanding ping alive; sends do not."""
        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        conn._timers.read_timeout = 6.0
        conn._timers.ping_outstanding = True
        conn._timers.ping_sent_at = 100.0
        conn._timers.last_send = 100.0
        conn._timers.last_recv = 100.0
        patch_connection_random(1)
        lost: list[Any] = []

        def at(now: float) -> Any:
            proxy = SimpleNamespace(monotonic=lambda: now)
            return patch.object(connection_mod, "time", proxy)

        with patch.object(
            ConnectionHandler, "_emit_event", side_effect=lost.append
        ):
            # A large reply queued ahead of the ping reply streams in every
            # 0.5s, well past the 2.99s ping wait.
            now = 100.0
            for _ in range(12):
                now += 0.5

                def chunk(at_time: float = now) -> None:
                    conn._timers.last_recv = at_time

                with (
                    at(now),
                    patch.object(
                        ConnectionHandler, "_read_socket", side_effect=chunk
                    ),
                ):
                    conn._dispatch_ready_events({"zk_socket"})
            assert lost == []

            # Once the stream stops, the ping is lost read_timeout/2 later,
            # even though requests keep going out meanwhile.
            conn._timers.last_send = now + 2.5
            with at(now + 2.98):
                assert conn._compute_poll_timeout() == pytest.approx(0.01)
                conn._dispatch_ready_events(set())
            assert lost == []
            with at(now + 2.99):
                conn._dispatch_ready_events(set())
            assert [type(e) for e in lost] == [ConnectionLostEvent]

    def test_heartbeat_ping_timeout_does_not_collapse_to_jitter(
        self, patch_connection_random: Callable[[int], Mock]
    ) -> None:
        """Pending ping gets ~read_timeout/2 and fresh deadline."""
        from kazoo.protocol.serialization import PingResponse, WatchPacket

        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda v: len(v)
        conn._timers.read_timeout = 6.67
        conn._timers.last_send = 1000.0
        conn._timers.last_recv = 1000.0

        # Deterministic minimal jitter (0.01s) — worst case for the C-1 bug.
        patch_connection_random(1)
        with _patch_connection_monotonic(1003.33):
            conn._compute_poll_timeout()
            conn._dispatch_ready_events(set())

        assert isinstance(client.state_machine, Connected)
        assert conn._timers.ping_outstanding is True
        assert conn._timers.last_send == pytest.approx(1003.33)

        # Immediately after sending the ping, the next poll timeout must
        # be ~read_timeout/2 - jitter (~3.325s), NOT jitter (0.01s).
        with _patch_connection_monotonic(1003.33):
            timeout = conn._compute_poll_timeout()
            assert timeout == pytest.approx(6.67 / 2.0 - 0.01, abs=1e-3)

        # A Watch arriving while ping_outstanding=True proves the server is
        # alive: the ping wait restarts from it, still ~read_timeout/2.
        conn._timers.last_recv = 1003.83
        with _patch_connection_monotonic(1003.83):
            conn._packet_router.process_packet(
                WatchPacket(zxid=1, type=3, state=3, path="/w")
            )
            timeout_after_watch = conn._compute_poll_timeout()
            assert timeout_after_watch == pytest.approx(
                6.67 / 2.0 - 0.01, abs=1e-3
            )

        # Ping reply arriving 0.5s later keeps session Connected and does
        # not trigger a spurious second ping from a stale deadline.
        with _patch_connection_monotonic(1003.83):
            with patch.object(
                ConnectionHandler,
                "_read_socket",
                side_effect=lambda: (
                    setattr(conn._timers, "last_recv", 1003.83),
                    conn._packet_router.process_packet(
                        PingResponse(zxid=2, err=0)
                    ),
                ),
            ):
                conn._dispatch_ready_events({"zk_socket"})

        assert isinstance(client.state_machine, Connected)
        assert conn._timers.ping_outstanding is False

    def test_sasl_drop_and_timeout_clears_pending_before_reconnect(
        self,
    ) -> None:
        """Mid-SASL drop clears pending so reconnect keeps XIDs valid."""
        from kazoo.protocol.connection import _ACTIVE_CONNECTION_LOOP
        from kazoo.protocol.sasl import SASLConfig
        from kazoo.protocol.serialization import (
            Connect,
            SASLResponse,
        )
        from kazoo.protocol.statemachine import (
            ConnectAttemptStarted,
            ConnectionLostEvent,
            SocketConnected,
            StartRequested,
        )

        class FakeSASLExchange:
            def __init__(self, config: Any, host: str) -> None:
                self.step = 0
                self.is_complete = False

            def next_token(self, challenge: bytes | None) -> bytes | None:
                self.step += 1
                if self.step == 1:
                    return b"tok1"
                if self.step == 2:
                    return b"tok2"
                self.is_complete = True
                return None

            def dispose(self) -> None:
                pass

        def make_sasl_wire(xid: int, zxid: int, challenge: bytes) -> bytes:
            body = reply_header_struct.pack(xid, zxid, 0) + _write_buffer(
                challenge
            )
            return int_struct.pack(len(body)) + body

        client = KazooClient(
            hosts="127.0.0.1:2181",
            sasl_options={
                "mechanism": "DIGEST-MD5",
                "username": "u",
                "password": "p",
            },
        )
        conn = client._connection
        conn.sasl_config = SASLConfig(
            mechanism="DIGEST-MD5", username="u", password="p"
        )

        with patch("kazoo.protocol.connection.SASLExchange", FakeSASLExchange):
            token = _ACTIVE_CONNECTION_LOOP.set((conn, threading.get_ident()))
            try:
                # Attempt 1: send Connect -> receive Connect -> SASL step 1
                # -> SASL step 2 -> socket drops mid-SASL (xid=2 pending).
                conn._emit_event(StartRequested())
                conn._transport.socket = Mock()
                conn._transport.socket.send.side_effect = lambda v: len(v)
                conn._requests.reset_xid(0)
                conn._emit_event(
                    ConnectAttemptStarted(host="127.0.0.1", port=2181)
                )
                conn._emit_event(
                    SocketConnected(
                        host="127.0.0.1",
                        port=2181,
                        num_hosts=1,
                        session_id=0,
                        session_passwd=b"\x00" * 16,
                        session_timeout=10000,
                        last_zxid=0,
                        read_only=False,
                        has_sasl=True,
                        auth_data=(),
                    )
                )
                conn._packet_router.process_packet(
                    Connect(0, 0, 10000, 1, b"p" * 16, False)
                )
                assert len(conn._requests.pending) == 1
                assert conn._requests.pending[0][2] == 1

                # Advance to SASL step 2 (xid=2 pending), then drop socket.
                conn._frame_decoder._feed(make_sasl_wire(1, 1, b"ch1"))
                conn._read_socket()
                assert len(conn._requests.pending) == 1
                assert conn._requests.pending[0][2] == 2

                conn._emit_event(ConnectionLostEvent(reason="mid-sasl drop"))
                assert len(conn._requests.pending) == 0

                # Attempt 2: reconnect, complete full 2-step SASL + GetData.
                conn._transport.socket = Mock()
                conn._transport.socket.send.side_effect = lambda v: len(v)
                conn._requests.reset_xid(0)
                conn._emit_event(
                    ConnectAttemptStarted(host="127.0.0.1", port=2181)
                )
                conn._emit_event(
                    SocketConnected(
                        host="127.0.0.1",
                        port=2181,
                        num_hosts=1,
                        session_id=0,
                        session_passwd=b"\x00" * 16,
                        session_timeout=10000,
                        last_zxid=0,
                        read_only=False,
                        has_sasl=True,
                        auth_data=(),
                    )
                )
                conn._packet_router.process_packet(
                    Connect(0, 0, 10000, 2, b"q" * 16, False)
                )
                conn._frame_decoder._feed(make_sasl_wire(1, 2, b"ch1"))
                pkt1 = conn._frame_decoder.pop_packet()
                assert isinstance(pkt1, SASLResponse)
                conn._packet_router.process_packet(pkt1)

                conn._frame_decoder._feed(make_sasl_wire(2, 3, b"ch2"))
                pkt2 = conn._frame_decoder.pop_packet()
                assert isinstance(pkt2, SASLResponse)
                conn._packet_router.process_packet(pkt2)

                assert isinstance(client.state_machine, Connected)
                assert len(conn._requests.pending) == 0

                # First post-connect user request (xid=3) succeeds cleanly.
                res = client.handler.async_result()
                conn._requests.enqueue(GetData("/ok", None), res)
                conn._send_request(10.0)
                assert conn._requests.pending[0][2] == 3
                conn._frame_decoder._feed(
                    TestConnectionRecvIntoAndBurstScheduling._make_getdata_wire(
                        3, b"hello"
                    )
                )
                conn._read_socket()
                assert res.get_nowait()[0] == b"hello"
            finally:
                _ACTIVE_CONNECTION_LOOP.reset(token)

    def test_cross_routine_stop_threading_selector(
        self,
    ) -> None:
        """Cross-routine stop() on threading keeps active selector open."""
        import socket

        from kazoo.protocol.statemachine import Handshaking

        # Threading handler: real zk_loop parked in Handshaking select()
        # while main thread calls client.stop().
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        accepted: list[socket.socket] = []

        def accept_one() -> None:
            try:
                c, _ = srv.accept()
                accepted.append(c)
            except OSError:
                pass

        accepter = threading.Thread(target=accept_one, daemon=True)
        accepter.start()

        client = KazooClient(hosts=f"127.0.0.1:{port}", timeout=5.0)
        try:
            client.start_async()
            accepter.join(timeout=2.0)
            assert len(accepted) == 1
            deadline = time.monotonic() + 2.0
            while (
                not isinstance(client.state_machine, Handshaking)
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert isinstance(client.state_machine, Handshaking)

            client.stop()
            assert client._connection.connection_stopped.is_set() is True
            assert isinstance(client.state_machine, Inactive)
        finally:
            client.stop()
            for s in accepted:
                s.close()
            srv.close()
            client.close()

    def test_cross_routine_stop_gevent_selector(
        self,
    ) -> None:
        """Cross-routine stop() on gevent keeps active selector open."""
        gevent = pytest.importorskip("gevent")
        from kazoo.handlers.gevent import SequentialGeventHandler
        from kazoo.protocol.statemachine import Handshaking

        gclient = KazooClient(
            hosts="127.0.0.1:2181", handler=SequentialGeventHandler()
        )
        gconn = gclient._connection
        try:
            gconn.connection_closed.clear()
            gconn._transport.read_sock, gconn._transport.write_sock = (
                gclient.handler.create_socket_pair()
            )
            gconn._transport.read_sock.setblocking(False)
            gconn._transport.write_sock.setblocking(False)
            gconn._transport.selector = gclient.handler.create_selector()
            gconn.connection_stopped.clear()
            gclient._state_machine.state = Handshaking(
                host="127.0.0.1", port=2181
            )

            s_a, s_b = gclient.handler.create_socket_pair()
            s_a.setblocking(False)
            s_b.setblocking(False)
            try:
                gconn._transport.socket = s_a
                gconn._setup_selector()

                entered = gevent.event.Event()
                loop_errors: list[BaseException] = []

                def fake_loop_wait() -> None:
                    from kazoo.protocol.connection import (
                        _ACTIVE_CONNECTION_LOOP,
                    )

                    tok = _ACTIVE_CONNECTION_LOOP.set(
                        (gconn, threading.get_ident())
                    )
                    try:
                        entered.set()
                        assert gconn._transport.selector is not None
                        gconn._transport.selector.select(0.1)
                    except BaseException as exc:
                        loop_errors.append(exc)
                    finally:
                        gconn._close_socket()
                        _ACTIVE_CONNECTION_LOOP.reset(tok)
                        gconn.connection_stopped.set()

                g = gevent.spawn(fake_loop_wait)
                entered.wait(timeout=1.0)
                gevent.sleep(0.01)

                # Another greenlet triggers CloseRequested -> must NOT close
                # socket/selector while fake_loop_wait is inside select().
                gclient.stop()
                g.join(timeout=2.0)
                assert loop_errors == []
                assert gconn._transport.socket is None
            finally:
                s_a.close()
                s_b.close()
        finally:
            gconn.connection_stopped.set()
            gconn._loop.routine = None
            gconn.close()

    def test_write_ssl_want_read_gevent_write_and_deadline(self) -> None:
        """_write handles SSL WANT_READ, .write(), and deadline."""
        import ssl

        client = _make_mock_client()
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        mock_ssl = Mock()
        mock_ssl.pending.return_value = 0
        # Simulate gevent's send()->0 quirk: send() must NOT be called on SSL.
        mock_ssl.send.return_value = 0
        mock_ssl.write.side_effect = [
            ssl.SSLWantReadError(ssl.SSL_ERROR_WANT_READ, "want read"),
            5,
            ssl.SSLWantWriteError(ssl.SSL_ERROR_WANT_WRITE, "want write"),
            5,
        ]
        mock_ssl.recv_into.side_effect = BlockingIOError()
        sel = _attach_fake_selector(conn, mock_ssl, ready=True)
        conn._transport.ssl_socket = mock_ssl

        # Step 1: SSL_ERROR_WANT_READ keeps selector on EVENT_READ (no spin).
        conn._write(b"0123456789", timeout=1.0)
        assert sel.get_key(mock_ssl).events == selectors.EVENT_READ
        assert conn._io.write_want_read is True

        # Step 2: readable triggers flush -> writes 5, hits WANT_WRITE ->
        # enables EVENT_READ | EVENT_WRITE.
        conn._dispatch_ready_events({"zk_socket"})
        assert sel.get_key(mock_ssl).events == (
            selectors.EVENT_READ | selectors.EVENT_WRITE
        )
        assert conn._io.write_want_read is False

        # Step 3: writable drains final 5 bytes and restores EVENT_READ.
        conn._dispatch_ready_events({"zk_write"})
        mock_ssl.send.assert_not_called()
        assert mock_ssl.write.call_count == 4
        assert conn._has_pending_write is False
        assert sel.get_key(mock_ssl).events == selectors.EVENT_READ

        # Post-deadline BlockingIOError must raise timeout instead of spinning.
        mock_sock = Mock()
        mock_sock.send.side_effect = BlockingIOError()
        sel2 = _attach_fake_selector(conn, mock_sock, ready=True)
        conn._transport.ssl_socket = None
        with patch(
            "kazoo.protocol.connection.time.monotonic", return_value=100.0
        ):
            conn._write(b"abc", timeout=1.0)
        assert sel2.get_key(mock_sock).events == (
            selectors.EVENT_READ | selectors.EVENT_WRITE
        )
        with (
            patch(
                "kazoo.protocol.connection.time.monotonic", return_value=101.0
            ),
            pytest.raises(KazooTimeoutError, match="time-out during write"),
        ):
            conn._dispatch_ready_events({"zk_write"})
        conn._close_socket()

    def test_write_releases_memoryview_before_batch_clear(self) -> None:
        """_write releases all memoryviews so bytearray.clear() works."""
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        mock_sock = Mock()
        _attach_fake_selector(conn, mock_sock, ready=True)

        captured_views: list[Any] = []

        def fake_send(buf: Any) -> int:
            # Verify buffer is alive during send(), and capture reference to
            # verify any memoryview is released once _write() exits.
            captured_views.append(buf)
            return len(buf) // 2 if len(captured_views) == 1 else len(buf)

        mock_sock.send.side_effect = fake_send

        buf = bytearray(b"abcdefghij")
        conn._write(buf, timeout=1.0)
        conn._flush_write_buf()
        # Any memoryviews exported by _write()/_flush_write_buf() are released.
        mvs = [v for v in captured_views if isinstance(v, memoryview)]
        assert len(mvs) >= 1
        for mv in mvs:
            with pytest.raises(ValueError, match="released"):
                _ = mv[0]
        buf.clear()
        assert len(buf) == 0

        # Error path (including TLS memoryview slicing) releases views cleanly.
        captured_views.clear()
        buf2 = bytearray(b"x" * (connection_mod._SSL_WRITE_CHUNK + 16))

        def fail_send(mv: Any) -> int:
            captured_views.append(mv)
            raise OSError("boom")

        mock_ssl = Mock()
        mock_ssl.write.side_effect = fail_send
        conn._transport.socket = mock_ssl
        conn._transport.ssl_socket = mock_ssl
        with pytest.raises(ConnectionDropped):
            conn._write(buf2, timeout=1.0)
        assert isinstance(captured_views[0], memoryview)
        with pytest.raises(ValueError, match="released"):
            _ = captured_views[0][0]
        buf2.clear()

    def test_read_packet_ssl_want_write_cumulative_deadline(self) -> None:
        """Repeated SSL_ERROR_WANT_WRITE uses cumulative deadline."""
        import ssl

        client = _make_mock_client()
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        mock_ssl = Mock()
        mock_ssl.pending.return_value = 0
        mock_ssl.recv_into.side_effect = ssl.SSLWantWriteError(
            ssl.SSL_ERROR_WANT_WRITE, "want write"
        )
        sel = _attach_fake_selector(
            conn, mock_ssl, ready=True, read_sock=Mock()
        )
        conn._transport.ssl_socket = mock_ssl
        conn._timers.last_send = 100.0
        conn._timers.last_recv = 100.0

        with patch(
            "kazoo.protocol.connection.time.monotonic", return_value=100.0
        ):
            assert conn._read_packet(timeout=1.0) is None
            assert conn._io.read_want_write is True
            assert conn._compute_poll_timeout(now=100.0) == pytest.approx(1.0)
        assert sel.get_key(mock_ssl).events == (
            selectors.EVENT_READ | selectors.EVENT_WRITE
        )
        assert conn._wakeup_registered is True

        # Second WANT_WRITE preserves cumulative deadline (0.4s remaining).
        with patch(
            "kazoo.protocol.connection.time.monotonic", return_value=100.6
        ):
            conn._dispatch_ready_events({"zk_write"})
            assert conn._io.read_want_write is True
            assert conn._compute_poll_timeout(now=100.6) == pytest.approx(0.4)

        # Past deadline raises KazooTimeoutError and restores EVENT_READ.
        with (
            patch(
                "kazoo.protocol.connection.time.monotonic", return_value=101.2
            ),
            pytest.raises(KazooTimeoutError, match="time-out during read"),
        ):
            conn._dispatch_ready_events({"zk_write"})
        assert sel.get_key(mock_ssl).events == selectors.EVENT_READ
        assert conn._wakeup_registered is True

    def test_call_wake_failure_after_request_consumed_preserves_result(
        self,
    ) -> None:
        """Failed wake() after item popped does not overwrite result."""
        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Connected(
            host="127.0.0.1", port=2181, session_id=7, session_passwd=b"pw"
        )
        assert client.client_id == (7, b"pw")

        async_obj = client.handler.async_result()
        callbacks: list[Any] = []
        async_obj.rawlink(callbacks.append)
        req = GetData("/raced", None)

        def pop_and_resolve_then_fail_wake() -> bool:
            item = client._request_manager.pop_queued()
            assert item is not None
            popped_req, comp = item
            client._request_manager.record_pending(popped_req, comp, 1)
            assert comp is not None
            comp.set((b"ok", None))
            return False

        with patch.object(
            ConnectionHandler,
            "wake",
            side_effect=pop_and_resolve_then_fail_wake,
        ):
            ret = client._call(req, async_obj)

        assert ret is None
        assert async_obj.get_nowait() == (b"ok", None)
        assert async_obj.exception is None
        assert len(callbacks) == 1

    def test_efficiency_send_buf_drain_wakeup_and_ready_singletons(
        self,
    ) -> None:
        """Verify _send_buf reuse, short-read drain, and ready singletons."""
        from kazoo.protocol import connection as conn_mod
        from kazoo.protocol.serialization import SetData

        assert not any(name.startswith("_") for name in conn_mod.__all__)

        client = _make_mock_client()
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda mv: len(mv)

        # 1. Persistent _send_buf reused on normal sends, trimmed after
        # > _SEND_BATCH_MAX payload.
        initial_buf = conn._io.send_buf
        conn._requests.enqueue(GetData("/a", None), Mock())
        conn._send_request(5.0)
        assert conn._io.send_buf is initial_buf
        assert len(conn._io.send_buf) == 0

        conn._requests.enqueue(
            SetData("/big", b"x" * (conn_mod._SEND_BATCH_MAX + 128), -1),
            Mock(),
        )
        conn._send_request(5.0)
        assert conn._io.send_buf is not initial_buf
        assert len(conn._io.send_buf) == 0

        # 2. Hot-path _drain_wakeup stops after a short read (1 recv).
        mock_read_sock = Mock()
        mock_read_sock.recv.return_value = b"\0"
        conn._transport.read_sock = mock_read_sock
        conn._drain_wakeup()
        assert mock_read_sock.recv.call_count == 1

        # 3. _select returns pre-allocated frozenset singletons.
        conn._transport.selector = Mock()
        conn._transport.selector.select.return_value = []
        assert conn._select(0.0) is conn_mod._READY_EMPTY
        conn._transport.selector.select.return_value = [
            (Mock(data="zk_socket"), 1)
        ]
        assert conn._select(0.0) is conn_mod._READY_ZK
        conn._transport.selector.select.return_value = [
            (Mock(data="wakeup"), 1)
        ]
        assert conn._select(0.0) is conn_mod._READY_WAKEUP
        conn._transport.selector.select.return_value = [
            (Mock(data="zk_socket"), 1),
            (Mock(data="wakeup"), 1),
        ]
        assert conn._select(0.0) is conn_mod._READY_BOTH

    def test_short_session_timeout_heartbeat_stays_positive(
        self, patch_connection_random: Callable[[int], Mock]
    ) -> None:
        """Short session_timeout (<=1.2s) never yields 0.0 ping wait."""
        patch_connection_random(40)  # max raw jitter 0.40s
        for session_timeout in (1.0, 0.3):
            client = KazooClient(
                hosts="127.0.0.1:2181", timeout=session_timeout
            )
            conn = client._connection
            read_timeout = session_timeout * 2.0 / 3.0
            conn._timers.read_timeout = read_timeout
            conn._timers.last_send = 100.0
            conn._timers.last_recv = 100.0
            client._state_machine.state = Connected(
                host="127.0.0.1",
                port=2181,
            )
            conn._timers.ping_outstanding = True
            with _patch_connection_monotonic(100.0):
                timeout = conn._compute_poll_timeout()
            assert timeout == pytest.approx(read_timeout / 4.0, rel=1e-3)
            assert timeout > 0.0

    def test_in_flight_requests_get_terminal_exception(self) -> None:
        """In-flight pending/auth match queued terminal errors."""
        from kazoo.exceptions import AuthFailedError, SessionExpiredError
        from kazoo.protocol.connection import _ACTIVE_CONNECTION_LOOP
        from kazoo.protocol.statemachine import SessionExpiredEvent

        for event, expected_exc in (
            (SessionExpiredEvent(session_id=1), SessionExpiredError),
            (AuthFailedEvent(error=AuthFailedError("bad")), AuthFailedError),
        ):
            client = KazooClient(hosts="127.0.0.1:2181")
            conn = client._connection
            conn.connection_stopped.clear()
            client._state_machine.state = Connected(
                host="127.0.0.1", port=2181, session_id=1
            )
            a_pending = client.handler.async_result()
            a_auth = client.handler.async_result()
            a_queued = client.handler.async_result()
            conn._requests.pending.append((GetData("/a", None), a_pending, 1))
            conn._requests.auth_pending.append(a_auth)
            conn._requests.enqueue(GetData("/b", None), a_queued)

            tok = _ACTIVE_CONNECTION_LOOP.set((conn, threading.get_ident()))
            try:
                client.send_event(event)
            finally:
                _ACTIVE_CONNECTION_LOOP.reset(tok)
                conn.connection_stopped.set()

            assert isinstance(a_pending.exception, expected_exc)
            assert isinstance(a_auth.exception, expected_exc)
            assert isinstance(a_queued.exception, expected_exc)

    def test_non_active_wakeup_still_enforces_phase_deadline(self) -> None:
        """Wakeups in Handshaking/Authenticating still time out."""
        from kazoo.protocol.statemachine import Authenticating, Handshaking

        for init_state in (
            Handshaking(host="127.0.0.1", port=2181),
            Authenticating(host="127.0.0.1", port=2181),
        ):
            client = KazooClient(hosts="127.0.0.1:2181")
            conn = client._connection
            client._state_machine.state = init_state
            conn._timers.phase_deadline = 100.0
            with _patch_connection_monotonic(200.0):
                conn._dispatch_ready_events({"wakeup"})
            assert isinstance(client.state_machine, Connecting)

    def test_is_on_loop_routine_rejects_inherited_context_on_foreign_thread(
        self,
    ) -> None:
        """Inherited _ACTIVE_CONNECTION_LOOP on another thread is False."""
        import contextvars

        from kazoo.protocol.connection import _ACTIVE_CONNECTION_LOOP

        client = KazooClient(hosts="127.0.0.1:2181")
        conn = client._connection
        conn.connection_stopped.clear()
        tok = _ACTIVE_CONNECTION_LOOP.set((conn, threading.get_ident()))
        try:
            assert conn._is_on_loop_routine() is True
            copied = contextvars.copy_context()
            result: list[bool] = []

            def foreign() -> None:
                result.append(copied.run(conn._is_on_loop_routine))

            t = threading.Thread(target=foreign)
            t.start()
            t.join()
            assert result == [False]
        finally:
            _ACTIVE_CONNECTION_LOOP.reset(tok)
            conn.connection_stopped.set()

    def test_start_auth_failed_and_closing_window_rejects_calls(self) -> None:
        """start() keeps AuthFailed; closing Connected rejects calls."""
        from kazoo.exceptions import AuthFailedError, ConnectionClosedError
        from kazoo.protocol.states import KeeperState

        # start() failing with AuthFailedError preserves AuthFailed.
        client = KazooClient(hosts="127.0.0.1:2181")
        res = client.handler.async_result()
        err = AuthFailedError("bad creds")
        res.set_exception(err)

        def fake_start_async() -> Any:
            client._state_machine.state = AuthFailed(error=err)
            return res

        with (
            patch.object(client, "start_async", side_effect=fake_start_async),
            pytest.raises(AuthFailedError),
        ):
            client.start(timeout=1.0)
        assert isinstance(client.state_machine, AuthFailed)
        assert client.client_state == KeeperState.AUTH_FAILED
        follow_up = client.handler.async_result()
        assert client._call(GetData("/x", None), follow_up) is False
        assert isinstance(follow_up.exception, AuthFailedError)

        # Closing reports connected=False,
        # rejects _call(), and does not short-circuit start()/start_async().
        client2 = KazooClient(hosts="127.0.0.1:2181")
        client2._state_machine.state = Closing(host="127.0.0.1", port=2181)
        assert client2.connected is False
        closing_res = client2.handler.async_result()
        assert client2._call(GetData("/x", None), closing_res) is False
        assert isinstance(closing_res.exception, ConnectionClosedError)

        with (
            patch.object(client2, "_safe_close") as mock_close,
            patch.object(client2.handler, "start"),
            patch.object(ConnectionHandler, "start"),
        ):
            started = client2.start_async()
            assert started.ready() is False
            mock_close.assert_called_once()

        # start() must not short-circuit while Closing.
        client3 = KazooClient(hosts="127.0.0.1:2181")
        client3._state_machine.state = Closing(host="127.0.0.1", port=2181)
        start_ar = client3.handler.async_result()
        start_ar.set(True)
        with patch.object(
            client3, "start_async", return_value=start_ar
        ) as spy_start_async:
            client3.start(timeout=1.0)
            spy_start_async.assert_called_once()

    def test_listener_runs_outside_dispatch_lock_no_deadlock(self) -> None:
        """Listener taking app_lock does not deadlock send_event."""
        from kazoo.protocol.states import KazooState

        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Connected(
            host="127.0.0.1", port=2181, session_id=1
        )
        client._last_notified_state = KazooState.CONNECTED

        app_lock = threading.Lock()
        in_listener = threading.Event()
        seen: list[KazooState] = []

        def listener(state: KazooState) -> None:
            seen.append(state)
            if state == KazooState.SUSPENDED:
                in_listener.set()
                with app_lock:
                    pass

        client.add_listener(listener)

        def trigger_drop() -> None:
            from kazoo.protocol.statemachine import ConnectionLostEvent

            client.send_event(ConnectionLostEvent(reason="drop"))

        other_done = threading.Event()

        with app_lock:
            t = threading.Thread(target=trigger_drop)
            t.start()
            assert in_listener.wait(timeout=2.0)
            # While t is blocked on app_lock inside listener, calling
            # send_event from this thread (holding app_lock) must not deadlock.
            client.send_event(CloseRequested())
            other_done.set()

        t.join(timeout=2.0)
        assert not t.is_alive()
        assert other_done.is_set()
        assert seen == [KazooState.SUSPENDED, KazooState.LOST]

    def test_call_vs_stop_and_reset_never_orphans_async_result(self) -> None:
        """Concurrent _call() during stop/reset fails cleanly without hang."""
        from kazoo.exceptions import ConnectionClosedError, ConnectionLoss

        # 1. Enqueue racing right before CloseRequested (FailPendingRequests)
        # is failed cleanly.
        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Connecting()
        raced_res = client.handler.async_result()
        client._request_manager.enqueue(GetData("/raced", None), raced_res)
        client.send_event(CloseRequested())
        assert raced_res.ready() is True
        assert isinstance(raced_res.exception, ConnectionLoss)
        assert len(client._request_manager.queue) == 0

        # 2. _call() whose state flips to Inactive between pre-check and
        # enqueue removes the entry and fails with ConnectionClosedError.
        client2 = KazooClient(hosts="127.0.0.1:2181")
        client2._state_machine.state = Connecting()
        orig_enqueue = RequestManager.enqueue

        def enqueue_after_stop(
            rm: RequestManager, req: object, comp: Any
        ) -> None:
            client2._state_machine.state = Inactive()
            orig_enqueue(rm, req, comp)

        ar2 = client2.handler.async_result()
        with patch.object(RequestManager, "enqueue", new=enqueue_after_stop):
            ret = client2._call(GetData("/after-stop", None), ar2)
        assert ret is False
        assert isinstance(ar2.exception, ConnectionClosedError)
        assert len(client2._request_manager.queue) == 0

    def test_concurrent_start_async_during_reconnect_shares_conn_result(
        self,
    ) -> None:
        """Concurrent start_async() in Suspended shares one AsyncResult."""
        from kazoo.protocol.statemachine import StateMachineDriver, Suspended

        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Suspended(
            host="127.0.0.1", port=2181, session_id=1
        )
        client._connection.connection_stopped.clear()
        old_res = client.handler.async_result()
        old_res.set(True)
        client._conn_result = old_res

        results: list[Any] = [None, None]
        ready_barrier = threading.Barrier(2)
        both_waiting = threading.Event()
        waiter_lock = threading.Lock()
        waiting_count = 0
        orig_locked = StateMachineDriver.locked

        @contextmanager
        def tracked_locked(driver: StateMachineDriver) -> Iterator[None]:
            nonlocal waiting_count
            if driver is client._state_machine:
                with waiter_lock:
                    waiting_count += 1
                    if waiting_count == 2:
                        both_waiting.set()
            with orig_locked(driver):
                yield

        def call_start(idx: int) -> None:
            ready_barrier.wait()
            results[idx] = client.start_async()

        # Hold _dispatch_lock so both threads pass the outer ready() check
        # and arrive at locked() before either enters the lock.
        with patch.object(StateMachineDriver, "locked", tracked_locked):
            with client._state_machine._dispatch_lock:
                t0 = threading.Thread(target=call_start, args=(0,))
                t1 = threading.Thread(target=call_start, args=(1,))
                t0.start()
                t1.start()
                assert both_waiting.wait(timeout=2.0)

        t0.join(timeout=2.0)
        t1.join(timeout=2.0)
        assert results[0] is not None
        assert results[0] is results[1]
        assert results[0] is client._conn_result

    def test_concurrent_connection_stop_does_not_raise_attribute_error(
        self,
    ) -> None:
        """Concurrent ConnectionHandler.stop() calls join routine safely."""
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        conn.connection_stopped.set()
        join_entered = threading.Event()
        release_join = threading.Event()

        class SlowRoutine:
            def join(self, timeout: float | None = None) -> None:
                join_entered.set()
                release_join.wait(timeout=2.0)

        conn._loop.routine = SlowRoutine()
        errors: list[BaseException] = []

        def run_stop() -> None:
            try:
                assert conn.stop(timeout=1.0) is True
            except BaseException as exc:
                errors.append(exc)

        t1 = threading.Thread(target=run_stop)
        t2 = threading.Thread(target=run_stop)
        t1.start()
        assert join_entered.wait(timeout=2.0)
        t2.start()
        release_join.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)
        assert errors == []
        assert conn._loop.routine is None

    def test_write_buffer_parity_across_handlers_with_unread_wakeup(
        self,
    ) -> None:
        """Selector write-buffer toggling preserves wakeup on all handlers."""
        from kazoo.handlers.threading import SequentialThreadingHandler

        handlers: list[Any] = [SequentialThreadingHandler()]
        try:
            from kazoo.handlers.gevent import SequentialGeventHandler

            handlers.append(SequentialGeventHandler())
        except ImportError:
            pass
        try:
            from kazoo.handlers.eventlet import SequentialEventletHandler

            handlers.append(SequentialEventletHandler())
        except ImportError:
            pass

        for handler in handlers:
            client = KazooClient(hosts="127.0.0.1:2181", handler=handler)
            client._state_machine.state = Connected(
                host="127.0.0.1", port=2181
            )
            conn = client._connection
            sock_a, sock_b = handler.create_socket_pair()
            try:
                sock_a.setblocking(False)
                sock_b.setblocking(False)
                conn._transport.read_sock, conn._transport.write_sock = (
                    handler.create_socket_pair()
                )
                conn._transport.read_sock.setblocking(False)
                conn._transport.write_sock.setblocking(False)
                conn._transport.selector = handler.create_selector()
                conn._transport.socket = sock_a
                conn._setup_selector()
                assert conn.wake() is True

                # Queue buffered bytes without blocking -> arms EVENT_WRITE
                # alongside EVENT_READ while leaving wakeup registered.
                conn._io.write_buf.extend(b"hello")
                conn._io.write_offset = 0
                conn._sync_zk_interest()
                assert conn._wakeup_registered is True

                # Drive up to 2 poll steps (eventlet may report wakeup and
                # zk_write in separate ticks) until wakeup and write drain.
                for _ in range(2):
                    if not conn._has_pending_write:
                        break
                    conn._poll_step()

                assert conn._has_pending_write is False
                assert sock_b.recv(16) == b"hello"
                assert conn._transport.selector.get_key(sock_a).events == (
                    selectors.EVENT_READ
                )
                assert conn._wakeup_registered is True
                # A subsequent wake byte is immediately visible to _select().
                assert conn.wake() is True
                assert "wakeup" in conn._select(0.5)
            finally:
                conn._close_socket()
                conn._release_wakeup()
                conn._close_selector()
                if conn._transport.write_sock is not None:
                    conn._transport.write_sock.close()
                    conn._transport.write_sock = None
                if conn._transport.read_sock is not None:
                    conn._transport.read_sock.close()
                    conn._transport.read_sock = None
                sock_a.close()
                sock_b.close()

    def test_connect_result_resolves_after_connected_listeners_finish(
        self,
    ) -> None:
        """Listeners added after start() returns never see stale CONNECTED."""
        from kazoo.protocol.serialization import Connect
        from kazoo.protocol.statemachine import (
            ConnectionLostEvent,
            ConnectResponseReceived,
            Handshaking,
        )
        from kazoo.protocol.states import KazooState

        client = KazooClient(hosts="127.0.0.1:2181")
        client._conn_result = client.handler.async_result()
        client._state_machine.state = Handshaking(host="127.0.0.1", port=2181)

        pre_seen: list[KazooState] = []
        post_seen: list[KazooState] = []
        conn_ready_during_listener: list[bool] = []

        def pre_listener(state: KazooState) -> None:
            pre_seen.append(state)
            assert client._conn_result is not None
            conn_ready_during_listener.append(client._conn_result.ready())

        client.add_listener(pre_listener)

        waiter_done = threading.Event()

        def simulate_start_caller() -> None:
            assert client._conn_result is not None
            client._conn_result.get(timeout=2.0)
            client.add_listener(post_seen.append)
            waiter_done.set()

        t = threading.Thread(target=simulate_start_caller)
        t.start()
        try:
            client.send_event(
                ConnectResponseReceived(
                    connect_result=Connect(0, 0, 10000, 42, b"pw", False)
                )
            )
            assert waiter_done.wait(timeout=2.0)
        finally:
            t.join(timeout=2.0)

        assert pre_seen == [KazooState.CONNECTED]
        assert conn_ready_during_listener == [False]
        assert post_seen == []
        assert client._conn_result.ready() is True

        # Subsequent transitions still reach the post-start listener.
        client.send_event(ConnectionLostEvent(reason="drop"))
        assert post_seen == [KazooState.SUSPENDED]


class TestSendRequestAtomicityAndEncodeIsolation:
    def test_concurrent_remove_queued_single_item_does_not_raise(self) -> None:
        """Removing the sole queued item before pop_queued does not crash."""
        from kazoo.protocol.session import RequestManager

        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        sent = bytearray()
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda v: (
            sent.extend(v),
            len(v),
        )[1]
        conn._requests.reset_xid(0)

        req = GetData("/only", None)
        async_obj = Mock()
        conn._requests.enqueue(req, async_obj)

        orig_pop = RequestManager.pop_queued_batch

        def remove_then_pop(
            mgr: RequestManager,
            limit: int | None,
            *,
            bypass_limit: bool = False,
            max_batch: int = 64,
        ) -> list[tuple[Any, Any]]:
            # Simulate client._call() removing the sole queued item between
            # ``while queue:`` and ``pop_queued_batch()``.
            assert mgr.remove_queued(req, async_obj) is True
            return orig_pop(
                mgr, limit, bypass_limit=bypass_limit, max_batch=max_batch
            )

        with patch.object(RequestManager, "pop_queued_batch", remove_then_pop):
            conn._send_request(10.0)

        assert bytes(sent) == b""
        assert len(conn._requests.queue) == 0
        assert len(conn._requests.pending) == 0
        assert conn._requests.xid == 0
        async_obj.set_exception.assert_not_called()

    def test_concurrent_remove_queued_with_trailing_close_stays_consistent(
        self,
    ) -> None:
        """Removing head R from [R, Close] sends and records Close, never R."""
        from kazoo.protocol.session import RequestManager

        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        sent = bytearray()
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda v: (
            sent.extend(v),
            len(v),
        )[1]
        conn._requests.reset_xid(0)

        req = GetData("/raced", None)
        async_obj = Mock()
        close_req = Close()
        conn._requests.enqueue(req, async_obj)
        conn._requests.enqueue(close_req, None)

        orig_pop = RequestManager.pop_queued_batch
        removed_once = False

        def remove_head_then_pop(
            mgr: RequestManager,
            limit: int | None,
            *,
            bypass_limit: bool = False,
            max_batch: int = 64,
        ) -> list[tuple[Any, Any]]:
            nonlocal removed_once
            if not removed_once:
                removed_once = True
                assert mgr.remove_queued(req, async_obj) is True
            return orig_pop(
                mgr, limit, bypass_limit=bypass_limit, max_batch=max_batch
            )

        with patch.object(
            RequestManager, "pop_queued_batch", remove_head_then_pop
        ):
            conn._send_request(10.0)

        assert bytes(sent) == encode_request(close_req, 1)
        assert list(conn._requests.pending) == [(close_req, None, 1)]
        assert len(conn._requests.queue) == 0
        assert conn._requests.xid == 1

    def test_encode_failure_preserves_batch_and_isolates_bad_request(
        self,
    ) -> None:
        """Fail only the malformed request and keep prior frames intact."""
        from kazoo.protocol.serialization import SetACL

        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        sent = bytearray()
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda v: (
            sent.extend(v),
            len(v),
        )[1]
        conn._requests.reset_xid(0)

        r1, a1 = GetData("/first", None), Mock()
        r2, a2 = SetACL("/bad", [object()], -1), Mock()  # type: ignore[list-item]
        r3, a3 = GetData("/third", None), Mock()

        conn._requests.enqueue(r1, a1)
        conn._requests.enqueue(r2, a2)
        conn._requests.enqueue(r3, a3)

        conn._send_request(10.0)

        expected_wire = encode_request(r1, 1) + encode_request(r3, 2)
        assert bytes(sent) == expected_wire
        assert list(conn._requests.pending) == [(r1, a1, 1), (r3, a3, 2)]
        assert conn._requests.xid == 2
        assert len(conn._requests.queue) == 0

        a1.set_exception.assert_not_called()
        a3.set_exception.assert_not_called()
        a2.set_exception.assert_called_once()
        assert isinstance(a2.set_exception.call_args[0][0], AttributeError)

    def test_encode_failure_single_request_sends_nothing_and_keeps_xid(
        self,
    ) -> None:
        """A lone malformed request fails without touching socket or XID."""
        from kazoo.protocol.serialization import SetACL

        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        conn._transport.socket = Mock()
        conn._requests.reset_xid(0)

        bad, async_obj = SetACL("/bad", [object()], -1), Mock()  # type: ignore[list-item]
        conn._requests.enqueue(bad, async_obj)

        conn._send_request(10.0)

        conn._transport.socket.send.assert_not_called()
        assert len(conn._requests.pending) == 0
        assert len(conn._requests.auth_pending) == 0
        assert conn._requests.xid == 0
        async_obj.set_exception.assert_called_once()
        assert isinstance(
            async_obj.set_exception.call_args[0][0], AttributeError
        )

    def test_connect_attempt_ping_require_sasl_drives_auth_failed(
        self,
    ) -> None:
        """PingResponse with -124 emits AuthFailedEvent and stops loop."""
        from kazoo.protocol.serialization import ReservedXID
        from kazoo.protocol.statemachine import AuthFailedEvent, Connected

        client = _make_mock_client()
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        connection = ConnectionHandler(client, KazooRetry())

        body = reply_header_struct.pack(
            ReservedXID.PING, 10, SessionClosedRequireSaslError.code
        )
        wire = int_struct.pack(len(body)) + body
        sock = Mock()
        sock.recv_into.side_effect = lambda buf: (
            buf.__setitem__(slice(0, len(wire)), wire),
            len(wire),
        )[1]

        with (
            patch.object(ConnectionHandler, "_open_socket", return_value=sock),
            patch.object(ConnectionHandler, "_setup_selector"),
            patch.object(
                ConnectionHandler,
                "_run_io_loop",
                side_effect=lambda: connection._read_socket(read_timeout=1.0),
            ),
        ):
            result = connection._connect_attempt(
                "127.0.0.1", "127.0.0.1", 2181, KazooRetry()
            )

        assert result is STOP_CONNECTING
        events = [call.args[0] for call in client.send_event.call_args_list]
        auth_events = [e for e in events if isinstance(e, AuthFailedEvent)]
        assert len(auth_events) == 1
        assert isinstance(auth_events[0].error, SessionClosedRequireSaslError)

    def test_connect_attempt_blather_log_omits_session_passwd(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """_connect_attempt BLATHER logs must not include session_passwd."""
        secret_passwd = b"\xde\xad\xbe\xef" * 4
        client = _make_mock_client()
        client._session_id = 42
        client._session_passwd = secret_passwd
        connection = ConnectionHandler(client, KazooRetry())
        connection.logger = logging.getLogger("kazoo.test.blather_redact")

        with (
            caplog.at_level(BLATHER, logger="kazoo.test.blather_redact"),
            patch.object(
                ConnectionHandler,
                "_open_socket",
                side_effect=OSError("refused"),
            ),
        ):
            connection._connect_attempt(
                "127.0.0.1", "127.0.0.1", 2181, KazooRetry()
            )

        logged = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "Using session_id: 42" in logged
        assert secret_passwd.hex() not in logged
        assert "session_passwd" not in logged

    def test_rw_pinger_probe_runs_outside_dispatch_lock(self) -> None:
        """Heartbeat RWPinger probe executes off _dispatch_lock."""
        from kazoo.client import KazooClient

        client = KazooClient(hosts="127.0.0.1:2181", read_only=True)
        conn = client._connection
        lock: Any = client._state_machine._dispatch_lock

        probe_lock_held: list[bool] = []

        class _FakePinger:
            def probe_next(
                self, *, max_timeout: float | None = None
            ) -> tuple[str, str, int] | None:
                # Acquire lock from a separate thread to verify _dispatch_lock
                # is NOT held on the calling thread during RWPinger probe.
                other_acquired: list[bool] = []

                def try_acquire() -> None:
                    got = lock.acquire(blocking=False)
                    other_acquired.append(got)
                    if got:
                        lock.release()

                t = threading.Thread(target=try_acquire)
                t.start()
                t.join()
                probe_lock_held.append(not other_acquired[0])
                return ("rw.example", "10.0.0.2", 2181)

        client._state_machine.state = Connected(
            host="127.0.0.1", port=2181, session_id=1, read_only=True
        )
        conn._transport.socket = Mock()
        conn._transport.socket.send.side_effect = lambda view: len(view)
        conn._timers.read_timeout = 10.0
        conn._timers.last_send = 1.0
        conn._timers.last_recv = 1.0
        conn._loop.ro_mode = _FakePinger()  # type: ignore[assignment]

        with (
            patch.object(
                ConnectionHandler, "_select", return_value=frozenset()
            ),
            patch(
                "kazoo.protocol.connection.time.monotonic",
                return_value=8.0,
            ),
            pytest.raises(RWServerAvailable),
        ):
            conn._poll_step()

        assert probe_lock_held == [False]
        assert conn._loop.rw_server == ("rw.example", "10.0.0.2", 2181)
        assert conn._loop.probe_rw_pending is False

    def test_safe_close_stops_connection_before_handler(self) -> None:
        """_safe_close stops connection before handler, even on timeout."""
        from kazoo.client import KazooClient
        from kazoo.exceptions import WriterNotClosedException

        client = KazooClient(hosts="127.0.0.1:2181")
        client._handler_started = True
        call_order: list[str] = []

        def stop_connection(timeout: float | None = None) -> bool:
            call_order.append("connection.stop")
            return True

        def stop_handler() -> None:
            call_order.append("handler.stop")

        with (
            patch.object(
                ConnectionHandler, "stop", side_effect=stop_connection
            ),
            patch.object(client.handler, "stop", side_effect=stop_handler),
        ):
            client._safe_close()

        assert call_order == ["connection.stop", "handler.stop"]

        # When connection.stop times out, handler.stop still runs after it
        # and WriterNotClosedException is raised.
        call_order.clear()
        client._handler_started = True
        conn_res = client.handler.async_result()
        client._conn_result = conn_res
        with (
            patch.object(
                ConnectionHandler,
                "stop",
                side_effect=lambda _t=None: (
                    call_order.append("connection.stop") or False
                ),
            ),
            patch.object(client.handler, "stop", side_effect=stop_handler),
            pytest.raises(WriterNotClosedException),
        ):
            client._safe_close()

        assert call_order == ["connection.stop", "handler.stop"]
        assert conn_res.ready()

    def test_graceful_close_skips_heartbeat_wakeups_and_enforces_read_timeout(
        self,
    ) -> None:
        """Graceful close avoids heartbeat wakeups and keeps read timeout."""
        from kazoo.protocol.serialization import Close

        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        closing_state = Closing(
            host="127.0.0.1",
            port=2181,
            session_id=1,
        )
        client._state_machine.state = closing_state
        conn._timers.read_timeout = 10.0
        conn._timers.last_send = 100.0
        conn._timers.last_recv = 100.0
        conn._requests.pending.append((Close(), None, 1))

        # Past heartbeat deadline (~105s) but before read timeout (110s):
        # _compute_poll_timeout returns remaining read timeout (4.0s).
        timeout = conn._compute_poll_timeout(state=closing_state, now=106.0)
        assert timeout == pytest.approx(4.0)

        # Without _last_recv set, falls back to _read_timeout.
        conn._timers.last_recv = 0.0
        assert conn._compute_poll_timeout(
            state=closing_state, now=106.0
        ) == pytest.approx(10.0)
        conn._timers.last_recv = 100.0

        # _check_session_health past deadline does not send a heartbeat ping.
        pings: list[float] = []
        with patch.object(
            ConnectionHandler, "_send_ping", side_effect=pings.append
        ):
            conn._check_session_health(now=106.0, state=closing_state)
            assert pings == []
            assert conn._timers.ping_outstanding is False

            # Once read_timeout elapses (110.0), _check_session_health raises
            # KazooTimeoutError even when pending/auth_pending/ping are empty
            # (preventing a 0.0s timeout busy-spin during graceful close).
            conn._requests.pending.clear()
            assert (
                conn._compute_poll_timeout(state=closing_state, now=110.0)
                == 0.0
            )
            with pytest.raises(
                KazooTimeoutError, match="no response from server"
            ):
                conn._check_session_health(now=110.0, state=closing_state)

    def test_closing_session_expired_notifies_watchers_with_expired_state(
        self,
    ) -> None:
        """Closing + SessionExpiredEvent passes EXPIRED_SESSION to watchers."""
        from kazoo.client import KazooClient
        from kazoo.protocol.statemachine import SessionExpiredEvent
        from kazoo.protocol.states import EventType, WatchedEvent

        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Closing(
            host="127.0.0.1", port=2181, session_id=1
        )
        received: list[WatchedEvent] = []
        client._watcher_manager.data_watchers["/x"].add(received.append)

        # Handler is not started; capture dispatched Callback directly.
        callbacks: list[Any] = []
        with patch.object(
            client.handler, "dispatch_callback", side_effect=callbacks.append
        ):
            client.send_event(SessionExpiredEvent(session_id=1))

        assert isinstance(client.state_machine, Inactive)
        assert len(callbacks) == 1
        assert callbacks[0].args == (
            WatchedEvent(EventType.NONE, KeeperState.EXPIRED_SESSION, None),
        )

    def test_drain_state_changes_fast_path_skips_listener_lock(self) -> None:
        """Empty pending queues bypass _listener_lock when draining."""
        from kazoo.client import KazooClient
        from kazoo.protocol.states import KazooState

        client = KazooClient(hosts="127.0.0.1:2181")

        class _ForbidLock:
            def __enter__(self) -> None:
                raise AssertionError("lock must not be acquired on fast path")

            def __exit__(self, *_args: object) -> None:
                pass

        real_lock = client._listener_lock
        client._listener_lock = _ForbidLock()  # type: ignore[assignment]
        # Both queues empty -> returns immediately without touching lock.
        client._drain_state_changes()

        # Non-empty queue acquires the real lock and notifies listeners.
        client._listener_lock = real_lock
        seen: list[KazooState] = []
        client.add_listener(seen.append)
        client._enqueue_state_change(KazooState.CONNECTED)
        client._drain_state_changes()
        assert seen == [KazooState.CONNECTED]


class TestTransportSSLErrorsAndWriteBufferEdgeCases:
    @pytest.mark.parametrize(
        "ssl_exc",
        [
            lambda: __import__("ssl").SSLEOFError(8, "EOF occurred"),
            lambda: __import__("ssl").SSLZeroReturnError(6, "TLS closed"),
            lambda: __import__("ssl").SSLCertVerificationError(
                1, "cert verify failed"
            ),
        ],
        ids=["SSLEOFError", "SSLZeroReturnError", "SSLCertVerificationError"],
    )
    def test_read_packet_propagates_non_want_ssl_errors_and_maps_to_drop(
        self, ssl_exc: Callable[[], Exception]
    ) -> None:
        exc = ssl_exc()
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        mock_ssl = Mock()
        mock_ssl.pending.return_value = 0
        mock_ssl.recv_into.side_effect = exc
        conn._transport.socket = mock_ssl
        conn._transport.ssl_socket = mock_ssl

        with pytest.raises(type(exc)) as raised:
            conn._read_packet(timeout=1.0)
        assert raised.value is exc

        mapped = _exception_to_event(
            exc, 42, None, logging.getLogger("kazoo.test.ssl")
        )
        assert mapped is not None
        event, reset_retry, stop_connecting = mapped
        assert isinstance(event, ConnectionLostEvent)
        assert reset_retry is False
        assert stop_connecting is False

    @pytest.mark.parametrize(
        "ssl_exc",
        [
            lambda: __import__("ssl").SSLEOFError(8, "EOF occurred"),
            lambda: __import__("ssl").SSLZeroReturnError(6, "TLS closed"),
            lambda: __import__("ssl").SSLCertVerificationError(
                1, "cert verify failed"
            ),
        ],
        ids=["SSLEOFError", "SSLZeroReturnError", "SSLCertVerificationError"],
    )
    def test_write_and_flush_normalize_non_want_ssl_errors_to_dropped(
        self, ssl_exc: Callable[[], Exception]
    ) -> None:
        # 1. Fast-path _write()
        exc1 = ssl_exc()
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        mock_ssl = Mock()
        mock_ssl.write.side_effect = exc1
        conn._transport.socket = mock_ssl
        conn._transport.ssl_socket = mock_ssl

        with pytest.raises(
            ConnectionDropped, match="socket connection error"
        ) as info1:
            conn._write(b"payload", timeout=1.0)
        assert info1.value.__cause__ is exc1

        # 2. Buffered _flush_write_buf() slow path
        exc2 = ssl_exc()
        mock_ssl2 = Mock()
        mock_ssl2.write.side_effect = [BlockingIOError(), exc2]
        _attach_fake_selector(conn, mock_ssl2, ready=True)
        conn._transport.ssl_socket = mock_ssl2

        conn._write(b"payload", timeout=1.0)
        assert conn._has_pending_write is True
        with pytest.raises(
            ConnectionDropped, match="socket connection error"
        ) as info2:
            conn._flush_write_buf()
        assert info2.value.__cause__ is exc2

    def test_write_and_flush_oserror_and_zero_bytes_sent(self) -> None:
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())

        # Fast-path bytes_sent == 0 -> ConnectionDropped
        mock_sock = Mock()
        mock_sock.send.return_value = 0
        conn._transport.socket = mock_sock
        with pytest.raises(
            ConnectionDropped, match="socket connection broken"
        ):
            conn._write(b"hello", timeout=1.0)

        # Slow-path bytes_sent == 0 -> ConnectionDropped
        mock_sock2 = Mock()
        mock_sock2.send.side_effect = [2, 0]
        _attach_fake_selector(conn, mock_sock2, ready=True)
        conn._write(b"hello", timeout=1.0)
        assert conn._has_pending_write is True
        with pytest.raises(
            ConnectionDropped, match="socket connection broken"
        ):
            conn._flush_write_buf()
        conn._close_socket()

        # Slow-path OSError -> ConnectionDropped preserving cause
        os_err = BrokenPipeError("broken pipe")
        mock_sock3 = Mock()
        mock_sock3.send.side_effect = [2, os_err]
        _attach_fake_selector(conn, mock_sock3, ready=True)
        conn._write(b"hello", timeout=1.0)
        with pytest.raises(
            ConnectionDropped, match="socket connection error"
        ) as info:
            conn._flush_write_buf()
        assert info.value.__cause__ is os_err
        conn._close_socket()

    def test_write_buffer_append_compaction_and_backpressure(self) -> None:
        client = _make_mock_client()
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())

        sent_chunks: list[bytes] = []
        mock_sock = Mock()

        def partial_send(mv: memoryview) -> int:
            if len(sent_chunks) == 0:
                sent_chunks.append(bytes(mv[:4]))
                return 4
            sent_chunks.append(bytes(mv))
            return len(mv)

        mock_sock.send.side_effect = partial_send
        _attach_fake_selector(conn, mock_sock, ready=True)

        # First write leaves tail; second write appends preserving order
        with patch(
            "kazoo.protocol.connection.time.monotonic", return_value=50.0
        ):
            conn._write(b"abcdefgh", timeout=1.0)
            conn._write(b"ijklmnop", timeout=5.0)
        assert conn._io.write_deadline == pytest.approx(51.0)
        conn._flush_write_buf()
        assert b"".join(sent_chunks) == b"abcdefghijklmnop"
        assert conn._has_pending_write is False

        # Prefix compaction triggers when _write_offset >= _SEND_BATCH_MAX
        chunk_size = connection_mod._SEND_BATCH_MAX
        big_sock = Mock()
        big_sock.send.side_effect = [
            BlockingIOError(),
            chunk_size,
            BlockingIOError(),
        ]
        _attach_fake_selector(conn, big_sock, ready=True)
        with patch(
            "kazoo.protocol.connection.time.monotonic", return_value=60.0
        ):
            conn._write(b"x" * (chunk_size + 16), timeout=2.0)
        conn._flush_write_buf()
        assert conn._io.write_offset == 0
        assert len(conn._io.write_buf) == 16

        # Backpressure pauses _send_request at or above _SEND_BATCH_MAX
        conn._write(b"y" * chunk_size, timeout=2.0)
        assert not conn._has_write_capacity
        conn._requests.enqueue(GetData("/a", None), Mock())
        conn._send_request(10.0)
        assert len(conn._requests.queue) == 1

        # Closing state bypasses write-buffer backpressure so Close enqueues
        client._state_machine.state = Closing(host="127.0.0.1", port=2181)
        conn._requests.queue.clear()
        conn._requests.enqueue(Close(), None)
        conn._send_request(10.0)
        assert len(conn._requests.queue) == 0
        assert len(conn._io.write_buf) > chunk_size + 16
        conn._close_socket()
        assert conn._io.write_batch_remaining == 0
        assert conn._io.write_timeout == 0.0

    def test_write_deadline_refreshes_on_progress_and_times_out_on_trickle(
        self,
    ) -> None:
        """Batch-watermark deadline refreshes on batch drain, not trickle."""
        client = _make_mock_client()
        client._state_machine.state = Connected()
        conn = ConnectionHandler(client, KazooRetry())

        now = 100.0
        mock_sock = Mock()
        _attach_fake_selector(conn, mock_sock, ready=True)

        # Steady progress: 100-byte batch buffered at t=100 (deadline=102.0).
        # Refilling while draining 100 bytes every 1.0s past t=102 must pass.
        mock_sock.send.side_effect = BlockingIOError()
        with patch(
            "kazoo.protocol.connection.time.monotonic",
            side_effect=lambda: now,
        ):
            conn._write(b"a" * 100, timeout=2.0)
            assert conn._io.write_deadline == pytest.approx(102.0)

            for _ in range(5):
                # Append next 100 bytes before flushing so buffer stays filled
                conn._write(b"b" * 100, timeout=2.0)
                now += 1.0
                mock_sock.send.side_effect = [100, BlockingIOError()]
                conn._flush_write_buf()
                conn._check_io_deadlines(now=now)
                assert conn._has_pending_write is True

            assert now == pytest.approx(105.0)
            assert conn._io.write_deadline == pytest.approx(107.0)

        conn._close_socket()
        assert conn._io.write_deadline is None
        assert conn._io.write_batch_remaining == 0
        assert conn._io.write_timeout == 0.0

        # 1-byte trickling batch must still time out at original deadline
        now = 200.0
        trickle_sock = Mock()
        trickle_sock.send.side_effect = BlockingIOError()
        _attach_fake_selector(conn, trickle_sock, ready=True)
        with patch(
            "kazoo.protocol.connection.time.monotonic",
            side_effect=lambda: now,
        ):
            conn._write(b"z" * 100, timeout=1.0)
            assert conn._io.write_deadline == pytest.approx(201.0)
            # Trickle 1 byte at t=200.5 -> watermark still 99, same deadline
            now = 200.5
            trickle_sock.send.side_effect = [1, BlockingIOError()]
            conn._flush_write_buf()
            assert conn._io.write_deadline == pytest.approx(201.0)
            conn._check_io_deadlines(now=now)

            # At t=201.0 -> initial 100-byte batch still not drained -> timeout
            now = 201.0
            with pytest.raises(
                KazooTimeoutError, match="time-out during write"
            ):
                conn._check_io_deadlines(now=now)
        conn._close_socket()

    @pytest.mark.parametrize(
        ("state", "expected_reason"),
        [
            (
                Handshaking(host="127.0.0.1", port=2181),
                "socket time-out during handshake",
            ),
            (
                Authenticating(
                    stage=AuthStage.SASL, host="127.0.0.1", port=2181
                ),
                "socket time-out during authentication",
            ),
            (
                Authenticating(
                    stage=AuthStage.INITIAL_AUTH, host="127.0.0.1", port=2181
                ),
                "socket time-out during authentication",
            ),
        ],
    )
    def test_poll_timeout_phase_deadlines_before_and_at_deadline(
        self,
        state: Handshaking | Authenticating,
        expected_reason: str,
    ) -> None:
        """Empty ready skips drop before _phase_deadline; drops at/after."""
        client = _make_mock_client()
        client._state_machine.state = state
        conn = ConnectionHandler(client, KazooRetry())
        events: list[Any] = []
        conn._timers.phase_deadline = 250.0

        with patch.object(
            ConnectionHandler, "_emit_event", side_effect=events.append
        ):
            # Early wake just before deadline must NOT drop the connection.
            with _patch_connection_monotonic(249.99):
                conn._dispatch_ready_events(set())
            assert events == []

            # At/after deadline emits ConnectionLostEvent with phase reason.
            with _patch_connection_monotonic(250.0):
                conn._dispatch_ready_events(set())
            assert events == [ConnectionLostEvent(reason=expected_reason)]

    def test_poll_timeout_outstanding_ping_before_and_at_deadline(
        self,
    ) -> None:
        """Outstanding ping drops at deadline in Connected, not Closing."""
        client = _make_mock_client()
        client._state_machine.state = Connected(
            host="127.0.0.1", port=2181, session_id=1
        )
        conn = ConnectionHandler(client, KazooRetry())
        events: list[Any] = []
        pings: list[float] = []

        conn._timers.read_timeout = 10.0
        conn._timers.heartbeat_jitter = 0.2
        conn._timers.last_send = 100.0
        conn._timers.last_recv = 100.0
        conn._timers.ping_outstanding = True
        conn._timers.ping_sent_at = 100.0
        # Ping deadline = 100.0 + 10.0 / 2.0 - 0.2 = 104.8

        with (
            patch.object(
                ConnectionHandler, "_emit_event", side_effect=events.append
            ),
            patch.object(
                ConnectionHandler, "_send_ping", side_effect=pings.append
            ),
        ):
            # Early wake before 104.8 must not drop or send another ping.
            with _patch_connection_monotonic(104.79):
                conn._dispatch_ready_events(set())
            assert events == []
            assert pings == []

            # At ping deadline (104.8): emits ConnectionLostEvent and returns
            # immediately without sending another ping.
            with _patch_connection_monotonic(104.8):
                conn._dispatch_ready_events(set())
            assert events == [
                ConnectionLostEvent(
                    reason="outstanding heartbeat ping not received"
                )
            ]
            assert pings == []

            # Wakeup readiness past ping deadline also enforces ping drop.
            events.clear()
            conn._transport.read_sock = Mock()
            conn._transport.read_sock.recv.side_effect = [
                b"\0",
                BlockingIOError(),
            ]
            with _patch_connection_monotonic(104.8):
                conn._dispatch_ready_events({"wakeup"})
            assert events == [
                ConnectionLostEvent(
                    reason="outstanding heartbeat ping not received"
                )
            ]

            # In Closing, an inherited ping_outstanding does not drop early on
            # ping_deadline; Closing honors read_timeout consistently.
            events.clear()
            client._state_machine.state = Closing(
                host="127.0.0.1", port=2181, session_id=1
            )
            with _patch_connection_monotonic([104.8, 104.8]):
                conn._dispatch_ready_events(set())
            assert events == []
            assert pings == []

    def test_dispatch_zk_write_resumes_read_want_write_and_exits_on_terminal(
        self,
    ) -> None:
        """zk_write resumes _read_want_write and exits on terminal state."""
        # 1. Resumes Handshaking read without churn when still WANT_WRITE
        client = _make_mock_client()
        client._state_machine.state = Handshaking(host="127.0.0.1", port=2181)
        conn = ConnectionHandler(client, KazooRetry())
        sock = Mock()
        sel = _attach_fake_selector(conn, sock, ready=True)
        conn._io.read_want_write = True
        conn._sync_zk_interest()
        assert sel.get_key(sock).events == (
            selectors.EVENT_READ | selectors.EVENT_WRITE
        )

        modify_calls = 0
        orig_modify = sel.modify

        def spy_modify(*args: Any, **kwargs: Any) -> Any:
            nonlocal modify_calls
            modify_calls += 1
            return orig_modify(*args, **kwargs)

        sel.modify = spy_modify  # type: ignore[method-assign]

        # Multi-flight WANT_WRITE: still WANT_WRITE -> 0 selector modify calls
        want_write = ssl.SSLWantWriteError("want write")
        want_write.errno = ssl.SSL_ERROR_WANT_WRITE
        sock.recv_into.side_effect = want_write
        with _patch_connection_monotonic(10.0):
            conn._dispatch_ready_events({"zk_write"})
        assert conn._io.read_want_write is True
        assert modify_calls == 0

        # 2. Early exit when read transitions Connected -> Inactive
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        conn._io.read_want_write = True
        conn._sync_zk_interest()
        sock.send.side_effect = BlockingIOError()
        conn._write(b"pending", timeout=1.0)
        flush_called = False

        def spy_flush() -> None:
            nonlocal flush_called
            flush_called = True

        def fake_read_to_inactive() -> None:
            conn._io.read_want_write = False
            client._state_machine.state = Inactive()

        with (
            patch.object(
                ConnectionHandler,
                "_read_socket",
                side_effect=fake_read_to_inactive,
            ),
            patch.object(
                ConnectionHandler, "_flush_write_buf", side_effect=spy_flush
            ),
        ):
            conn._dispatch_ready_events({"zk_write"})
        assert flush_called is False

        # 3. Early exit when read transitions Connected -> Suspended
        from kazoo.protocol.statemachine import Suspended

        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        conn._io.read_want_write = True

        def fake_read_to_suspended() -> None:
            conn._io.read_want_write = False
            client._state_machine.state = Suspended()

        with (
            patch.object(
                ConnectionHandler,
                "_read_socket",
                side_effect=fake_read_to_suspended,
            ),
            patch.object(
                ConnectionHandler, "_flush_write_buf", side_effect=spy_flush
            ),
        ):
            conn._dispatch_ready_events({"zk_write"})
        assert flush_called is False
        conn._close_socket()

    def test_flush_write_buf_ssl_want_read_switches_interest_and_resumes(
        self,
    ) -> None:
        """Slow-path SSL_ERROR_WANT_READ flips interest and flushes on read."""
        client = _make_mock_client()
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        conn = ConnectionHandler(client, KazooRetry())

        want_read = ssl.SSLWantReadError("want read")
        want_read.errno = ssl.SSL_ERROR_WANT_READ

        ssl_sock = Mock()
        ssl_sock.pending.return_value = 0
        # Initial _write() sends 3 of 8 bytes; first _flush_write_buf() hits
        # SSL_ERROR_WANT_READ; next flush via zk_socket sends remaining 5.
        ssl_sock.write.side_effect = [3, want_read, 5]
        ssl_sock.recv_into.side_effect = BlockingIOError()
        sel = _attach_fake_selector(conn, ssl_sock, ready=True)
        conn._transport.ssl_socket = ssl_sock

        with _patch_connection_monotonic(20.0):
            conn._write(b"12345678", timeout=2.0)
            assert conn._has_pending_write is True
            assert conn._io.write_want_read is False
            assert sel.get_key(ssl_sock).events == (
                selectors.EVENT_READ | selectors.EVENT_WRITE
            )

            # Slow-path flush hits SSL_ERROR_WANT_READ -> drops EVENT_WRITE
            conn._flush_write_buf()
            assert conn._io.write_want_read is True
            assert conn._has_pending_write is True
            assert sel.get_key(ssl_sock).events == selectors.EVENT_READ

            # Read readiness triggers flush of remaining 5 bytes
            conn._dispatch_ready_events({"zk_socket"})
            assert conn._io.write_want_read is False
            assert conn._has_pending_write is False
        conn._close_socket()

    def test_poll_step_resumes_queued_drain_after_write_backpressure_clears(
        self,
    ) -> None:
        """_poll_step() resumes queued drain once write buffer drops."""
        client = _make_mock_client()
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        conn = ConnectionHandler(client, KazooRetry())

        chunk_size = connection_mod._SEND_BATCH_MAX
        sock = Mock()
        sock.send.side_effect = BlockingIOError()
        _attach_fake_selector(conn, sock, ready=False)
        conn._timers.last_send = 100.0
        conn._timers.last_recv = 100.0
        conn._timers.heartbeat_jitter = 0.25

        # Fill write buffer to capacity so _has_write_capacity is False
        with _patch_connection_monotonic(100.0):
            conn._write(b"x" * chunk_size, timeout=5.0)
        assert not conn._has_write_capacity

        req_ar = Mock()
        conn._requests.enqueue(GetData("/after-bp", None), req_ar)

        # While backpressured, _poll_step() must NOT drain queued request
        with (
            patch.object(
                ConnectionHandler, "_select", return_value=frozenset()
            ),
            _patch_connection_monotonic(100.1),
        ):
            conn._poll_step()
        assert len(conn._requests.queue) == 1

        # Flush write buffer via zk_write readiness
        sock.send.side_effect = lambda mv: len(mv)
        with (
            patch.object(
                ConnectionHandler,
                "_select",
                return_value=frozenset(("zk_write",)),
            ),
            _patch_connection_monotonic(100.2),
        ):
            conn._poll_step()
        assert conn._has_pending_write is False
        assert conn._has_write_capacity is True

        # Next _poll_step() immediately resumes draining the queued request
        with (
            patch.object(
                ConnectionHandler, "_select", return_value=frozenset()
            ),
            _patch_connection_monotonic(100.3),
        ):
            conn._poll_step()
        assert len(conn._requests.queue) == 0
        assert len(conn._requests.pending) == 1
        conn._close_socket()

    def test_sync_zk_interest_calls_modify_without_register_keyerror(
        self,
    ) -> None:
        """_sync_zk_interest calls sel.modify() directly once registered."""
        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        sock = Mock()
        sel = Mock()
        conn._transport.socket = sock
        conn._transport.selector = sel

        # Initial registration uses register()
        conn._sync_zk_interest()
        sel.register.assert_called_once_with(
            sock, selectors.EVENT_READ, data="zk_socket"
        )
        sel.modify.assert_not_called()

        # Subsequent interest change uses modify() directly without register()
        conn._io.read_want_write = True
        conn._sync_zk_interest()
        sel.modify.assert_called_once_with(
            sock,
            selectors.EVENT_READ | selectors.EVENT_WRITE,
            data="zk_socket",
        )
        assert sel.register.call_count == 1

        # Changing back to EVENT_READ also uses modify() directly
        conn._io.read_want_write = False
        conn._sync_zk_interest()
        assert sel.modify.call_count == 2
        assert sel.register.call_count == 1

    def test_maybe_probe_rw_skips_raise_if_closing_started_during_probe(
        self,
    ) -> None:
        """_maybe_probe_rw re-checks is_connecting_allowed after probe."""
        client = _make_mock_client()
        client._state_machine.state = Connected(
            host="127.0.0.1", port=2181, session_id=1, read_only=True
        )
        conn = ConnectionHandler(client, KazooRetry())

        def probe_while_closing(
            *, max_timeout: float | None = None
        ) -> tuple[str, str, int]:
            # Simulate client.stop() arriving while probe_next() was blocking
            client._state_machine.state = Closing(
                host="127.0.0.1", port=2181, session_id=1, read_only=True
            )
            return ("rw.example", "10.0.0.2", 2181)

        pinger = Mock()
        pinger.probe_next.side_effect = probe_while_closing
        conn._loop.ro_mode = pinger
        conn._loop.probe_rw_pending = True

        # Must not raise RWServerAvailable or set _rw_server
        conn._maybe_probe_rw()
        assert conn._loop.rw_server is None
        pinger.probe_next.assert_called_once()

        # _close_socket clears _ro_mode
        conn._close_socket()
        assert conn._loop.ro_mode is None

    def test_tls_write_caps_and_pins_chunk_across_want_write_and_appends(
        self,
    ) -> None:
        """TLS writes cap to 16 KiB and pin retry chunk length on appends."""
        from kazoo.protocol.connection import _SSL_WRITE_CHUNK

        client = _make_mock_client()
        conn = ConnectionHandler(client, KazooRetry())
        seen_chunks: list[bytes] = []
        sent_stream = bytearray()
        want_write = ssl.SSLWantWriteError()
        want_write.errno = ssl.SSL_ERROR_WANT_WRITE
        block_on_calls = {1, 3}
        call_num = 0

        def fake_ssl_write(data: memoryview) -> int:
            nonlocal call_num
            call_num += 1
            chunk = bytes(data)
            seen_chunks.append(chunk)
            if call_num in block_on_calls:
                raise want_write
            sent_stream.extend(chunk)
            return len(chunk)

        ssl_sock = Mock()
        ssl_sock.write.side_effect = fake_ssl_write
        conn._transport.socket = ssl_sock
        conn._transport.ssl_socket = ssl_sock

        # 20 KiB initial payload: first 16 KiB gets SSLWantWriteError and pins
        # chunk length to 16 KiB.
        first_msg = b"A" * _SSL_WRITE_CHUNK + b"B" * 4096
        conn._write(first_msg, timeout=5.0)
        assert conn._io.ssl_write_chunk == _SSL_WRITE_CHUNK
        assert len(seen_chunks) == 1
        assert len(seen_chunks[0]) == _SSL_WRITE_CHUNK

        # Appending another 10 KiB while blocked must NOT change the pinned
        # retry slice length.
        second_msg = b"C" * 10000
        conn._write(second_msg, timeout=5.0)
        assert conn._io.ssl_write_chunk == _SSL_WRITE_CHUNK

        # Flush: call 2 succeeds with exact pinned 16 KiB; call 3 attempts the
        # remaining 14096 bytes (< 16 KiB) and gets WANT_WRITE, pinning 14096.
        conn._flush_write_buf()
        assert len(seen_chunks[1]) == _SSL_WRITE_CHUNK
        assert seen_chunks[1] == seen_chunks[0]
        assert len(seen_chunks[2]) == 4096 + 10000
        assert conn._io.ssl_write_chunk == 4096 + 10000

        # Append one more chunk; retry must still pass exact 14096 bytes,
        # then drain the trailing 2000 bytes in a fresh chunk.
        third_msg = b"D" * 2000
        conn._write(third_msg, timeout=5.0)
        conn._flush_write_buf()
        assert len(seen_chunks[3]) == 4096 + 10000
        assert seen_chunks[3] == seen_chunks[2]
        assert len(seen_chunks[4]) == 2000
        assert conn._io.has_pending_write is False
        assert conn._io.ssl_write_chunk == 0
        assert bytes(sent_stream) == first_msg + second_msg + third_msg

    def test_poll_step_burst_yield_deadlines_flush_and_state_refresh(
        self,
    ) -> None:
        """Burst yield checks deadlines, flushes writes, and reloads state."""
        from kazoo.protocol.serialization import ReservedXID

        client = _make_mock_client()
        client._state_machine.state = Connected(
            host="127.0.0.1", port=2181, session_id=1
        )
        conn = ConnectionHandler(client, KazooRetry())
        sock = Mock()
        sent = bytearray()

        def fake_send(data: memoryview) -> int:
            sent.extend(data)
            return len(data)

        sock.send.side_effect = fake_send
        conn._transport.socket = sock

        # Feed two ping frames so frame_ready is True.
        ping_body = reply_header_struct.pack(ReservedXID.PING, 1, 0)
        ping_wire = int_struct.pack(len(ping_body)) + ping_body
        conn._frame_decoder._feed(ping_wire * 2)

        # 1. On yield, pending outbound write is opportunistically flushed.
        conn._io.write_buf = bytearray(b"pending-out")
        conn._io.write_offset = 0
        conn._io.write_batch_remaining = len(conn._io.write_buf)
        conn._io.write_timeout = 5.0
        conn._io.write_deadline = 200.0
        conn._io.replies_since_select = conn._REPLIES_PER_YIELD - 1
        with _patch_connection_monotonic([100.0] * 6):
            conn._poll_step()
        assert bytes(sent) == b"pending-out"
        assert conn._io.has_pending_write is False

        # 2. On yield, an expired write_deadline raises KazooTimeoutError
        # instead of starving until frame_ready clears.
        conn._frame_decoder._feed(ping_wire)
        conn._io.write_buf = bytearray(b"stalled")
        conn._io.write_offset = 0
        conn._io.write_deadline = 100.0
        conn._io.replies_since_select = conn._REPLIES_PER_YIELD - 1
        with (
            _patch_connection_monotonic([100.0, 100.0]),
            pytest.raises(KazooTimeoutError, match="socket time-out"),
        ):
            conn._poll_step()

        # 3. If _yield_control() transitions state to Inactive (e.g. sibling
        # greenlet called stop()), _poll_step() exits cleanly without reading.
        conn._io.write_buf.clear()
        conn._io.write_deadline = None
        conn._frame_decoder._feed(ping_wire)
        conn._io.replies_since_select = conn._REPLIES_PER_YIELD - 1

        def stop_during_yield() -> None:
            client._state_machine.state = Inactive()

        conn._yield_control = stop_during_yield
        read_called = False

        def fail_if_read(*_args: Any, **_kwargs: Any) -> None:
            nonlocal read_called
            read_called = True

        with patch.object(
            ConnectionHandler, "_read_socket", side_effect=fail_if_read
        ):
            conn._poll_step()
        assert read_called is False

    def test_rw_pinger_enforces_cumulative_deadline_and_ping_budget(
        self,
    ) -> None:
        """RWPinger enforces one cumulative budget and respects ping budget."""
        from kazoo.protocol.connection import RWPinger

        # 1. Cumulative deadline shrinks across connect -> sendall -> recv
        # and aborts without calling recv if already expired.
        timeouts_set: list[float] = []
        connect_timeouts: list[float | None] = []
        recv_calls = 0

        class _SlowSock:
            def settimeout(self, t: float) -> None:
                timeouts_set.append(t)

            def sendall(self, _data: bytes) -> None:
                pass

            def recv(self, _n: int) -> bytes:
                nonlocal recv_calls
                recv_calls += 1
                return b"r"

            def close(self) -> None:
                pass

        sock = _SlowSock()

        def fake_connect(
            _h: str, _ip: str, _p: int, t: float | None
        ) -> _SlowSock:
            connect_timeouts.append(t)
            return sock

        pinger = RWPinger(
            [("rw.example", "10.0.0.2", 2181)],
            fake_connect,  # type: ignore[arg-type]
            timeout=1.0,
        )
        # Entry at 100.0 (deadline 100.5 with max_timeout=0.5); connect takes
        # 0.2s (now=100.2 -> sendall gets 0.3s); sendall takes 0.1s (now=100.3
        # -> first recv gets 0.2s, returns b"r"); next check at 100.55 aborts.
        with _patch_connection_monotonic([100.0, 100.2, 100.3, 100.55, 100.6]):
            assert pinger.probe_next(max_timeout=0.5) is None
        assert connect_timeouts == [pytest.approx(0.5)]
        assert timeouts_set == [pytest.approx(0.3), pytest.approx(0.2)]
        assert recv_calls == 1

        # 2. Zero/non-positive max_timeout skips probing without advancing idx.
        pinger2 = RWPinger(
            [("rw.example", "10.0.0.2", 2181)],
            fake_connect,  # type: ignore[arg-type]
            timeout=1.0,
        )
        connect_timeouts.clear()
        assert pinger2.probe_next(max_timeout=0.0) is None
        assert connect_timeouts == []
        assert pinger2._idx == 0

        # 3. _maybe_probe_rw() caps max_timeout to half the remaining ping
        # deadline so an RO probe cannot starve the active heartbeat ping.
        client = _make_mock_client()
        client._state_machine.state = Connected(
            host="127.0.0.1", port=2181, session_id=1, read_only=True
        )
        conn = ConnectionHandler(client, KazooRetry())
        conn._timers.read_timeout = 2.0
        conn._timers.heartbeat_jitter = 0.2
        conn._timers.ping_outstanding = True
        conn._timers.ping_sent_at = 100.0
        conn._timers.last_recv = 100.0
        # ping_deadline = 100.0 + 1.0 - 0.2 = 100.8; at now=100.2 remaining is
        # 0.6s -> max_timeout passed to probe_next should be 0.3s.
        seen_max: list[float | None] = []
        mock_pinger = Mock()
        mock_pinger.probe_next.side_effect = lambda *, max_timeout=None: (
            seen_max.append(max_timeout) or None
        )
        conn._loop.ro_mode = mock_pinger
        conn._loop.probe_rw_pending = True
        with _patch_connection_monotonic([100.2]):
            conn._maybe_probe_rw()
        assert seen_max == [pytest.approx(0.3)]

        # When a poll ran late so last_recv + read_timeout is closer than
        # ping_deadline, cap max_timeout against the tighter read_timeout.
        # last_recv=100.0 -> recv_deadline=102.0 (rem 0.4 at now=101.6);
        # ping_sent_at=101.6 -> ping_deadline=102.4 (rem 0.8) -> cap is 0.2s.
        seen_max.clear()
        conn._timers.ping_sent_at = 101.6
        conn._loop.probe_rw_pending = True
        with _patch_connection_monotonic([101.6]):
            conn._maybe_probe_rw()
        assert seen_max == [pytest.approx(0.2)]
