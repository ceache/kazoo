"""A eventlet based handler."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Generator
from typing import TYPE_CHECKING, Any, cast

import eventlet
from eventlet import queue as green_queue
from eventlet.green import selectors as green_selectors
from eventlet.green import socket as green_socket
from eventlet.green import ssl as green_ssl
from eventlet.green import threading as green_threading

from kazoo.handlers import utils
from kazoo.handlers._base import _SequentialHandlerBase
from kazoo.handlers.utils import selector_select

if TYPE_CHECKING:
    import ssl

    from kazoo.interfaces import (
        Event,
        FdLike,
        IHandler,
        Lockable,
        ReentrantLock,
        Socket,
        SpawnedFunc,
    )


@contextlib.contextmanager
def _yield_before_after() -> Generator[None, None, None]:
    # Yield to any other co-routines...
    #
    # See: http://eventlet.net/doc/modules/greenthread.html
    # for how this zero sleep is really a cooperative yield to other potential
    # co-routines...
    eventlet.sleep(0)  # type: ignore[no-untyped-call]
    try:
        yield
    finally:
        eventlet.sleep(0)  # type: ignore[no-untyped-call]


class TimeoutError(Exception):
    pass


def _create_condition() -> Any:
    return green_threading.Condition(  # type: ignore[attr-defined]
        green_threading.Lock()  # type: ignore[attr-defined]
    )


class AsyncResult(utils.AsyncResult):
    """A one-time event that stores a value or an exception"""

    __slots__ = ()

    def __init__(self, handler: IHandler) -> None:
        super().__init__(
            handler,
            _create_condition,
            TimeoutError,
        )


# FIXME This should inherit from IHandler
class SequentialEventletHandler(_SequentialHandlerBase):
    """Eventlet handler for sequentially executing callbacks.

    This handler executes callbacks in a sequential manner. A queue is
    created for each of the callback events, so that each type of event
    has its callback type run sequentially. These are split into two
    queues, one for watch events and one for async result completion
    callbacks.

    Each queue type has a greenthread worker that pulls the callback event
    off the queue and runs it in the order the client sees it.

    This split helps ensure that watch callbacks won't block session
    re-establishment should the connection be lost during a Zookeeper
    client call.

    Watch and completion callbacks should avoid blocking behavior as
    the next callback of that type won't be run until it completes. If
    you need to block, spawn a new greenthread and return immediately so
    callbacks can proceed.

    .. note::

        Completion callbacks can block to wait on Zookeeper calls, but
        no other completion callbacks will execute until the callback
        returns.

    """

    name = "sequential_eventlet_handler"
    queue_impl = green_queue.LightQueue
    queue_empty = green_queue.Empty
    sleep_func = staticmethod(eventlet.sleep)
    timeout_exception = TimeoutError
    ssl_context_cls = green_ssl.GreenSSLContext

    def __init__(self) -> None:
        """Create a :class:`SequentialEventletHandler` instance"""
        super().__init__()

    def _spawn_worker(
        self, target: Callable[[], None]
    ) -> eventlet.greenthread.GreenThread:
        return cast(
            "eventlet.greenthread.GreenThread",
            eventlet.spawn(target),  # type: ignore[no-untyped-call]
        )

    def _join_worker(self, worker: eventlet.greenthread.GreenThread) -> None:
        try:
            worker.wait()  # type: ignore[no-untyped-call]
        except BaseException:
            if not worker.dead:
                raise

    def _current_worker(self) -> Any:
        return eventlet.getcurrent()

    def yield_control(self) -> None:
        """Yield to the eventlet hub so sibling greenlets can make progress."""
        eventlet.sleep(0)  # type: ignore[no-untyped-call]

    def socket(self) -> Socket:
        return utils.create_tcp_socket(green_socket)

    def create_socket_pair(self) -> tuple[Socket, Socket]:
        return utils.create_socket_pair(green_socket)

    def event_object(self) -> Event:
        return cast(
            "Event",
            green_threading.Event(),  # type: ignore[attr-defined]
        )

    def lock_object(self) -> Lockable:
        return cast(
            "Lockable",
            green_threading.Lock(),  # type: ignore[attr-defined]
        )

    def rlock_object(self) -> ReentrantLock:
        return cast(
            "ReentrantLock",
            green_threading.RLock(),  # type: ignore[attr-defined]
        )

    def create_connection(
        self,
        address: tuple[str, str | int],
        timeout: float | None = None,
        ssl_context: ssl.SSLContext | None = None,
        server_hostname: str | None = None,
    ) -> Socket:
        return utils.create_tcp_connection(
            green_socket,
            address,
            timeout=timeout,
            ssl_context=ssl_context,
            server_hostname=server_hostname,
        )

    # FIXME fix parameters
    def select(
        self, *args: Any, **kwargs: Any
    ) -> tuple[list[FdLike], list[FdLike], list[FdLike]]:
        with _yield_before_after():
            # Following appears to be a bug in mypy (see
            # https://github.com/python/mypy/issues/6799)
            return selector_select(
                *args,
                selectors_module=green_selectors,  # type: ignore[misc]
                **kwargs,
            )

    def async_result(self) -> AsyncResult:
        return AsyncResult(self)  # type: ignore[arg-type]

    def spawn(
        self, func: SpawnedFunc, *args: Any, **kwargs: Any
    ) -> green_threading.Thread:  # type: ignore[name-defined]
        t = green_threading.Thread(  # type: ignore[attr-defined]
            target=func, args=args, kwargs=kwargs
        )
        t.daemon = True
        t.start()
        return t
