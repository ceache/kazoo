"""A threading based handler.

The :class:`SequentialThreadingHandler` is intended for regular Python
environments that use threads.

.. warning::

    Do not use :class:`SequentialThreadingHandler` with applications
    using asynchronous event loops (like gevent). Use the
    :class:`~kazoo.handlers.gevent.SequentialGeventHandler` instead.

"""

from __future__ import annotations

import queue
import socket
import ssl
import threading
import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, cast

from kazoo.handlers import utils
from kazoo.handlers._base import _SequentialHandlerBase
from kazoo.handlers.utils import selector_select
from kazoo.interfaces import IHandler

if TYPE_CHECKING:
    from kazoo.interfaces import (
        Event,
        FdLike,
        Lockable,
        ReentrantLock,
        Socket,
        SpawnedFunc,
    )


def _to_fileno(obj: FdLike) -> int:
    if isinstance(obj, int):
        fd = int(obj)
    elif hasattr(obj, "fileno"):
        fd = obj.fileno()
        if not isinstance(fd, int):
            raise TypeError("fileno() returned a non-integer")
        fd = int(fd)
    else:
        raise TypeError("argument must be an int, or have a fileno() method.")

    if fd < 0:
        raise ValueError(
            "file descriptor cannot be a negative integer (%d)" % (fd,)
        )

    return fd


class KazooTimeoutError(Exception):
    pass


def _create_condition() -> threading.Condition:
    return threading.Condition(threading.Lock())


class AsyncResult(utils.AsyncResult):
    """A one-time event that stores a value or an exception"""

    __slots__ = ()

    def __init__(self, handler: Any) -> None:
        super().__init__(handler, _create_condition, KazooTimeoutError)


class SequentialThreadingHandler(_SequentialHandlerBase, IHandler):
    """Threading handler for sequentially executing callbacks.

    This handler executes callbacks in a sequential manner. A queue is
    created for each of the callback events, so that each type of event
    has its callback type run sequentially. These are split into two
    queues, one for watch events and one for async result completion
    callbacks.

    Each queue type has a thread worker that pulls the callback event
    off the queue and runs it in the order the client sees it.

    This split helps ensure that watch callbacks won't block session
    re-establishment should the connection be lost during a Zookeeper
    client call.

    Watch and completion callbacks should avoid blocking behavior as
    the next callback of that type won't be run until it completes. If
    you need to block, spawn a new thread and return immediately so
    callbacks can proceed.

    .. note::

        Completion callbacks can block to wait on Zookeeper calls, but
        no other completion callbacks will execute until the callback
        returns.

    """

    name = "sequential_threading_handler"
    timeout_exception = KazooTimeoutError
    sleep_func = staticmethod(time.sleep)  # type: ignore[assignment]
    queue_impl = queue.Queue
    queue_empty = queue.Empty
    ssl_context_cls = ssl.SSLContext

    def __init__(self) -> None:
        """Create a :class:`SequentialThreadingHandler` instance"""
        super().__init__()

    def _make_internal_queue(self) -> queue.SimpleQueue[Any]:
        return queue.SimpleQueue()

    def _current_worker(self) -> threading.Thread:
        return threading.current_thread()

    def select(
        self, *args: Any, **kwargs: Any
    ) -> tuple[Iterable[FdLike], Iterable[FdLike], Iterable[FdLike]]:
        return selector_select(*args, **kwargs)

    def socket(self) -> Socket:
        return utils.create_tcp_socket(socket)

    def create_connection(
        self,
        address: tuple[str, str | int],
        timeout: float | None = None,
        ssl_context: ssl.SSLContext | None = None,
        server_hostname: str | None = None,
    ) -> Socket:
        return utils.create_tcp_connection(
            socket,
            address,
            timeout=timeout,
            ssl_context=ssl_context,
            server_hostname=server_hostname,
        )

    def create_socket_pair(self) -> tuple[Socket, Socket]:
        return utils.create_socket_pair(socket)

    def event_object(self) -> Event:
        """Create an appropriate Event object"""
        return threading.Event()

    def lock_object(self) -> Lockable:
        """Create a lock object"""
        # Note: This is not ideal, but the ContextManager Protocol seems to
        # think you should return an object of the same type.
        return cast("Lockable", threading.Lock())

    def rlock_object(self) -> ReentrantLock:
        """Create an appropriate RLock object"""
        return cast("ReentrantLock", threading.RLock())

    def async_result(self) -> AsyncResult:
        """Create a :class:`AsyncResult` instance"""
        return AsyncResult(self)

    def spawn(
        self, func: SpawnedFunc, *args: Any, **kwargs: Any
    ) -> threading.Thread:
        t = threading.Thread(
            target=func, args=args, kwargs=kwargs, daemon=True
        )
        t.start()
        return t
