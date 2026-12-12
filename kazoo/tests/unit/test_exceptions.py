from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType


class TestExceptions:
    def _get(self) -> ModuleType:
        from kazoo import exceptions

        return exceptions

    def test_backwards_alias(self) -> None:
        module = self._get()
        assert hasattr(module, "NoNodeException")
        assert module.NoNodeException is module.NoNodeError

    def test_exceptions_code(self) -> None:
        module = self._get()
        exc_8 = module.EXCEPTIONS[-8]
        assert isinstance(exc_8(), module.BadArgumentsError)

    def test_invalid_code(self) -> None:
        module = self._get()
        with pytest.raises(RuntimeError):
            module.EXCEPTIONS.__getitem__(666)

    def test_exceptions_construction(self) -> None:
        module = self._get()
        exc = module.EXCEPTIONS[-101]()
        assert type(exc) is module.NoNodeError
        assert exc.args == ()

    def test_zookeeper_error_base_code_default(self) -> None:
        module = self._get()
        assert module.ZookeeperError.code is None
        assert module.ZookeeperError().code is None
        assert module.NoNodeError.code == -101
        assert module.NoNodeError().code == -101

    def test_kazoo_timeout_error_hierarchy_and_no_handler_aliases(
        self,
    ) -> None:
        from kazoo.handlers import threading as threading_handler

        module = self._get()
        assert issubclass(module.KazooTimeoutError, module.KazooException)
        assert issubclass(module.KazooTimeoutError, TimeoutError)
        assert str(module.KazooTimeoutError()) == ""
        assert str(module.KazooTimeoutError("timed out")) == "timed out"
        assert not hasattr(threading_handler, "KazooTimeoutError")

    def test_error_for_code_known_and_unknown(self) -> None:
        module = self._get()
        err = module._error_for_code(-101)
        assert type(err) is module.NoNodeError

        unknown = module._error_for_code(99999)
        assert type(unknown) is module.SystemZookeeperError
        assert str(unknown) == "Unknown error code: 99999"
        assert 99999 not in module.EXCEPTIONS

    def test_invalid_state_transition_error_pickle_roundtrip(self) -> None:
        import pickle

        module = self._get()
        err = module.InvalidStateTransitionError(
            "Connected", "UnexpectedEvent"
        )
        restored = pickle.loads(pickle.dumps(err))
        assert isinstance(restored, module.InvalidStateTransitionError)
        assert restored.state == "Connected"
        assert restored.event == "UnexpectedEvent"
        assert str(restored) == str(err)
