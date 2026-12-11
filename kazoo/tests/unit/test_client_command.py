"""Unit tests for KazooClient.command()."""

from __future__ import annotations

from unittest.mock import Mock, patch

import pytest

from kazoo.client import KazooClient
from kazoo.exceptions import ConnectionLoss, ReplyTooLargeError
from kazoo.tests.unit._helpers import patch_module_time


class TestClientCommand:
    """Unit tests for KazooClient.command()."""

    def test_passes_peer_host_as_hostname(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._live.set()
        client._connection = Mock()
        client._connection._socket = Mock()
        client._connection._socket.getpeername.return_value = (
            "127.0.0.1",
            2181,
        )
        sock = Mock()
        sock.recv.side_effect = [b"imok", b""]
        with patch.object(
            client.handler, "create_connection", return_value=sock
        ) as mock_create_connection:
            assert client.command(b"ruok") == "imok"

            kwargs = mock_create_connection.call_args.kwargs
            assert kwargs["server_hostname"] == "127.0.0.1"
            assert kwargs["ssl_context"] is None
            sock.close.assert_called_once()

    def test_toctou_none_socket_or_getpeername_oserror_raises_connection_loss(
        self,
    ) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._live.set()
        client._connection = Mock()
        client._connection._socket = None
        with pytest.raises(ConnectionLoss):
            client.command(b"ruok")

        client._connection._socket = Mock()
        client._connection._socket.getpeername.side_effect = OSError("closed")
        with pytest.raises(ConnectionLoss):
            client.command(b"ruok")

    def test_reads_multi_chunk_response_until_eof(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._live.set()
        client._connection = Mock()
        client._connection._socket = Mock()
        client._connection._socket.getpeername.return_value = (
            "127.0.0.1",
            2181,
        )
        sock = Mock()
        sock.recv.side_effect = [b"part1-", b"part2-", b"part3", b""]
        with patch.object(
            client.handler, "create_connection", return_value=sock
        ):
            assert client.command(b"stat") == "part1-part2-part3"
        sock.close.assert_called_once()

    def test_enforces_response_size_cap_and_closes_socket(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._live.set()
        client._connection = Mock()
        client._connection._socket = Mock()
        client._connection._socket.getpeername.return_value = (
            "127.0.0.1",
            2181,
        )
        sock = Mock()
        sock.recv.side_effect = [b"a" * 8192, b"b" * 8192]
        with (
            patch.object(
                client.handler, "create_connection", return_value=sock
            ),
            patch.object(KazooClient, "_MAX_COMMAND_RESPONSE_BYTES", 10000),
            pytest.raises(ReplyTooLargeError, match="maximum size"),
        ):
            client.command(b"stat")
        sock.close.assert_called_once()

    def test_closes_socket_on_send_or_recv_error(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._live.set()
        client._connection = Mock()
        client._connection._socket = Mock()
        client._connection._socket.getpeername.return_value = (
            "127.0.0.1",
            2181,
        )
        sock = Mock()
        sock.sendall.side_effect = OSError("broken pipe")
        with (
            patch.object(
                client.handler, "create_connection", return_value=sock
            ),
            pytest.raises(OSError, match="broken pipe"),
        ):
            client.command(b"ruok")
        sock.close.assert_called_once()

    def test_command_validates_cmd_type_before_opening_socket(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        client._live.set()
        client._connection = Mock()
        client._connection._socket = Mock()
        client._connection._socket.getpeername.return_value = (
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
        client._live.set()
        client._connection = Mock()
        client._connection._socket = Mock()
        client._connection._socket.getpeername.return_value = (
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
