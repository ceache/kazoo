from __future__ import annotations

import socket
import ssl
from unittest.mock import Mock, patch

import pytest

from kazoo.handlers import utils
from kazoo.handlers.utils import create_tcp_connection
from kazoo.tests.unit._helpers import patch_module_time

try:
    from eventlet.green import socket as green_socket

    EVENTLET_HANDLER_AVAILABLE = True
except ImportError:
    EVENTLET_HANDLER_AVAILABLE = False


class TestCreateTCPConnection:
    def test_timeout_arg(self) -> None:
        with patch.object(socket, "create_connection") as create_connection:
            with patch.object(utils, "_set_default_tcpsock_options"):
                with patch_module_time(utils, monotonic=range(10)):
                    create_tcp_connection(
                        socket, ("127.0.0.1", 2181), timeout=1.5
                    )

                for call_args in create_connection.call_args_list:
                    timeout = call_args[0][1]
                    assert timeout >= 0, "socket timeout must be nonnegative"

    def test_ssl_server_hostname(self) -> None:
        raw_sock = Mock()
        wrapped = Mock()
        with (
            patch.object(socket, "create_connection", return_value=raw_sock),
            patch.object(utils, "_set_default_tcpsock_options"),
            patch.object(
                ssl.SSLContext, "wrap_socket", return_value=wrapped
            ) as wrap_socket,
        ):
            sock = create_tcp_connection(
                socket,
                ("127.0.0.1", 2181),
                timeout=1.5,
                hostname="fakehostname",
                use_ssl=True,
            )

            assert sock is wrapped
            wrap_socket.assert_called_once_with(
                raw_sock,
                server_hostname="fakehostname",
                do_handshake_on_connect=False,
            )
            assert len(wrapped.settimeout.call_args_list) == 2
            assert wrapped.settimeout.call_args_list[0].args[0] > 0
            assert wrapped.settimeout.call_args_list[1].args[0] == 1.5
            wrapped.do_handshake.assert_called_once_with()

    def test_ssl_server_check_hostname(self) -> None:
        raw_sock = Mock()
        wrapped = Mock()
        with (
            patch.object(socket, "create_connection", return_value=raw_sock),
            patch.object(utils, "_set_default_tcpsock_options"),
            patch.object(
                ssl.SSLContext,
                "wrap_socket",
                autospec=True,
                return_value=wrapped,
            ) as wrap_socket,
        ):
            create_tcp_connection(
                socket,
                ("127.0.0.1", 2181),
                timeout=1.5,
                hostname="fakehostname",
                use_ssl=True,
                check_hostname=True,
            )

            for call_args in wrap_socket.call_args_list:
                ssl_context = call_args[0][0]
                assert ssl_context.check_hostname

    def test_ssl_server_check_hostname_config_validation(self) -> None:
        with pytest.raises(ValueError, match="verify_certs"):
            create_tcp_connection(
                socket,
                ("127.0.0.1", 2181),
                timeout=1.5,
                hostname="fakehostname",
                use_ssl=True,
                verify_certs=False,
                check_hostname=True,
            )

    def test_ssl_orphan_keyfile_rejected(self) -> None:
        with pytest.raises(ValueError, match="certfile"):
            create_tcp_connection(
                socket,
                ("127.0.0.1", 2181),
                timeout=1.5,
                use_ssl=True,
                keyfile="/path/to/key.pem",
            )

    def test_ssl_private_ca_does_not_load_default_certs(self) -> None:
        raw_sock = Mock()
        wrapped = Mock()
        with (
            patch.object(socket, "create_connection", return_value=raw_sock),
            patch.object(utils, "_set_default_tcpsock_options"),
            patch.object(
                ssl.SSLContext, "load_default_certs"
            ) as load_default_certs,
            patch.object(
                ssl.SSLContext, "load_verify_locations"
            ) as load_verify_locations,
            patch.object(ssl.SSLContext, "wrap_socket", return_value=wrapped),
        ):
            create_tcp_connection(
                socket,
                ("127.0.0.1", 2181),
                timeout=1.5,
                use_ssl=True,
                ca="/path/to/ca.pem",
            )
            load_default_certs.assert_not_called()
            load_verify_locations.assert_called_once_with("/path/to/ca.pem")

    def test_ssl_verify_certs_false_does_not_load_default_certs(self) -> None:
        raw_sock = Mock()
        wrapped = Mock()
        with (
            patch.object(socket, "create_connection", return_value=raw_sock),
            patch.object(utils, "_set_default_tcpsock_options"),
            patch.object(
                ssl.SSLContext, "load_default_certs"
            ) as load_default_certs,
            patch.object(ssl.SSLContext, "wrap_socket", return_value=wrapped),
        ):
            create_tcp_connection(
                socket,
                ("127.0.0.1", 2181),
                timeout=1.5,
                use_ssl=True,
                verify_certs=False,
            )
            load_default_certs.assert_not_called()

    def test_ssl_combined_pem_certfile_without_keyfile(self) -> None:
        raw_sock = Mock()
        wrapped = Mock()
        with (
            patch.object(socket, "create_connection", return_value=raw_sock),
            patch.object(utils, "_set_default_tcpsock_options"),
            patch.object(ssl.SSLContext, "load_cert_chain") as load_cert_chain,
            patch.object(ssl.SSLContext, "wrap_socket", return_value=wrapped),
        ):
            create_tcp_connection(
                socket,
                ("127.0.0.1", 2181),
                timeout=1.5,
                use_ssl=True,
                certfile="/path/to/combined.pem",
                keyfile_password="secret",
            )
            load_cert_chain.assert_called_once_with(
                certfile="/path/to/combined.pem",
                keyfile=None,
                password="secret",
            )

    def test_ssl_custom_options_ored_without_clobbering_defaults(self) -> None:
        raw_sock = Mock()
        wrapped = Mock()
        captured_contexts: list[ssl.SSLContext] = []

        def fake_wrap(
            self_ctx: ssl.SSLContext, *args: object, **kwargs: object
        ) -> Mock:
            captured_contexts.append(self_ctx)
            return wrapped

        with (
            patch.object(socket, "create_connection", return_value=raw_sock),
            patch.object(utils, "_set_default_tcpsock_options"),
            patch.object(
                ssl.SSLContext,
                "wrap_socket",
                autospec=True,
                side_effect=fake_wrap,
            ),
        ):
            create_tcp_connection(
                socket,
                ("127.0.0.1", 2181),
                timeout=1.5,
                use_ssl=True,
                options=ssl.OP_NO_TLSv1,
            )

        assert len(captured_contexts) == 1
        default_opts = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).options
        opts = captured_contexts[0].options
        assert opts & ssl.OP_NO_TLSv1
        assert (opts & default_opts) == default_opts

    def test_ssl_closes_socket_on_wrap_or_handshake_failure(self) -> None:
        raw_sock = Mock()
        with (
            patch.object(socket, "create_connection", return_value=raw_sock),
            patch.object(
                ssl.SSLContext,
                "wrap_socket",
                side_effect=ssl.SSLError("wrap failed"),
            ),
        ):
            with pytest.raises(ssl.SSLError, match="wrap failed"):
                create_tcp_connection(
                    socket, ("127.0.0.1", 2181), timeout=1.5, use_ssl=True
                )
        raw_sock.close.assert_called_once_with()

        raw_sock2 = Mock()
        wrapped2 = Mock()
        wrapped2.do_handshake.side_effect = ssl.SSLError("handshake failed")
        with (
            patch.object(socket, "create_connection", return_value=raw_sock2),
            patch.object(utils, "_set_default_tcpsock_options"),
            patch.object(ssl.SSLContext, "wrap_socket", return_value=wrapped2),
        ):
            with pytest.raises(ssl.SSLError, match="handshake failed"):
                create_tcp_connection(
                    socket, ("127.0.0.1", 2181), timeout=1.5, use_ssl=True
                )
        wrapped2.close.assert_called_once_with()

    def test_timeout_arg_eventlet(self) -> None:
        if not EVENTLET_HANDLER_AVAILABLE:
            pytest.skip("eventlet handler not available.")

        with patch.object(
            green_socket, "create_connection"
        ) as create_connection:
            with patch.object(utils, "_set_default_tcpsock_options"):
                with patch_module_time(utils, monotonic=range(10)):
                    create_tcp_connection(
                        green_socket, ("127.0.0.1", 2181), timeout=1.5
                    )

                for call_args in create_connection.call_args_list:
                    timeout = call_args[0][1]
                    assert timeout >= 0, "socket timeout must be nonnegative"

    def test_negative_timeout(self) -> None:
        with pytest.raises(socket.timeout, match="timed out"):
            create_tcp_connection(socket, ("127.0.0.1", 2181), timeout=-1)

    def test_zero_timeout(self) -> None:
        # Rather than pass '0' through as a timeout to
        # socket.create_connection, create_tcp_connection should raise
        # socket.timeout. This is because the socket library treats '0' as an
        # indicator to create a non-blocking socket.
        with pytest.raises(socket.timeout, match="timed out"):
            create_tcp_connection(socket, ("127.0.0.1", 2181), timeout=0)
