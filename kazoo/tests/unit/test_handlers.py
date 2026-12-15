from __future__ import annotations

import atexit
import logging
import os
import queue
import sys
import threading
from dataclasses import dataclass
from typing import Any
from unittest.mock import patch

import pytest

from kazoo.handlers import utils
from kazoo.protocol.states import Callback


@dataclass(frozen=True)
class _HandlerSpec:
    kind: str
    handler: Any
    event_cls: type[Any]
    async_result_cls: type[Any]
    empty_exc: type[Exception]


@pytest.fixture(params=["threading", "gevent", "eventlet"])
def handler_spec(request: pytest.FixtureRequest) -> Any:
    kind: str = request.param
    if kind == "threading":
        from kazoo.handlers.threading import (
            AsyncResult,
            SequentialThreadingHandler,
        )

        handler: Any = SequentialThreadingHandler()
        spec = _HandlerSpec(
            kind=kind,
            handler=handler,
            event_cls=threading.Event,
            async_result_cls=AsyncResult,
            empty_exc=queue.Empty,
        )
    elif kind == "gevent":
        if sys.platform == "win32":
            pytest.skip("gevent handler tests do not run on windows")
        pytest.importorskip("gevent")
        import gevent.event
        import gevent.queue

        from kazoo.handlers.gevent import (
            AsyncResult as GeventAsyncResult,
        )
        from kazoo.handlers.gevent import (
            SequentialGeventHandler,
        )

        handler = SequentialGeventHandler()
        spec = _HandlerSpec(
            kind=kind,
            handler=handler,
            event_cls=gevent.event.Event,
            async_result_cls=GeventAsyncResult,
            empty_exc=gevent.queue.Empty,
        )
    elif kind == "eventlet":
        if sys.platform == "win32":
            pytest.skip("eventlet handler tests do not run on windows")
        pytest.importorskip("eventlet")
        from eventlet import queue as green_queue
        from eventlet.green import threading as green_threading

        from kazoo.handlers.eventlet import (
            AsyncResult as EventletAsyncResult,
        )
        from kazoo.handlers.eventlet import (
            SequentialEventletHandler,
        )

        handler = SequentialEventletHandler()
        spec = _HandlerSpec(
            kind=kind,
            handler=handler,
            event_cls=green_threading.Event,
            async_result_cls=EventletAsyncResult,
            empty_exc=green_queue.Empty,
        )
    else:  # pragma: nocover
        raise ValueError(f"Unknown handler kind: {kind}")

    try:
        yield spec
    finally:
        handler.stop()


def _wait_until(h: Any, predicate: Any, timeout: float = 5.0) -> None:
    """Yield to *h* until *predicate* holds; fail instead of hanging."""
    import time

    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        h.sleep_func(0.001)


class _DelayedLock:
    """Wrap a handler lock so chosen threads sleep before acquiring it."""

    def __init__(self, h: Any, delay_if: Any, delay: float = 0.2) -> None:
        self._h = h
        self._lock = h._state_change
        self._delay_if = delay_if
        self._delay = delay

    def acquire(self, *args: Any, **kwargs: Any) -> Any:
        if self._delay_if():
            self._h.sleep_func(self._delay)
        return self._lock.acquire(*args, **kwargs)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> Any:
        return self.acquire()

    def __exit__(self, *exc: Any) -> None:
        self.release()


class TestSequentialHandlers:
    def test_recipe_handler_contract(self, handler_spec: _HandlerSpec) -> None:
        h = handler_spec.handler
        for attr in (
            "async_result",
            "event_object",
            "lock_object",
            "rlock_object",
            "queue_impl",
            "sleep_func",
            "spawn",
        ):
            assert hasattr(h, attr), f"Missing recipe-required attr {attr}"

        assert isinstance(h.name, str) and h.name

        lock = h.lock_object()
        with lock:
            assert lock.locked() is True
            assert lock.acquire(False) is False
        assert lock.locked() is False
        with pytest.raises(RuntimeError):
            lock.release()

        rlock = h.rlock_object()
        with rlock:
            with rlock:
                pass

    @pytest.mark.parametrize("kind", ["lock", "rlock"])
    def test_contended_lock_acquire_timeout_minus_one(
        self, handler_spec: _HandlerSpec, kind: str
    ) -> None:
        h = handler_spec.handler
        lock = h.lock_object() if kind == "lock" else h.rlock_object()
        acquired = h.event_object()
        holder_released = h.event_object()

        def holder() -> None:
            with lock:
                if kind == "rlock":
                    assert bool(lock.acquire(blocking=True, timeout=-1))
                acquired.set()
                h.sleep_func(0.03)
                if kind == "rlock":
                    lock.release()
            holder_released.set()

        worker = h.spawn(holder)
        try:
            assert acquired.wait(5.0) is True
            assert lock.acquire(blocking=False) is False
            assert lock.acquire(blocking=True, timeout=0.005) is False
            # timeout=-1 must block until released and succeed, not fail early.
            assert lock.acquire(blocking=True, timeout=-1) is True
            try:
                assert holder_released.wait(5.0) is True
            finally:
                lock.release()
        finally:
            worker.join()

        with pytest.raises(ValueError):
            lock.acquire(blocking=False, timeout=0.1)
        with pytest.raises(ValueError):
            lock.acquire(blocking=True, timeout=-2)

    def test_event_object_type(self, handler_spec: _HandlerSpec) -> None:
        h = handler_spec.handler
        h.start()
        assert isinstance(h.event_object(), handler_spec.event_cls)

    def test_async_result_type_slots_and_lazy_callbacks(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        ar = h.async_result()
        assert isinstance(ar, handler_spec.async_result_cls)
        assert not hasattr(ar, "__dict__")
        assert ar._callbacks is None

    def test_blocking_get_timeout_raises_timeout(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        ar = h.async_result()
        timeout_exc: type[BaseException] = h.timeout_exception
        if handler_spec.kind == "gevent":
            import gevent

            timeout_exc = gevent.Timeout
        with pytest.raises(timeout_exc):
            ar.get(timeout=0.01)
        with pytest.raises(timeout_exc):
            ar.get(block=False)
        with pytest.raises(timeout_exc):
            ar.get_nowait()

    def test_start_stop_and_double_start_stop(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        assert h.running is False
        assert len(h._workers) == 0

        h.start()
        assert h.running is True
        assert len(h._workers) == 2

        workers_before = list(h._workers)
        h.start()
        assert h._workers == workers_before

        h.stop()
        assert h.running is False
        assert len(h._workers) == 0

        h.stop()
        assert h.running is False

    def test_spawn(self, handler_spec: _HandlerSpec) -> None:
        h = handler_spec.handler
        captures: list[int] = []
        done = h.event_object()

        def cb() -> None:
            captures.append(1)
            done.set()

        h.start()
        worker = h.spawn(cb)
        assert done.wait(5.0) is True
        worker.join()
        assert captures == [1]

    def test_dispatch_callback(self, handler_spec: _HandlerSpec) -> None:
        h = handler_spec.handler
        captures: list[int] = []

        def cb() -> None:
            captures.append(1)

        h.start()
        h.dispatch_callback(Callback("watch", cb, ()))
        h.stop()
        assert captures == [1]

    def test_exception_in_callback_queue_isolated(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        ev1 = h.event_object()
        ev2 = h.event_object()
        ev3 = h.event_object()

        def fail_value() -> None:
            ev1.set()
            raise ValueError("bang")

        def fail_empty() -> None:
            ev2.set()
            raise handler_spec.empty_exc()

        def after_errors() -> None:
            ev3.set()

        h.dispatch_callback(Callback("completion", fail_value, ()))
        h.dispatch_callback(Callback("completion", fail_empty, ()))
        h.dispatch_callback(Callback("completion", after_errors, ()))
        assert ev1.wait(5.0) is True
        assert ev2.wait(5.0) is True
        assert ev3.wait(5.0) is True

    def test_async_rawlink_unlink_and_double_set(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        captures: list[Any] = []

        def cb1(res: Any) -> None:
            captures.append(("cb1", res.value))

        def cb2(res: Any) -> None:
            captures.append(("cb2", res.value))

        def unlinked_cb(res: Any) -> None:
            captures.append(("unlinked", res.value))

        ar = h.async_result()
        ar.rawlink(cb1)
        ar.rawlink(cb1)  # duplicate registration ignored
        ar.rawlink(unlinked_cb)
        ar.unlink(unlinked_cb)
        ar.set(2)
        ar.set(3)  # second set is a no-op
        ar.set_exception(RuntimeError("late"))
        ar.rawlink(cb2)  # must fire only cb2, never re-fire cb1
        h.stop()

        assert ar.get() == 2
        assert ar.value == 2
        assert ar.exception is None
        assert captures == [("cb1", 2), ("cb2", 2)]

    def test_async_set_exception_idempotent(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        captures: list[Any] = []

        def cb1(res: Any) -> None:
            captures.append(("cb1", res.exception))

        def cb2(res: Any) -> None:
            captures.append(("cb2", res.exception))

        ar = h.async_result()
        ar.rawlink(cb1)
        first_err = ValueError("initial")
        ar.set_exception(first_err)
        ar.set_exception(RuntimeError("duplicate"))
        ar.set("late-value")
        ar.rawlink(cb2)
        h.stop()

        assert ar.ready() is True
        assert ar.successful() is False
        assert ar.exception is first_err
        with pytest.raises(ValueError, match="initial"):
            ar.get_nowait()
        assert captures == [("cb1", first_err), ("cb2", first_err)]

    def test_stopped_handler_inline_callback_exception_isolated(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        assert h.running is False
        seen: list[str] = []

        def bad_cb(_res: Any) -> None:
            seen.append("bad")
            raise RuntimeError("boom")

        def good_cb(_res: Any) -> None:
            seen.append("good")

        ar_val = h.async_result()
        ar_val.rawlink(bad_cb)
        ar_val.rawlink(good_cb)
        ar_val.set("ok")
        assert seen == ["bad", "good"]

        seen.clear()
        ar_err = h.async_result()
        ar_err.rawlink(bad_cb)
        ar_err.rawlink(good_cb)
        ar_err.set_exception(RuntimeError("closed"))
        assert seen == ["bad", "good"]

    def test_async_wrap_ok_exception_and_metadata(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        captures: list[Any] = []

        def delayed() -> int:
            """Return one."""
            captures.append(1)
            return 1

        def after_delayed(res: Any) -> None:
            captures.append(res.value)

        ar = h.async_result()
        wrapped = utils.wrap(ar)(delayed)
        assert wrapped.__name__ == "delayed"
        assert wrapped.__doc__ == "Return one."
        assert wrapped.__wrapped__ is delayed  # type: ignore[attr-defined]

        ar.rawlink(after_delayed)
        w = h.spawn(wrapped)
        w.join()

        ar_err = h.async_result()

        def broken() -> None:
            raise OSError("Failed")

        w_err = h.spawn(utils.wrap(ar_err)(broken))
        w_err.join()
        h.stop()

        assert captures == [1, 1]
        assert ar.get() == 1
        assert ar_err.successful() is False
        with pytest.raises(OSError, match="Failed"):
            ar_err.get()

    def test_get_with_no_block_and_wait(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        ar = h.async_result()
        timeout_exc: type[BaseException] = h.timeout_exception
        if handler_spec.kind == "gevent":
            import gevent

            timeout_exc = gevent.Timeout

        if handler_spec.kind != "gevent":
            assert ar.wait(0.01) is False
        else:
            ar.wait(0.01)
            assert ar.ready() is False
        with pytest.raises(timeout_exc):
            ar.get(block=False)
        with pytest.raises(timeout_exc):
            ar.get_nowait()

        ar.set(1)
        if handler_spec.kind != "gevent":
            assert ar.wait(0.01) is True
        else:
            ar.wait(0.01)
            assert ar.ready() is True
        assert ar.get() == 1
        assert ar.get_nowait() == 1

    def test_stop_clears_queues(self, handler_spec: _HandlerSpec) -> None:
        h = handler_spec.handler
        h.start()
        old_cb_q = h.callback_queue
        old_comp_q = h.completion_queue

        gate = h.event_object()
        entered = h.event_object()
        ran: list[str] = []

        def hold_and_allow() -> None:
            entered.set()
            gate.wait(5.0)

        h.callback_queue.put(hold_and_allow)
        assert entered.wait(5.0) is True
        h.callback_queue.put(lambda: ran.append("before_stop"))

        stopper = h.spawn(h.stop)
        _wait_until(h, lambda: not h.running)
        # Synchronize with stop() releasing _state_change so _STOP is already
        # enqueued on both old queues before pushing stragglers directly.
        with h._state_change:
            pass

        # Enqueue stragglers behind _STOP on both old queues while stop() is
        # waiting for the blocked worker to finish.
        old_cb_q.put(lambda: ran.append("straggler_cb"))
        old_comp_q.put(lambda: ran.append("straggler_comp"))
        gate.set()
        stopper.join()

        assert ran == ["before_stop"]
        assert not old_cb_q.empty()
        assert not old_comp_q.empty()
        assert h.callback_queue is not old_cb_q
        assert h.completion_queue is not old_comp_q
        assert h.callback_queue.empty()
        assert h.completion_queue.empty()

    def test_concurrent_external_and_worker_stop_no_deadlock(
        self,
        handler_spec: _HandlerSpec,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        h = handler_spec.handler

        # Ordering A: external caller enters stop() first while worker calls
        # stop() concurrently.
        h.start()
        entered = h.event_object()
        gate = h.event_object()
        worker_done = h.event_object()

        def worker_calls_stop() -> None:
            entered.set()
            assert gate.wait(5.0) is True
            h.stop()
            worker_done.set()

        with caplog.at_level(logging.WARNING, logger="kazoo.handlers._base"):
            h.dispatch_callback(Callback("watch", worker_calls_stop, ()))
            assert entered.wait(5.0) is True
            stopper = h.spawn(h.stop)
            _wait_until(h, lambda: not h.running)
            gate.set()
            stopper.join()
            assert worker_done.wait(5.0) is True

        assert h.running is False
        assert len(h._workers) == 0
        assert "Skipping re-entrant stop()" in caplog.text

        # Ordering B: callback worker enters stop() first while completion
        # worker is busy and an external caller concurrently calls stop().
        caplog.clear()
        h.start()
        comp_entered = h.event_object()
        comp_gate = h.event_object()
        external_done = h.event_object()

        def slow_completion(_res: Any) -> None:
            comp_entered.set()
            assert comp_gate.wait(5.0) is True

        ar = h.async_result()
        ar.rawlink(slow_completion)
        ar.set("go")
        assert comp_entered.wait(5.0) is True

        h.dispatch_callback(Callback("watch", h.stop, ()))
        _wait_until(h, lambda: not h.running)

        def external_stop() -> None:
            h.stop()
            external_done.set()

        ext = h.spawn(external_stop)
        h.sleep_func(0.01)
        # External stop() must wait for the in-flight worker stop() to finish.
        assert external_done.is_set() is False
        comp_gate.set()
        ext.join()
        assert external_done.wait(5.0) is True
        assert h.running is False
        assert len(h._workers) == 0

    def test_start_waits_for_in_flight_stop(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        entered = h.event_object()
        gate = h.event_object()
        started = h.event_object()

        def hold() -> None:
            entered.set()
            assert gate.wait(5.0) is True

        h.dispatch_callback(Callback("watch", hold, ()))
        assert entered.wait(5.0) is True

        stopper = h.spawn(h.stop)
        _wait_until(h, lambda: not h.running)

        def restart() -> None:
            h.start()
            started.set()

        starter = h.spawn(restart)
        h.sleep_func(0.01)
        assert started.is_set() is False

        gate.set()
        stopper.join()
        starter.join()
        assert started.is_set() is True
        assert h.running is True
        assert len(h._workers) == 2

        ran = h.event_object()
        h.dispatch_callback(Callback("watch", ran.set, ()))
        assert ran.wait(5.0) is True

    def test_async_result_callbacks_race_with_stop(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        for i in range(40):
            h.start()
            ar = h.async_result()
            calls: list[int] = []
            lock = h.lock_object()

            def cb(
                res: Any,
                _calls: list[int] = calls,
                _lock: Any = lock,
            ) -> None:
                with _lock:
                    _calls.append(res.value)

            ar.rawlink(cb)
            w_set = h.spawn(ar.set, i)
            w_stop = h.spawn(h.stop)
            w_set.join()
            w_stop.join()
            # Every callback must run exactly once: either queued ahead of
            # _STOP or executed inline after stop() flips _running.
            assert calls == [i], f"iteration {i}: got {calls!r}"

        # Restarting must not fire any leaked callbacks from earlier stops.
        h.start()
        h.stop()

    def test_worker_stop_racing_external_stop_does_not_deadlock(
        self, handler_spec: _HandlerSpec
    ) -> None:
        """A worker entering stop() just as an outside stop() begins."""
        h = handler_spec.handler
        h.start()
        workers = list(h._workers)
        # Workers reach the lock only after the outside stop() took it.
        h._state_change = _DelayedLock(
            h, lambda: h._current_worker() in workers
        )
        calling_stop = h.event_object()
        worker_done = h.event_object()

        def worker_stop() -> None:
            calling_stop.set()
            h.stop()
            worker_done.set()

        h.dispatch_callback(Callback("watch", worker_stop, ()))
        assert calling_stop.wait(5.0) is True
        stopped = h.event_object()
        h.spawn(lambda: (h.stop(), stopped.set()))
        if not stopped.wait(5.0):
            atexit.unregister(h.stop)  # its stop() would hang the exit
            pytest.fail("stop() deadlocked")
        assert worker_done.wait(5.0) is True
        assert h.running is False

    def test_completion_racing_stop_runs_exactly_once(
        self, handler_spec: _HandlerSpec
    ) -> None:
        """A completion enqueued while stop() starts is neither lost nor
        carried into the next session."""
        from kazoo.handlers._base import _STOP

        h = handler_spec.handler
        h.start()
        real_queue = h.completion_queue
        in_put = h.event_object()

        class SlowPutQueue:
            def put(self, item: Any) -> None:
                if item is not _STOP:
                    in_put.set()
                    h.sleep_func(0.05)
                real_queue.put(item)

        h.completion_queue = SlowPutQueue()
        ran: list[Any] = []
        ar = h.async_result()
        ar.rawlink(lambda res: ran.append(res.value))
        setter = h.spawn(ar.set, "v")
        assert in_put.wait(5.0) is True
        h.stop()
        setter.join()
        assert ran == ["v"]
        h.start()
        h.stop()
        assert ran == ["v"]

    def test_batch_completions_never_split_out_of_order_on_stop(
        self, handler_spec: _HandlerSpec
    ) -> None:
        """Multiple rawlink callbacks preserve order when racing stop()."""
        from kazoo.handlers._base import _STOP

        h = handler_spec.handler
        h.start()
        real_queue = h.completion_queue
        first_put = h.event_object()
        put_count = 0

        class SlowAfterFirstPutQueue:
            def put(self, item: Any) -> None:
                nonlocal put_count
                if item is not _STOP:
                    put_count += 1
                    if put_count == 1:
                        real_queue.put(item)
                        first_put.set()
                        h.sleep_func(0.05)
                        return
                real_queue.put(item)

        h.completion_queue = SlowAfterFirstPutQueue()
        order: list[int] = []
        ar = h.async_result()
        ar.rawlink(lambda _res: (h.sleep_func(0.02), order.append(1)))
        ar.rawlink(lambda _res: order.append(2))
        setter = h.spawn(ar.set, "ok")
        assert first_put.wait(5.0) is True
        # stop() must wait for _state_change until BOTH cb1 and cb2 are queued,
        # so cb2 cannot run inline before cb1 finishes on the worker.
        h.stop()
        setter.join()
        assert order == [1, 2]

    def test_worker_self_stop_drains_queued_callbacks_and_restart(
        self, handler_spec: _HandlerSpec
    ) -> None:
        """Self-stopped worker drains queued items inline before stop()
        returns and exits cleanly even after a re-entrant start()."""
        h = handler_spec.handler
        h.start()
        first_started = h.event_object()
        release_first = h.event_object()
        old_workers = list(h._workers)
        ran: list[str] = []

        def stop_and_restart() -> None:
            ran.append("stop_cb")
            first_started.set()
            assert release_first.wait(5.0) is True
            h.stop()
            ran.append("after_stop")
            h.start()
            ran.append("restarted")

        h.dispatch_callback(Callback("watch", stop_and_restart, ()))
        assert first_started.wait(5.0) is True
        # Queue another callback behind stop_and_restart on the OLD queue.
        h.dispatch_callback(
            Callback("watch", ran.append, ("queued_before_stop",))
        )
        release_first.set()

        # Wait for the old callback worker to exit cleanly.
        for w in old_workers:
            h._join_worker(w)

        # Verify the newly started generation works normally.
        fresh_done = h.event_object()
        h.dispatch_callback(
            Callback(
                "watch", lambda: (ran.append("fresh"), fresh_done.set()), ()
            )
        )
        assert fresh_done.wait(5.0) is True
        h.stop()
        assert ran == [
            "stop_cb",
            "queued_before_stop",
            "after_stop",
            "restarted",
            "fresh",
        ]

    def test_completion_worker_self_stop_drains_queued_rawlink_callbacks(
        self, handler_spec: _HandlerSpec
    ) -> None:
        """rawlink callbacks queued behind a completion that calls stop()
        must run before stop() returns rather than being dropped."""
        h = handler_spec.handler
        h.start()
        first_started = h.event_object()
        release_first = h.event_object()
        old_workers = list(h._workers)
        order: list[str] = []

        ar1 = h.async_result()
        ar2 = h.async_result()

        def stop_from_completion(_res: Any) -> None:
            order.append("cb1")
            first_started.set()
            assert release_first.wait(5.0) is True
            h.stop()
            order.append("after_stop")
            h.start()

        ar1.rawlink(stop_from_completion)
        ar2.rawlink(lambda res: order.append(f"cb2:{res.value}"))

        ar1.set("one")
        assert first_started.wait(5.0) is True
        # Enqueue cb2 on completion_queue before cb1 invokes h.stop().
        ar2.set("two")
        release_first.set()

        for w in old_workers:
            h._join_worker(w)

        fresh_done = h.event_object()
        ar3 = h.async_result()
        ar3.rawlink(
            lambda res: (order.append(f"cb3:{res.value}"), fresh_done.set())
        )
        ar3.set("three")
        assert fresh_done.wait(5.0) is True
        h.stop()
        assert order == ["cb1", "cb2:two", "after_stop", "cb3:three"]

    def test_finish_stop_clears_stopping_flag_even_if_queue_creation_fails(
        self, handler_spec: _HandlerSpec
    ) -> None:
        """Queue creation error during stop() must not wedge _stopping=True."""
        h = handler_spec.handler
        h.start()
        real_make_queue = h._make_internal_queue
        fail_once = True

        def flaky_make_queue() -> Any:
            nonlocal fail_once
            if fail_once:
                fail_once = False
                raise RuntimeError("queue alloc failed")
            return real_make_queue()

        h._make_internal_queue = flaky_make_queue  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="queue alloc failed"):
            h.stop()

        assert h._stopping is False
        assert h._stop_done is None
        assert h._workers == []
        # Handler remains usable and can start/stop cleanly without spinning.
        h._make_internal_queue = real_make_queue  # type: ignore[method-assign]
        h.start()
        h.stop()

    def test_start_from_worker_while_stopping_raises(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        entered = h.event_object()
        gate = h.event_object()
        outcome: list[Any] = []

        def start_from_worker() -> None:
            entered.set()
            assert gate.wait(5.0) is True
            try:
                h.start()
            except RuntimeError as exc:
                outcome.append(exc)

        h.dispatch_callback(Callback("watch", start_from_worker, ()))
        assert entered.wait(5.0) is True
        stopped = h.event_object()
        h.spawn(lambda: (h.stop(), stopped.set()))
        _wait_until(h, lambda: not h.running)
        gate.set()
        if not stopped.wait(5.0):
            atexit.unregister(h.stop)  # its stop() would hang the exit
            pytest.fail("stop() deadlocked")
        assert len(outcome) == 1
        assert isinstance(outcome[0], RuntimeError)
        assert h.running is False

    def test_watch_callback_dispatched_while_stopped_is_dropped(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        h.stop()
        ran: list[str] = []
        h.dispatch_callback(Callback("watch", ran.append, ("stale",)))
        h.start()
        try:
            flushed = h.event_object()
            h.dispatch_callback(Callback("watch", flushed.set, ()))
            assert flushed.wait(5.0) is True
        finally:
            h.stop()
        assert ran == []

    def test_start_rolls_back_first_worker_if_second_spawn_fails(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        real_spawn = h._spawn_worker
        spawned_workers: list[Any] = []
        call_count = 0

        def flaky_spawn(target: Any) -> Any:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise RuntimeError("spawn #2 failed")
            w = real_spawn(target)
            spawned_workers.append(w)
            return w

        with patch.object(h, "_spawn_worker", side_effect=flaky_spawn):
            with pytest.raises(RuntimeError, match="spawn #2 failed"):
                h.start()

        assert len(spawned_workers) == 1
        assert h.running is False
        assert h._stopping is False
        assert h._workers == []
        # Worker #1 must have been shut down and joined.
        w1 = spawned_workers[0]
        if hasattr(w1, "is_alive"):
            assert w1.is_alive() is False
        elif hasattr(w1, "dead"):
            assert w1.dead is True

        # A subsequent start() must succeed cleanly.
        h.start()
        assert h.running is True
        assert len(h._workers) == 2
        done = h.event_object()
        h.dispatch_callback(Callback("watch", done.set, ()))
        assert done.wait(5.0) is True

    def test_worker_yields_control_only_when_queue_non_empty(
        self, handler_spec: _HandlerSpec
    ) -> None:
        h = handler_spec.handler
        h.start()
        with patch.object(
            h, "yield_control", wraps=h.yield_control
        ) as mock_yield:
            # Single callback on an idle queue must not call yield_control().
            ev_single = h.event_object()
            h.dispatch_callback(Callback("watch", ev_single.set, ()))
            assert ev_single.wait(5.0) is True
            # Give worker a moment to return to work_queue.get().
            h.sleep_func(0.01)
            assert mock_yield.call_count == 0

            # Burst queued while worker is busy must call yield_control()
            # between items (including after a raising callback).
            entered = h.event_object()
            gate = h.event_object()
            finished = h.event_object()

            def hold() -> None:
                entered.set()
                assert gate.wait(5.0) is True

            def boom() -> None:
                raise RuntimeError("boom")

            h.dispatch_callback(Callback("watch", hold, ()))
            assert entered.wait(5.0) is True
            h.dispatch_callback(Callback("watch", boom, ()))
            h.dispatch_callback(Callback("watch", finished.set, ()))
            gate.set()
            assert finished.wait(5.0) is True
            assert mock_yield.call_count >= 2

    def test_stop_from_inside_callback_worker(
        self,
        handler_spec: _HandlerSpec,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        h = handler_spec.handler
        h.start()
        old_cb_q = h.callback_queue
        old_comp_q = h.completion_queue
        finished = h.event_object()
        errors: list[BaseException] = []

        def stop_self() -> None:
            try:
                h.stop()
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()

        with (
            caplog.at_level(logging.WARNING, logger="kazoo.handlers._base"),
            patch.object(
                atexit, "unregister", wraps=atexit.unregister
            ) as mock_unregister,
        ):
            h.dispatch_callback(Callback("watch", stop_self, ()))
            assert finished.wait(5.0) is True

        assert errors == []
        assert h.running is False
        assert len(h._workers) == 0
        assert h.callback_queue is not old_cb_q
        assert h.completion_queue is not old_comp_q
        assert h.callback_queue.empty()
        assert h.completion_queue.empty()
        mock_unregister.assert_called_once_with(h.stop)
        assert "Skipping self-join" in caplog.text

    def test_stop_from_inside_completion_worker(
        self,
        handler_spec: _HandlerSpec,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        h = handler_spec.handler
        h.start()
        old_cb_q = h.callback_queue
        old_comp_q = h.completion_queue
        finished = h.event_object()
        errors: list[BaseException] = []

        def stop_self(_res: Any) -> None:
            try:
                h.stop()
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()

        with (
            caplog.at_level(logging.WARNING, logger="kazoo.handlers._base"),
            patch.object(
                atexit, "unregister", wraps=atexit.unregister
            ) as mock_unregister,
        ):
            ar = h.async_result()
            ar.rawlink(stop_self)
            ar.set("done")
            assert finished.wait(5.0) is True

        assert errors == []
        assert h.running is False
        assert len(h._workers) == 0
        assert h.callback_queue is not old_cb_q
        assert h.completion_queue is not old_comp_q
        assert h.callback_queue.empty()
        assert h.completion_queue.empty()
        mock_unregister.assert_called_once_with(h.stop)
        assert "Skipping self-join" in caplog.text

    def test_huge_file_descriptor(self, handler_spec: _HandlerSpec) -> None:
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

        h = handler_spec.handler
        high_fd = 4000
        s_a, s_b = h.create_socket_pair()
        duped = False
        try:
            os.dup2(s_a.fileno(), high_fd)
            duped = True
            h.start()
            assert h.select([high_fd], [], [], 0) == ([], [], [])
            s_b.send(b"x")
            rlist, _, _ = h.select([high_fd], [], [], 1.0)
            assert list(rlist) == [high_fd]
            assert os.read(high_fd, 1) == b"x"
        finally:
            h.stop()
            if duped:
                os.close(high_fd)
            s_a.close()
            s_b.close()
            if raised:
                resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

        assert resource.getrlimit(resource.RLIMIT_NOFILE) == (soft, hard)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_gevent_blocking_rawlink_no_blocking_switch_out_error() -> None:
    gevent = pytest.importorskip("gevent")
    from kazoo.handlers.gevent import SequentialGeventHandler

    handler = SequentialGeventHandler()
    hub = gevent.get_hub()
    orig_handle_error = hub.handle_error
    hub_errors: list[tuple[type[BaseException], BaseException]] = []

    def capture_hub_error(
        context: Any,
        exc_type: type[BaseException],
        exc_value: BaseException,
        tb: Any,
    ) -> None:
        hub_errors.append((exc_type, exc_value))

    hub.handle_error = capture_hub_error
    try:
        handler.start()
        outer_ar = handler.async_result()
        inner_ar = handler.async_result()
        done = handler.event_object()
        results: list[Any] = []

        def blocking_callback(res: Any) -> None:
            # Blocking operations inside rawlink must execute in the
            # completion_queue worker greenlet rather than the gevent hub.
            gevent.sleep(0.01)
            nested = inner_ar.get(timeout=2.0)
            results.append((res.value, nested))
            done.set()

        outer_ar.rawlink(blocking_callback)
        outer_ar.set("outer")
        gevent.spawn_later(0.02, inner_ar.set, "inner")

        assert done.wait(timeout=2.0) is True
        assert results == [("outer", "inner")]
        assert hub_errors == []
    finally:
        handler.stop()
        hub.handle_error = orig_handle_error


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_gevent_async_result_works_with_gevent_wait() -> None:
    gevent = pytest.importorskip("gevent")
    from kazoo.handlers.gevent import SequentialGeventHandler

    handler = SequentialGeventHandler()
    try:
        handler.start()
        ar1 = handler.async_result()
        ar2 = handler.async_result()
        linked: list[Any] = []
        done = handler.event_object()

        def on_ar1(res: Any) -> None:
            gevent.sleep(0.005)
            linked.append(res.value)
            done.set()

        ar1.rawlink(on_ar1)

        def settle() -> None:
            gevent.sleep(0.01)
            ar1.set("a")
            ar2.set("b")

        setter = gevent.spawn(settle)
        ready = gevent.wait([ar1, ar2], timeout=2.0)
        setter.join(timeout=2.0)
        assert set(ready) == {ar1, ar2}
        assert done.wait(timeout=2.0) is True
        assert linked == ["a"]
    finally:
        handler.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_gevent_lock_object_and_rlock_semantics() -> None:
    pytest.importorskip("gevent")
    import gevent.lock
    import gevent.thread

    from kazoo.handlers.gevent import SequentialGeventHandler

    handler = SequentialGeventHandler()
    lock = handler.lock_object()
    assert isinstance(lock, gevent.thread.LockType)
    with lock:
        assert lock.locked() is True
        assert lock.acquire(blocking=False) is False
    assert lock.locked() is False
    with pytest.raises(RuntimeError):
        lock.release()

    rlock = handler.rlock_object()
    assert isinstance(rlock, gevent.lock.RLock)
    assert rlock.acquire(blocking=True, timeout=-1) is True
    assert rlock.acquire(blocking=True, timeout=-1) is True
    rlock.release()
    rlock.release()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_gevent_async_result_set_result_alias_and_waiter_detection() -> None:
    gevent = pytest.importorskip("gevent")

    from kazoo.handlers.gevent import (
        SequentialGeventHandler,
        _is_gevent_waiter,
    )

    waiter = gevent.hub.Waiter()
    assert _is_gevent_waiter(waiter) is True
    assert _is_gevent_waiter(waiter.switch) is True
    assert _is_gevent_waiter(lambda _r: None) is False

    handler = SequentialGeventHandler()
    try:
        handler.start()
        ar = handler.async_result()
        ar.rawlink(waiter)
        assert ar._callbacks is None
        ar.unlink(waiter)

        seen: list[Any] = []
        done = handler.event_object()

        def on_done(res: Any) -> None:
            seen.append(res.value)
            done.set()

        ar.rawlink(on_done)
        ar.set_result("via-alias")
        ar.set_result("ignored")
        ar.set("also-ignored")
        assert done.wait(5.0) is True
        assert seen == ["via-alias"]
        assert ar.get() == "via-alias"
    finally:
        handler.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_eventlet_sleep_func_identity_and_retry_compatibility() -> None:
    eventlet = pytest.importorskip("eventlet")
    from kazoo.client import KazooClient
    from kazoo.handlers.eventlet import SequentialEventletHandler
    from kazoo.retry import KazooRetry

    handler = SequentialEventletHandler()
    assert handler.sleep_func is eventlet.sleep

    client = KazooClient(
        handler=handler,
        connection_retry=KazooRetry(sleep_func=eventlet.sleep),
        command_retry=KazooRetry(sleep_func=eventlet.sleep),
    )
    assert client.handler is handler


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_eventlet_concurrent_start_stop_and_queue_clearing() -> None:
    eventlet = pytest.importorskip("eventlet")
    from kazoo.handlers.eventlet import SequentialEventletHandler

    handler = SequentialEventletHandler()
    try:
        # Concurrent starts serialize and leave exactly two workers.
        starters = [eventlet.spawn(handler.start) for _ in range(4)]
        for g in starters:
            g.wait()
        assert handler.running is True
        assert len(handler._workers) == 2

        old_cb_q = handler.callback_queue
        old_comp_q = handler.completion_queue

        # Concurrent stops serialize cleanly and replace both queues.
        stoppers = [eventlet.spawn(handler.stop) for _ in range(4)]
        for g in stoppers:
            g.wait()
        assert handler.running is False
        assert len(handler._workers) == 0
        assert handler.callback_queue is not old_cb_q
        assert handler.completion_queue is not old_comp_q
        assert handler.callback_queue.empty()
        assert handler.completion_queue.empty()
    finally:
        handler.stop()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_eventlet_stop_joins_second_worker_when_first_killed() -> None:
    """Dead worker #1 BaseException must not abort joining worker #2."""
    eventlet = pytest.importorskip("eventlet")
    from kazoo.handlers.eventlet import SequentialEventletHandler

    handler = SequentialEventletHandler()
    try:
        handler.start()
        worker1, worker2 = handler._workers
        worker1.kill()
        eventlet.sleep(0)
        assert worker1.dead is True
        assert worker2.dead is False

        handler.stop()
        assert worker2.dead is True
        assert handler._workers == []
        assert handler.running is False
    finally:
        handler.stop()


def test_threading_handler_internal_simple_queue_and_public_queue_impl() -> (
    None
):
    from kazoo.handlers.threading import SequentialThreadingHandler

    handler = SequentialThreadingHandler()
    try:
        assert handler.queue_impl is queue.Queue
        assert isinstance(handler.callback_queue, queue.SimpleQueue)
        assert isinstance(handler.completion_queue, queue.SimpleQueue)

        handler.start()
        handler.stop()

        assert handler.queue_impl is queue.Queue
        assert isinstance(handler.callback_queue, queue.SimpleQueue)
        assert isinstance(handler.completion_queue, queue.SimpleQueue)
    finally:
        handler.stop()
