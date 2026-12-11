from __future__ import annotations

import socket
import threading
from typing import Any
from unittest.mock import Mock

import pytest

from kazoo.exceptions import KazooTimeoutError
from kazoo.handlers.threading import AsyncResult, SequentialThreadingHandler
from kazoo.handlers.utils import create_tcp_socket


class TestThreadingHandler:
    def _makeOne(self, *args: Any) -> SequentialThreadingHandler:
        return SequentialThreadingHandler(*args)

    def _getAsync(self) -> type[AsyncResult]:
        return AsyncResult

    def test_proper_threading(self) -> None:
        h = self._makeOne()
        h.start()
        try:
            assert isinstance(h.event_object(), threading.Event)
        finally:
            h.stop()

    def test_matching_async(self) -> None:
        h = self._makeOne()
        h.start()
        try:
            async_result = self._getAsync()
            assert isinstance(h.async_result(), async_result)
        finally:
            h.stop()

    def test_exception_raising(self) -> None:
        h = self._makeOne()
        assert not hasattr(h, "timeout_exception")

        with pytest.raises(KazooTimeoutError):
            raise KazooTimeoutError("This is a timeout")

    def test_double_start_stop(self) -> None:
        h = self._makeOne()
        h.start()
        assert h._running is True
        h.start()
        h.stop()
        h.stop()
        assert h._running is False

    def test_huge_file_descriptor(self) -> None:
        try:
            import resource
        except ImportError:
            pytest.skip("resource module unavailable on this platform")
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = 4096
        raised = False
        if soft < target:
            if hard != resource.RLIM_INFINITY and hard < target:
                pytest.skip("hard fd limit too low")
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
                raised = True
            except (OSError, ValueError):
                pytest.skip("couldn't raise fd limit high enough")
        fd = 0
        socks = []
        h = self._makeOne()
        try:
            while fd < 4000:
                sock = create_tcp_socket(socket)
                fd = sock.fileno()
                socks.append(sock)
            h.start()
            h.select(socks, [], [], 0)
        finally:
            h.stop()
            for sock in socks:
                sock.close()
            if raised:
                resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


class TestThreadingAsync:
    def _makeOne(self, *args: Any) -> AsyncResult:
        return AsyncResult(*args)

    def _makeHandler(self) -> SequentialThreadingHandler:
        return SequentialThreadingHandler()

    def test_ready(self) -> None:
        mock_handler = Mock()
        async_result = self._makeOne(mock_handler)

        assert async_result.ready() is False
        async_result.set("val")
        assert async_result.ready() is True
        assert async_result.successful() is True
        assert async_result.exception is None

    def test_callback_queued(self) -> None:
        mock_handler = Mock(spec=SequentialThreadingHandler)
        async_result = self._makeOne(mock_handler)

        async_result.rawlink(lambda a: a)
        async_result.set("val")

        assert mock_handler._enqueue_completions.called

    def test_set_exception(self) -> None:
        mock_handler = Mock(spec=SequentialThreadingHandler)
        async_result = self._makeOne(mock_handler)
        async_result.rawlink(lambda a: a)
        async_result.set_exception(ImportError("Error occurred"))

        assert isinstance(async_result.exception, ImportError)
        assert mock_handler._enqueue_completions.called

    def test_get_wait_while_setting(self) -> None:
        mock_handler = Mock()
        async_result = self._makeOne(mock_handler)

        lst = []
        bv = threading.Event()
        cv = threading.Event()

        def wait_for_val() -> None:
            bv.set()
            val = async_result.get()
            lst.append(val)
            cv.set()

        th = threading.Thread(target=wait_for_val)
        th.start()
        bv.wait()

        async_result.set("fred")
        cv.wait()
        assert lst == ["fred"]
        th.join()

    def test_get_with_nowait(self) -> None:
        mock_handler = Mock()
        async_result = self._makeOne(mock_handler)

        with pytest.raises(KazooTimeoutError):
            async_result.get(block=False)

        with pytest.raises(KazooTimeoutError):
            async_result.get_nowait()

    def test_get_with_exception(self) -> None:
        mock_handler = Mock()
        async_result = self._makeOne(mock_handler)

        lst = []
        bv = threading.Event()
        cv = threading.Event()

        def wait_for_val() -> None:
            bv.set()
            try:
                val = async_result.get()
            except ImportError:
                lst.append("oops")
            else:
                lst.append(val)
            cv.set()

        th = threading.Thread(target=wait_for_val)
        th.start()
        bv.wait()

        async_result.set_exception(ImportError())
        cv.wait()
        assert lst == ["oops"]
        th.join()

    def test_wait(self) -> None:
        mock_handler = Mock()
        async_result = self._makeOne(mock_handler)

        lst: list[bool | str] = []
        bv = threading.Event()
        cv = threading.Event()

        def wait_for_val() -> None:
            bv.set()
            try:
                val = async_result.wait(10)
            except ImportError:
                lst.append("oops")
            else:
                lst.append(val)
            cv.set()

        th = threading.Thread(target=wait_for_val)
        th.start()
        bv.wait(10)

        async_result.set("fred")
        cv.wait(15)
        assert lst == [True]
        th.join()

    def test_wait_race(self) -> None:
        """Test that there is no race condition in `IAsyncResult.wait()`.

        Guards against the reappearance of:
            https://github.com/python-zk/kazoo/issues/485
        """
        mock_handler = Mock()
        async_result = self._makeOne(mock_handler)

        async_result.set("immediate")

        cv = threading.Event()

        def wait_for_val() -> None:
            # NB: should not sleep
            async_result.wait(20)
            cv.set()

        th = threading.Thread(target=wait_for_val)
        th.daemon = True
        th.start()

        # if the wait() didn't sleep (correctly), cv will be set quickly
        # if it did sleep, the cv will not be set yet and this will timeout
        cv.wait(10)
        assert cv.is_set() is True
        th.join()

    def test_set_before_wait(self) -> None:
        mock_handler = Mock()
        async_result = self._makeOne(mock_handler)

        lst = []
        cv = threading.Event()
        async_result.set("fred")

        def wait_for_val() -> None:
            val = async_result.get()
            lst.append(val)
            cv.set()

        th = threading.Thread(target=wait_for_val)
        th.start()
        cv.wait()
        assert lst == ["fred"]
        th.join()

    def test_set_exc_before_wait(self) -> None:
        mock_handler = Mock()
        async_result = self._makeOne(mock_handler)

        lst = []
        cv = threading.Event()
        async_result.set_exception(ImportError())

        def wait_for_val() -> None:
            try:
                val = async_result.get()
            except ImportError:
                lst.append("ooops")
            else:
                lst.append(val)
            cv.set()

        th = threading.Thread(target=wait_for_val)
        th.start()
        cv.wait()
        assert lst == ["ooops"]
        th.join()

    def test_linkage(self) -> None:
        mock_handler = Mock(spec=SequentialThreadingHandler)
        async_result = self._makeOne(mock_handler)
        cv = threading.Event()

        lst = []

        def add_on() -> None:
            lst.append(True)

        def wait_for_val() -> None:
            async_result.get()
            cv.set()

        th = threading.Thread(target=wait_for_val)
        th.start()

        async_result.rawlink(add_on)
        async_result.set(b"fred")
        assert mock_handler._enqueue_completions.called
        async_result.unlink(add_on)
        cv.wait()
        assert async_result.value == b"fred"
        th.join()

    def test_linkage_not_ready(self) -> None:
        mock_handler = Mock(spec=SequentialThreadingHandler)
        async_result = self._makeOne(mock_handler)

        lst = []

        def add_on() -> None:
            lst.append(True)

        async_result.set("fred")
        assert not mock_handler._enqueue_completions.called
        async_result.rawlink(add_on)
        assert mock_handler._enqueue_completions.called

    def test_link_and_unlink(self) -> None:
        mock_handler = Mock(spec=SequentialThreadingHandler)
        async_result = self._makeOne(mock_handler)

        lst = []

        def add_on() -> None:
            lst.append(True)

        async_result.rawlink(add_on)
        assert not mock_handler._enqueue_completions.called
        async_result.unlink(add_on)
        async_result.set("fred")
        assert not mock_handler._enqueue_completions.called

    def test_captured_exception(self) -> None:
        from kazoo.handlers.utils import capture_exceptions

        mock_handler = Mock()
        async_result = self._makeOne(mock_handler)

        @capture_exceptions(async_result)
        def exceptional_function() -> float:
            return 1 / 0

        exceptional_function()

        with pytest.raises(ZeroDivisionError):
            async_result.get()

    def test_no_capture_exceptions(self) -> None:
        from kazoo.handlers.utils import capture_exceptions

        mock_handler = Mock(spec=SequentialThreadingHandler)
        async_result = self._makeOne(mock_handler)

        lst = []

        def add_on() -> None:
            lst.append(True)

        async_result.rawlink(add_on)

        @capture_exceptions(async_result)
        def regular_function() -> bool:
            return True

        regular_function()

        assert not mock_handler._enqueue_completions.called

    def test_wraps(self) -> None:
        from kazoo.handlers.utils import wrap

        mock_handler = Mock(spec=SequentialThreadingHandler)
        async_result = self._makeOne(mock_handler)

        lst = []

        def add_on(result: AsyncResult) -> None:
            lst.append(result.get())

        async_result.rawlink(add_on)

        @wrap(async_result)
        def regular_function() -> str:
            return "hello"

        assert regular_function() == "hello"
        assert mock_handler._enqueue_completions.called
        assert async_result.get() == "hello"

    def test_multiple_callbacks(self) -> None:
        mockback1 = Mock(name="mockback1")
        mockback2 = Mock(name="mockback2")
        handler = self._makeHandler()
        handler.start()
        try:
            async_result = self._makeOne(handler)
            async_result.rawlink(mockback1)
            async_result.rawlink(mockback2)
            async_result.set("howdy")
            assert async_result.wait(timeout=5.0) is True
        finally:
            handler.stop()

        mockback2.assert_called_once_with(async_result)
        mockback1.assert_called_once_with(async_result)

    def test_inline_callback_exception_on_stopped_handler_is_isolated(
        self,
    ) -> None:
        handler = self._makeHandler()
        assert handler.running is False

        seen: list[str] = []

        def bad_cb(_res: AsyncResult) -> None:
            seen.append("bad")
            raise RuntimeError("boom")

        def good_cb(_res: AsyncResult) -> None:
            seen.append("good")

        async_result = self._makeOne(handler)
        async_result.rawlink(bad_cb)
        async_result.rawlink(good_cb)
        # Must not propagate and must still invoke subsequent callbacks.
        async_result.set_exception(RuntimeError("closed"))
        assert seen == ["bad", "good"]

    def test_rawlink_after_set_does_not_refire_prior_callbacks(self) -> None:
        handler = self._makeHandler()
        seen: list[str] = []

        def cb1(_res: AsyncResult) -> None:
            seen.append("cb1")

        def cb2(_res: AsyncResult) -> None:
            seen.append("cb2")

        async_result = self._makeOne(handler)
        async_result.rawlink(cb1)
        async_result.set("val")
        assert seen == ["cb1"]
        assert async_result._callbacks is None

        async_result.rawlink(cb2)
        assert seen == ["cb1", "cb2"]
        assert async_result._callbacks is None

    def test_double_set_and_set_exception_are_noops(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        handler = self._makeHandler()
        calls: list[Any] = []

        # set() followed by set() and set_exception()
        ar1 = self._makeOne(handler)
        ar1.rawlink(lambda res: calls.append(res.value))
        with caplog.at_level(logging.DEBUG, logger="kazoo.handlers.utils"):
            ar1.set("first")
            ar1.set("second")
            ar1.set_exception(RuntimeError("late"))

        assert ar1.get_nowait() == "first"
        assert ar1.exception is None
        assert calls == ["first"]
        assert "ignoring set()" in caplog.text
        assert "ignoring set_exception()" in caplog.text

        # set_exception() followed by set_exception() and set()
        caplog.clear()
        calls.clear()
        ar2 = self._makeOne(handler)
        ar2.rawlink(lambda res: calls.append(res.exception))
        first_err = ValueError("initial")
        with caplog.at_level(logging.DEBUG, logger="kazoo.handlers.utils"):
            ar2.set_exception(first_err)
            ar2.set_exception(RuntimeError("duplicate"))
            ar2.set("late-value")

        assert ar2.exception is first_err
        with pytest.raises(ValueError, match="initial"):
            ar2.get_nowait()
        assert calls == [first_err]
        assert "ignoring set_exception()" in caplog.text
        assert "ignoring set()" in caplog.text

    def test_stopped_handler_inline_callback_runs_off_lock(self) -> None:
        handler = self._makeHandler()
        assert handler.running is False

        async_result = self._makeOne(handler)
        entered = threading.Event()
        unblock = threading.Event()
        other_thread_got: list[Any] = []

        def inline_cb(_res: AsyncResult) -> None:
            entered.set()
            # Another thread must be able to acquire _condition / call get()
            # while this inline callback is running.
            assert unblock.wait(timeout=5.0)

        async_result.rawlink(inline_cb)

        def reader() -> None:
            assert entered.wait(timeout=5.0)
            other_thread_got.append(async_result.get(timeout=5.0))
            unblock.set()

        t = threading.Thread(target=reader)
        t.start()
        try:
            async_result.set("done")
        finally:
            unblock.set()
            t.join(timeout=5.0)

        assert other_thread_got == ["done"]

        # Same check when rawlink() is called after set() on a stopped handler.
        entered2 = threading.Event()
        unblock2 = threading.Event()
        other_thread_got2: list[Any] = []

        def late_cb(_res: AsyncResult) -> None:
            entered2.set()
            assert unblock2.wait(timeout=5.0)

        def reader2() -> None:
            assert entered2.wait(timeout=5.0)
            other_thread_got2.append(async_result.get(timeout=5.0))
            unblock2.set()

        t2 = threading.Thread(target=reader2)
        t2.start()
        try:
            async_result.rawlink(late_cb)
        finally:
            unblock2.set()
            t2.join(timeout=5.0)

        assert other_thread_got2 == ["done"]
