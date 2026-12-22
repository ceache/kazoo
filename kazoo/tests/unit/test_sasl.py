from __future__ import annotations

import dataclasses
import importlib
import inspect
import pkgutil
import re
from types import SimpleNamespace
from typing import Any

import pytest

import kazoo.protocol
from kazoo.exceptions import (
    AuthFailedError,
    ConfigurationError,
    SASLException,
)
from kazoo.protocol import sasl as sasl_mod
from kazoo.protocol.sasl import SASLConfig, SASLExchange

_SENSITIVE_FIELD_RE = re.compile(
    r"pass|secret|token|auth|challenge|cred|option", re.IGNORECASE
)
# Non-secret metadata/flag fields in kazoo.protocol whose names match the
# sensitive-field regex but carry no credentials or opaque user options.
_NON_SECRET_REPR_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("Auth", "auth_type"),
        ("TLSConfig", "options"),
    }
)


class _FakeSASLError(Exception):
    pass


class _FakeSASLProtocolException(_FakeSASLError):
    pass


_FAKE_PURESASL = SimpleNamespace(
    SASLError=_FakeSASLError,
    SASLProtocolException=_FakeSASLProtocolException,
)


class TestProtocolSensitiveReprGuard:
    def test_sasl_config_extra_options_redacted_in_repr(self) -> None:
        cfg = SASLConfig.from_dict(
            {
                "mechanism": "GSSAPI",
                "keytab": "/secure/krb5.keytab",
                "custom_token": "top-secret-token",
            }
        )
        rendered = repr(cfg)
        assert "extra_options" not in rendered
        assert "krb5.keytab" not in rendered
        assert "top-secret-token" not in rendered
        assert dict(cfg.extra_options) == {
            "keytab": "/secure/krb5.keytab",
            "custom_token": "top-secret-token",
        }

    def test_all_protocol_dataclasses_redact_sensitive_fields(self) -> None:
        """All kazoo.protocol dataclass secret/option fields set repr=False."""
        seen_dataclasses: set[type[Any]] = set()
        for mod_info in pkgutil.walk_packages(
            kazoo.protocol.__path__, prefix=f"{kazoo.protocol.__name__}."
        ):
            module = importlib.import_module(mod_info.name)
            for _, obj in inspect.getmembers(module, inspect.isclass):
                if (
                    obj.__module__ == module.__name__
                    and dataclasses.is_dataclass(obj)
                ):
                    seen_dataclasses.add(obj)

        assert seen_dataclasses, "Expected dataclasses in kazoo.protocol"

        exposed: list[str] = []
        matched_allowlist: set[tuple[str, str]] = set()
        for cls in sorted(
            seen_dataclasses, key=lambda c: (c.__module__, c.__qualname__)
        ):
            for fld in dataclasses.fields(cls):
                if not _SENSITIVE_FIELD_RE.search(fld.name):
                    continue
                key = (cls.__name__, fld.name)
                if key in _NON_SECRET_REPR_ALLOWLIST:
                    matched_allowlist.add(key)
                    continue
                if fld.repr:
                    exposed.append(
                        f"{cls.__module__}.{cls.__name__}.{fld.name}"
                    )

        assert exposed == [], (
            "Sensitive dataclass fields must set repr=False: "
            + ", ".join(exposed)
        )
        assert matched_allowlist == _NON_SECRET_REPR_ALLOWLIST


class TestSASLConfigValidation:
    @pytest.mark.parametrize(
        "bad_options", ["DIGEST-MD5", 123, ["a"], object()]
    )
    def test_from_dict_rejects_non_mapping(self, bad_options: Any) -> None:
        with pytest.raises(ConfigurationError, match="must be a mapping"):
            SASLConfig.from_dict(bad_options)
        with pytest.raises(ConfigurationError, match="must be a mapping"):
            SASLConfig.from_client_options(bad_options)

    @pytest.mark.parametrize("blank_service", ["", "   ", "\t\n"])
    def test_rejects_blank_service(self, blank_service: str) -> None:
        with pytest.raises(ConfigurationError, match="must not be blank"):
            SASLConfig(mechanism="GSSAPI", service=blank_service)
        with pytest.raises(ConfigurationError, match="must not be blank"):
            SASLConfig.from_dict(
                {"mechanism": "GSSAPI", "service": blank_service}
            )

    def test_from_dict_uses_class_default_service_when_omitted_or_none(
        self,
    ) -> None:
        cfg_omitted = SASLConfig.from_dict({"mechanism": "GSSAPI"})
        assert cfg_omitted.service == "zookeeper"

        cfg_none = SASLConfig.from_dict(
            {"mechanism": "GSSAPI", "service": None}
        )
        assert cfg_none.service == "zookeeper"

        cfg_custom = SASLConfig.from_dict(
            {"mechanism": "GSSAPI", "service": "myzk"}
        )
        assert cfg_custom.service == "myzk"

    @pytest.mark.parametrize(
        ("field_name", "bad_value"),
        [
            ("username", 123),
            ("username", b"alice"),
            ("password", 456),
            ("password", b"secret"),
            ("principal", 789),
            ("principal", b"client@EXAMPLE.COM"),
        ],
    )
    def test_rejects_non_string_credentials(
        self, field_name: str, bad_value: Any
    ) -> None:
        kwargs: dict[str, Any] = {
            "mechanism": "DIGEST-MD5",
            "username": "alice",
            "password": "secret",
            field_name: bad_value,
        }
        with pytest.raises(
            ConfigurationError, match=f"SASL {field_name} must be a string"
        ):
            SASLConfig(**kwargs)
        with pytest.raises(
            ConfigurationError, match=f"SASL {field_name} must be a string"
        ):
            SASLConfig.from_dict(kwargs)

    def test_rejects_explicit_host_option(self) -> None:
        with pytest.raises(ConfigurationError, match="'host'"):
            SASLConfig.from_dict({"mechanism": "GSSAPI", "host": "zk.example"})
        with pytest.raises(ConfigurationError, match="'host'"):
            SASLConfig(
                mechanism="GSSAPI",
                extra_options=(("host", "zk.example"),),
            )

    def test_strips_service_whitespace(self) -> None:
        cfg = SASLConfig(mechanism="GSSAPI", service="  myzk \t")
        assert cfg.service == "myzk"
        assert cfg.to_client_kwargs("zk1")["service"] == "myzk"

        cfg2 = SASLConfig.from_dict(
            {"mechanism": "GSSAPI", "service": "  zk-svc "}
        )
        assert cfg2.service == "zk-svc"

    @pytest.mark.parametrize(
        "smuggled_key",
        ["mechanism", "service", "username", "password", "principal"],
    )
    def test_rejects_known_keys_smuggled_in_extra_options(
        self, smuggled_key: str
    ) -> None:
        with pytest.raises(
            ConfigurationError,
            match=f"SASL option '{smuggled_key}' must be passed",
        ):
            SASLConfig(
                mechanism="GSSAPI",
                extra_options=((smuggled_key, 123),),
            )

    @pytest.mark.parametrize(
        "bad_extra",
        [
            {"k": "v"},
            [("k", "v")],
            "ab",
            (("only_one",),),
            (("a", 1, 2),),
            ("ab",),
            ((123, "val"),),
            (("", "val"),),
            (("   ", "val"),),
        ],
    )
    def test_rejects_malformed_extra_options(self, bad_extra: Any) -> None:
        with pytest.raises(ConfigurationError):
            SASLConfig(mechanism="GSSAPI", extra_options=bad_extra)


class TestSASLExchangeIsCompleteErrorHandling:
    @pytest.mark.parametrize(
        ("raised", "expected_type", "expected_match"),
        [
            (
                _FakeSASLProtocolException("bad state"),
                AuthFailedError,
                "protocol error: bad state",
            ),
            (
                _FakeSASLError("lib boom"),
                SASLException,
                "library error: lib boom",
            ),
            (
                RuntimeError("complete failed"),
                SASLException,
                "SASL step failed: complete failed",
            ),
        ],
    )
    def test_next_token_normalizes_error_from_is_complete(
        self,
        monkeypatch: pytest.MonkeyPatch,
        raised: Exception,
        expected_type: type[Exception],
        expected_match: str,
    ) -> None:
        class BrokenCompleteClient:
            @property
            def complete(self) -> bool:
                raise raised

            def process(self, challenge: bytes | None = None) -> bytes | None:
                raise AssertionError("process() should not be called")

            def dispose(self) -> None:
                pass

        monkeypatch.setattr(sasl_mod, "PURESASL_AVAILABLE", True)
        monkeypatch.setattr(
            sasl_mod, "puresasl", _FAKE_PURESASL, raising=False
        )
        ex = SASLExchange(
            SASLConfig(mechanism="GSSAPI"),
            "127.0.0.1",
            client_factory=lambda **kw: BrokenCompleteClient(),
        )
        with pytest.raises(expected_type, match=expected_match) as exc_info:
            ex.next_token()
        assert exc_info.value.__cause__ is raised

    @pytest.mark.parametrize(
        ("raised", "expected_type", "expected_match"),
        [
            (
                _FakeSASLProtocolException("bad mech"),
                AuthFailedError,
                "protocol error: bad mech",
            ),
            (
                _FakeSASLError("gssapi err"),
                SASLException,
                "library error: gssapi err",
            ),
            (
                RuntimeError("complete failed"),
                SASLException,
                "SASL step failed: complete failed",
            ),
        ],
    )
    def test_is_complete_normalizes_errors(
        self,
        monkeypatch: pytest.MonkeyPatch,
        raised: Exception,
        expected_type: type[Exception],
        expected_match: str,
    ) -> None:
        class BrokenCompleteClient:
            @property
            def complete(self) -> bool:
                raise raised

            def process(self, challenge: bytes | None = None) -> bytes | None:
                raise AssertionError("process() should not be called")

            def dispose(self) -> None:
                pass

        monkeypatch.setattr(sasl_mod, "PURESASL_AVAILABLE", True)
        monkeypatch.setattr(
            sasl_mod, "puresasl", _FAKE_PURESASL, raising=False
        )
        ex = SASLExchange(
            SASLConfig(mechanism="GSSAPI"),
            "127.0.0.1",
            client_factory=lambda **kw: BrokenCompleteClient(),
        )
        with pytest.raises(expected_type, match=expected_match) as exc_info:
            _ = ex.is_complete
        assert exc_info.value.__cause__ is raised
