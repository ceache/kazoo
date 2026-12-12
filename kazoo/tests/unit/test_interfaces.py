from __future__ import annotations

import selectors
import time
from unittest.mock import patch

import pytest

from kazoo.handlers.threading import SequentialThreadingHandler
from kazoo.interfaces import IHandler


def test_ihandler_default_create_selector() -> None:
    import socket

    class CustomHandler(IHandler):
        pass

    s_a, s_b = socket.socketpair()
    try:
        s_a.setblocking(False)
        s_b.setblocking(False)
        with CustomHandler().create_selector() as sel:
            sel.register(s_a, selectors.EVENT_READ, data="a")
            assert sel.select(0.0) == []
            s_b.send(b"x")
            ready = sel.select(1.0)
            assert len(ready) == 1
            assert ready[0][0].data == "a"
            assert s_a.recv(16) == b"x"
            sel.modify(s_a, selectors.EVENT_WRITE, data="w")
            ready_w = sel.select(1.0)
            assert len(ready_w) == 1
            assert ready_w[0][0].data == "w"
            assert ready_w[0][1] & selectors.EVENT_WRITE
    finally:
        s_a.close()
        s_b.close()


def test_yield_control_threading_noop() -> None:
    class CustomHandler(IHandler):
        pass

    threading_handler = SequentialThreadingHandler()
    with patch.object(time, "sleep") as mock_sleep:
        CustomHandler().yield_control()
        threading_handler.yield_control()
        mock_sleep.assert_not_called()


def test_yield_control_gevent_switches_greenlets() -> None:
    gevent = pytest.importorskip("gevent")
    from kazoo.handlers.gevent import SequentialGeventHandler

    handler = SequentialGeventHandler()
    ran: list[str] = []

    def worker() -> None:
        ran.append("gevent")

    g = gevent.spawn(worker)
    try:
        handler.yield_control()
        assert ran == ["gevent"]
    finally:
        g.join(timeout=1.0)


def test_yield_control_eventlet_switches_greenlets() -> None:
    eventlet = pytest.importorskip("eventlet")
    from kazoo.handlers.eventlet import SequentialEventletHandler

    handler = SequentialEventletHandler()
    ran: list[str] = []

    def worker() -> None:
        ran.append("eventlet")

    g = eventlet.spawn(worker)
    try:
        handler.yield_control()
        assert ran == ["eventlet"]
    finally:
        g.wait()


def test_eventlet_selector_supports_register_select_modify() -> None:
    eventlet = pytest.importorskip("eventlet")
    from kazoo.handlers.eventlet import SequentialEventletHandler

    handler = SequentialEventletHandler()
    s_a, s_b = handler.create_socket_pair()
    try:
        s_a.setblocking(False)
        s_b.setblocking(False)
        s_b.send(b"x")
        with handler.create_selector() as sel:
            sel.register(s_a, selectors.EVENT_READ, data="a")
            with patch.object(eventlet, "sleep") as mock_sleep:
                ready = sel.select(1.0)
                assert len(ready) == 1
                assert ready[0][0].data == "a"
                mock_sleep.assert_not_called()
            assert s_a.recv(16) == b"x"
            sel.modify(s_a, selectors.EVENT_WRITE, data="w")
            ready_w = sel.select(1.0)
            assert len(ready_w) == 1
            assert ready_w[0][0].data == "w"
            assert ready_w[0][1] & selectors.EVENT_WRITE
    finally:
        s_a.close()
        s_b.close()


def test_handlers_expose_create_selector_and_no_legacy_select() -> None:
    from kazoo.handlers.threading import SequentialThreadingHandler

    handlers = [SequentialThreadingHandler()]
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
        assert not hasattr(handler, "select")
        s_a, s_b = handler.create_socket_pair()
        try:
            assert s_a.get_inheritable() is False
            assert s_b.get_inheritable() is False
            s_a.setblocking(False)
            s_b.setblocking(False)
            with handler.create_selector() as sel:
                sel.register(s_a, selectors.EVENT_READ, data="a")
                assert sel.select(0.0) == []
                s_b.send(b"hi")
                ready = sel.select(1.0)
                assert len(ready) == 1
                assert ready[0][0].data == "a"
                assert s_a.recv(16) == b"hi"
                sel.modify(s_a, selectors.EVENT_WRITE, data="a")
                ready_w = sel.select(1.0)
                assert len(ready_w) == 1
                assert ready_w[0][1] & selectors.EVENT_WRITE
        finally:
            s_a.close()
            s_b.close()


def test_builtin_handlers_satisfy_ihandler_protocol() -> None:
    """All built-in handlers satisfy IHandler for KazooClient at runtime."""
    from typing_extensions import get_protocol_members

    from kazoo.client import KazooClient

    members = get_protocol_members(IHandler)
    assert members
    non_callable_attrs = {"name", "running"}

    def _assert_handler(handler: IHandler) -> None:
        for member in members:
            assert hasattr(handler, member), (
                f"{type(handler).__name__} missing IHandler member {member!r}"
            )
            if member not in non_callable_attrs:
                assert callable(getattr(handler, member)), (
                    f"{type(handler).__name__}.{member} must be callable"
                )
        client = KazooClient(handler=handler)
        assert client.handler is handler

    h_thread: IHandler = SequentialThreadingHandler()
    _assert_handler(h_thread)

    try:
        from kazoo.handlers.gevent import SequentialGeventHandler
    except ImportError:
        pass
    else:
        h_gevent: IHandler = SequentialGeventHandler()
        _assert_handler(h_gevent)

    try:
        from kazoo.handlers.eventlet import SequentialEventletHandler
    except ImportError:
        pass
    else:
        h_eventlet: IHandler = SequentialEventletHandler()
        _assert_handler(h_eventlet)


def test_gevent_async_result_unified_timeout_and_wait() -> None:
    gevent = pytest.importorskip("gevent")
    from kazoo.exceptions import KazooTimeoutError
    from kazoo.handlers.gevent import SequentialGeventHandler

    handler = SequentialGeventHandler()
    assert not hasattr(handler, "timeout_exception")

    ar = handler.async_result()
    assert ar.wait(timeout=0.01) is False

    with pytest.raises(KazooTimeoutError):
        ar.get(timeout=0.01)

    with pytest.raises(KazooTimeoutError):
        ar.get(block=False)

    with pytest.raises(KazooTimeoutError):
        ar.get_nowait()

    # Outer gevent.Timeout must propagate untouched.
    with pytest.raises(gevent.Timeout):
        with gevent.Timeout(0.01):
            ar.get(timeout=5.0)

    # Settling with None still makes wait() return True and get() return None.
    ar.set(None)
    assert ar.wait(timeout=0.01) is True
    assert ar.get() is None
    assert ar.get_nowait() is None

    # Settling with a value.
    ar_val = handler.async_result()
    ar_val.set("ok")
    assert ar_val.wait(timeout=0.01) is True
    assert ar_val.get() == "ok"
    assert ar_val.get_nowait() == "ok"

    # Settling with an exception.
    ar_err = handler.async_result()
    ar_err.set_exception(ValueError("boom"))
    assert ar_err.wait(timeout=0.01) is True
    with pytest.raises(ValueError, match="boom"):
        ar_err.get()
    with pytest.raises(ValueError, match="boom"):
        ar_err.get_nowait()


def test_handlers_expose_cooperative_ssl_context_cls_and_getaddrinfo() -> None:
    import socket
    import ssl

    class CustomHandler(IHandler):
        pass

    assert CustomHandler().ssl_context_cls is ssl.SSLContext
    assert CustomHandler().getaddrinfo(
        "127.0.0.1", 2181, 0, 0, socket.IPPROTO_TCP
    )

    t_handler = SequentialThreadingHandler()
    assert t_handler.ssl_context_cls is ssl.SSLContext
    t_addrs = t_handler.getaddrinfo(
        "127.0.0.1", 2181, 0, 0, socket.IPPROTO_TCP
    )
    assert t_addrs[0][4][:2] == ("127.0.0.1", 2181)

    try:
        import gevent.socket
        import gevent.ssl

        from kazoo.handlers.gevent import SequentialGeventHandler
    except ImportError:
        pass
    else:
        g_handler = SequentialGeventHandler()
        assert g_handler.ssl_context_cls is gevent.ssl.SSLContext
        with patch.object(
            gevent.socket,
            "getaddrinfo",
            wraps=gevent.socket.getaddrinfo,
        ) as mock_g_gai:
            g_addrs = g_handler.getaddrinfo(
                "127.0.0.1", 2181, 0, 0, socket.IPPROTO_TCP
            )
            mock_g_gai.assert_called_once_with(
                "127.0.0.1", 2181, 0, 0, socket.IPPROTO_TCP, 0
            )
            assert g_addrs[0][4][:2] == ("127.0.0.1", 2181)

    try:
        from eventlet.green import socket as green_socket
        from eventlet.green import ssl as green_ssl

        from kazoo.handlers.eventlet import SequentialEventletHandler
    except ImportError:
        pass
    else:
        e_handler = SequentialEventletHandler()
        assert e_handler.ssl_context_cls is green_ssl.GreenSSLContext
        with patch.object(
            green_socket,
            "getaddrinfo",
            wraps=green_socket.getaddrinfo,
        ) as mock_e_gai:
            e_addrs = e_handler.getaddrinfo(
                "127.0.0.1", 2181, 0, 0, socket.IPPROTO_TCP
            )
            mock_e_gai.assert_called_once_with(
                "127.0.0.1", 2181, 0, 0, socket.IPPROTO_TCP, 0
            )
            assert e_addrs[0][4][:2] == ("127.0.0.1", 2181)
