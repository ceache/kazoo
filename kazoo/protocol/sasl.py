"""SASL Configuration and Sans-I/O Handshake Stepper for Kazoo."""

from __future__ import annotations

import warnings
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, NoReturn, Protocol

from kazoo.exceptions import (
    AuthFailedError,
    ConfigurationError,
    SASLException,
)

try:
    import puresasl
    import puresasl.client

    PURESASL_AVAILABLE = True
except ImportError:
    PURESASL_AVAILABLE = False

__all__ = (
    "PURESASL_AVAILABLE",
    "SASLClientProtocol",
    "SASLConfig",
    "SASLExchange",
)

_KNOWN_SASL_KEYS: frozenset[str] = frozenset(
    {"mechanism", "service", "username", "password", "principal"}
)


class SASLClientProtocol(Protocol):
    """Structural protocol for puresasl.client.SASLClient."""

    @property
    def complete(self) -> bool: ...

    def process(self, challenge: bytes | None = None) -> bytes | None: ...

    def dispose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class SASLConfig:
    """Immutable SASL configuration normalized from client options.

    Note that ``extra_options`` may carry arbitrary option values passed
    through to ``puresasl``; if any value in ``extra_options`` is unhashable
    (for example a ``dict`` or ``list``), calling ``hash()`` on the
    :class:`SASLConfig` instance raises ``TypeError``.
    """

    mechanism: str
    service: str = "zookeeper"
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    principal: str | None = None
    extra_options: tuple[tuple[str, Any], ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        raw_mechanism: object = self.mechanism
        if not isinstance(raw_mechanism, str) or not raw_mechanism.strip():
            raise ConfigurationError("SASL options must specify a mechanism")
        mechanism = raw_mechanism.strip().upper()
        object.__setattr__(self, "mechanism", mechanism)

        raw_service: object = self.service
        if raw_service is None:
            object.__setattr__(self, "service", "zookeeper")
        elif not isinstance(raw_service, str):
            raise ConfigurationError("SASL service must be a string")
        elif not raw_service.strip():
            raise ConfigurationError("SASL service must not be blank")
        else:
            object.__setattr__(self, "service", raw_service.strip())

        for field_name, value in (
            ("username", self.username),
            ("password", self.password),
            ("principal", self.principal),
        ):
            if value is not None and not isinstance(value, str):
                raise ConfigurationError(f"SASL {field_name} must be a string")

        raw_extra: object = self.extra_options
        if not isinstance(raw_extra, tuple):
            raise ConfigurationError(
                "SASL extra_options must be a tuple of (key, value) pairs"
            )
        for item in raw_extra:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ConfigurationError(
                    "SASL extra_options must be a tuple of (key, value) pairs"
                )
            key, _ = item
            if not isinstance(key, str) or not key.strip():
                raise ConfigurationError(
                    "SASL extra_options keys must be non-empty strings"
                )
            if key == "host":
                raise ConfigurationError(
                    "SASL option 'host' is determined per connection and "
                    "cannot be configured explicitly"
                )
            if key in _KNOWN_SASL_KEYS:
                raise ConfigurationError(
                    f"SASL option {key!r} must be passed as a dedicated "
                    "SASLConfig field"
                )

        has_callback = any(
            k == "callback" and v is not None for k, v in self.extra_options
        )
        if mechanism in ("DIGEST-MD5", "PLAIN") and not has_callback:
            if not self.username:
                raise ConfigurationError(
                    f"SASL mechanism {mechanism} requires a username"
                )
            if self.password is None:
                raise ConfigurationError(
                    f"SASL mechanism {mechanism} requires a password"
                )

    def effective_host(self, host: str) -> str:
        """Return the SASL host parameter expected by ZooKeeper.

        ZooKeeper hardcodes the DIGEST-MD5 domain to ``zk-sasl-md5`` instead
        of using the server hostname (see SecurityUtils.java).
        """
        if self.mechanism == "DIGEST-MD5":
            return "zk-sasl-md5"
        return host

    def to_client_kwargs(self, host: str) -> dict[str, Any]:
        """Build keyword arguments for ``puresasl.client.SASLClient``."""
        kwargs: dict[str, Any] = dict(self.extra_options)
        kwargs["mechanism"] = self.mechanism
        kwargs["service"] = self.service
        kwargs["host"] = self.effective_host(host)
        if self.username is not None:
            kwargs["username"] = self.username
        if self.password is not None:
            kwargs["password"] = self.password
        if self.principal is not None:
            kwargs["principal"] = self.principal
        return kwargs

    @classmethod
    def from_dict(cls, options: Mapping[str, Any]) -> SASLConfig:
        """Construct a :class:`SASLConfig` from a raw options mapping."""
        if not isinstance(options, Mapping):
            raise ConfigurationError("SASL options must be a mapping")
        if "mechanism" not in options:
            raise ConfigurationError("SASL options must specify a mechanism")
        extra = tuple(
            (k, v) for k, v in options.items() if k not in _KNOWN_SASL_KEYS
        )
        kwargs: dict[str, Any] = {
            "mechanism": options["mechanism"],
            "username": options.get("username"),
            "password": options.get("password"),
            "principal": options.get("principal"),
            "extra_options": extra,
        }
        if "service" in options:
            kwargs["service"] = options["service"]
        return cls(**kwargs)

    @classmethod
    def from_client_options(
        cls,
        sasl_options: Mapping[str, Any] | SASLConfig | None,
        auth_data: Iterable[tuple[str, str]] = (),
    ) -> tuple[SASLConfig | None, set[tuple[str, str]]]:
        """Normalize ``sasl_options`` and legacy ``auth_data`` SASL entries."""
        legacy_config: SASLConfig | None = None
        filtered_auth: set[tuple[str, str]] = set()

        for scheme, auth in auth_data:
            if scheme != "sasl":
                filtered_auth.add((scheme, auth))
                continue
            if sasl_options is not None or legacy_config is not None:
                raise ConfigurationError(
                    "Multiple SASL configurations provided"
                )
            warnings.warn(
                "Passing SASL configuration as part of the auth_data is "
                "deprecated, please use the sasl_options configuration "
                "instead",
                DeprecationWarning,
                stacklevel=3,
            )
            username, sep, password = auth.partition(":")
            if not sep:
                raise ConfigurationError(
                    "Legacy SASL auth_data credential must be "
                    "'username:password'"
                )
            legacy_config = cls(
                mechanism="DIGEST-MD5",
                service="zookeeper",
                username=username,
                password=password,
                principal="zk-sasl-md5",
            )

        if legacy_config is not None:
            return legacy_config, filtered_auth
        if sasl_options is None:
            return None, filtered_auth
        if isinstance(sasl_options, SASLConfig):
            return sasl_options, filtered_auth
        return cls.from_dict(sasl_options), filtered_auth


def _normalize_sasl_error(
    exc: Exception, default_message: str
) -> AuthFailedError | SASLException | None:
    """Map underlying puresasl/kerberos errors to Kazoo SASL exceptions.

    Returns ``None`` if ``exc`` is already a ``SASLException`` or
    ``AuthFailedError`` and should be re-raised as-is.
    """
    if isinstance(exc, (SASLException, AuthFailedError)):
        return None
    detail = str(exc)
    if PURESASL_AVAILABLE:
        if isinstance(exc, puresasl.SASLProtocolException):
            msg = f"protocol error: {detail}" if detail else "protocol error"
            return AuthFailedError(msg)
        if isinstance(exc, puresasl.SASLError):
            msg = f"library error: {detail}" if detail else "library error"
            return SASLException(msg)
    msg = f"{default_message}: {detail}" if detail else default_message
    return SASLException(msg)


def _reraise_sasl_error(exc: Exception, default_message: str) -> NoReturn:
    """Normalize *exc* and re-raise it as an AuthFailedError/SASLException."""
    normalized = _normalize_sasl_error(exc, default_message)
    if normalized is None:
        raise exc
    raise normalized from exc


class SASLExchange:
    """Sans-I/O driver for a single SASL challenge-response exchange."""

    __slots__ = ("config", "_sasl_cli")

    def __init__(
        self,
        config: SASLConfig | Mapping[str, Any],
        host: str,
        client_factory: Callable[..., SASLClientProtocol] | None = None,
    ) -> None:
        sasl_cfg = (
            config
            if isinstance(config, SASLConfig)
            else SASLConfig.from_dict(config)
        )
        self.config = sasl_cfg
        kwargs = sasl_cfg.to_client_kwargs(host)
        if client_factory is None and not PURESASL_AVAILABLE:
            raise SASLException("Missing SASL support")
        try:
            if client_factory is not None:
                self._sasl_cli: SASLClientProtocol = client_factory(**kwargs)
            else:
                self._sasl_cli = puresasl.client.SASLClient(  # type: ignore[no-untyped-call]
                    **kwargs
                )
        except Exception as exc:
            _reraise_sasl_error(exc, "SASL init failed")

    @property
    def is_complete(self) -> bool:
        """Return whether the SASL exchange has completed."""
        try:
            return bool(self._sasl_cli.complete)
        except Exception as exc:
            _reraise_sasl_error(exc, "SASL step failed")

    def next_token(self, challenge: bytes | None = None) -> bytes | None:
        """Process a server challenge and return the next token to send.

        Returns ``None`` if the SASL exchange is complete and no further
        token needs to be transmitted.
        """
        try:
            if self.is_complete:
                return None
            response = self._sasl_cli.process(challenge=challenge)
            if bool(self._sasl_cli.complete) and not response:
                return None
            if response is None:
                return b""
            return bytes(response)
        except Exception as exc:
            _reraise_sasl_error(exc, "SASL step failed")

    def dispose(self) -> None:
        """Dispose of sensitive credential material in the SASL client."""
        try:
            self._sasl_cli.dispose()
        except Exception:
            pass
