"""Typed TLS configuration and SSLContext construction for ZooKeeper."""

from __future__ import annotations

import os
import ssl
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class TLSConfig:
    """Typed TLS configuration for ZooKeeper client connections."""

    use_ssl: bool = False
    ca: str | None = None
    certfile: str | None = None
    keyfile: str | None = None
    keyfile_password: str | None = field(default=None, repr=False)
    verify_certs: bool = True
    check_hostname: bool = False
    options: ssl.Options | int | None = None
    ciphers: str | None = None

    def _validate(self) -> None:
        if self.check_hostname and not self.verify_certs:
            raise ValueError(
                "verify_certs must be True when check_hostname is True"
            )
        if self.keyfile and not self.certfile:
            raise ValueError("certfile must be provided when keyfile is set")

    def __post_init__(self) -> None:
        if self.use_ssl:
            self._validate()


def build_ssl_context(
    config: TLSConfig,
    ssl_context_cls: type[ssl.SSLContext] = ssl.SSLContext,
) -> ssl.SSLContext:
    """Construct an :class:`ssl.SSLContext` from a :class:`TLSConfig`."""
    config._validate()
    # Disallow SSLv2 and SSLv3 (requiring TLSv1.0+) and OR in custom options
    # without clobbering stdlib defaults.
    context = ssl_context_cls(ssl.PROTOCOL_TLS_CLIENT)
    opts = ssl.OP_NO_SSLv2 | ssl.OP_NO_SSLv3
    if config.options is not None:
        opts |= config.options
    context.options |= opts

    if config.ciphers:
        context.set_ciphers(config.ciphers)

    if config.verify_certs:
        context.verify_mode = ssl.CERT_REQUIRED
        context.check_hostname = config.check_hostname
    else:
        # check_hostname must be set to False prior to setting verify_mode to
        # CERT_NONE.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    if config.verify_certs and not config.ca:
        # Load default OS CA certs only when verifying without a private CA.
        context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    if config.ca:
        context.load_verify_locations(config.ca)
    if config.certfile:
        context.load_cert_chain(
            certfile=config.certfile,
            keyfile=config.keyfile,
            password=config.keyfile_password,
        )
    return context


class SSLContextCache:
    """Cache an :class:`ssl.SSLContext` keyed by config and TLS file stamps."""

    __slots__ = ("_cached",)

    def __init__(self) -> None:
        self._cached: (
            tuple[
                TLSConfig,
                tuple[tuple[int, int, int] | None, ...],
                type[ssl.SSLContext],
                ssl.SSLContext,
            ]
            | None
        ) = None

    @staticmethod
    def _file_stamps(
        cfg: TLSConfig,
    ) -> tuple[tuple[int, int, int] | None, ...]:
        """Return ``(st_mtime_ns, st_ino, st_size)`` stamps for TLS files."""
        stamps: list[tuple[int, int, int] | None] = []
        for path in (cfg.ca, cfg.certfile, cfg.keyfile):
            if not path:
                stamps.append(None)
                continue
            try:
                st = os.stat(path)
                stamps.append((st.st_mtime_ns, st.st_ino, st.st_size))
            except OSError:
                stamps.append(None)
        return tuple(stamps)

    def get(
        self,
        cfg: TLSConfig,
        *,
        ssl_context_cls: type[ssl.SSLContext] = ssl.SSLContext,
    ) -> ssl.SSLContext:
        """Return a cached context, rebuilding on config or file changes."""
        stamps = self._file_stamps(cfg)
        cached = self._cached
        if (
            cached is not None
            and cached[0] == cfg
            and cached[1] == stamps
            and cached[2] is ssl_context_cls
        ):
            return cached[3]
        ctx = build_ssl_context(cfg, ssl_context_cls=ssl_context_cls)
        self._cached = (cfg, stamps, ssl_context_cls, ctx)
        return ctx


__all__ = (
    "SSLContextCache",
    "TLSConfig",
    "build_ssl_context",
)
