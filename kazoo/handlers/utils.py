"""Kazoo handler helpers"""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Callable
from enum import Enum, auto
from typing import TYPE_CHECKING, Any, Literal, ParamSpec, TypeVar, cast

from kazoo.exceptions import KazooTimeoutError
from kazoo.interfaces import IAsyncResult

if TYPE_CHECKING:
    import ssl
    from types import ModuleType

    from kazoo.interfaces import Socket


log = logging.getLogger(__name__)


class _Unset(Enum):
    """Sentinel distinguishing an unsettled AsyncResult from a None value."""

    UNSET = auto()


_UNSET: Literal[_Unset.UNSET] = _Unset.UNSET

CallbackFunc = Callable[..., Any]


def dispatch_async_callbacks(
    handler: Any,
    async_result: Any,
    callbacks: list[CallbackFunc],
) -> None:
    """Execute or enqueue callbacks registered via :meth:`rawlink`.

    When *handler* is running, callbacks are scheduled atomically on its
    completion queue (synchronized against ``stop()`` for sequential
    handlers). When stopped or absent, callbacks execute inline in order
    with exceptions logged and isolated.
    """
    if not callbacks:
        return
    enqueue = getattr(handler, "_enqueue_completions", None)
    if enqueue is not None and enqueue(async_result, callbacks):
        return
    for callback in callbacks:
        try:
            callback(async_result)
        except Exception:
            log.exception("Exception in AsyncResult callback")


class AsyncResult(IAsyncResult):
    """A one-time event that stores a value or an exception"""

    __slots__ = (
        "_handler",
        "_exception",
        "_condition",
        "_callbacks",
        "_value",
    )

    def __init__(
        self,
        handler: Any,
        condition_factory: Callable[[], Any],
    ) -> None:
        self._handler = handler
        self._exception: Exception | Literal[_Unset.UNSET] | None = _UNSET
        self._condition = condition_factory()
        self._callbacks: list[CallbackFunc] | None = None
        self._value: Any = None

    @property
    def value(self) -> Any:
        return self._value

    def ready(self) -> bool:
        """Return true if and only if it holds a value or an
        exception"""
        return self._exception is not _UNSET

    def successful(self) -> bool:
        """Return true if and only if it is ready and holds a value"""
        return self._exception is None

    @property
    def exception(self) -> Exception | None:
        if self._exception is not _UNSET:
            return self._exception
        return None

    def _settle(
        self, value: Any, exception: Exception | None, method_name: str
    ) -> None:
        with self._condition:
            if self._exception is not _UNSET:
                log.debug(
                    "AsyncResult already settled; ignoring %s()",
                    method_name,
                )
                return
            if exception is None:
                self._value = value
            self._exception = exception
            callbacks = self._callbacks
            self._callbacks = None
            self._condition.notify_all()
        if callbacks:
            self._do_callbacks(callbacks)

    def set(self, value: Any = None) -> None:
        """Store the value. Wake up the waiters."""
        self._settle(value, None, "set")

    def set_exception(self, exception: Exception) -> None:
        """Store the exception. Wake up the waiters."""
        self._settle(None, exception, "set_exception")

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        """Return the stored value or raise the exception.

        If there is no value raises :exc:`~kazoo.exceptions.KazooTimeoutError`.

        """
        exc = self._exception
        if exc is _UNSET:
            with self._condition:
                if self._exception is _UNSET and block:
                    self._condition.wait(timeout)
                exc = self._exception
        if exc is _UNSET:
            raise KazooTimeoutError()
        if exc is None:
            return self._value
        raise exc

    def get_nowait(self) -> Any:
        """Return the value or raise the exception without blocking.

        If nothing is available, raises
        :exc:`~kazoo.exceptions.KazooTimeoutError`.

        """
        return self.get(block=False)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the instance is ready."""
        if self._exception is not _UNSET:
            return True
        with self._condition:
            if self._exception is _UNSET:
                self._condition.wait(timeout)
            return self._exception is not _UNSET

    def rawlink(self, callback: CallbackFunc) -> None:
        """Register a callback to call when a value or an exception is
        set"""
        with self._condition:
            if self.ready():
                dispatch_now = True
            else:
                dispatch_now = False
                if self._callbacks is None:
                    self._callbacks = [callback]
                elif callback not in self._callbacks:
                    self._callbacks.append(callback)

        if dispatch_now:
            self._do_callbacks([callback])

    def unlink(self, callback: CallbackFunc) -> None:
        """Remove the callback set by :meth:`rawlink`"""
        with self._condition:
            if self.ready():
                # Already triggered, ignore
                return

            if self._callbacks is not None and callback in self._callbacks:
                self._callbacks.remove(callback)

    def _do_callbacks(self, callbacks: list[CallbackFunc]) -> None:
        dispatch_async_callbacks(self._handler, self, callbacks)


def _set_default_tcpsock_options(module: ModuleType, sock: Socket) -> None:
    sock.setsockopt(module.IPPROTO_TCP, module.TCP_NODELAY, 1)


def create_socket_pair(module: ModuleType) -> tuple[Socket, Socket]:
    """Create a connected pair of sockets using ``module.socketpair()``."""
    return cast("tuple[Socket, Socket]", module.socketpair())


def create_tcp_connection(
    module: ModuleType,
    address: tuple[str, str | int],
    timeout: float | None = None,
    ssl_context: ssl.SSLContext | None = None,
    server_hostname: str | None = None,
) -> Socket:
    if timeout is None:
        # Match socket.create_connection()'s fallback to the default timeout.
        timeout = module.getdefaulttimeout()

    end: float | None = None
    if timeout is not None:
        # Reject <= 0 and NaN because socket.settimeout(0) enables non-blocking
        # mode and NaN bypasses numeric comparisons.
        if not (timeout > 0):
            raise module.timeout("timed out")
        end = time.monotonic() + timeout

    raw_sock: Any = module.create_connection(address, timeout)
    sock: Socket = raw_sock
    try:
        if ssl_context is not None:
            handshake_timeout: float | None = None
            if end is not None:
                handshake_timeout = end - time.monotonic()
                if not (handshake_timeout > 0):
                    raise module.timeout("timed out")
            sock = cast(
                "Socket",
                ssl_context.wrap_socket(
                    raw_sock,
                    server_hostname=server_hostname,
                    do_handshake_on_connect=False,
                ),
            )
            _set_default_tcpsock_options(module, sock)
            sock.settimeout(handshake_timeout)
            sock.do_handshake()  # type: ignore[attr-defined]
            if end is not None:
                sock.settimeout(timeout)
        else:
            _set_default_tcpsock_options(module, sock)
    except BaseException:
        sock.close()
        raise
    return sock


CapturedResult = TypeVar("CapturedResult")
GenericArgs = ParamSpec("GenericArgs")


def capture_exceptions(
    async_result: IAsyncResult,
) -> Callable[
    [Callable[GenericArgs, CapturedResult]],
    Callable[GenericArgs, CapturedResult | None],
]:
    """Return a new decorated function that propagates the exceptions of the
    wrapped function to an async_result.

    :param async_result: An async result implementing :class:`IAsyncResult`

    """

    def capture(
        function: Callable[GenericArgs, CapturedResult],
    ) -> Callable[GenericArgs, CapturedResult | None]:
        @functools.wraps(function)
        def captured_function(
            *args: GenericArgs.args, **kwargs: GenericArgs.kwargs
        ) -> CapturedResult | None:
            try:
                return function(*args, **kwargs)
            except Exception as exc:
                async_result.set_exception(exc)
                return None

        return captured_function

    return capture


def wrap(
    async_result: IAsyncResult,
) -> Callable[
    [Callable[GenericArgs, CapturedResult]],
    Callable[GenericArgs, CapturedResult | None],
]:
    """Return a new decorated function that propagates the return value or
    exception of wrapped function to an async_result.  NOTE: Only propagates a
    non-None return value.

    :param async_result: An async result implementing :class:`IAsyncResult`

    """

    def capture(
        function: Callable[GenericArgs, CapturedResult],
    ) -> Callable[GenericArgs, CapturedResult | None]:
        @functools.wraps(function)
        def captured_function(
            *args: GenericArgs.args, **kwargs: GenericArgs.kwargs
        ) -> CapturedResult | None:
            try:
                value = function(*args, **kwargs)
            except Exception as exc:
                async_result.set_exception(exc)
                return None
            if value is not None:
                async_result.set(value)
            return value

        return captured_function

    return capture
