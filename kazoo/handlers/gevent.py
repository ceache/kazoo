"""A gevent based handler."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, ClassVar, cast

import gevent
import gevent.event
import gevent.hub
import gevent.queue
import gevent.selectors
import gevent.ssl
import gevent.thread
import greenlet
from gevent import socket
from gevent.lock import RLock

from kazoo.exceptions import KazooTimeoutError
from kazoo.handlers import utils
from kazoo.handlers._base import _SequentialHandlerBase
from kazoo.handlers.utils import selector_select
from kazoo.interfaces import IHandler

if TYPE_CHECKING:
    import selectors

    from kazoo.interfaces import (
        Event,
        FdLike,
        Lockable,
        ReentrantLock,
        Socket,
        SpawnedFunc,
    )

_using_libevent = gevent.__version__.startswith("0.")

log = logging.getLogger(__name__)


class _GeventRLock(RLock):
    """Gevent RLock accepting Python's ``timeout=-1`` sentinel."""

    __slots__ = ()

    def acquire(
        self, blocking: bool = True, timeout: float | None = -1
    ) -> bool:
        if timeout == -1:
            timeout = None
        elif not blocking and timeout is not None:
            raise ValueError("can't specify a timeout for a non-blocking call")
        elif timeout is not None and not (timeout >= 0):
            raise ValueError("timeout value must be strictly positive")
        return bool(super().acquire(blocking=blocking, timeout=timeout))


def _is_gevent_waiter(callback: Any) -> bool:
    """Return True if *callback* is an internal gevent waiter or switch."""
    if isinstance(callback, gevent.hub.Waiter):
        return True
    owner = getattr(callback, "__self__", None)
    return getattr(callback, "__name__", None) == "switch" and isinstance(
        owner, (greenlet.greenlet, gevent.hub.Waiter)
    )


class AsyncResult(gevent.event.AsyncResult):  # type: ignore[type-arg]
    """Gevent AsyncResult raising :exc:`~kazoo.exceptions.KazooTimeoutError`
    on timeout, returning a ``bool`` from :meth:`wait`, and dispatching
    :meth:`rawlink` callbacks through the handler's completion queue."""

    __slots__ = ("_handler", "_callbacks")

    def __init__(self, handler: SequentialGeventHandler | None = None) -> None:
        super().__init__()
        self._handler = handler
        self._callbacks: list[Callable[[Any], Any]] | None = None

    def wait(self, timeout: float | None = None) -> bool:
        super().wait(timeout)
        return bool(self.ready())

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        if block and not self.ready():
            self.wait(timeout)
        if not self.ready():
            raise KazooTimeoutError()
        return super().get(block=False)

    def get_nowait(self) -> Any:
        return self.get(block=False)

    def _flush_callbacks(self) -> None:
        callbacks = self._callbacks
        self._callbacks = None
        if callbacks:
            self._do_callbacks(callbacks)

    def set(self, value: Any = None) -> None:
        if self.ready():
            log.debug("AsyncResult already settled; ignoring set()")
            return
        super().set(value)
        self._flush_callbacks()

    set_result = set

    def set_exception(self, exception: Any, exc_info: Any = None) -> None:
        if self.ready():
            log.debug("AsyncResult already settled; ignoring set_exception()")
            return
        super().set_exception(exception, exc_info=exc_info)
        self._flush_callbacks()

    def rawlink(self, callback: Callable[[Any], Any], /) -> None:
        if _is_gevent_waiter(callback):
            super().rawlink(callback)
            return
        if self.ready():
            self._do_callbacks([callback])
            return
        if self._callbacks is None:
            self._callbacks = [callback]
        elif callback not in self._callbacks:
            self._callbacks.append(callback)

    def unlink(self, callback: Callable[[Any], Any], /) -> None:
        if _is_gevent_waiter(callback):
            super().unlink(callback)
            return
        if self.ready():
            return
        if self._callbacks is not None and callback in self._callbacks:
            self._callbacks.remove(callback)

    def _do_callbacks(self, callbacks: list[Callable[[Any], Any]]) -> None:
        utils.dispatch_async_callbacks(self._handler, self, callbacks)


class SequentialGeventHandler(_SequentialHandlerBase, IHandler):
    """Gevent handler for sequentially executing callbacks.

    This handler executes callbacks in a sequential manner. A queue is
    created for each of the callback events, so that each type of event
    has its callback type run sequentially. These are split into two
    queues, one for watch events and one for async result completion
    callbacks.

    Each queue type has a greenlet worker that pulls the callback event
    off the queue and runs it in the order the client sees it.

    This split helps ensure that watch callbacks won't block session
    re-establishment should the connection be lost during a Zookeeper
    client call.

    Watch and completion callbacks should avoid blocking behavior as
    the next callback of that type won't be run until it completes. If
    you need to block, spawn a new greenlet and return immediately so
    callbacks can proceed.

    .. note::

        Completion callbacks can block to wait on Zookeeper calls, but
        no other completion callbacks will execute until the callback
        returns.

    """

    name = "sequential_gevent_handler"
    _socket_module: ClassVar[Any] = socket
    queue_impl = gevent.queue.Queue
    queue_empty = gevent.queue.Empty
    sleep_func = staticmethod(gevent.sleep)
    ssl_context_cls = gevent.ssl.SSLContext

    def __init__(self) -> None:
        """Create a :class:`SequentialGeventHandler` instance"""
        super().__init__()

    def _current_worker(self) -> Any:
        return gevent.getcurrent()

    def create_selector(self) -> selectors.BaseSelector:
        return gevent.selectors.DefaultSelector()

    def yield_control(self) -> None:
        """Yield to the gevent hub so sibling greenlets can make progress."""
        gevent.sleep(0)

    def select(
        self, *args: Any, **kwargs: Any
    ) -> tuple[Iterable[FdLike], Iterable[FdLike], Iterable[FdLike]]:
        # FIXME use the correct arguments, not *args, *kwargs
        return selector_select(
            # Likely a bug in mypy (see
            # https://github.com/python/mypy/issues/6799)
            *args,
            selectors_module=gevent.selectors,
            **kwargs,  # type: ignore[misc]
        )

    def socket(self) -> Socket:
        return utils.create_tcp_socket(socket)

    def event_object(self) -> Event:
        """Create an appropriate Event object"""
        return cast("Event", gevent.event.Event())

    def lock_object(self) -> Lockable:
        """Create an appropriate Lock object"""
        return cast(
            "Lockable",
            gevent.thread.allocate_lock(),  # type: ignore[no-untyped-call]
        )

    def rlock_object(self) -> ReentrantLock:
        """Create an appropriate RLock object"""
        return _GeventRLock()

    def async_result(self) -> AsyncResult:
        """Create a :class:`AsyncResult` instance

        Completion callbacks registered with :meth:`~AsyncResult.rawlink`
        are dispatched sequentially through this handler's
        ``completion_queue`` worker greenlet while the handler is running.

        """
        return AsyncResult(self)

    def spawn(
        self, func: SpawnedFunc, *args: Any, **kwargs: Any
    ) -> gevent.Greenlet[..., Any]:
        """Spawn a function to run asynchronously"""
        return gevent.spawn(func, *args, **kwargs)
