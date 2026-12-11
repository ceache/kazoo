from __future__ import annotations

import shutil
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

from kazoo.handlers import utils
from kazoo.handlers.utils import create_tcp_connection
from kazoo.protocol.tls import TLSConfig, build_ssl_context
from kazoo.tests.unit._helpers import patch_module_time

try:
    from eventlet.green import socket as green_socket

    EVENTLET_HANDLER_AVAILABLE = True
except ImportError:
    EVENTLET_HANDLER_AVAILABLE = False


@pytest.fixture(scope="module")
def loopback_tls_certs(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path]:
    if shutil.which("openssl") is None:
        pytest.skip("openssl CLI not available")
    cert_dir = tmp_path_factory.mktemp("loopback_tls")
    cfg_path = cert_dir / "openssl.cnf"
    cert_path = cert_dir / "cert.pem"
    key_path = cert_dir / "key.pem"
    cfg_path.write_text(
        "[req]\n"
        "distinguished_name = dn\n"
        "x509_extensions = v3_ext\n"
        "prompt = no\n"
        "[dn]\n"
        "CN = localhost\n"
        "[v3_ext]\n"
        "subjectAltName = DNS:localhost, IP:127.0.0.1\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-config",
            str(cfg_path),
        ],
        check=True,
        capture_output=True,
    )
    return cert_path, key_path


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
        ctx = build_ssl_context(TLSConfig(use_ssl=True, verify_certs=False))
        raw_sock = Mock()
        wrapped = Mock()
        with (
            patch.object(socket, "create_connection", return_value=raw_sock),
            patch.object(utils, "_set_default_tcpsock_options"),
            patch.object(
                ctx, "wrap_socket", return_value=wrapped
            ) as wrap_socket,
        ):
            sock = create_tcp_connection(
                socket,
                ("127.0.0.1", 2181),
                timeout=1.5,
                ssl_context=ctx,
                server_hostname="fakehostname",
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

    def test_ssl_uses_module_create_connection(self) -> None:
        fake_module = Mock()
        fake_module.timeout = socket.timeout
        raw_sock = Mock()
        fake_module.create_connection.return_value = raw_sock
        ctx = Mock()
        wrapped = Mock()
        ctx.wrap_socket.return_value = wrapped

        with (
            patch_module_time(utils, monotonic=[10.0, 10.25]),
            patch.object(utils, "_set_default_tcpsock_options") as set_opts,
        ):
            sock = create_tcp_connection(
                fake_module,
                ("zk.example", 2181),
                timeout=1.5,
                ssl_context=ctx,
                server_hostname="zk.example",
            )

        assert sock is wrapped
        fake_module.create_connection.assert_called_once_with(
            ("zk.example", 2181), 1.5
        )
        ctx.wrap_socket.assert_called_once_with(
            raw_sock,
            server_hostname="zk.example",
            do_handshake_on_connect=False,
        )
        assert wrapped.settimeout.call_args_list == [
            ((pytest.approx(1.25),), {}),
            ((1.5,), {}),
        ]
        wrapped.do_handshake.assert_called_once_with()
        set_opts.assert_called_once_with(fake_module, wrapped)

    def test_ssl_closes_raw_socket_when_wrap_socket_fails(self) -> None:
        fake_module = Mock()
        fake_module.timeout = socket.timeout
        raw_sock = Mock()
        fake_module.create_connection.return_value = raw_sock
        ctx = Mock()
        ctx.wrap_socket.side_effect = ssl.SSLError("wrap failed")

        with pytest.raises(ssl.SSLError, match="wrap failed"):
            create_tcp_connection(
                fake_module,
                ("127.0.0.1", 2181),
                timeout=1.5,
                ssl_context=ctx,
                server_hostname="zk.example",
            )

        raw_sock.close.assert_called_once_with()

    def test_ssl_closes_raw_socket_when_connect_exhausts_timeout(self) -> None:
        fake_module = Mock()
        fake_module.timeout = socket.timeout
        raw_sock = Mock()
        fake_module.create_connection.return_value = raw_sock
        ctx = Mock()

        with patch_module_time(utils, monotonic=[10.0, 11.0]):
            with pytest.raises(socket.timeout, match="timed out"):
                create_tcp_connection(
                    fake_module,
                    ("127.0.0.1", 2181),
                    timeout=0.5,
                    ssl_context=ctx,
                    server_hostname="zk.example",
                )

        ctx.wrap_socket.assert_not_called()
        raw_sock.close.assert_called_once_with()

    def test_ssl_closes_wrapped_socket_when_handshake_or_settimeout_fails(
        self,
    ) -> None:
        for exc_cls in (ssl.SSLError, OSError, KeyboardInterrupt):
            fake_module = Mock()
            fake_module.timeout = socket.timeout
            raw_sock = Mock()
            fake_module.create_connection.return_value = raw_sock
            ctx = Mock()
            wrapped = Mock()
            wrapped.do_handshake.side_effect = exc_cls("handshake boom")
            ctx.wrap_socket.return_value = wrapped

            with (
                patch.object(utils, "_set_default_tcpsock_options"),
                pytest.raises(exc_cls, match="handshake boom"),
            ):
                create_tcp_connection(
                    fake_module,
                    ("127.0.0.1", 2181),
                    timeout=1.5,
                    ssl_context=ctx,
                    server_hostname="zk.example",
                )

            wrapped.close.assert_called_once_with()

        # Also verify socket is closed if setting TCP_NODELAY fails.
        fake_module2 = Mock()
        fake_module2.timeout = socket.timeout
        plain_sock = Mock()
        plain_sock.setsockopt.side_effect = OSError("setsockopt failed")
        fake_module2.create_connection.return_value = plain_sock
        with pytest.raises(OSError, match="setsockopt failed"):
            create_tcp_connection(
                fake_module2, ("127.0.0.1", 2181), timeout=1.5
            )
        plain_sock.close.assert_called_once_with()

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

    @pytest.mark.parametrize("kind", ["threading", "gevent", "eventlet"])
    def test_real_loopback_tls_handshake(
        self,
        kind: str,
        loopback_tls_certs: tuple[Path, Path],
    ) -> None:
        if kind == "threading":
            from kazoo.handlers.threading import SequentialThreadingHandler

            handler: Any = SequentialThreadingHandler()
        elif kind == "gevent":
            if sys.platform == "win32":
                pytest.skip("gevent handler tests do not run on windows")
            pytest.importorskip("gevent")
            from kazoo.handlers.gevent import SequentialGeventHandler

            handler = SequentialGeventHandler()
        elif kind == "eventlet":
            if sys.platform == "win32":
                pytest.skip("eventlet handler tests do not run on windows")
            pytest.importorskip("eventlet")
            from kazoo.handlers.eventlet import SequentialEventletHandler

            handler = SequentialEventletHandler()
        else:  # pragma: nocover
            raise ValueError(f"Unknown handler kind: {kind}")

        cert_path, key_path = loopback_tls_certs
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(
            certfile=str(cert_path), keyfile=str(key_path)
        )

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(5.0)
        port = listener.getsockname()[1]

        server_errors: list[BaseException] = []

        def serve_once() -> None:
            try:
                conn, _addr = listener.accept()
                with conn:
                    conn.settimeout(5.0)
                    with server_ctx.wrap_socket(
                        conn, server_side=True
                    ) as tls_conn:
                        data = tls_conn.recv(4)
                        if data == b"ping":
                            tls_conn.sendall(b"pong")
            except BaseException as exc:
                server_errors.append(exc)
            finally:
                listener.close()

        server_thread = threading.Thread(target=serve_once, daemon=True)
        server_thread.start()
        try:
            client_ctx = build_ssl_context(
                TLSConfig(
                    use_ssl=True,
                    ca=str(cert_path),
                    verify_certs=True,
                    check_hostname=True,
                ),
                ssl_context_cls=handler.ssl_context_cls,
            )

            client_sock = handler.create_connection(
                ("127.0.0.1", port),
                timeout=5.0,
                ssl_context=client_ctx,
                server_hostname="localhost",
            )
            try:
                client_sock.sendall(b"ping")
                assert client_sock.recv(4) == b"pong"
            finally:
                client_sock.close()
        finally:
            listener.close()
            server_thread.join(timeout=5.0)

        assert server_errors == []
