from __future__ import annotations

from typing import Any
from unittest import mock

import pytest

from kazoo import exceptions as ke
from kazoo import retry as kr


def _make_retry(*args: Any, **kwargs: Any) -> kr.KazooRetry:
    """Return a KazooRetry instance with a dummy sleep function."""

    def _sleep_func(_time: float) -> None:
        pass

    # FIXME better way of doing this? Use TypedDict perhaps?
    return kr.KazooRetry(
        *args,
        sleep_func=_sleep_func,
        **kwargs,  # type: ignore[misc]
    )


def _make_try_func(times: int = 1) -> mock.Mock:
    """Returns a function that raises ForceRetryError `times` time before
    returning None.
    """
    callmock = mock.Mock(
        side_effect=[kr.ForceRetryError("Failed!")] * times + [None]
    )
    return callmock


def test_call() -> None:
    retry = _make_retry(delay=0, max_tries=2)
    func = _make_try_func()
    retry(func, "foo", bar="baz")
    assert func.call_args_list == [
        mock.call("foo", bar="baz"),
        mock.call("foo", bar="baz"),
    ]


def test_reset() -> None:
    retry = _make_retry(delay=0, max_tries=2)
    func = _make_try_func()
    retry(func)
    assert func.call_count == retry._attempts + 1 == 2, (
        "Called 2 times, failed _attempts 1, succeeded 1"
    )
    retry.reset()
    assert retry._attempts == 0


def test_too_many_tries() -> None:
    retry = _make_retry(delay=0, max_tries=10)
    func = _make_try_func(times=999)
    with pytest.raises(kr.RetryFailedError):
        retry(func)
    assert func.call_count == retry._attempts == 10, (
        "Called 10 times, failed _attempts 10"
    )


def test_maximum_delay() -> None:
    retry = _make_retry(delay=10, max_tries=100, max_jitter=0)
    func = _make_try_func(times=2)
    retry(func)
    assert func.call_count == 3, "Called 3 times, 2 failed _attempts"
    assert retry._cur_delay == 10 * 2**2, "Normal exponential backoff"
    retry.reset()
    func = _make_try_func(times=10)
    retry(func)
    assert func.call_count == 11, "Called 11 times, 10 failed _attempts"
    assert retry._cur_delay == 60, "Delay capped by maximum"
    # gevent's sleep function is picky about the type
    assert isinstance(retry._cur_delay, float)


def test_copy() -> None:
    retry = _make_retry()
    rcopy = retry.copy()
    assert rcopy is not retry
    assert rcopy.sleep_func is retry.sleep_func


def test_connection_closed() -> None:
    retry = _make_retry()

    def testit() -> None:
        raise ke.ConnectionClosedError

    with pytest.raises(ke.ConnectionClosedError):
        retry(testit)


def test_session_expired() -> None:
    retry = _make_retry(max_tries=1)

    def testit() -> None:
        raise ke.SessionExpiredError

    with pytest.raises(kr.RetryFailedError):
        retry(testit)

    retry = _make_retry(max_tries=1, ignore_expire=False)

    with pytest.raises(ke.SessionExpiredError):
        retry(testit)


def test_max_tries_zero() -> None:
    sleeps: list[float] = []
    retry = kr.KazooRetry(delay=0.1, max_tries=0, sleep_func=sleeps.append)
    func = _make_try_func(times=5)
    with pytest.raises(kr.RetryFailedError):
        retry(func)
    assert func.call_count == 1
    assert retry._attempts == 1
    assert sleeps == []

    # Succeeds on first attempt when no retryable exception is raised.
    ok_func = mock.Mock(return_value="ok")
    assert retry(ok_func) == "ok"
    assert ok_func.call_count == 1


@pytest.mark.parametrize("max_tries", [None, -1])
def test_max_tries_infinite(max_tries: int | None) -> None:
    retry = _make_retry(delay=0, max_tries=max_tries)
    func = _make_try_func(times=25)
    retry(func)
    assert func.call_count == 26
    assert retry._attempts == 25


@pytest.mark.parametrize("bad_max_tries", [-2, -100])
def test_max_tries_invalid_negative_value(bad_max_tries: int) -> None:
    with pytest.raises(ValueError, match="max_tries"):
        _make_retry(max_tries=bad_max_tries)


@pytest.mark.parametrize("bad_max_tries", [True, False, "1", 1.5])
def test_max_tries_invalid_type(bad_max_tries: Any) -> None:
    with pytest.raises(TypeError, match="max_tries"):
        _make_retry(max_tries=bad_max_tries)


def test_interrupt_checked_before_zero_delay_sleep() -> None:
    calls = 0

    def interrupt() -> bool:
        nonlocal calls
        calls += 1
        return calls >= 2

    sleeps: list[float] = []
    retry = kr.KazooRetry(
        delay=0,
        max_tries=-1,
        sleep_func=sleeps.append,
        interrupt=interrupt,
    )
    func = _make_try_func(times=100)
    with pytest.raises(kr.InterruptedError):
        retry(func)
    assert func.call_count == 2
    assert calls == 2
    assert sleeps == []


def test_interrupt_checked_before_nonzero_sleep() -> None:
    sleeps: list[float] = []
    retry = kr.KazooRetry(
        delay=1.0,
        max_tries=5,
        sleep_func=sleeps.append,
        interrupt=lambda: True,
    )
    func = _make_try_func(times=5)
    with pytest.raises(kr.InterruptedError):
        retry(func)
    assert func.call_count == 1
    assert sleeps == []


def test_backoff_progression_does_not_compound_jitter() -> None:
    sleeps: list[float] = []
    observed_delays: list[float] = []
    retry = kr.KazooRetry(
        delay=1.0,
        backoff=2,
        max_jitter=0.4,
        max_delay=10.0,
        max_tries=10,
        sleep_func=sleeps.append,
    )

    def flaky() -> str:
        observed_delays.append(retry._cur_delay)
        if len(observed_delays) < 6:
            raise kr.ForceRetryError("retry")
        return "done"

    # Always return minimum jitter (0.6); previously this compounded into
    # 1.0 -> 1.2 -> 1.44 -> 1.728 instead of 1.0 -> 2.0 -> 4.0 -> 8.0 -> 10.0.
    with mock.patch("kazoo.retry.random.uniform", return_value=0.6):
        assert retry(flaky) == "done"

    assert observed_delays == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0]
    assert sleeps == [
        pytest.approx(0.6),
        pytest.approx(1.2),
        pytest.approx(2.4),
        pytest.approx(4.8),
        pytest.approx(6.0),
    ]


def test_jittered_sleep_capped_at_max_delay() -> None:
    sleeps: list[float] = []
    retry = kr.KazooRetry(
        delay=50.0,
        backoff=2,
        max_jitter=0.4,
        max_delay=60.0,
        max_tries=5,
        sleep_func=sleeps.append,
    )
    func = _make_try_func(times=4)

    # Maximum jitter multiplier 1.4 would yield 70.0 and 84.0 without capping.
    with mock.patch("kazoo.retry.random.uniform", return_value=1.4):
        retry(func)

    assert sleeps == [60.0, 60.0, 60.0, 60.0]
    assert retry._cur_delay == 60.0


def test_copy_preserves_subclass_custom_init_and_resets_state() -> None:
    from kazoo.client import KazooClient
    from kazoo.handlers.threading import SequentialThreadingHandler

    class CustomRetry(kr.KazooRetry):
        def __init__(
            self,
            tag: str,
            *,
            max_tries: int | None = 2,
            delay: float = 0.0,
            sleep_func: Any = None,
            ignore_expire: bool = False,
        ) -> None:
            super().__init__(
                max_tries=max_tries,
                delay=delay,
                sleep_func=sleep_func,
                ignore_expire=ignore_expire,
            )
            self.tag = tag
            self.invocations: list[str] = []

        def __call__(self, func: Any, *args: Any, **kwargs: Any) -> Any:
            self.invocations.append(self.tag)
            return super().__call__(func, *args, **kwargs)

    handler = SequentialThreadingHandler()
    custom = CustomRetry(
        "audit",
        max_tries=3,
        delay=0.0,
        sleep_func=handler.sleep_func,
        ignore_expire=False,
    )
    custom._attempts = 2
    custom._cur_delay = 5.0
    custom._cur_stoptime = 123.0

    cloned = custom.copy()
    assert type(cloned) is CustomRetry
    assert cloned is not custom
    assert cloned.tag == "audit"
    assert cloned.retry_exceptions == custom.retry_exceptions
    assert ke.SessionExpiredError not in cloned.retry_exceptions
    assert cloned._attempts == 0
    assert cloned._cur_delay == 0.0
    assert cloned._cur_stoptime is None
    # Original remains untouched.
    assert custom._attempts == 2

    client = KazooClient(handler=handler, command_retry=custom)
    seen: list[str] = []

    class TrackingRetry(kr.KazooRetry):
        def __init__(self, label: str, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.label = label

        def __call__(self, func: Any, *args: Any, **kwargs: Any) -> Any:
            seen.append(self.label)
            return super().__call__(func, *args, **kwargs)

    tracker = TrackingRetry(
        "tracked", max_tries=2, delay=0.0, sleep_func=handler.sleep_func
    )
    tracked_client = KazooClient(handler=handler, command_retry=tracker)
    assert tracked_client.retry(lambda x: x + 1, 41) == 42
    assert seen == ["tracked"]
    assert client.retry(lambda: "ok") == "ok"


@pytest.mark.parametrize(
    "param", ["delay", "backoff", "max_delay", "deadline"]
)
@pytest.mark.parametrize("bad_val", [-0.1, -1, float("nan"), float("inf")])
def test_timing_params_reject_negative_or_non_finite(
    param: str, bad_val: float
) -> None:
    with pytest.raises(ValueError, match=param):
        _make_retry(**{param: bad_val})


@pytest.mark.parametrize(
    "param", ["delay", "backoff", "max_delay", "deadline"]
)
@pytest.mark.parametrize("bad_val", [True, False, "1.0"])
def test_timing_params_reject_invalid_types(param: str, bad_val: Any) -> None:
    with pytest.raises(TypeError, match=param):
        _make_retry(**{param: bad_val})


def test_float_backoff_supported() -> None:
    sleeps: list[float] = []
    retry = kr.KazooRetry(
        delay=1.0,
        backoff=1.5,
        max_jitter=0.0,
        max_delay=10.0,
        max_tries=4,
        sleep_func=sleeps.append,
    )
    func = _make_try_func(times=3)
    retry(func)
    assert sleeps == [
        pytest.approx(1.0),
        pytest.approx(1.5),
        pytest.approx(2.25),
    ]


@pytest.mark.parametrize(
    "bad_val", [float("nan"), float("inf"), float("-inf")]
)
def test_max_jitter_rejects_non_finite(bad_val: float) -> None:
    with pytest.raises(ValueError, match="max_jitter"):
        _make_retry(max_jitter=bad_val)


@pytest.mark.parametrize("bad_val", [True, False, "0.5", None])
def test_max_jitter_rejects_invalid_types(bad_val: Any) -> None:
    with pytest.raises(TypeError, match="max_jitter"):
        _make_retry(max_jitter=bad_val)


def test_max_jitter_clamps_finite_out_of_range() -> None:
    assert _make_retry(max_jitter=-0.5).max_jitter == 0.0
    assert _make_retry(max_jitter=2.5).max_jitter == 1.0
    assert _make_retry(max_jitter=0).max_jitter == 0.0


def test_interrupt_falsy_callable_is_still_invoked() -> None:
    class _FalsyInterrupt:
        def __init__(self) -> None:
            self.called = 0

        def __bool__(self) -> bool:
            return False

        def __call__(self) -> bool:
            self.called += 1
            return True

    intr = _FalsyInterrupt()
    retry = kr.KazooRetry(
        delay=0.05, max_tries=3, sleep_func=lambda _t: None, interrupt=intr
    )
    with pytest.raises(kr.InterruptedError):
        retry(_make_try_func(times=2))
    assert intr.called == 1


def test_deadline_rearms_after_reset_inside_func(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calling retry.reset() inside func (like ConnectionHandler does on
    SessionEstablished) must re-arm the deadline for subsequent disconnects."""
    import threading
    import time
    from types import SimpleNamespace

    now = [100.0]
    test_tid = threading.get_ident()
    real_monotonic = time.monotonic

    def fake_monotonic() -> float:
        if threading.get_ident() != test_tid:
            return real_monotonic()
        return now[0]

    def fake_sleep(dt: float) -> None:
        now[0] += dt

    monkeypatch.setattr(kr, "time", SimpleNamespace(monotonic=fake_monotonic))

    retry = kr.KazooRetry(
        max_tries=-1,
        delay=1.0,
        backoff=1,
        max_jitter=0.0,
        deadline=3.5,
        sleep_func=fake_sleep,
    )
    attempts = 0

    def connect_then_drop() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            # Connected at t=100.1, stay up for 10 minutes, then drop.
            now[0] = 100.1
            retry.reset()
            now[0] = 700.1
            raise kr.ForceRetryError("dropped after session established")
        if attempts > 20:
            raise AssertionError("deadline did not re-arm after retry.reset()")
        raise kr.ForceRetryError("still unreachable")

    with pytest.raises(kr.RetryFailedError, match="Exceeded retry deadline"):
        retry(connect_then_drop)

    # Fresh 3.5s window starts at t=700.1 (stoptime=703.6):
    # sleeps 1s (701.1), 1s (702.1), 1s (703.1), then 703.1 + 1.0 >= 703.6.
    assert attempts == 4
    assert now[0] == pytest.approx(703.1)

    # When delay >= deadline after reset(), fail immediately without sleeping.
    sleeps: list[float] = []
    retry_short = kr.KazooRetry(
        max_tries=-1,
        delay=5.0,
        backoff=1,
        max_jitter=0.0,
        deadline=2.0,
        sleep_func=sleeps.append,
    )

    def reset_and_fail() -> None:
        retry_short.reset()
        raise kr.ForceRetryError("dropped")

    with pytest.raises(kr.RetryFailedError, match="Exceeded retry deadline"):
        retry_short(reset_and_fail)
    assert sleeps == []
