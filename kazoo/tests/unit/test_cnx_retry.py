from unittest import mock

import pytest

from kazoo import retry
from kazoo.exceptions import KazooTimeoutError
from kazoo.handlers import threading
from kazoo.protocol import connection, session, statemachine, states


@mock.patch("kazoo.protocol.connection.ConnectionHandler._expand_client_hosts")
def test_retry_logic(mock_expand: mock.MagicMock) -> None:
    mock_client = mock.Mock()
    mock_client.client_state = states.KeeperState.CLOSED
    mock_client._session_id = None
    mock_client._session_passwd = b"\x00" * 16
    mock_client._session_timeout = 10000
    mock_client._request_manager = session.RequestManager(
        lock=threading.SequentialThreadingHandler().lock_object()
    )
    mock_client._watcher_manager = session.WatcherManager()
    mock_client._state_machine.state = statemachine.Connecting()
    mock_client.hosts = [("a", 2181), ("b", 2181), ("c", 2181)]
    mock_client.use_ssl = False
    mock_client.keyfile = None
    mock_client.certfile = None
    mock_client.ca = None
    mock_client.keyfile_password = None
    mock_client.verify_certs = True
    mock_client.check_hostname = False
    mock_client.read_only = False
    mock_client.auth_data = set()
    mock_client.last_zxid = 0
    mock_client.handler.lock_object = (
        threading.SequentialThreadingHandler().lock_object
    )
    mock_client.handler.create_connection.side_effect = KazooTimeoutError()
    test_retry = retry.KazooRetry(
        max_tries=6,
        delay=1.0,
        backoff=2,
        max_delay=30.0,
        max_jitter=0.0,
        sleep_func=lambda _x: None,
    )
    test_cnx = connection.ConnectionHandler(
        client=mock_client,
        retry_sleeper=test_retry,
    )
    mock_expand.return_value = [
        ("a", "1.1.1.1", 2181),
        ("b", "2.2.2.2", 2181),
        ("c", "3.3.3.3", 2181),
    ]

    with pytest.raises(retry.RetryFailedError):
        test_retry(test_cnx._connect_loop, test_retry)

    expected_timeout = 10.0 / 3
    assert mock_client.handler.create_connection.call_args_list[:3] == [
        mock.call(
            address=("1.1.1.1", 2181),
            timeout=expected_timeout,
            ssl_context=None,
            server_hostname="a",
        ),
        mock.call(
            address=("2.2.2.2", 2181),
            timeout=expected_timeout,
            ssl_context=None,
            server_hostname="b",
        ),
        mock.call(
            address=("3.3.3.3", 2181),
            timeout=expected_timeout,
            ssl_context=None,
            server_hostname="c",
        ),
    ], "All hosts are first tried with session-derived connect timeout"
    assert mock_client.handler.create_connection.call_args_list[-3:] == [
        mock.call(
            address=("1.1.1.1", 2181),
            timeout=expected_timeout,
            ssl_context=None,
            server_hostname="a",
        ),
        mock.call(
            address=("2.2.2.2", 2181),
            timeout=expected_timeout,
            ssl_context=None,
            server_hostname="b",
        ),
        mock.call(
            address=("3.3.3.3", 2181),
            timeout=expected_timeout,
            ssl_context=None,
            server_hostname="c",
        ),
    ], "Connect timeout stays decoupled from retry backoff delay"


@pytest.mark.parametrize(
    "session_timeout_ms, num_hosts, retry_delay, expected_timeout",
    [
        # Tiny retry delay does not shrink connect timeout
        (10_000, 1, 0.1, 10.0),
        # Huge retry delay does not inflate connect timeout
        (10_000, 3, 3600.0, 10.0 / 3),
        # Large host list respects 1.0s floor
        (10_000, 20, 0.1, 1.0),
        # Small session timeout caps the floor so tests stay bounded
        (500, 3, 5.0, 0.5),
    ],
)
@mock.patch("kazoo.protocol.connection.ConnectionHandler._expand_client_hosts")
def test_connect_timeout_decoupled_from_retry_delay(
    mock_expand: mock.MagicMock,
    session_timeout_ms: int,
    num_hosts: int,
    retry_delay: float,
    expected_timeout: float,
) -> None:
    mock_client = mock.Mock()
    mock_client.client_state = states.KeeperState.CLOSED
    mock_client._session_id = None
    mock_client._session_passwd = b"\x00" * 16
    mock_client._session_timeout = session_timeout_ms
    mock_client._request_manager = session.RequestManager(
        lock=threading.SequentialThreadingHandler().lock_object()
    )
    mock_client._watcher_manager = session.WatcherManager()
    mock_client._state_machine.state = statemachine.Connecting()
    mock_client.hosts = [(f"h{i}", 2181) for i in range(num_hosts)]
    mock_client.use_ssl = False
    mock_client.read_only = False
    mock_client.auth_data = set()
    mock_client.last_zxid = 0
    mock_client.handler.lock_object = (
        threading.SequentialThreadingHandler().lock_object
    )
    mock_client.handler.create_connection.side_effect = KazooTimeoutError()

    test_retry = retry.KazooRetry(
        max_tries=0,
        delay=retry_delay,
        max_delay=max(retry_delay, 60.0),
        max_jitter=0.0,
        sleep_func=lambda _x: None,
    )
    test_cnx = connection.ConnectionHandler(
        client=mock_client,
        retry_sleeper=test_retry,
    )
    mock_expand.return_value = [("h0", "1.1.1.1", 2181)]

    with pytest.raises(retry.ForceRetryError):
        test_cnx._connect_loop(test_retry)

    mock_client.handler.create_connection.assert_called_once_with(
        address=("1.1.1.1", 2181),
        timeout=pytest.approx(expected_timeout),
        ssl_context=None,
        server_hostname="h0",
    )
