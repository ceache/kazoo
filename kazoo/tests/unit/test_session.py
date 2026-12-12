from __future__ import annotations

import logging
import threading
from typing import Any

import pytest

from kazoo.exceptions import (
    AuthFailedError,
    ConnectionDropped,
    ConnectionLoss,
    KazooTimeoutError,
    SessionClosedRequireSaslError,
    SessionExpiredError,
    SystemZookeeperError,
)
from kazoo.protocol.paths import unchroot
from kazoo.protocol.serialization import (
    AuthResponse,
    Close,
    Create,
    Create2,
    CreateContainer,
    CreateTTL,
    GetData,
    PingResponse,
    ReplyHeader,
    ResponsePacket,
    SASLResponse,
    Sync,
    Transaction,
    WatchPacket,
)
from kazoo.protocol.session import (
    PacketRouter,
    RequestManager,
    RWServerAvailable,
    WatcherManager,
    _exception_to_event,
)
from kazoo.protocol.statemachine import (
    Authenticating,
    AuthPacketCompleted,
    AuthStage,
    ClientEvent,
    ClientState,
    Closing,
    Connected,
    ConnectionLostEvent,
    Handshaking,
    RWServerFoundEvent,
    SASLChallengeReceived,
    SessionClosedEvent,
    SessionExpiredEvent,
)
from kazoo.protocol.states import (
    Callback,
    EventType,
    KeeperState,
    WatchedEvent,
)


class _FakeCompletion:
    """Minimal ICompletion test double (no IHandler needed)."""

    def __init__(self) -> None:
        self.value: Any = None
        self.exc: Exception | None = None
        self.done: bool = False

    def set(self, value: Any, /) -> None:
        self.value = value
        self.done = True

    def set_exception(self, exception: Exception, /) -> None:
        self.exc = exception
        self.done = True


class TestPacketRouter:
    @staticmethod
    def _make_router(
        state_box: list[ClientState],
        *,
        chroot: str = "",
    ) -> tuple[
        PacketRouter,
        RequestManager,
        WatcherManager,
        list[ClientEvent],
        list[Callback],
        list[int],
    ]:
        requests = RequestManager(lock=threading.Lock())
        watchers = WatcherManager()
        events: list[ClientEvent] = []
        dispatched: list[Callback] = []
        zxids: list[int] = []
        router = PacketRouter(
            requests=requests,
            watchers=watchers,
            get_state=lambda: state_box[0],
            set_last_zxid=zxids.append,
            unchroot=lambda p: unchroot(chroot, p),
            emit_event=events.append,
            dispatch_watch=dispatched.append,
            logger=logging.getLogger("kazoo.test.session"),
        )
        return router, requests, watchers, events, dispatched, zxids

    def test_pre_session_guards_reject_session_packets(self) -> None:
        state_box: list[ClientState] = [
            Handshaking(host="127.0.0.1", port=2181)
        ]
        router, _, _, _, _, _ = self._make_router(state_box)

        for pkt in (
            PingResponse(zxid=1, err=0),
            WatchPacket(zxid=1, type=3, state=3, path="/a"),
            AuthResponse(zxid=1, err=0),
            SASLResponse(xid=1, zxid=1, err=0, challenge=b"tok"),
            ResponsePacket(
                header=ReplyHeader(1, 1, 0),
                request=GetData("/a", None),
                async_object=None,
            ),
        ):
            with pytest.raises(ConnectionDropped, match="Unexpected"):
                router.process_packet(pkt)

    def test_sasl_and_auth_routing_and_error_classification(self) -> None:
        state_box: list[ClientState] = [
            Authenticating(stage=AuthStage.SASL, host="127.0.0.1")
        ]
        router, requests, _, events, _, zxids = self._make_router(state_box)

        router.process_packet(
            SASLResponse(xid=1, zxid=10, err=0, challenge=b"c1")
        )
        assert zxids == [10]
        assert events == [SASLChallengeReceived(challenge=b"c1")]

        with pytest.raises(ConnectionDropped, match="Transient SASL error"):
            router.process_packet(
                SASLResponse(xid=2, zxid=11, err=ConnectionLoss.code)
            )
        with pytest.raises(AuthFailedError, match="SASL error -999"):
            router.process_packet(SASLResponse(xid=3, zxid=12, err=-999))

        # Switch to INITIAL_AUTH stage for AuthResponse tests.
        state_box[0] = Authenticating(
            stage=AuthStage.INITIAL_AUTH, host="127.0.0.1"
        )
        ok_comp = _FakeCompletion()
        requests.auth_pending.append(ok_comp)
        router.process_packet(AuthResponse(zxid=20, err=0))
        assert ok_comp.value is True
        assert events[-1] == AuthPacketCompleted()

        transient_comp = _FakeCompletion()
        requests.auth_pending.append(transient_comp)
        with pytest.raises(ConnectionDropped, match="Transient auth error"):
            router.process_packet(
                AuthResponse(zxid=21, err=ConnectionLoss.code)
            )
        assert isinstance(transient_comp.exc, ConnectionLoss)

        perm_comp = _FakeCompletion()
        requests.auth_pending.append(perm_comp)
        with pytest.raises(AuthFailedError):
            router.process_packet(
                AuthResponse(zxid=22, err=AuthFailedError.code)
            )
        assert isinstance(perm_comp.exc, AuthFailedError)

        unknown_comp = _FakeCompletion()
        requests.auth_pending.append(unknown_comp)
        with pytest.raises(AuthFailedError, match="auth error -999"):
            router.process_packet(AuthResponse(zxid=23, err=-999))
        assert isinstance(unknown_comp.exc, AuthFailedError)

        sasl_req_comp = _FakeCompletion()
        requests.auth_pending.append(sasl_req_comp)
        with pytest.raises(SessionClosedRequireSaslError):
            router.process_packet(
                AuthResponse(zxid=24, err=SessionClosedRequireSaslError.code)
            )
        assert isinstance(sasl_req_comp.exc, SessionClosedRequireSaslError)

    def test_watch_dispatch_unchroot_and_empty_short_circuit(self) -> None:
        state_box: list[ClientState] = [Connected(host="127.0.0.1")]
        router, _, watchers, _, dispatched, _ = self._make_router(
            state_box, chroot="/app"
        )

        # No watchers registered -> short-circuit without dispatching.
        router.process_packet(
            WatchPacket(zxid=5, type=3, state=3, path="/app/node")
        )
        assert dispatched == []

        seen_cb = lambda ev: None  # noqa: E731
        watchers.data_watchers["/app/node"].add(seen_cb)
        router.process_packet(
            WatchPacket(zxid=6, type=3, state=3, path="/app/node")
        )
        assert len(dispatched) == 1
        ev = dispatched[0].args[0]
        assert ev.type == EventType.CHANGED
        assert ev.state == KeeperState.CONNECTED
        assert ev.path == "/node"
        assert ev.zxid == 6

    def test_response_unknown_error_transaction_unchroot_and_close(
        self,
    ) -> None:
        state_box: list[ClientState] = [Connected(host="127.0.0.1")]
        router, _, _, events, _, zxids = self._make_router(
            state_box, chroot="/app"
        )

        err_comp = _FakeCompletion()
        router.process_packet(
            ResponsePacket(
                header=ReplyHeader(xid=1, zxid=30, err=-9999),
                request=GetData("/app/k", None),
                async_object=err_comp,
            )
        )
        assert isinstance(err_comp.exc, SystemZookeeperError)
        assert zxids == [30]

        tx_comp = _FakeCompletion()
        router.process_packet(
            ResponsePacket(
                header=ReplyHeader(xid=2, zxid=31, err=0),
                request=Transaction([]),
                async_object=tx_comp,
                response=["/app/a", True],
            )
        )
        assert tx_comp.value == ["/a", True]

        router.process_packet(
            ResponsePacket(
                header=ReplyHeader(xid=3, zxid=32, err=0),
                request=Close(),
                async_object=None,
            )
        )
        assert events == [SessionClosedEvent()]

    def test_response_unchroots_sync_and_create_variants_inline(self) -> None:
        from kazoo.protocol.states import ZnodeStat

        state_box: list[ClientState] = [Connected(host="127.0.0.1")]
        router, _, _, _, _, _ = self._make_router(state_box, chroot="/app")
        stat = ZnodeStat(1, 2, 3, 4, 0, 0, 0, 0, 4, 0, 1)

        # Sync and Create return unchrooted path strings.
        for xid, req, raw_path, expected in (
            (1, Sync("/app/node"), "/app/node", "/node"),
            (2, Sync("/app"), "/app", "/"),
            (
                3,
                Create("/app/n", b"", [], 0),
                "/app/n0000000000",
                "/n0000000000",
            ),
            (4, Create("/app/n", b"", [], 0), "/app2/other", "/app2/other"),
        ):
            comp = _FakeCompletion()
            router.process_packet(
                ResponsePacket(
                    header=ReplyHeader(xid=xid, zxid=xid, err=0),
                    request=req,
                    async_object=comp,
                    response=raw_path,
                )
            )
            assert comp.value == expected

        # Create2, CreateContainer, and CreateTTL return (unchrooted, stat).
        for xid, req in (
            (5, Create2("/app/c2", b"", [], 0)),
            (6, CreateContainer("/app/cc", b"", [], 4)),
            (7, CreateTTL("/app/ct", b"", [], 5, 5000)),
        ):
            comp = _FakeCompletion()
            router.process_packet(
                ResponsePacket(
                    header=ReplyHeader(xid=xid, zxid=xid, err=0),
                    request=req,
                    async_object=comp,
                    response=(req.path, stat),
                )
            )
            expected_path = req.path[len("/app") :]
            assert comp.value == (expected_path, stat)

    def test_watch_during_closing_preserves_one_shot_watchers_for_closed(
        self,
    ) -> None:
        from kazoo.client import KazooClient

        client = KazooClient(hosts="127.0.0.1:2181")
        received: list[WatchedEvent] = []
        client._watcher_manager.data_watchers["/node"].add(received.append)
        client._state_machine.state = Closing(
            host="127.0.0.1", port=2181, session_id=1
        )

        # A watch arriving while Closing must not pop or fire the one-shot
        # watcher; it stays registered so session close delivers CLOSED.
        client._connection._packet_router.process_packet(
            WatchPacket(zxid=10, type=3, state=3, path="/node")
        )
        assert received == []
        assert (
            received.append in client._watcher_manager.data_watchers["/node"]
        )

        # Closing completes -> _reset_watchers dispatches CLOSED to watcher.
        dispatched: list[Callback] = []
        client.handler.dispatch_callback = dispatched.append  # type: ignore[method-assign]
        client.send_event(SessionClosedEvent())
        for cb in dispatched:
            cb.func(*cb.args)
        assert received == [
            WatchedEvent(EventType.NONE, KeeperState.CLOSED, None)
        ]


class TestExceptionToEvent:
    def test_maps_handled_exceptions_and_returns_none_for_unknown(
        self,
    ) -> None:
        logger = logging.getLogger("kazoo.test.session")

        ev_to = _exception_to_event(KazooTimeoutError("t"), 1, None, logger)
        assert ev_to == (ConnectionLostEvent(reason="t"), False, False)

        ev_exp = _exception_to_event(SessionExpiredError(), 42, None, logger)
        assert ev_exp == (SessionExpiredEvent(session_id=42), True, False)

        ev_rw = _exception_to_event(
            RWServerAvailable(), 42, ("10.0.0.1", 2181), logger
        )
        assert ev_rw == (
            RWServerFoundEvent(server=("10.0.0.1", 2181)),
            True,
            False,
        )

        assert _exception_to_event(ValueError("bug"), 1, None, logger) is None


class TestRequestAndWatcherManagers:
    def test_fail_in_flight_drains_pending_and_auth_preserves_queue(
        self,
    ) -> None:
        rm = RequestManager(lock=threading.Lock())
        c_pending = _FakeCompletion()
        c_auth = _FakeCompletion()
        c_queued = _FakeCompletion()

        rm.pending.append((GetData("/a", None), c_pending, 1))
        rm.pending.append(("sasl_tok", None, 2))
        rm.auth_pending.append(c_auth)
        rm.auth_pending.append(None)
        rm.enqueue(GetData("/b", None), c_queued)

        err = ConnectionLoss()
        rm.fail_in_flight(err)

        assert len(rm.pending) == 0
        assert len(rm.auth_pending) == 0
        assert c_pending.exc is err
        assert c_auth.exc is err
        assert len(rm.queue) == 1
        assert c_queued.done is False

    def test_remove_queued_returns_bool(self) -> None:
        rm = RequestManager(lock=threading.Lock())
        req = GetData("/x", None)
        comp = _FakeCompletion()
        rm.enqueue(req, comp)

        assert rm.remove_queued(req, comp) is True
        assert rm.remove_queued(req, comp) is False

    def test_remove_queued_matches_by_identity(self) -> None:
        rm = RequestManager(lock=threading.Lock())
        req1 = GetData("/x", None)
        req2 = GetData("/x", None)
        comp1 = _FakeCompletion()
        comp2 = _FakeCompletion()
        rm.enqueue(req1, comp1)
        rm.enqueue(req2, comp2)

        assert rm.remove_queued(req1, comp2) is True
        assert list(rm.queue) == [(req1, comp1)]

        # None async_object matches by request identity.
        marker1 = object()
        marker2 = object()
        rm.enqueue(marker1, None)
        rm.enqueue(marker2, None)
        assert rm.remove_queued(marker2, None) is True
        assert list(rm.queue) == [(req1, comp1), (marker1, None)]

    def test_watcher_manager_reset_swaps_tables_before_collecting(
        self,
    ) -> None:
        wm = WatcherManager()
        w_data = lambda ev: None  # noqa: E731
        w_child = lambda ev: None  # noqa: E731
        old_data = wm.data_watchers
        old_child = wm.child_watchers
        old_data["/a"].add(w_data)
        old_child["/b"].add(w_child)

        collected = wm.reset()
        assert set(collected) == {w_data, w_child}
        assert wm.data_watchers is not old_data
        assert wm.child_watchers is not old_child
        assert len(wm.data_watchers) == 0
        assert len(wm.child_watchers) == 0

    def test_find_persistent_recursive_deep_path_order_and_root(self) -> None:
        wm = WatcherManager()
        w_root = lambda ev: None  # noqa: E731
        w_a = lambda ev: None  # noqa: E731
        w_abc = lambda ev: None  # noqa: E731
        w_other = lambda ev: None  # noqa: E731

        wm.persistent_recursive_watchers["/"].add(w_root)
        wm.persistent_recursive_watchers["/a"].add(w_a)
        wm.persistent_recursive_watchers["/a/b/c"].add(w_abc)
        wm.persistent_recursive_watchers["/a/other"].add(w_other)

        assert wm.find_persistent_recursive("/") == [w_root]
        assert wm.find_persistent_recursive("/a/b/c/d/e") == [
            w_root,
            w_a,
            w_abc,
        ]
        assert wm.find_persistent_recursive("/z") == [w_root]

    def test_session_all_excludes_internal_symbols(self) -> None:
        from kazoo.protocol import session

        assert not any(name.startswith("_") for name in session.__all__)

    def test_request_manager_reset_clears_deques_in_place(self) -> None:
        """reset() clears deques in place without rebinding them."""
        rm = RequestManager(lock=threading.Lock())
        q_ref = rm.queue
        p_ref = rm.pending
        a_ref = rm.auth_pending
        comp = _FakeCompletion()
        rm.enqueue(GetData("/k", None), comp)
        rm.reset()
        assert rm.queue is q_ref and len(rm.queue) == 0
        assert rm.pending is p_ref and len(rm.pending) == 0
        assert rm.auth_pending is a_ref and len(rm.auth_pending) == 0

    def test_request_manager_reset_with_state_preserves_late_enqueue(
        self,
    ) -> None:
        """reset(state) does not clear items enqueued after fail_all drains."""
        rm = RequestManager(lock=threading.Lock())
        late_req = GetData("/late", None)
        late_comp = _FakeCompletion()

        class _EnqueuingCompletion(_FakeCompletion):
            def set_exception(self, exception: Exception, /) -> None:
                super().set_exception(exception)
                rm.enqueue(late_req, late_comp)

        first_comp = _EnqueuingCompletion()
        rm.enqueue(GetData("/first", None), first_comp)
        rm.reset(KeeperState.CLOSED)

        assert isinstance(first_comp.exc, ConnectionLoss)
        assert list(rm.queue) == [(late_req, late_comp)]
        assert late_comp.done is False

    def test_request_manager_concurrent_queue_stress(self) -> None:
        """Concurrent enqueue/remove vs pop/fail_all settles each once."""

        class _CountingCompletion:
            def __init__(self) -> None:
                self._lock = threading.Lock()
                self.count = 0

            def set(self, value: Any, /) -> None:
                with self._lock:
                    self.count += 1

            def set_exception(self, exception: Exception, /) -> None:
                with self._lock:
                    self.count += 1

        rm = RequestManager(lock=threading.Lock())
        total = 2500
        completions = [_CountingCompletion() for _ in range(total)]
        errors: list[BaseException] = []
        producer_done = threading.Event()

        def producer() -> None:
            try:
                for i, comp in enumerate(completions):
                    req = GetData(f"/k/{i}", None)
                    rm.enqueue(req, comp)
                    if i % 2 == 0 and rm.remove_queued(req, comp):
                        comp.set("removed")
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                producer_done.set()

        def consumer() -> None:
            try:
                step = 0
                while not producer_done.is_set() or rm.queue:
                    step += 1
                    if step % 17 == 0:
                        rm.fail_all(KeeperState.CLOSED)
                    else:
                        item = rm.pop_queued()
                        if item is not None:
                            _, comp = item
                            if comp is not None:
                                comp.set("popped")
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=producer)
        t2 = threading.Thread(target=consumer)
        t1.start()
        t2.start()
        t1.join(timeout=15.0)
        t2.join(timeout=15.0)
        assert not t1.is_alive() and not t2.is_alive()
        assert errors == []

        rm.fail_all(KeeperState.CLOSED)
        assert all(c.count == 1 for c in completions)

    def test_packet_router_rejects_unexpected_connect_outside_handshaking(
        self,
    ) -> None:
        """Stray Connect outside Handshaking raises ConnectionDropped."""
        import logging

        from kazoo.exceptions import ConnectionDropped
        from kazoo.protocol.serialization import Connect
        from kazoo.protocol.session import PacketRouter
        from kazoo.protocol.statemachine import (
            Authenticating,
            Connected,
            Handshaking,
        )

        emitted: list[object] = []
        state_box: list[Any] = [Connected(host="h", port=2181, session_id=1)]
        router = PacketRouter(
            requests=RequestManager(lock=threading.Lock()),
            watchers=WatcherManager(),
            get_state=lambda: state_box[0],
            set_last_zxid=lambda _z: None,
            unchroot=lambda p: p,
            emit_event=emitted.append,
            dispatch_watch=lambda _cb: None,
            logger=logging.getLogger("test"),
        )
        pkt = Connect(0, 0, 10000, 1, b"\x00" * 16, False)

        for bad_state in (
            Connected(host="h", port=2181, session_id=1),
            Authenticating(host="h", port=2181, session_id=1),
        ):
            state_box[0] = bad_state
            with pytest.raises(ConnectionDropped, match="Unexpected Connect"):
                router.process_packet(pkt)
        assert emitted == []

        state_box[0] = Handshaking(host="h", port=2181)
        router.process_packet(pkt)
        assert len(emitted) == 1

    def test_require_sasl_error_on_response_and_ping_raises(self) -> None:
        """Error -124 raises on regular responses and PingResponse."""
        state_box: list[ClientState] = [
            Connected(host="127.0.0.1", port=2181, session_id=1)
        ]
        router, _, _, events, _, _ = TestPacketRouter._make_router(state_box)
        pings = 0

        def on_ping() -> None:
            nonlocal pings
            pings += 1

        router._on_ping = on_ping

        # Regular ResponsePacket with -124: fails async_object AND raises.
        comp = _FakeCompletion()
        pkt = ResponsePacket(
            header=ReplyHeader(xid=1, zxid=5, err=-124),
            request=GetData("/x", None),
            async_object=comp,
        )
        with pytest.raises(SessionClosedRequireSaslError) as exc_info:
            router.process_packet(pkt)
        assert comp.exc is exc_info.value
        assert events == []

        # PingResponse with -124: raises without invoking on_ping.
        with pytest.raises(SessionClosedRequireSaslError):
            router.process_packet(PingResponse(zxid=6, err=-124))
        assert events == []
        assert pings == 0

        # -112 and -115 remain untouched on regular responses and pings.
        for code, expected_cls in (
            (SessionExpiredError.code, SessionExpiredError),
            (AuthFailedError.code, AuthFailedError),
        ):
            other_comp = _FakeCompletion()
            other_pkt = ResponsePacket(
                header=ReplyHeader(xid=2, zxid=7, err=code),
                request=GetData("/y", None),
                async_object=other_comp,
            )
            router.process_packet(other_pkt)
            assert isinstance(other_comp.exc, expected_cls)

            prev_pings = pings
            router.process_packet(PingResponse(zxid=8, err=code))
            assert pings == prev_pings + 1


class TestRequestManagerThreadSafety:
    def test_uses_injected_lock_and_client_passes_handler_lock(self) -> None:
        from kazoo.client import KazooClient
        from kazoo.handlers.threading import SequentialThreadingHandler

        acquired = 0

        class _CountingLock:
            def __enter__(self) -> None:
                nonlocal acquired
                acquired += 1

            def __exit__(self, *args: object) -> None:
                pass

            def acquire(
                self, blocking: bool = True, timeout: float = -1
            ) -> bool:
                return True

            def release(self) -> None:
                pass

        rm = RequestManager(lock=_CountingLock())
        rm.record_pending(GetData("/a", None), None, 1)
        assert rm.has_in_flight is True
        assert rm.has_send_capacity(2) is True
        assert rm.pop_pending()[2] == 1
        assert rm.pop_auth_pending() is None
        assert acquired >= 5

        handler = SequentialThreadingHandler()
        orig_lock_object = handler.lock_object
        created: list[object] = []

        def tracked_lock() -> Any:
            lock = orig_lock_object()
            created.append(lock)
            return lock

        handler.lock_object = tracked_lock  # type: ignore[method-assign]
        client = KazooClient(hosts="127.0.0.1:2181", handler=handler)
        assert client._request_manager._queue_lock in created

    def test_pop_auth_pending_concurrent_with_fail_in_flight(self) -> None:
        import threading

        from kazoo.protocol.serialization import ReservedXID

        rm = RequestManager(lock=threading.Lock())
        errors: list[BaseException] = []
        stop = threading.Event()

        def producer_and_failer() -> None:
            try:
                for _ in range(300):
                    rm.record_pending(
                        None, _FakeCompletion(), ReservedXID.AUTH
                    )
                    rm.fail_in_flight(ConnectionLoss())
            except BaseException as exc:
                errors.append(exc)
            finally:
                stop.set()

        t = threading.Thread(target=producer_and_failer)
        t.start()
        try:
            while not stop.is_set():
                rm.pop_auth_pending()
        finally:
            t.join(timeout=5.0)
        assert not errors

    def test_reset_with_state_does_not_drop_racing_record_pending(
        self,
    ) -> None:
        rm = RequestManager(lock=threading.Lock())
        raced_comp = _FakeCompletion()

        class _RacingCompletion(_FakeCompletion):
            def set_exception(self, exc: BaseException) -> None:
                super().set_exception(exc)
                # Must run outside _queue_lock so record_pending() succeeds,
                # and reset(state) must not silently clear it afterward.
                rm.record_pending(GetData("/raced", None), raced_comp, 2)

        first_comp = _RacingCompletion()
        rm.record_pending(GetData("/first", None), first_comp, 1)
        rm.reset(KeeperState.CLOSED)

        assert isinstance(first_comp.exc, ConnectionLoss)
        assert raced_comp.exc is None
        assert len(rm.pending) == 1
        assert rm.pop_pending()[1] is raced_comp
