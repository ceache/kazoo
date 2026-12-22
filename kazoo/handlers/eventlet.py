"""A eventlet based handler."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar, cast

import eventlet
from eventlet import queue as green_queue
from eventlet.green import selectors as green_selectors
from eventlet.green import socket as green_socket
from eventlet.green import ssl as green_ssl
from eventlet.green import threading as green_threading

from kazoo.handlers import utils
from kazoo.handlers._base import _SequentialHandlerBase
from kazoo.interfaces import IHandler

if TYPE_CHECKING:
    import selectors

    from kazoo.interfaces import (
        Event,
        Lockable,
        ReentrantLock,
        SpawnedFunc,
    )


def _create_condition() -> Any:
    return green_threading.Condition(  # type: ignore[attr-defined]
        green_threading.Lock()  # type: ignore[attr-defined]
    )


class AsyncResult(utils.AsyncResult):
    """A one-time event that stores a value or an exception"""

    __slots__ = ()

    def __init__(self, handler: IHandler) -> None:
        super().__init__(handler, _create_condition)


class SequentialEventletHandler(_SequentialHandlerBase, IHandler):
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
    _socket_module: ClassVar[Any] = green_socket
    queue_impl = green_queue.LightQueue
    sleep_func = staticmethod(eventlet.sleep)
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

    def create_selector(self) -> selectors.BaseSelector:
        return cast(
            "selectors.BaseSelector", green_selectors.DefaultSelector()
        )

    def yield_control(self) -> None:
        """Yield to the eventlet hub so sibling greenlets can make progress."""
        eventlet.sleep(0)  # type: ignore[no-untyped-call]

    def async_result(self) -> AsyncResult:
        return AsyncResult(self)

    def spawn(
        self, func: SpawnedFunc, *args: Any, **kwargs: Any
    ) -> green_threading.Thread:  # type: ignore[name-defined]
        t = green_threading.Thread(  # type: ignore[attr-defined]
            target=func, args=args, kwargs=kwargs
        )
        t.daemon = True
        t.start()
        return t
