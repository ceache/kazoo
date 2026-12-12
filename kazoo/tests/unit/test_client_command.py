"""Unit tests for KazooClient.command()."""

from __future__ import annotations

import ssl
from unittest.mock import Mock, patch

import pytest

from kazoo.client import KazooClient
from kazoo.exceptions import ConnectionLoss, ReplyTooLargeError
from kazoo.protocol.statemachine import Connected
from kazoo.tests.unit._helpers import patch_module_time


class TestClientCommand:
    """command() TLS hostname, EOF looping, TOCTOU, and socket cleanup."""

    def test_passes_peer_host_as_hostname_when_state_host_missing(
        self,
    ) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Connected()
        client._connection._transport.socket = Mock()
        client._connection._transport.socket.getpeername.return_value = (
            "127.0.0.1",
            2181,
        )
        sock = Mock()
        sock.recv.side_effect = [b"imok", b""]
        with patch.object(
            client.handler, "create_connection", return_value=sock
        ) as mock_create_connection:
            result = client.command(b"ruok")

            assert result == "imok"
            kwargs = mock_create_connection.call_args.kwargs
            assert kwargs["server_hostname"] == "127.0.0.1"
            assert kwargs["ssl_context"] is None
            sock.close.assert_called_once_with()

    def test_prefers_state_host_and_passes_ssl_context_when_tls_enabled(
        self,
    ) -> None:
        client = KazooClient(
            hosts="zk1.example.com:2281", use_ssl=True, verify_certs=False
        )
        client._state_machine.state = Connected(
            host="zk1.example.com", port=2281
        )
        client._connection._transport.socket = Mock()
        client._connection._transport.socket.getpeername.return_value = (
            "10.0.0.1",
            2281,
        )
        sock = Mock()
        sock.recv.side_effect = [b"imok", b""]
        with patch.object(
            client.handler, "create_connection", return_value=sock
        ) as mock_create_connection:
            assert client.command(b"ruok") == "imok"

            assert mock_create_connection.call_args.args == (
                ("10.0.0.1", 2281),
            )
            kwargs = mock_create_connection.call_args.kwargs
            assert kwargs["server_hostname"] == "zk1.example.com"
            assert isinstance(kwargs["ssl_context"], ssl.SSLContext)
            sock.close.assert_called_once_with()

    def test_toctou_none_socket_or_getpeername_oserror_raises_connection_loss(
        self,
    ) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Connected(host="zk1.example", port=2181)
        client._connection._transport.socket = None

        with pytest.raises(ConnectionLoss, match="No connection to server"):
            client.command(b"ruok")

        broken_sock = Mock()
        broken_sock.getpeername.side_effect = OSError("not connected")
        client._connection._transport.socket = broken_sock
        with pytest.raises(ConnectionLoss, match="No connection to server"):
            client.command(b"ruok")

    def test_reads_multi_chunk_response_until_eof(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        client._connection._transport.socket = Mock()
        client._connection._transport.socket.getpeername.return_value = (
            "127.0.0.1",
            2181,
        )
        sock = Mock()
        sock.recv.side_effect = [b"a" * 8192, b"b" * 4096, b"tail", b""]
        with patch.object(
            client.handler, "create_connection", return_value=sock
        ):
            result = client.command(b"stat")

        assert result == ("a" * 8192) + ("b" * 4096) + "tail"
        assert sock.recv.call_count == 4
        sock.close.assert_called_once_with()

    def test_enforces_response_size_cap_and_closes_socket(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        client._connection._transport.socket = Mock()
        client._connection._transport.socket.getpeername.return_value = (
            "127.0.0.1",
            2181,
        )
        sock = Mock()
        sock.recv.side_effect = [b"x" * 100, b"y" * 100]
        with (
            patch.object(client, "_MAX_COMMAND_RESPONSE_BYTES", 150),
            patch.object(
                client.handler, "create_connection", return_value=sock
            ),
        ):
            with pytest.raises(ReplyTooLargeError):
                client.command(b"dump")

        sock.close.assert_called_once_with()

    def test_closes_socket_on_send_or_recv_error(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        client._connection._transport.socket = Mock()
        client._connection._transport.socket.getpeername.return_value = (
            "127.0.0.1",
            2181,
        )

        sock1 = Mock()
        sock1.sendall.side_effect = OSError("broken pipe")
        with patch.object(
            client.handler, "create_connection", return_value=sock1
        ):
            with pytest.raises(OSError, match="broken pipe"):
                client.command(b"ruok")
        sock1.close.assert_called_once_with()

        sock2 = Mock()
        sock2.recv.side_effect = TimeoutError("read timeout")
        with patch.object(
            client.handler, "create_connection", return_value=sock2
        ):
            with pytest.raises(TimeoutError, match="read timeout"):
                client.command(b"ruok")
        sock2.close.assert_called_once_with()

    def test_command_rejects_non_connected_and_closing_states(self) -> None:
        from kazoo.protocol.statemachine import Closing, Inactive

        client = KazooClient(hosts="127.0.0.1:2181")
        for state in (Inactive(), Closing(host="127.0.0.1", port=2181)):
            client._state_machine.state = state
            with pytest.raises(
                ConnectionLoss, match="No connection to server"
            ):
                client.command(b"ruok")

    def test_command_validates_cmd_type_before_opening_socket(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        client._connection._transport.socket = Mock()
        client._connection._transport.socket.getpeername.return_value = (
            "127.0.0.1",
            2181,
        )
        with patch.object(client.handler, "create_connection") as mock_create:
            for bad_cmd in ("ruok", 123, None):
                with pytest.raises(
                    TypeError, match="cmd must be bytes or bytearray"
                ):
                    client.command(bad_cmd)  # type: ignore[arg-type]
            mock_create.assert_not_called()

        # bytearray is accepted alongside bytes.
        sock = Mock()
        sock.recv.side_effect = [b"imok", b""]
        with patch.object(
            client.handler, "create_connection", return_value=sock
        ):
            assert client.command(bytearray(b"ruok")) == "imok"
        sock.close.assert_called_once_with()

    def test_command_enforces_cumulative_io_deadline_and_closes_socket(
        self,
    ) -> None:
        import kazoo.client as client_mod

        client = KazooClient(hosts="127.0.0.1:2181", timeout=2.0)
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        client._connection._transport.socket = Mock()
        client._connection._transport.socket.getpeername.return_value = (
            "127.0.0.1",
            2181,
        )
        sock = Mock()
        sock.recv.side_effect = [b"part1", b"part2"]
        # Start at 100.0 (deadline 102.0); connect takes 0.5s -> sendall gets
        # 1.5s; first recv at 101.0 gets 1.0s; second recv at 102.1 times out.
        with (
            patch_module_time(
                client_mod, monotonic=[100.0, 100.5, 101.0, 102.1]
            ),
            patch.object(
                client.handler, "create_connection", return_value=sock
            ),
            pytest.raises(TimeoutError, match="command timed out"),
        ):
            client.command(b"stat")

        assert sock.settimeout.call_args_list == [
            ((pytest.approx(1.5),), {}),
            ((pytest.approx(1.0),), {}),
        ]
        assert sock.recv.call_count == 1
        sock.close.assert_called_once_with()
