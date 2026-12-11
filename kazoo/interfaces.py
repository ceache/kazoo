"""Kazoo Interfaces

Structural :class:`typing.Protocol` definitions for Kazoo's async result
contract (:class:`IAsyncResult`) and internal handler/socket protocols.

"""

from __future__ import annotations

import selectors
import socket
import ssl
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from typing_extensions import Buffer

from kazoo.protocol.states import KazooState, WatchedEvent

if TYPE_CHECKING:
    from types import TracebackType

    from kazoo.protocol.states import Callback

# public API

# Signature for functions called by add_listener
ListenerFunc = Callable[[KazooState], bool | None]

# Signatures for get, get_children and exists watches
WatchFunc = Callable[[WatchedEvent], Any]


T_contra = TypeVar("T_contra", contravariant=True)


class ICompletion(Protocol[T_contra]):
    """Minimal completion handle resolved or failed by protocol decoding."""

    def set(self, value: T_contra, /) -> None: ...
    def set_exception(self, exception: Exception, /) -> None: ...


class HasUnchroot(Protocol):
    """Protocol for stripping a chroot prefix from ZooKeeper paths."""

    def unchroot(self, path: str) -> str: ...


class HasFileNo(Protocol):
    """Protocol for objects that support a fileno method."""

    def fileno(self) -> int: ...


FdLike = int | HasFileNo


class Socket(HasFileNo, Protocol):
    """Protocol for objects that provide a ``socket.socket``-like interface.

    Required because greenlet socket implementations (such as gevent's) do not
    inherit from :class:`socket.socket`.
    """

    def close(self) -> None: ...

    def fileno(self) -> int: ...

    def getpeername(self) -> tuple[Any, ...]: ...

    def getsockname(self) -> tuple[Any, ...]: ...

    def recv(self, bufsize: int, flags: int = 0) -> bytes: ...

    def recv_into(
        self, buffer: Buffer, nbytes: int = 0, flags: int = 0
    ) -> int: ...

    def send(self, data: Buffer, flags: int = 0) -> int: ...

    def sendall(self, data: Buffer, flags: int = 0) -> None: ...

    def setblocking(self, flags: bool) -> None: ...

    def settimeout(self, value: float | None) -> None: ...

    def setsockopt(self, level: int, optname: int, value: int) -> None: ...

    def shutdown(self, flag: int) -> None: ...


class Lockable(Protocol):
    """This is what threading.Lock implements.

    In python 3.10+ it's available natively. Though given it has some
    very odd typing, I wouldn't put money on it.
    """

    def __enter__(self) -> bool | None: ...

    def __exit__(
        self,
        type_: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None: ...

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool: ...

    def release(self) -> int | None:
        """The gevent release returns an int..."""
        ...

    def locked(self) -> bool: ...


class ReentrantLock(Protocol):
    """This is what threading.RLock implements.

    In python 3.14+, it's the same as Lock, which adds to the fun.
    """

    def __enter__(self) -> bool | None: ...

    def __exit__(
        self,
        type_: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None: ...

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool: ...

    def release(self) -> None: ...


class Event(Protocol):
    """Protocol for threading.Event"""

    def is_set(self) -> bool: ...

    def set(self) -> None: ...

    def clear(self) -> None: ...

    def wait(self, timeout: float | None = None) -> bool: ...


class Threadlike(Protocol):
    """Protocol for something like a thread."""

    def join(self, timeout: float | None = None) -> None: ...


SpawnedFunc = Callable[..., Any]


class IHandler(Protocol):
    """A Callback Handler for Zookeeper completion and watch callbacks.

    This object must implement several methods responsible for
    determining how completion / watch callbacks are handled as well as
    the method for calling :class:`IAsyncResult` callback functions.

    These functions are used to abstract differences between a Python
    threading environment and asynchronous single-threaded environments
    like gevent. The minimum functionality needed for Kazoo to handle
    these differences is encompassed in this interface.

    The Handler should document how callbacks are called for:

    * Zookeeper completion events
    * Zookeeper watch events

    .. attribute:: name

        Human readable name of the Handler interface.

    .. attribute:: sleep_func

        Appropriate sleep function that can be called with a single
        argument and sleep.

    """

    # Declared as read-only properties on the Protocol so implementations
    # may provide class attributes or staticmethods.
    @property
    def name(self) -> str: ...

    @property
    def running(self) -> bool: ...

    @property
    def timeout_exception(self) -> type[BaseException]: ...

    @property
    def sleep_func(self) -> Callable[[float], Any]: ...

    @property
    def queue_impl(self) -> type[Any]: ...

    @property
    def ssl_context_cls(self) -> type[ssl.SSLContext]:
        """Return the :class:`ssl.SSLContext` subclass used by this handler."""
        return ssl.SSLContext

    def start(self) -> None:
        """Start the handler, used for setting up the handler."""

    def stop(self) -> None:
        """Stop the handler. Should block until the handler is safely
        stopped."""

    def select(
        self,
        rlist: Iterable[FdLike],
        wlist: Iterable[FdLike],
        xlist: Iterable[FdLike],
        timeout: float | None = None,
    ) -> tuple[Iterable[FdLike], Iterable[FdLike], Iterable[FdLike]]:
        """A select method that implements Python's select.select API"""

    def socket(self) -> Socket:
        """A socket method that implements Python's socket.socket API"""

    def create_selector(self) -> selectors.BaseSelector:
        """Return a new persistent :class:`selectors.BaseSelector` appropriate
        for this handler.

        This is the sole socket readiness-polling primitive on
        :class:`IHandler`.
        """
        return selectors.DefaultSelector()

    def yield_control(self) -> None:
        """Yield execution briefly to sibling coroutines/threads when draining
        large response bursts without returning to the selector.

        Cooperative greenlet handlers (gevent, eventlet) override this to
        yield to their hub without introducing wall-clock timer sleep. The
        default implementation is a no-op suitable for OS-thread handlers.
        """
        return

    def getaddrinfo(
        self,
        host: str | bytes | None,
        port: str | bytes | int | None,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> list[Any]:
        """Resolve *host*/*port* using the handler's socket implementation."""
        return socket.getaddrinfo(host, port, family, type, proto, flags)

    def create_connection(
        self,
        address: tuple[str, str | int],
        timeout: float | None = None,
        ssl_context: ssl.SSLContext | None = None,
        server_hostname: str | None = None,
    ) -> Socket:
        """Create a TCP connection, optionally wrapped with ``ssl_context``.

        :param address: ``(host, port)`` tuple to connect to.
        :param timeout: Optional socket timeout in seconds.
        :param ssl_context: Optional pre-built :class:`ssl.SSLContext` used
            to wrap the socket when TLS is enabled.
        :param server_hostname: Optional hostname for SNI and certificate
            hostname verification when ``ssl_context`` is provided.
        """

    def create_socket_pair(self) -> tuple[Socket, Socket]:
        """A socket method that implements Python's socket.socketpair API"""

    def event_object(self) -> Event:
        """Return an appropriate object that implements Python's
        threading.Event API"""

    def lock_object(self) -> Lockable:
        """Return an appropriate object that implements Python's
        threading.Lock API"""

    def rlock_object(self) -> ReentrantLock:
        """Return an appropriate object that implements Python's
        threading.RLock API"""

    def async_result(self) -> IAsyncResult:
        """Return an instance that conforms to the
        :class:`~IAsyncResult` interface appropriate for this
        handler"""

    def spawn(
        self, func: SpawnedFunc, *args: Any, **kwargs: Any
    ) -> Threadlike:
        """Spawn a function to run asynchronously

        :param args: args to call the function with.
        :param kwargs: keyword args to call the function with.

        This method should return immediately and execute the function
        with the provided args and kwargs in an asynchronous manner.

        """

    def dispatch_callback(self, callback: Callback) -> None:
        """Dispatch to the callback object

        :param callback: A :class:`~kazoo.protocol.states.Callback`
                         object to be called.

        """


class IAsyncResult(Protocol):
    """An Async Result object that can be queried for a value that has
    been set asynchronously.

    This object is modeled on the ``gevent`` AsyncResult object.

    The implementation must account for the fact that the :meth:`set`
    and :meth:`set_exception` methods will be called from within the
    Zookeeper thread which may require extra care under asynchronous
    environments.

    .. attribute:: value

        Holds the value passed to :meth:`set` if :meth:`set` was
        called. Otherwise `None`.

    .. attribute:: exception

        Holds the exception instance passed to :meth:`set_exception`
        if :meth:`set_exception` was called. Otherwise `None`.

    """

    __slots__ = ()

    def ready(self) -> bool:
        """Return `True` if and only if it holds a value or an
        exception"""

    def successful(self) -> bool:
        """Return `True` if and only if it is ready and holds a
        value"""

    def set(self, value: Any = None) -> None:
        """Store the value. Wake up the waiters.

        :param value: Value to store as the result.

        Any waiters blocking on :meth:`get` or :meth:`wait` are woken
        up. Sequential calls to :meth:`wait` and :meth:`get` will not
        block at all."""

    def set_exception(self, exception: Exception) -> None:
        """Store the exception. Wake up the waiters.

        :param exception: Exception to raise when fetching the value.

        Any waiters blocking on :meth:`get` or :meth:`wait` are woken
        up. Sequential calls to :meth:`wait` and :meth:`get` will not
        block at all."""

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        """Return the stored value or raise the exception

        :param block: Whether this method should block or return
                      immediately.
        :type block: bool
        :param timeout: How long to wait for a value when `block` is
                        `True`.
        :type timeout: float

        If this instance already holds a value / an exception, return /
        raise it immediately. Otherwise, block until :meth:`set` or
        :meth:`set_exception` has been called or until the optional
        timeout occurs."""

    def get_nowait(self) -> Any:
        """Return the value or raise the exception without blocking.

        If nothing is available, raise
        :exc:`~kazoo.exceptions.KazooTimeoutError`."""

    def wait(self, timeout: float | None = None) -> Any:
        """Block until the instance is ready.

        :param timeout: Maximum time in seconds to wait, or ``None`` to
            wait indefinitely.
        :type timeout: float | None
        :returns: ``True`` if the result is ready, ``False`` if the
            timeout expired first.
        :rtype: bool

        If this instance already holds a value or an exception, return
        ``True`` immediately without raising. Otherwise, block until
        :meth:`set` or :meth:`set_exception` has been called or until the
        optional timeout occurs."""

    def rawlink(self, callback: Callable[[Any], Any], /) -> None:
        """Register a callback to call when a value or an exception is
        set

        :param callback:
            A callback function to call after :meth:`set` or
            :meth:`set_exception` has been called. This function will
            be passed a single argument, this instance.
        :type callback: func

        """

    def unlink(self, callback: Callable[[Any], Any], /) -> None:
        """Remove the callback set by :meth:`rawlink`

        :param callback: A callback function to remove.
        :type callback: func

        """

    @property
    def value(self) -> Any:
        """The value set by :meth:`set` or ``None`` if no value has been
        set"""

    @property
    def exception(self) -> BaseException | None:
        """The exception set by :meth:`set_exception` or `None` if no
        exception has been set"""
