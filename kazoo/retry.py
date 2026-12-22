from __future__ import annotations

import copy
import math
import random
import time
from collections.abc import Callable
from typing import Any, TypeVar

from typing_extensions import Self

from kazoo.exceptions import (
    ConnectionClosedError,
    ConnectionLoss,
    KazooException,
    OperationTimeoutError,
    SessionExpiredError,
)


class ForceRetryError(Exception):
    """Raised when some recipe logic wants to force a retry."""


class RetryFailedError(KazooException):
    """Raised when retrying an operation ultimately failed, after
    retrying the maximum number of attempts.
    """


class InterruptedError(RetryFailedError):
    """Raised when the retry is forcibly interrupted by the interrupt
    function"""


class KazooRetry:
    """Helper for retrying a method in the face of retry-able
    exceptions"""

    RETRY_EXCEPTIONS = (ConnectionLoss, OperationTimeoutError, ForceRetryError)

    EXPIRED_EXCEPTIONS = (SessionExpiredError,)

    RETRY_RETURN = TypeVar("RETRY_RETURN")

    def __init__(
        self,
        max_tries: int | None = 1,
        delay: float = 0.1,
        backoff: float = 2,
        max_jitter: float = 0.4,
        max_delay: float = 60.0,
        ignore_expire: bool = True,
        sleep_func: Callable[[float], None] = time.sleep,
        deadline: float | None = None,
        interrupt: Callable[[], bool] | None = None,
    ) -> None:
        """Create a :class:`KazooRetry` instance for retrying function
        calls.

        :param max_tries: How many times to retry the command. -1 or None
                          means infinite tries.
        :param delay: Initial delay between retry attempts.
        :param backoff: Backoff multiplier between retry attempts.
                        Defaults to 2 for exponential backoff.
        :param max_jitter: Percentage of jitter to apply to each retry's delay
                           to ensure all clients do not hammer the server at
                           the same time. Between 0.0 and 1.0.
        :param max_delay: Maximum delay in seconds, regardless of other
                          backoff settings. Defaults to one minute.
        :param ignore_expire:
            Whether a session expiration should be ignored and treated
            as a retry-able command.
        :param interrupt:
            Function that will be called with no args that may return
            True if the retry should be ceased immediately. This will
            be called no more than every 0.1 seconds during a wait
            between retries.

        """
        if max_tries is not None:
            if isinstance(max_tries, bool) or not isinstance(max_tries, int):
                raise TypeError(
                    "max_tries must be None, -1, or a non-negative int"
                )
            if max_tries < -1:
                raise ValueError(
                    "max_tries must be None, -1, or a non-negative int"
                )
        for name, value in (
            ("delay", delay),
            ("backoff", backoff),
            ("max_delay", max_delay),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a non-negative number")
            if not math.isfinite(value) or value < 0:
                raise ValueError(
                    f"{name} must be a finite non-negative number"
                )
        if isinstance(max_jitter, bool) or not isinstance(
            max_jitter, (int, float)
        ):
            raise TypeError("max_jitter must be a finite number")
        if not math.isfinite(max_jitter):
            raise ValueError("max_jitter must be a finite number")
        if deadline is not None:
            if isinstance(deadline, bool) or not isinstance(
                deadline, (int, float)
            ):
                raise TypeError(
                    "deadline must be None or a non-negative number"
                )
            if not math.isfinite(deadline) or deadline < 0:
                raise ValueError(
                    "deadline must be a finite non-negative number"
                )
        self.max_tries = max_tries
        self.delay = delay
        self.backoff = backoff
        # Ensure max_jitter is in [0.0, 1.0]
        self.max_jitter = max(min(float(max_jitter), 1.0), 0.0)
        self.max_delay = float(max_delay)
        self._attempts = 0
        self._cur_delay: float = float(delay)
        self.deadline = deadline
        self._cur_stoptime: float | None = None
        self.sleep_func = sleep_func
        self.retry_exceptions: tuple[type[Exception], ...] = (
            self.RETRY_EXCEPTIONS
        )
        self.interrupt = interrupt
        if ignore_expire:
            self.retry_exceptions += self.EXPIRED_EXCEPTIONS

    def reset(self) -> None:
        """Reset the attempt counter"""
        self._attempts = 0
        self._cur_delay = float(self.delay)
        self._cur_stoptime = None

    def copy(self) -> Self:
        """Return a clone of this retry manager"""
        obj = copy.copy(self)
        obj.reset()
        return obj

    def __call__(
        self,
        func: Callable[..., RETRY_RETURN],
        *args: Any,
        **kwargs: Any,
    ) -> RETRY_RETURN:
        """Call a function with arguments until it completes without
        throwing a Kazoo exception

        :param func: Function to call
        :param args: Positional arguments to call the function with
        :param kwargs: Keyword arguments to call the function with

        The function will be called until it doesn't throw one of the
        retryable exceptions (ConnectionLoss, OperationTimeout, or
        ForceRetryError), and optionally retrying on session
        expiration.

        """
        self.reset()
        if self.deadline is not None:
            self._cur_stoptime = time.monotonic() + self.deadline

        while True:
            try:
                return func(*args, **kwargs)
            except ConnectionClosedError:
                raise
            except self.retry_exceptions as exc:
                self._attempts += 1
                # Note: max_tries == -1 or None means infinite tries.
                if (
                    self.max_tries is not None
                    and self.max_tries >= 0
                    and self._attempts >= self.max_tries
                ):
                    raise RetryFailedError("Too many retry attempts") from exc
                jitter = random.uniform(
                    1.0 - self.max_jitter, 1.0 + self.max_jitter
                )
                sleeptime = min(self._cur_delay * jitter, self.max_delay)

                if self.deadline is not None:
                    now = time.monotonic()
                    if self._cur_stoptime is None:
                        # func() called reset() (e.g., after establishing a
                        # session); start a fresh deadline window for this
                        # retry sequence.
                        self._cur_stoptime = now + self.deadline
                    if now + sleeptime >= self._cur_stoptime:
                        raise RetryFailedError(
                            "Exceeded retry deadline"
                        ) from exc

                if self.interrupt is not None:
                    if self.interrupt():
                        raise InterruptedError()
                    remain_time = sleeptime
                    while remain_time > 0:
                        # Break the time period down and sleep for no
                        # longer than 0.1 before calling the interrupt
                        self.sleep_func(min(0.1, remain_time))
                        remain_time -= 0.1
                        if self.interrupt():
                            raise InterruptedError()
                else:
                    self.sleep_func(sleeptime)
                self._cur_delay = min(
                    float(self._cur_delay) * self.backoff, self.max_delay
                )
