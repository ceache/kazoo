from __future__ import annotations

import socket
import time
from typing import Any

import pytest

from kazoo.client import KazooClient
from kazoo.exceptions import ConfigurationError, KazooTimeoutError
from kazoo.protocol.statemachine import Inactive
from kazoo.retry import KazooRetry


def test_invalid_handler() -> None:
    from kazoo.handlers.threading import (
        SequentialThreadingHandler,
    )

    with pytest.raises(ConfigurationError):
        KazooClient(
            handler=SequentialThreadingHandler,  # type: ignore[call-overload]
        )


def test_chroot() -> None:
    assert KazooClient(hosts="127.0.0.1:2181/").chroot == ""
    assert KazooClient(hosts=["127.0.0.1:2181", "/"]).chroot == ""
    assert KazooClient(hosts=["127.0.0.1:2181", "//"]).chroot == ""
    assert KazooClient(hosts="127.0.0.1:2181/a").chroot == "/a"
    assert KazooClient(hosts="127.0.0.1/a").chroot == "/a"
    assert KazooClient(hosts="127.0.0.1/a/b").chroot == "/a/b"
    assert (
        KazooClient(hosts="127.0.0.1:2181,127.0.0.1:2182/a/b").chroot == "/a/b"
    )


def test_set_hosts_root_chroot_normalization() -> None:
    client = KazooClient(hosts=["127.0.0.1:2181", "/"])
    assert client.chroot == ""
    assert client.unchroot("/a/b") == "/a/b"

    client.set_hosts("127.0.0.1:2181/")
    assert client.chroot == ""
    assert client.hosts == [("127.0.0.1", 2181)]

    client.set_hosts(["127.0.0.2:2181", "/"])
    assert client.chroot == ""
    assert client.hosts == [("127.0.0.2", 2181)]

    chrooted = KazooClient(hosts="127.0.0.1:2181/app")
    assert chrooted.unchroot("/app2/node") == "/app2/node"
    with pytest.raises(ConfigurationError):
        chrooted.set_hosts("127.0.0.1:2181/")
    with pytest.raises(ConfigurationError):
        chrooted.set_hosts(["127.0.0.1:2181", "/"])


def test_set_hosts_atomic_on_error() -> None:
    """Failed set_hosts() leaves hosts, chroot, and randomize_hosts intact."""
    client = KazooClient(hosts="127.0.0.1:2181/app", randomize_hosts=True)
    orig_hosts = list(client.hosts)

    with pytest.raises(ConfigurationError):
        client.set_hosts("127.0.0.2:2182/other", randomize_hosts=False)
    assert client.hosts == orig_hosts
    assert client.chroot == "/app"
    assert client.randomize_hosts is True

    with pytest.raises(ValueError):
        client.set_hosts([], randomize_hosts=False)
    assert client.hosts == orig_hosts
    assert client.chroot == "/app"
    assert client.randomize_hosts is True

    with pytest.raises(ValueError):
        client.set_hosts("127.0.0.2:0/app", randomize_hosts=False)
    assert client.hosts == orig_hosts
    assert client.chroot == "/app"
    assert client.randomize_hosts is True

    client.set_hosts(["127.0.0.2:2182", " /app"], randomize_hosts=False)
    assert client.hosts == [("127.0.0.2", 2182)]
    assert client.chroot == "/app"
    assert client.randomize_hosts is False


def test_connection_timeout() -> None:
    client = KazooClient(hosts="127.0.0.1:9")
    assert not hasattr(client.handler, "timeout_exception")

    with pytest.raises(KazooTimeoutError):
        client.start(0.1)


def test_ordered_host_selection() -> None:
    client = KazooClient(
        hosts="127.0.0.1:9,127.0.0.2:9/a", randomize_hosts=False
    )
    hosts = [h for h in client.hosts]
    assert hosts == [("127.0.0.1", 9), ("127.0.0.2", 9)]


def test_invalid_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail_getaddrinfo(*args: object, **kwargs: object) -> list[object]:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _fail_getaddrinfo)
    client = KazooClient(hosts="nosuchhost/a")
    try:
        with pytest.raises(KazooTimeoutError):
            client.start(0.1)
    finally:
        client.stop()
        client.close()


def test_another_invalid_hostname() -> None:
    with pytest.raises(ValueError):
        KazooClient(hosts="/nosuchhost/a")


def test_retry_options_dict() -> None:
    cmd_opts = {"max_tries": 99}
    conn_opts = {"delay": 99}
    client = KazooClient(command_retry=cmd_opts, connection_retry=conn_opts)
    assert isinstance(client._conn_retry, KazooRetry)
    assert isinstance(client._retry, KazooRetry)
    assert client._retry.max_tries == 99
    assert client._conn_retry.delay == 99
    # Caller dicts must not be mutated (e.g. by injecting sleep_func).
    assert "sleep_func" not in cmd_opts
    assert "sleep_func" not in conn_opts


def test_retry_options_dict_with_custom_sleep_func_handler() -> None:
    from types import MappingProxyType

    from kazoo.handlers.threading import SequentialThreadingHandler

    def custom_sleep(_seconds: float) -> None:
        pass

    handler = SequentialThreadingHandler()
    handler.sleep_func = custom_sleep  # type: ignore[assignment]

    cmd_opts = {"max_tries": 7}
    conn_opts = MappingProxyType({"delay": 0.5})
    client = KazooClient(
        handler=handler,
        command_retry=cmd_opts,
        connection_retry=conn_opts,  # type: ignore[arg-type]
    )
    assert client._retry.max_tries == 7
    assert client._retry.sleep_func is custom_sleep
    assert client._conn_retry.delay == 0.5
    assert client._conn_retry.sleep_func is custom_sleep
    assert "sleep_func" not in cmd_opts

    # Explicit mismatched sleep_func inside dict is still rejected.
    with pytest.raises(ConfigurationError, match="sleep func"):
        KazooClient(
            handler=handler,
            command_retry={"max_tries": 3, "sleep_func": lambda _s: None},
        )
    with pytest.raises(ConfigurationError, match="sleep func"):
        KazooClient(
            handler=handler,
            connection_retry={"max_tries": 3, "sleep_func": lambda _s: None},
        )


def test_retry_options_dict_gevent_and_eventlet() -> None:
    gevent_mod = pytest.importorskip("kazoo.handlers.gevent")
    g_handler = gevent_mod.SequentialGeventHandler()
    g_client = KazooClient(
        handler=g_handler,
        connection_retry={"max_tries": 3},
        command_retry={"max_tries": 4},
    )
    assert g_client._conn_retry.sleep_func == g_handler.sleep_func
    assert g_client._retry.sleep_func == g_handler.sleep_func

    eventlet_mod = pytest.importorskip("kazoo.handlers.eventlet")
    e_handler = eventlet_mod.SequentialEventletHandler()
    e_client = KazooClient(
        handler=e_handler,
        connection_retry={"max_tries": 3},
        command_retry={"max_tries": 4},
    )
    assert e_client._conn_retry.sleep_func == e_handler.sleep_func
    assert e_client._retry.sleep_func == e_handler.sleep_func


def test_retry_subclass_preserved() -> None:
    from kazoo.handlers.threading import SequentialThreadingHandler

    class CustomRetry(KazooRetry):
        def copy(self) -> CustomRetry:
            return CustomRetry(
                max_tries=self.max_tries,
                delay=self.delay,
                backoff=self.backoff,
                max_jitter=self.max_jitter,
                max_delay=self.max_delay,
                sleep_func=self.sleep_func,
                deadline=self.deadline,
                interrupt=self.interrupt,
            )

    handler = SequentialThreadingHandler()
    conn_retry = CustomRetry(max_tries=2, sleep_func=handler.sleep_func)
    cmd_retry = CustomRetry(max_tries=5, sleep_func=handler.sleep_func)
    client = KazooClient(
        handler=handler,
        connection_retry=conn_retry,
        command_retry=cmd_retry,
    )
    assert client._conn_retry is conn_retry
    assert client._retry is cmd_retry

    # Subclass with mismatched sleep_func is rejected.
    bad_retry = CustomRetry(max_tries=2, sleep_func=lambda _s: None)
    with pytest.raises(ConfigurationError, match="sleep func"):
        KazooClient(handler=handler, connection_retry=bad_retry)
    with pytest.raises(ConfigurationError, match="sleep func"):
        KazooClient(handler=handler, command_retry=bad_retry)


@pytest.mark.parametrize("bad_value", ["junk", 5, [1, 2], object()])
def test_retry_invalid_types_raise_configuration_error(
    bad_value: object,
) -> None:
    with pytest.raises(ConfigurationError, match="command_retry"):
        KazooClient(command_retry=bad_value)  # type: ignore[arg-type]
    with pytest.raises(ConfigurationError, match="connection_retry"):
        KazooClient(connection_retry=bad_value)  # type: ignore[arg-type]


def test_retry_conflicting_legacy_kwargs() -> None:
    # Conflicting legacy kwargs when both retry policies are specified must
    # raise ConfigurationError rather than a misleading TypeError.
    with pytest.raises(ConfigurationError, match="max_retries"):
        KazooClient(
            connection_retry={"max_tries": 2},
            command_retry={"max_tries": 3},
            max_retries=5,
        )

    # Legacy kwargs still apply to whichever policy is left unspecified.
    with pytest.deprecated_call():
        client = KazooClient(
            connection_retry={"max_tries": 2},
            max_retries=5,
        )
    assert client._conn_retry.max_tries == 2
    assert client._retry.max_tries == 5

    # Truly unknown kwargs still raise TypeError.
    with pytest.raises(TypeError, match="unexpected keyword arguments"):
        KazooClient(not_a_real_param=123)  # type: ignore[call-overload]


def test_retry_is_normal_method() -> None:
    from kazoo.exceptions import ConnectionLoss

    assert callable(KazooClient.retry)
    client = KazooClient(command_retry={"max_tries": 3, "delay": 0})
    assert "retry" not in client.__dict__

    attempts = 0

    def flaky(val: str) -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            raise ConnectionLoss()
        return val

    assert client.retry(flaky, "ok") == "ok"
    assert attempts == 2


def test_persistent_watchers_collections_initialized() -> None:
    client = KazooClient(hosts="127.0.0.1:2181")
    assert client._watcher_manager.persistent_watchers == {}
    assert client._watcher_manager.persistent_recursive_watchers == {}


def test_reset_watchers_clears_persistent_watchers() -> None:
    client = KazooClient(hosts="127.0.0.1:2181")
    dummy_cb = lambda event: None  # noqa: E731
    client._watcher_manager.persistent_watchers["/a"].add(dummy_cb)
    client._watcher_manager.persistent_recursive_watchers["/b"].add(dummy_cb)

    client._reset_watchers()

    assert len(client._watcher_manager.persistent_watchers) == 0
    assert len(client._watcher_manager.persistent_recursive_watchers) == 0


def test_client_lifecycle_properties() -> None:
    from kazoo.protocol.statemachine import (
        AuthFailed,
        Connected,
        Connecting,
        Inactive,
    )

    client = KazooClient(hosts="127.0.0.1:2181")

    # Initial state is Inactive
    assert client.connected is False
    assert client.is_stopped is True
    assert client.is_terminal is False

    # Connected state
    client._state_machine.state = Connected()
    assert client.connected is True
    assert client.is_stopped is False
    assert client.is_terminal is False

    # Connecting state
    client._state_machine.state = Connecting()
    assert client.connected is False
    assert client.is_stopped is False
    assert client.is_terminal is False

    # AuthFailed state
    client._state_machine.state = AuthFailed()
    assert client.connected is False
    assert client.is_stopped is False
    assert client.is_terminal is True

    # Inactive state & double stop no-op
    client._state_machine.state = Inactive()
    assert client.is_stopped is True
    client.stop()
    assert client.is_stopped is True


def test_start_async_during_expired_and_post_connect_suspended() -> None:
    """start_async() reuses/attaches result during reconnects without hang."""
    from kazoo.protocol.statemachine import (
        ExpiredSession,
        Suspended,
    )

    client = KazooClient(hosts="127.0.0.1:2181")
    conn = client._connection

    # 1. Duplicate start_async() during ExpiredSession while _conn_result is
    # still pending returns the existing _conn_result without stopping.
    pending = client.handler.async_result()
    client._conn_result = pending
    client._state_machine.state = ExpiredSession(session_id=1)
    conn.connection_stopped.clear()
    try:
        assert client.start_async() is pending

        # 2. Previously connected client (ready _conn_result) now reconnecting
        # in Suspended attaches a fresh pending result instead of calling
        # _safe_close() without CloseRequested().
        pending.set(True)
        client._state_machine.state = Suspended(
            host="127.0.0.1", port=2181, session_id=1
        )
        reattached = client.start_async()
        assert reattached is not pending
        assert not reattached.ready()

        # When connection re-establishes, the reattached result resolves.
        from kazoo.protocol.serialization import Connect
        from kazoo.protocol.statemachine import (
            ConnectResponseReceived,
            Handshaking,
        )

        client._state_machine.state = Handshaking(
            host="127.0.0.1", port=2181, num_hosts=1
        )
        client.send_event(
            ConnectResponseReceived(
                connect_result=Connect(0, 0, 10000, 1, b"pwd", False)
            )
        )
        assert reattached.ready()
        assert reattached.get_nowait() is True
        assert client.start_async().get_nowait() is True
    finally:
        conn.connection_stopped.set()


def test_constructor_sasl_options_and_bool_limits() -> None:
    """Validate SASLConfig edge cases and reject bool integer limits."""
    from kazoo.protocol.sasl import SASLConfig

    with pytest.raises(ConfigurationError):
        KazooClient(sasl_options={})

    with pytest.raises(ConfigurationError):
        KazooClient(max_buffer=True)

    with pytest.raises(ConfigurationError):
        KazooClient(concurrent_request_limit=True)

    for bad_limit in (False, 1.5, 10.0, "10", 0, -1):
        with pytest.raises(ConfigurationError):
            KazooClient(concurrent_request_limit=bad_limit)  # type: ignore[arg-type]
        with pytest.raises(ConfigurationError):
            KazooClient(max_buffer=bad_limit)  # type: ignore[arg-type]

    for bad_timeout in (
        0,
        0.0,
        -1,
        -0.5,
        0.0005,
        True,
        False,
        float("inf"),
        float("-inf"),
        float("nan"),
        "10",
        None,
    ):
        with pytest.raises(ConfigurationError, match="timeout"):
            KazooClient(timeout=bad_timeout)  # type: ignore[arg-type]

    min_timeout_client = KazooClient(timeout=0.001)
    assert min_timeout_client._session_timeout == 1

    cfg = SASLConfig(mechanism="DIGEST-MD5", username="u", password="p:w")
    c_cfg = KazooClient(sasl_options=cfg)
    assert c_cfg._connection.sasl_config == cfg

    c_empty_pw = KazooClient(
        sasl_options={
            "mechanism": "PLAIN",
            "username": "u",
            "password": "",
        }
    )
    assert c_empty_pw._connection.sasl_config is not None
    assert c_empty_pw._connection.sasl_config.password == ""

    cb = lambda: ("u", "p")  # noqa: E731
    c_cb = KazooClient(
        sasl_options={"mechanism": "DIGEST-MD5", "callback": cb}
    )
    assert c_cb._connection.sasl_config is not None
    assert ("callback", cb) in c_cb._connection.sasl_config.extra_options

    c_custom_mech = KazooClient(sasl_options={"mechanism": "EXTERNAL"})
    assert c_custom_mech._connection.sasl_config is not None
    assert c_custom_mech._connection.sasl_config.mechanism == "EXTERNAL"

    with pytest.deprecated_call():
        c_legacy = KazooClient(auth_data=[("sasl", "user:pass:with:colons")])
    assert c_legacy._connection.sasl_config is not None
    assert c_legacy._connection.sasl_config.username == "user"
    assert c_legacy._connection.sasl_config.password == "pass:with:colons"

    with pytest.deprecated_call(), pytest.raises(ConfigurationError):
        KazooClient(auth_data=[("sasl", "no-colon")])


def test_start_cleans_up_on_base_exception() -> None:
    from unittest.mock import Mock, patch

    from kazoo.protocol.connection import ConnectionHandler
    from kazoo.protocol.statemachine import AuthFailed, Connecting, Inactive

    client = KazooClient(hosts="127.0.0.1:2181")
    client._state_machine.state = Connecting(host="127.0.0.1", port=2181)
    fake_result = Mock()
    fake_result.get.side_effect = KeyboardInterrupt("interrupted")

    with (
        patch.object(client, "start_async", return_value=fake_result),
        patch.object(client, "_safe_close") as mock_safe_close,
        patch.object(ConnectionHandler, "close") as mock_conn_close,
    ):
        with pytest.raises(KeyboardInterrupt, match="interrupted"):
            client.start(timeout=1.0)
        assert isinstance(client.state_machine, Inactive)
        mock_safe_close.assert_called_once_with()
        mock_conn_close.assert_called_once_with()

    client2 = KazooClient(hosts="127.0.0.1:2181")
    client2._state_machine.state = AuthFailed()
    client2._handler_started = True
    fake_result2 = Mock()
    fake_result2.get.side_effect = KeyboardInterrupt("interrupted")

    with (
        patch.object(client2, "start_async", return_value=fake_result2),
        patch.object(client2, "_safe_close") as mock_safe_close2,
        patch.object(ConnectionHandler, "close") as mock_conn_close2,
    ):
        with pytest.raises(KeyboardInterrupt, match="interrupted"):
            client2.start(timeout=1.0)
        # AuthFailed state is preserved (CloseRequested not sent).
        assert isinstance(client2.state_machine, AuthFailed)
        mock_safe_close2.assert_called_once_with()
        mock_conn_close2.assert_called_once_with()


def test_concurrent_start_async_from_inactive_serializes_start() -> None:
    """Concurrent start_async() from Inactive starts once and shares result."""
    import threading
    from unittest.mock import patch

    from kazoo.protocol.connection import ConnectionHandler
    from kazoo.protocol.statemachine import StartRequested

    client = KazooClient(hosts="127.0.0.1:2181")
    num_threads = 8
    barrier = threading.Barrier(num_threads)
    start_calls = 0
    results: list[object] = [None] * num_threads
    errors: list[BaseException] = []

    def fake_conn_start() -> None:
        nonlocal start_calls
        start_calls += 1
        client._connection.connection_stopped.clear()
        client.send_event(StartRequested())

    def worker(idx: int) -> None:
        try:
            barrier.wait()
            results[idx] = client.start_async()
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    with (
        patch.object(client.handler, "start") as mock_handler_start,
        patch.object(ConnectionHandler, "start", side_effect=fake_conn_start),
        patch.object(client, "_safe_close") as mock_safe_close,
    ):
        threads = [
            threading.Thread(target=worker, args=(i,))
            for i in range(num_threads)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

    try:
        assert not errors
        assert start_calls == 1
        mock_handler_start.assert_called_once_with()
        mock_safe_close.assert_not_called()
        assert results[0] is not None
        assert results[0] is client._conn_result
        assert all(r is results[0] for r in results)
    finally:
        client._connection.connection_stopped.set()


def test_start_async_releases_start_lock_across_safe_close() -> None:
    """start_async() never holds _start_lock while invoking _safe_close()."""
    from unittest.mock import patch

    from kazoo.protocol.connection import ConnectionHandler
    from kazoo.protocol.statemachine import AuthFailed, Inactive

    client = KazooClient(hosts="127.0.0.1:2181")
    client._state_machine.state = AuthFailed()

    lock_held_in_safe_close: list[bool] = []

    def fake_safe_close() -> None:
        lock_held_in_safe_close.append(client._start_lock.locked())
        client._state_machine.state = Inactive()

    with (
        patch.object(client, "_safe_close", side_effect=fake_safe_close),
        patch.object(client.handler, "start"),
        patch.object(ConnectionHandler, "start"),
    ):
        res = client.start_async()
        assert res is client._conn_result
        assert lock_held_in_safe_close == [False]


def _get_unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_start_refused_port_max_tries_one_cleans_up_threads() -> None:
    """Real start() failing on a refused port must not leak handler workers."""
    import threading

    from kazoo.exceptions import ConnectionClosedError

    port = _get_unused_port()
    before_threads = {t for t in threading.enumerate() if t.is_alive()}

    client = KazooClient(
        hosts=f"127.0.0.1:{port}",
        connection_retry={"max_tries": 1, "delay": 0.0},
    )
    with pytest.raises((ConnectionClosedError, KazooTimeoutError)):
        client.start(timeout=5.0)

    assert client.is_stopped is True
    assert client.handler.running is False
    assert client._connection._connection_routine is None
    after_threads = {
        t for t in threading.enumerate() if t.is_alive()
    } - before_threads
    assert not after_threads

    # Also verify explicit stop() after autonomous zk_loop exit via
    # start_async() cleans up handler workers and _connection_routine even
    # though client.is_stopped is already True.
    client2 = KazooClient(
        hosts=f"127.0.0.1:{port}",
        connection_retry={"max_tries": 1, "delay": 0.0},
    )
    try:
        res = client2.start_async()
        with pytest.raises(ConnectionClosedError):
            res.get(timeout=5.0)
        assert client2._connection.connection_stopped.wait(timeout=5.0)
        assert client2.is_stopped is True
        assert client2.handler.running is True
        assert client2._connection._connection_routine is not None

        client2.stop()
        assert client2.handler.running is False
        assert client2._connection._connection_routine is None
    finally:
        client2.stop()
        client2.close()

    after_threads_2 = {
        t for t in threading.enumerate() if t.is_alive()
    } - before_threads
    assert not after_threads_2


def test_concurrent_start_async_single_flight_real_safe_close() -> None:
    """Two concurrent start_async() callers serialize real _safe_close()."""
    import threading

    from kazoo.protocol.statemachine import AuthFailedEvent

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = int(srv.getsockname()[1])

    client = KazooClient(
        hosts=f"127.0.0.1:{port}",
        timeout=5.0,
        connection_retry={"max_tries": 1, "delay": 0.0},
    )
    accepted: list[socket.socket] = []

    def accept_loop() -> None:
        srv.settimeout(0.2)
        while not stop_accept.is_set():
            try:
                conn_sock, _ = srv.accept()
                accepted.append(conn_sock)
            except OSError:
                continue

    stop_accept = threading.Event()
    accept_thread = threading.Thread(target=accept_loop, daemon=True)
    accept_thread.start()

    try:
        # Start a real session so handler workers and zk_loop are active.
        initial_res = client.start_async()
        assert client.handler.running is True
        assert client._connection._connection_routine is not None

        # Force client into AuthFailed so _needs_close() is True and
        # _reuse_active_conn_result() returns None, with real workers alive.
        client.send_event(AuthFailedEvent())
        assert initial_res.ready()

        # Spy on real _safe_close() without mocking it out, pausing the first
        # caller briefly inside real _safe_close() so caller 2 must wait on
        # _closing_done rather than racing into a second teardown.
        orig_safe_close = client._safe_close
        entered_close = threading.Event()
        release_close = threading.Event()
        close_calls = 0

        def spied_safe_close() -> None:
            nonlocal close_calls
            close_calls += 1
            entered_close.set()
            assert release_close.wait(timeout=5.0)
            orig_safe_close()

        client._safe_close = spied_safe_close  # type: ignore[method-assign]

        results: list[object] = [None, None]
        errors: list[BaseException] = []

        def caller_1() -> None:
            try:
                results[0] = client.start_async()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def caller_2() -> None:
            try:
                assert entered_close.wait(timeout=5.0)
                results[1] = client.start_async()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=caller_1)
        t2 = threading.Thread(target=caller_2)
        t1.start()
        t2.start()

        assert entered_close.wait(timeout=5.0)
        # Wait briefly so caller_2 reaches _closing_done.wait() while t1 holds
        # single-flight close ownership.
        deadline = threading.Event()
        deadline.wait(0.05)
        release_close.set()

        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert not t1.is_alive()
        assert not t2.is_alive()

        assert not errors
        assert close_calls == 1
        assert results[0] is not None
        assert results[0] is results[1]
        assert results[0] is client._conn_result
        assert not results[0].ready()  # type: ignore[attr-defined]
        assert client.handler.running is True
        assert client._connection._connection_routine is not None
    finally:
        stop_accept.set()
        client.stop()
        client.close()
        for s in accepted:
            s.close()
        srv.close()
        accept_thread.join(timeout=2.0)


def test_start_async_rolls_back_when_loop_spawn_fails() -> None:
    """A failed loop spawn leaves the client stopped and restartable."""
    from unittest.mock import patch

    client = KazooClient(hosts="127.0.0.1:1")
    orig_spawn = client.handler.spawn

    def failing_spawn(func, *args, **kwargs):  # type: ignore[no-untyped-def]
        if func == client._connection.zk_loop:
            raise RuntimeError("spawn failed")
        return orig_spawn(func, *args, **kwargs)

    with patch.object(client.handler, "spawn", side_effect=failing_spawn):
        with pytest.raises(RuntimeError, match="spawn failed"):
            client.start_async()
        conn_res = client._conn_result

    assert client.handler.running is False
    assert conn_res is None
    assert isinstance(client.state_machine, Inactive)
    assert client.is_stopped

    began = time.monotonic()
    client.stop()
    assert time.monotonic() - began < 1.0

    # The client can start again; stop it before it reaches a server.
    client.start_async()
    try:
        assert client.handler.running is True
    finally:
        client.stop()
        client.close()
    assert client.handler.running is False


def test_start_async_closes_wakeup_sockets_when_selector_fails() -> None:
    from unittest.mock import patch

    client = KazooClient(hosts="127.0.0.1:1")
    orig_pair = client.handler.create_socket_pair
    pairs: list[tuple[socket.socket, socket.socket]] = []

    def tracked_pair():  # type: ignore[no-untyped-def]
        pair = orig_pair()
        pairs.append(pair)
        return pair

    with (
        patch.object(
            client.handler, "create_socket_pair", side_effect=tracked_pair
        ),
        patch.object(
            client.handler,
            "create_selector",
            side_effect=OSError("too many open files"),
        ),
    ):
        with pytest.raises(OSError, match="too many open files"):
            client.start_async()

    assert len(pairs) == 1
    assert all(sock.fileno() == -1 for sock in pairs[0])
    assert client.handler.running is False


def _gate_safe_close(
    client: KazooClient,
) -> tuple[Any, Any, list[None]]:
    """Pause the real _safe_close() at entry until ``release`` is set."""
    import threading

    orig = client._safe_close
    entered = threading.Event()
    release = threading.Event()
    calls: list[None] = []

    def gated() -> None:
        calls.append(None)
        entered.set()
        assert release.wait(timeout=5.0)
        orig()

    client._safe_close = gated  # type: ignore[method-assign]
    return entered, release, calls


def test_stop_never_started_client_leaves_shared_handler_running() -> None:
    from kazoo.handlers.threading import SequentialThreadingHandler

    handler = SequentialThreadingHandler()
    handler.start()
    try:
        client = KazooClient(hosts="127.0.0.1:1", handler=handler)
        client.stop()
        assert handler.running is True
    finally:
        handler.stop()


def test_start_async_waits_for_concurrent_stop() -> None:
    """A start during stop() runs after it instead of racing its close."""
    import threading

    client = KazooClient(hosts="127.0.0.1:1")
    client.start_async()
    entered, release, close_calls = _gate_safe_close(client)
    stopper = threading.Thread(target=client.stop)
    stopper.start()
    try:
        assert entered.wait(timeout=5.0)
        started: list[object] = []
        starter = threading.Thread(
            target=lambda: started.append(client.start_async())
        )
        starter.start()
        starter.join(timeout=0.1)
        assert started == []

        release.set()
        stopper.join(timeout=5.0)
        starter.join(timeout=5.0)
        assert not stopper.is_alive() and not starter.is_alive()
        # The start found the client stopped: it had nothing to close.
        assert len(close_calls) == 1
        assert len(started) == 1
        assert client.handler.running is True
        assert client._connection._connection_routine is not None
    finally:
        release.set()
        del client._safe_close
        client.stop()
        client.close()
    assert client.handler.running is False


def test_lifecycle_calls_from_handler_worker_during_close_do_not_hang() -> (
    None
):
    """start_async() raises and stop() returns instead of deadlocking."""
    import threading

    from kazoo.protocol.states import Callback

    client = KazooClient(hosts="127.0.0.1:1")
    client.start_async()
    entered, release, _ = _gate_safe_close(client)
    stopper = threading.Thread(target=client.stop)
    stopper.start()
    outcomes: list[object] = []
    done = threading.Event()

    def from_worker() -> None:
        try:
            client.start_async()
        except RuntimeError as exc:
            outcomes.append(exc)
        client.stop()
        outcomes.append("stop returned")
        done.set()

    try:
        assert entered.wait(timeout=5.0)
        client.handler.dispatch_callback(Callback("watch", from_worker, ()))
        assert done.wait(timeout=5.0)
        release.set()
        stopper.join(timeout=5.0)
        assert not stopper.is_alive()
    finally:
        release.set()
        client.close()
    assert isinstance(outcomes[0], RuntimeError)
    assert outcomes[1] == "stop returned"
    assert client.handler.running is False


def test_watch_and_listener_aliases_live_in_interfaces() -> None:
    import kazoo.client as client_mod
    import kazoo.interfaces as interfaces_mod

    assert interfaces_mod.WatchFunc is client_mod.WatchFunc
    assert interfaces_mod.ListenerFunc is client_mod.ListenerFunc


def test_tree_cache_reset_watchers_clears_watcher_manager() -> None:
    from kazoo.recipe.cache import TreeCache

    client = KazooClient(hosts="127.0.0.1:2181/ns")
    cache = TreeCache(client, "/root")
    node = cache._root
    full_path = "/ns/root"
    client._watcher_manager.data_watchers[full_path].add(node._process_watch)
    client._watcher_manager.child_watchers[full_path].add(node._process_watch)

    node._reset_watchers()

    wm = client._watcher_manager
    assert node._process_watch not in wm.data_watchers[full_path]
    assert node._process_watch not in wm.child_watchers[full_path]


def test_start_auth_failed_serializes_with_stop_and_never_masks_timeout() -> (
    None
):
    """start() AuthFailed cleanup uses _closing_done and guards close()."""
    import threading
    from unittest.mock import Mock, patch

    from kazoo.exceptions import AuthFailedError, WriterNotClosedException
    from kazoo.protocol.statemachine import AuthFailed, Inactive

    # 1. AuthFailed cleanup from start() serializes with a concurrent stop()
    # via _closing_done so _safe_close() never overlaps concurrently.
    client = KazooClient(hosts="127.0.0.1:2181")
    client._state_machine.state = AuthFailed()
    client._handler_started = True
    in_flight = 0
    max_in_flight = 0
    in_flight_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()
    orig_safe_close = client._safe_close

    def gated_safe_close() -> None:
        nonlocal in_flight, max_in_flight
        with in_flight_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        entered.set()
        release.wait(timeout=5.0)
        try:
            orig_safe_close()
        finally:
            with in_flight_lock:
                in_flight -= 1

    fake_res = Mock()
    fake_res.get.side_effect = AuthFailedError("bad auth")
    errors: list[BaseException] = []

    def run_start() -> None:
        try:
            with patch.object(client, "start_async", return_value=fake_res):
                client.start(timeout=1.0)
        except AuthFailedError:
            pass
        except BaseException as exc:
            errors.append(exc)

    with patch.object(client, "_safe_close", side_effect=gated_safe_close):
        t_start = threading.Thread(target=run_start)
        t_start.start()
        assert entered.wait(timeout=5.0)
        t_stop = threading.Thread(target=client.stop)
        t_stop.start()
        # stop() must wait on _closing_done instead of overlapping _safe_close.
        assert max_in_flight == 1
        release.set()
        t_start.join(timeout=5.0)
        t_stop.join(timeout=5.0)

    assert not errors
    assert max_in_flight == 1
    assert isinstance(client.state_machine, Inactive)

    # 2. If _safe_close() raises WriterNotClosedException while the loop is
    # still running, start() does not mask it with connection.close()'s error.
    client2 = KazooClient(hosts="127.0.0.1:2181")
    client2._state_machine.state = AuthFailed()
    client2._handler_started = True
    client2._connection.connection_stopped.clear()
    fake_res2 = Mock()
    fake_res2.get.side_effect = AuthFailedError("bad auth")
    with (
        patch.object(client2, "start_async", return_value=fake_res2),
        patch.object(
            client2,
            "_safe_close",
            side_effect=WriterNotClosedException("stuck"),
        ),
        pytest.raises(WriterNotClosedException, match="stuck"),
    ):
        client2.start(timeout=1.0)

    # 3. If _connection.close() raises during _close_single_flight's finally
    # block, _closing_done is still cleared and close_event is still signaled.
    client3 = KazooClient(hosts="127.0.0.1:2181")
    client3._handler_started = True
    client3._connection.connection_stopped.set()
    with (
        patch.object(client3, "_safe_close"),
        patch.object(
            type(client3._connection), "close", side_effect=OSError("bad fd")
        ),
        pytest.raises(OSError, match="bad fd"),
    ):
        client3._close_single_flight(send_close=False, close_transport=True)
    assert client3._closing_done is None
    client3.stop()


def test_start_async_clears_closing_done_before_start_and_always_sets_event():
    """start_async() clears _closing_done early and always signals waiters."""
    import threading
    from unittest.mock import patch

    # 1. On the restart path, _closing_done is already None when
    # _start_connection_locked() spawns the new connection loop.
    client = KazooClient(hosts="127.0.0.1:2181")
    client._handler_started = True
    observed_closing_done: list[object] = []

    def fake_safe_close() -> None:
        client._handler_started = False

    def fake_start_locked():
        observed_closing_done.append(client._closing_done)
        res = client.handler.async_result()
        res.set(True)
        return res

    with (
        patch.object(client, "_safe_close", side_effect=fake_safe_close),
        patch.object(
            client,
            "_start_connection_locked",
            side_effect=fake_start_locked,
        ),
    ):
        res = client.start_async()
        assert res.get(timeout=1.0) is True

    assert observed_closing_done == [None]
    assert client._closing_done is None

    # 2. If acquiring _start_lock in finally: is interrupted, close_event is
    # still signaled so concurrent waiters cannot hang forever.
    client2 = KazooClient(hosts="127.0.0.1:2181")
    client2._handler_started = True
    created_events: list[threading.Event] = []
    orig_event_object = client2.handler.event_object

    def capture_event():
        ev = orig_event_object()
        created_events.append(ev)
        return ev

    class _InterruptSecondLock:
        def __init__(self) -> None:
            self.calls = 0

        def __enter__(self) -> None:
            self.calls += 1
            if self.calls == 2:
                raise KeyboardInterrupt("interrupted acquiring lock")

        def __exit__(self, *args: object) -> None:
            pass

    client2._start_lock = _InterruptSecondLock()  # type: ignore[assignment]
    with (
        patch.object(
            client2.handler, "event_object", side_effect=capture_event
        ),
        patch.object(
            client2, "_safe_close", side_effect=RuntimeError("close failed")
        ),
        pytest.raises(KeyboardInterrupt, match="interrupted acquiring lock"),
    ):
        client2.start_async()

    assert len(created_events) == 1
    assert created_events[0].is_set()
