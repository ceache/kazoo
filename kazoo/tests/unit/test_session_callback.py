from __future__ import annotations

import time

import pytest

from kazoo.client import KazooClient
from kazoo.exceptions import AuthFailedError
from kazoo.protocol.serialization import Connect
from kazoo.protocol.statemachine import (
    AuthFailedEvent,
    ConnectionLostEvent,
    ConnectResponseReceived,
    Handshaking,
    SessionExpiredEvent,
    StartRequested,
)
from kazoo.protocol.states import KazooState


def test_session_callback_states() -> None:
    client = KazooClient()

    client._state_machine.state = Handshaking(
        host="127.0.0.1", port=2181, num_hosts=1
    )
    client.send_event(
        ConnectResponseReceived(
            connect_result=Connect(0, 0, 10000, 1, b"pwd", False)
        )
    )
    assert client.state == KazooState.CONNECTED

    client.send_event(ConnectionLostEvent(reason="drop"))
    assert client.state == KazooState.SUSPENDED

    client.send_event(AuthFailedEvent())
    assert client.state == KazooState.LOST

    # Terminal AuthFailed must not be resurrected by late ConnectionLostEvent
    client.send_event(ConnectionLostEvent(reason="late"))
    assert client.state == KazooState.LOST


def test_start_fails_immediately_on_auth_failed() -> None:
    from unittest.mock import patch

    from kazoo.protocol.connection import ConnectionHandler

    client = KazooClient()

    def fake_conn_start() -> None:
        client.send_event(StartRequested())
        client.send_event(AuthFailedEvent())

    try:
        start_time = time.monotonic()
        with (
            patch.object(
                ConnectionHandler, "start", side_effect=fake_conn_start
            ),
            pytest.raises(AuthFailedError),
        ):
            client.start(timeout=10.0)
        elapsed = time.monotonic() - start_time
        assert elapsed < 1.0
    finally:
        client.handler.stop()


def test_start_fails_immediately_with_underlying_auth_error() -> None:
    from unittest.mock import patch

    from kazoo.protocol.connection import ConnectionHandler

    client = KazooClient()
    expected_err = AuthFailedError("custom auth error")

    def fake_conn_start() -> None:
        client.send_event(StartRequested())
        client.send_event(AuthFailedEvent(error=expected_err))

    try:
        with (
            patch.object(
                ConnectionHandler, "start", side_effect=fake_conn_start
            ),
            pytest.raises(AuthFailedError) as exc_info,
        ):
            client.start(timeout=10.0)
        assert exc_info.value is expected_err
    finally:
        client.handler.stop()


def test_start_async_triggers_on_auth_failed() -> None:
    from unittest.mock import patch

    from kazoo.protocol.connection import ConnectionHandler

    client = KazooClient()
    expected_err = AuthFailedError("custom auth error")

    def fake_conn_start() -> None:
        client.send_event(StartRequested())
        client.send_event(AuthFailedEvent(error=expected_err))

    try:
        with patch.object(
            ConnectionHandler, "start", side_effect=fake_conn_start
        ):
            res = client.start_async()
        assert res.ready()
        assert not res.successful()
        assert res.exception is expected_err
        assert res.wait(timeout=5.0)
        with pytest.raises(AuthFailedError) as exc_info:
            res.get()
        assert exc_info.value is expected_err
    finally:
        client.handler.stop()


def test_start_async_success() -> None:
    from unittest.mock import patch

    from kazoo.protocol.connection import ConnectionHandler

    client = KazooClient()

    def fake_conn_start() -> None:
        client._state_machine.state = Handshaking(
            host="127.0.0.1", port=2181, num_hosts=1
        )
        client.send_event(
            ConnectResponseReceived(
                connect_result=Connect(0, 0, 10000, 1, b"pwd", False)
            )
        )

    try:
        with patch.object(
            ConnectionHandler, "start", side_effect=fake_conn_start
        ):
            res = client.start_async()
            assert res.ready()
            assert res.successful()
            assert res.get() is True
            assert client.connected

            # Calling start_async when already connected returns completed
            # result
            res2 = client.start_async()
            assert res2.ready()
            assert res2.successful()
            assert res2.get() is True
    finally:
        client.handler.stop()


def test_start_async_recovers_from_expired_session() -> None:
    from unittest.mock import patch

    from kazoo.protocol.connection import ConnectionHandler

    client = KazooClient()

    def fake_conn_start() -> None:
        # First attempt receives EXPIRED_SESSION (not terminal)
        client.send_event(SessionExpiredEvent())
        # Second attempt receives CONNECTED
        client._state_machine.state = Handshaking(
            host="127.0.0.1", port=2181, num_hosts=1
        )
        client.send_event(
            ConnectResponseReceived(
                connect_result=Connect(0, 0, 10000, 1, b"pwd", False)
            )
        )

    try:
        with patch.object(
            ConnectionHandler, "start", side_effect=fake_conn_start
        ):
            res = client.start_async()
        assert res.ready()
        assert res.successful()
        assert res.get() is True
        assert client.connected
    finally:
        client.handler.stop()
