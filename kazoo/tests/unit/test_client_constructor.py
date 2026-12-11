from __future__ import annotations

import socket

import pytest

from kazoo.client import KazooClient
from kazoo.exceptions import ConfigurationError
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


def test_connection_timeout() -> None:
    from kazoo.handlers.threading import (
        KazooTimeoutError,
    )

    client = KazooClient(hosts="127.0.0.1:9")
    assert client.handler.timeout_exception is KazooTimeoutError

    with pytest.raises(client.handler.timeout_exception):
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
    timeout = client.handler.timeout_exception
    try:
        with pytest.raises(timeout):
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


def test_constructor_concurrent_request_limit_validation() -> None:
    for bad_limit in (True, False, 1.5, 10.0, "10", 0, -1):
        with pytest.raises(ConfigurationError):
            KazooClient(concurrent_request_limit=bad_limit)  # type: ignore[arg-type]

    assert (
        KazooClient(concurrent_request_limit=1).concurrent_request_limit == 1
    )
    assert (
        KazooClient(concurrent_request_limit=None).concurrent_request_limit
        is None
    )


def test_persistent_watchers_collections_initialized() -> None:
    client = KazooClient(hosts="127.0.0.1:2181")
    assert client._persistent_watchers == {}
    assert client._persistent_recursive_watchers == {}


def test_reset_watchers_clears_persistent_watchers() -> None:
    client = KazooClient(hosts="127.0.0.1:2181")
    dummy_cb = lambda event: None  # noqa: E731
    client._persistent_watchers["/a"].add(dummy_cb)
    client._persistent_recursive_watchers["/b"].add(dummy_cb)

    client._reset_watchers()

    assert len(client._persistent_watchers) == 0
    assert len(client._persistent_recursive_watchers) == 0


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


def test_constructor_timeout_validation() -> None:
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


def test_watch_and_listener_aliases_live_in_interfaces() -> None:
    import kazoo.client as client_mod
    import kazoo.interfaces as interfaces_mod

    assert interfaces_mod.WatchFunc is client_mod.WatchFunc
    assert interfaces_mod.ListenerFunc is client_mod.ListenerFunc
