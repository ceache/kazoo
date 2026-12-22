from __future__ import annotations

import ssl
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

import pytest

from kazoo.client import KazooClient
from kazoo.protocol.tls import TLSConfig, build_ssl_context


class TestTLSConfig:
    def test_defaults_and_immutability(self) -> None:
        cfg = TLSConfig()
        assert cfg.use_ssl is False
        assert cfg.ca is None
        assert cfg.certfile is None
        assert cfg.keyfile is None
        assert cfg.keyfile_password is None
        assert cfg.verify_certs is True
        assert cfg.check_hostname is False
        assert cfg.options is None
        assert cfg.ciphers is None
        with pytest.raises(FrozenInstanceError):
            cfg.use_ssl = True  # type: ignore[misc]

    def test_keyfile_password_redacted_in_repr(self) -> None:
        cfg = TLSConfig(use_ssl=True, keyfile_password="super-secret-pw")
        rendered = repr(cfg)
        assert "super-secret-pw" not in rendered
        assert "keyfile_password" not in rendered

    def test_validation_rejects_check_hostname_without_verify(self) -> None:
        with pytest.raises(ValueError, match="verify_certs must be True"):
            TLSConfig(use_ssl=True, verify_certs=False, check_hostname=True)

        # When use_ssl=False, TLSConfig allows inactive defaults/combinations,
        # while build_ssl_context still enforces the invariant.
        inactive_cfg = TLSConfig(
            use_ssl=False, verify_certs=False, check_hostname=True
        )
        with pytest.raises(ValueError, match="verify_certs must be True"):
            build_ssl_context(inactive_cfg)

    def test_validation_rejects_orphan_keyfile(self) -> None:
        with pytest.raises(
            ValueError, match="certfile must be provided when keyfile is set"
        ):
            TLSConfig(use_ssl=True, keyfile="/fake/key.pem")

        with pytest.raises(
            ValueError, match="certfile must be provided when keyfile is set"
        ):
            KazooClient(
                hosts="127.0.0.1:2181",
                use_ssl=True,
                keyfile="/fake/key.pem",
            )

        inactive_cfg = TLSConfig(use_ssl=False, keyfile="/fake/key.pem")
        with pytest.raises(
            ValueError, match="certfile must be provided when keyfile is set"
        ):
            build_ssl_context(inactive_cfg)

    def test_build_ssl_context_validates_before_allocating_context(
        self,
    ) -> None:
        called = False

        class TrackingSSLContext(ssl.SSLContext):
            def __new__(
                cls, *args: object, **kwargs: object
            ) -> ssl.SSLContext:
                nonlocal called
                called = True
                return super().__new__(cls, *args, **kwargs)  # type: ignore[arg-type]

        for bad_cfg in (
            TLSConfig(use_ssl=False, verify_certs=False, check_hostname=True),
            TLSConfig(use_ssl=False, keyfile="/fake/key.pem"),
        ):
            called = False
            with pytest.raises(ValueError):
                build_ssl_context(bad_cfg, ssl_context_cls=TrackingSSLContext)
            assert called is False

    def test_client_init_validates_tls_config_eagerly(self) -> None:
        with pytest.raises(ValueError, match="verify_certs must be True"):
            KazooClient(
                hosts="127.0.0.1:2181",
                use_ssl=True,
                verify_certs=False,
                check_hostname=True,
            )

        client = KazooClient(
            hosts="127.0.0.1:2181",
            use_ssl=True,
            ca="/tmp/ca.pem",
            certfile="/tmp/cert.pem",
            keyfile="/tmp/key.pem",
            keyfile_password="secret",
            verify_certs=True,
            check_hostname=True,
        )
        assert client.tls_config == TLSConfig(
            use_ssl=True,
            ca="/tmp/ca.pem",
            certfile="/tmp/cert.pem",
            keyfile="/tmp/key.pem",
            keyfile_password="secret",
            verify_certs=True,
            check_hostname=True,
        )


class TestBuildSSLContext:
    def test_default_options_and_verify_required(self) -> None:
        ctx = build_ssl_context(TLSConfig(use_ssl=True))
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is False
        assert (ctx.options & ssl.OP_NO_SSLv2) == ssl.OP_NO_SSLv2
        assert (ctx.options & ssl.OP_NO_SSLv3) == ssl.OP_NO_SSLv3

    def test_verify_certs_false_and_check_hostname_true(self) -> None:
        ctx_no_verify = build_ssl_context(
            TLSConfig(use_ssl=True, verify_certs=False, check_hostname=False)
        )
        assert ctx_no_verify.verify_mode == ssl.CERT_NONE
        assert ctx_no_verify.check_hostname is False

        ctx_check = build_ssl_context(
            TLSConfig(use_ssl=True, verify_certs=True, check_hostname=True)
        )
        assert ctx_check.verify_mode == ssl.CERT_REQUIRED
        assert ctx_check.check_hostname is True

    def test_custom_options_ciphers_ca_and_cert_chain(self) -> None:
        custom_opts = ssl.OP_NO_COMPRESSION
        cfg = TLSConfig(
            use_ssl=True,
            ca="/fake/ca.pem",
            certfile="/fake/cert.pem",
            keyfile="/fake/key.pem",
            keyfile_password="pw",
            options=custom_opts,
            ciphers="HIGH:!aNULL",
        )
        with (
            patch.object(
                ssl.SSLContext, "load_default_certs"
            ) as mock_defaults,
            patch.object(ssl.SSLContext, "set_ciphers") as mock_ciphers,
            patch.object(ssl.SSLContext, "load_verify_locations") as mock_ca,
            patch.object(ssl.SSLContext, "load_cert_chain") as mock_chain,
        ):
            ctx = build_ssl_context(cfg)
            assert bool(ctx.options & ssl.OP_NO_COMPRESSION)
            assert (ctx.options & ssl.OP_NO_SSLv2) == ssl.OP_NO_SSLv2
            assert (ctx.options & ssl.OP_NO_SSLv3) == ssl.OP_NO_SSLv3
            mock_defaults.assert_not_called()
            mock_ciphers.assert_called_once_with("HIGH:!aNULL")
            mock_ca.assert_called_once_with("/fake/ca.pem")
            mock_chain.assert_called_once_with(
                certfile="/fake/cert.pem",
                keyfile="/fake/key.pem",
                password="pw",
            )

    def test_combined_pem_certfile_without_keyfile_loads_cert_chain(
        self,
    ) -> None:
        cfg = TLSConfig(
            use_ssl=True,
            certfile="/fake/combined.pem",
            keyfile_password="pw",
            verify_certs=False,
        )
        with patch.object(ssl.SSLContext, "load_cert_chain") as mock_chain:
            build_ssl_context(cfg)
            mock_chain.assert_called_once_with(
                certfile="/fake/combined.pem",
                keyfile=None,
                password="pw",
            )

    def test_default_ca_loading_narrowed_for_private_ca_and_no_verify(
        self,
    ) -> None:
        # 1. Default verify_certs=True without ca loads OS default roots.
        with patch.object(
            ssl.SSLContext, "load_default_certs"
        ) as mock_defaults:
            build_ssl_context(TLSConfig(use_ssl=True, verify_certs=True))
            mock_defaults.assert_called_once_with(ssl.Purpose.SERVER_AUTH)

        # 2. Private ca narrows trust away from OS roots.
        with (
            patch.object(
                ssl.SSLContext, "load_default_certs"
            ) as mock_defaults,
            patch.object(ssl.SSLContext, "load_verify_locations") as mock_ca,
        ):
            build_ssl_context(
                TLSConfig(use_ssl=True, verify_certs=True, ca="/private/ca")
            )
            mock_defaults.assert_not_called()
            mock_ca.assert_called_once_with("/private/ca")

        # 3. verify_certs=False skips loading OS roots.
        with patch.object(
            ssl.SSLContext, "load_default_certs"
        ) as mock_defaults:
            build_ssl_context(TLSConfig(use_ssl=True, verify_certs=False))
            mock_defaults.assert_not_called()

    def test_build_ssl_context_uses_custom_ssl_context_cls(self) -> None:
        class CustomSSLContext(ssl.SSLContext):
            pass

        ctx = build_ssl_context(
            TLSConfig(use_ssl=True, verify_certs=False),
            ssl_context_cls=CustomSSLContext,
        )
        assert type(ctx) is CustomSSLContext

    def test_client_tls_config_dynamic_and_ssl_context_cached(self) -> None:
        """tls_config reflects mutations; SSLContext is cached."""
        client = KazooClient(
            hosts="127.0.0.1:2181",
            use_ssl=True,
            verify_certs=True,
            check_hostname=False,
        )
        with patch(
            "kazoo.protocol.tls.build_ssl_context", wraps=build_ssl_context
        ) as spy_build:
            ctx1 = client._get_ssl_context()
            ctx2 = client._get_ssl_context()
            assert ctx1 is not None
            assert ctx1 is ctx2
            assert spy_build.call_count == 1

            # Mutating a TLS attribute updates tls_config and rebuilds cache.
            client.verify_certs = False
            assert client.tls_config.verify_certs is False
            ctx3 = client._get_ssl_context()
            assert ctx3 is not None
            assert ctx3 is not ctx1
            assert ctx3.verify_mode == ssl.CERT_NONE
            assert spy_build.call_count == 2

            # Disabling use_ssl returns None without calling build_ssl_context.
            client.use_ssl = False
            assert client._get_ssl_context() is None
            assert spy_build.call_count == 2

    def test_create_tcp_connection_reuses_supplied_ssl_context(self) -> None:
        """create_tcp_connection reuses supplied ssl_context."""
        import socket
        from unittest.mock import Mock

        from kazoo.handlers import utils as handlers_utils
        from kazoo.handlers.utils import create_tcp_connection

        assert not hasattr(handlers_utils, "build_ssl_context")
        prebuilt = build_ssl_context(TLSConfig(use_ssl=True))
        raw_sock = Mock()
        wrapped = Mock()
        with (
            patch(
                "socket.create_connection", return_value=raw_sock
            ) as mock_connect,
            patch("kazoo.handlers.utils._set_default_tcpsock_options"),
            patch.object(
                prebuilt, "wrap_socket", return_value=wrapped
            ) as mock_wrap,
        ):
            sock = create_tcp_connection(
                socket,
                ("127.0.0.1", 2181),
                timeout=1.0,
                ssl_context=prebuilt,
                server_hostname="zk.example",
            )
            assert sock is wrapped
            mock_connect.assert_called_once()
            assert mock_connect.call_args.args[0] == ("127.0.0.1", 2181)
            mock_wrap.assert_called_once_with(
                raw_sock,
                server_hostname="zk.example",
                do_handshake_on_connect=False,
            )
            wrapped.do_handshake.assert_called_once_with()

    def test_client_ssl_context_uses_handler_ssl_context_cls(self) -> None:
        client = KazooClient(
            hosts="127.0.0.1:2181", use_ssl=True, verify_certs=False
        )
        ctx = client._get_ssl_context()
        assert type(ctx) is ssl.SSLContext

        try:
            import gevent.ssl

            from kazoo.handlers.gevent import SequentialGeventHandler
        except ImportError:
            pass
        else:
            g_client = KazooClient(
                hosts="127.0.0.1:2181",
                handler=SequentialGeventHandler(),
                use_ssl=True,
                verify_certs=False,
            )
            g_ctx = g_client._get_ssl_context()
            assert type(g_ctx) is gevent.ssl.SSLContext

        try:
            from eventlet.green import ssl as green_ssl

            from kazoo.handlers.eventlet import SequentialEventletHandler
        except ImportError:
            pass
        else:
            e_client = KazooClient(
                hosts="127.0.0.1:2181",
                handler=SequentialEventletHandler(),
                use_ssl=True,
                verify_certs=False,
            )
            e_ctx = e_client._get_ssl_context()
            assert type(e_ctx) is green_ssl.GreenSSLContext

    def test_client_ssl_context_reloads_when_cert_or_ca_rotates(
        self, tmp_path: Path
    ) -> None:
        """Rewriting or replacing TLS files invalidates the cache."""
        import os

        ca_file = tmp_path / "ca.pem"
        ca_file.write_text("v1")
        client = KazooClient(
            hosts="127.0.0.1:2181",
            use_ssl=True,
            ca=str(ca_file),
            verify_certs=True,
            check_hostname=False,
        )
        built: list[ssl.SSLContext] = []

        def fake_build(
            cfg: TLSConfig,
            ssl_context_cls: type[ssl.SSLContext] = ssl.SSLContext,
        ) -> ssl.SSLContext:
            ctx = ssl_context_cls(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            built.append(ctx)
            return ctx

        with patch(
            "kazoo.protocol.tls.build_ssl_context", side_effect=fake_build
        ):
            ctx1 = client._get_ssl_context()
            ctx2 = client._get_ssl_context()
            assert ctx1 is ctx2
            assert len(built) == 1

            # Rewrite in place and advance mtime_ns deterministically.
            ca_file.write_text("v2")
            st = os.stat(ca_file)
            os.utime(ca_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            ctx3 = client._get_ssl_context()
            assert ctx3 is not ctx1
            assert len(built) == 2

            # Size change with identical mtime_ns and inode also invalidates.
            st_before = os.stat(ca_file)
            ca_file.write_text("v2-longer")
            os.utime(
                ca_file, ns=(st_before.st_atime_ns, st_before.st_mtime_ns)
            )
            ctx_resized = client._get_ssl_context()
            assert ctx_resized is not ctx3
            assert len(built) == 3

            # Atomic rename rotation (new inode) also invalidates cache.
            tmp_ca = tmp_path / "ca.pem.new"
            tmp_ca.write_text("v3")
            os.replace(tmp_ca, ca_file)
            ctx4 = client._get_ssl_context()
            assert ctx4 is not ctx_resized
            assert len(built) == 4

    def test_ssl_context_cache_invalidates_on_context_class_change(
        self,
    ) -> None:
        from kazoo.protocol.tls import SSLContextCache

        class _AltSSLContext(ssl.SSLContext):
            pass

        cache = SSLContextCache()
        cfg = TLSConfig(use_ssl=True, verify_certs=False)
        ctx1 = cache.get(cfg, ssl_context_cls=ssl.SSLContext)
        ctx2 = cache.get(cfg, ssl_context_cls=ssl.SSLContext)
        ctx3 = cache.get(cfg, ssl_context_cls=_AltSSLContext)
        assert ctx1 is ctx2
        assert type(ctx3) is _AltSSLContext
        assert ctx3 is not ctx1
