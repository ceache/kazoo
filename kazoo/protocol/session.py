"""Transport-agnostic ZooKeeper session managers and packet router.

This module contains pure, socket-free protocol session components extracted
from :mod:`kazoo.protocol.connection`:

* :class:`RequestManager`: client request queue, positive-XID pending FIFO,
  dedicated ``auth_pending`` queue, and 31-bit XID generator.
* :class:`WatcherManager`: one-shot, persistent, and persistent-recursive
  watcher registries.
* :class:`PacketRouter`: decoded :data:`ServerPacket` validation and dispatch.
* :func:`_exception_to_event`: I/O exception to state-machine event mapping.
"""

from __future__ import annotations

import logging
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from typing import TYPE_CHECKING, Any

from kazoo.exceptions import (
    EXCEPTIONS,
    AuthFailedError,
    ConnectionDropped,
    ConnectionLoss,
    KazooException,
    KazooTimeoutError,
    NoNodeError,
    OperationTimeoutError,
    ReplyTooLargeError,
    SASLException,
    SessionClosedRequireSaslError,
    SessionExpiredError,
    SessionMovedError,
    ThrottledOpError,
    _error_for_code,
)
from kazoo.loggingsupport import BLATHER
from kazoo.protocol.serialization import (
    AddWatch,
    AuthResponse,
    Close,
    Connect,
    Create,
    Create2,
    CreateContainer,
    CreateTTL,
    Exists,
    GetChildren,
    GetChildren2,
    PingResponse,
    RemoveWatches,
    ReservedXID,
    ResponsePacket,
    SASLResponse,
    Sync,
    Transaction,
    WatchPacket,
)
from kazoo.protocol.statemachine import (
    Authenticating,
    AuthFailedEvent,
    AuthPacketCompleted,
    AuthStage,
    ClientEvent,
    ClientState,
    ConnectionLostEvent,
    ConnectResponseReceived,
    Handshaking,
    RWServerFoundEvent,
    SASLChallengeReceived,
    SessionClosedEvent,
    SessionExpiredEvent,
    is_stopping_or_stopped,
)
from kazoo.protocol.states import (
    EVENT_TYPE_MAP,
    AddWatchMode,
    Callback,
    EventType,
    KeeperState,
    WatchedEvent,
    WatcherType,
)

if TYPE_CHECKING:
    from kazoo.interfaces import ICompletion, Lockable, WatchFunc
    from kazoo.protocol.serialization import ServerPacket


# Special testing hook objects used to force a session expired or drop error as
# if it came from the server.
_SESSION_EXPIRED = object()
_CONNECTION_DROP = object()

STOP_CONNECTING = object()

_UNCHROOT_PATH_TYPES = frozenset((Sync.type, Create.type))
_UNCHROOT_TUPLE_TYPES = frozenset(
    (Create2.type, CreateContainer.type, CreateTTL.type)
)


class RWServerAvailable(Exception):
    """Thrown if a RW Server becomes available"""


class RequestManager:
    """Encapsulates client request queuing, in-flight pending requests, and
    XID sequence generation.
    """

    __slots__ = ("queue", "pending", "auth_pending", "xid", "_queue_lock")

    def __init__(self, lock: Lockable) -> None:
        self.queue: deque[tuple[Any, ICompletion[Any] | None]] = deque()
        self.pending: deque[tuple[Any, ICompletion[Any] | None, int]] = deque()
        self.auth_pending: deque[ICompletion[Any] | None] = deque()
        self.xid: int | None = None
        self._queue_lock: Lockable = lock

    def reset_xid(self, value: int = 0) -> None:
        """Reset the XID counter for a new connection attempt."""
        self.xid = value

    def peek_next_xid(self) -> int:
        """Return the next positive 31-bit XID without advancing."""
        return ((self.xid or 0) % 2147483647) + 1

    def next_xid(self) -> int:
        """Advance and return the next positive 31-bit XID."""
        self.xid = self.peek_next_xid()
        return self.xid

    def enqueue(
        self, request: Any, async_object: ICompletion[Any] | None = None
    ) -> None:
        """Append a request and its completion handle to the send queue."""
        with self._queue_lock:
            self.queue.append((request, async_object))

    def remove_queued(
        self, request: Any, async_object: ICompletion[Any] | None
    ) -> bool:
        """Remove a specific queued entry by identity if present.

        Matches by ``async_object`` identity (or ``request`` identity when
        ``async_object`` is ``None``) so objects with custom ``__eq__`` cannot
        collide. Returns ``True`` if found and removed, ``False`` if it had
        already been popped or failed.
        """
        with self._queue_lock:
            queue = self.queue
            idx = len(queue) - 1
            for queued_req, queued_obj in reversed(queue):
                if (
                    queued_obj is async_object
                    if async_object is not None
                    else queued_req is request and queued_obj is None
                ):
                    del queue[idx]
                    return True
                idx -= 1
            return False

    def pop_queued(self) -> tuple[Any, ICompletion[Any] | None] | None:
        """Atomically pop and return the oldest queued request, or None."""
        with self._queue_lock:
            try:
                return self.queue.popleft()
            except IndexError:
                return None

    def pop_queued_batch(
        self,
        limit: int | None,
        *,
        bypass_limit: bool = False,
        max_batch: int = 64,
    ) -> list[tuple[Any, ICompletion[Any] | None]]:
        """Atomically pop up to available send capacity from ``self.queue``."""
        with self._queue_lock:
            queue = self.queue
            if not queue:
                return []
            if bypass_limit or limit is None:
                take = min(len(queue), max_batch)
            else:
                avail = limit - (len(self.pending) + len(self.auth_pending))
                if avail <= 0:
                    return []
                take = min(len(queue), avail, max_batch)
            popleft = queue.popleft
            return [popleft() for _ in range(take)]

    def requeue_front(
        self, items: Sequence[tuple[Any, ICompletion[Any] | None]]
    ) -> None:
        """Return unconsumed popped items to the front of ``self.queue``."""
        if not items:
            return
        with self._queue_lock:
            appendleft = self.queue.appendleft
            for item in reversed(items):
                appendleft(item)

    def record_pending(
        self,
        request: Any,
        async_object: ICompletion[Any] | None,
        xid: int,
    ) -> None:
        """Record an encoded request as in-flight pending with xid."""
        with self._queue_lock:
            if xid == ReservedXID.AUTH:
                self.auth_pending.append(async_object)
            else:
                self.pending.append((request, async_object, xid))

    def record_pending_batch(
        self,
        items: Sequence[tuple[Any, ICompletion[Any] | None, int]],
    ) -> None:
        """Record a batch of encoded requests under a single lock."""
        if not items:
            return
        with self._queue_lock:
            pending_append = self.pending.append
            auth_append = self.auth_pending.append
            for request, async_object, xid in items:
                if xid == ReservedXID.AUTH:
                    auth_append(async_object)
                else:
                    pending_append((request, async_object, xid))

    def pop_pending(self) -> tuple[Any, ICompletion[Any] | None, int]:
        """Pop and return the oldest in-flight pending request."""
        with self._queue_lock:
            return self.pending.popleft()

    def pop_auth_pending(self) -> ICompletion[Any] | None:
        """Pop the oldest pending Auth request completion, if any."""
        with self._queue_lock:
            try:
                return self.auth_pending.popleft()
            except IndexError:
                return None

    @property
    def has_in_flight(self) -> bool:
        """Return True if any request is currently in flight."""
        with self._queue_lock:
            return bool(self.pending or self.auth_pending)

    def has_send_capacity(self, limit: int | None) -> bool:
        """Return True if the number of pending requests is below limit."""
        if limit is None:
            return True
        with self._queue_lock:
            return len(self.pending) + len(self.auth_pending) < limit

    def drain_in_flight(self) -> list[ICompletion[Any]]:
        """Drain and return in-flight ``pending`` and ``auth_pending`` handles.

        Preserves ``self.queue`` so queued requests still drain after a
        reconnect. Callers must fail the returned handles outside any
        state-machine dispatch lock.
        """
        with self._queue_lock:
            objs = [obj for _, obj, _ in self.pending if obj]
            self.pending.clear()
            objs.extend(obj for obj in self.auth_pending if obj)
            self.auth_pending.clear()
        return objs

    def fail_in_flight(self, exc: Exception) -> None:
        """Fail and drain in-flight ``pending`` and ``auth_pending`` items."""
        for async_object in self.drain_in_flight():
            async_object.set_exception(exc)

    @staticmethod
    def _exception_for_state(state: KeeperState) -> KazooException:
        if state == KeeperState.AUTH_FAILED:
            return AuthFailedError()
        if state == KeeperState.EXPIRED_SESSION:
            return SessionExpiredError()
        return ConnectionLoss()

    def drain_all(
        self, state: KeeperState
    ) -> tuple[KazooException, list[ICompletion[Any]]]:
        """Drain all pending and queued handles with the state's exception.

        Callers must fail the returned handles outside any state-machine
        dispatch lock.
        """
        exc = self._exception_for_state(state)
        with self._queue_lock:
            objs = [obj for _, obj, _ in self.pending if obj]
            self.pending.clear()
            objs.extend(obj for obj in self.auth_pending if obj)
            self.auth_pending.clear()
            objs.extend(obj for _, obj in self.queue if obj)
            self.queue.clear()
        return exc, objs

    def fail_all(self, state: KeeperState) -> None:
        """Fail all pending and queued requests with the state's exception."""
        exc, objs = self.drain_all(state)
        for async_object in objs:
            async_object.set_exception(exc)

    def reset(self, state: KeeperState | None = None) -> None:
        """Fail any remaining requests and clear all queues in place."""
        if state is not None:
            self.fail_all(state)
            return
        with self._queue_lock:
            self.queue.clear()
            self.pending.clear()
            self.auth_pending.clear()


class WatcherManager:
    """Encapsulates client data, child, persistent, and recursive watchers."""

    __slots__ = (
        "_lock",
        "child_watchers",
        "data_watchers",
        "persistent_watchers",
        "persistent_recursive_watchers",
    )

    def __init__(self, lock: Lockable | None = None) -> None:
        self._lock: AbstractContextManager[Any] = (
            lock if lock is not None else nullcontext()
        )
        self.child_watchers: defaultdict[str, set[WatchFunc]] = defaultdict(
            set
        )
        self.data_watchers: defaultdict[str, set[WatchFunc]] = defaultdict(set)
        self.persistent_watchers: defaultdict[str, set[WatchFunc]] = (
            defaultdict(set)
        )
        self.persistent_recursive_watchers: defaultdict[
            str, set[WatchFunc]
        ] = defaultdict(set)

    def find_persistent_recursive(self, path: str) -> list[WatchFunc]:
        """Return persistent recursive watchers matching path or ancestors."""
        with self._lock:
            return self._find_persistent_recursive_locked(path)

    def _find_persistent_recursive_locked(self, path: str) -> list[WatchFunc]:
        pr_watchers = self.persistent_recursive_watchers
        if not pr_watchers:
            return []
        watchers: list[WatchFunc] = []
        root_watchers = pr_watchers.get("/")
        if root_watchers:
            watchers.extend(root_watchers)
        stripped = path.strip("/")
        if stripped:
            prefix = ""
            for part in stripped.split("/"):
                prefix = f"{prefix}/{part}"
                hit = pr_watchers.get(prefix)
                if hit:
                    watchers.extend(hit)
        return watchers

    def collect_for_event(
        self, watch_type: int | EventType, path: str
    ) -> list[WatchFunc] | None:
        """Pop one-shot watchers and collect persistent watchers for event."""
        event_type = (
            watch_type
            if isinstance(watch_type, EventType)
            else EVENT_TYPE_MAP.get(watch_type)
        )
        if event_type is None:
            return None
        with self._lock:
            watchers: list[WatchFunc] = []
            if event_type in (EventType.CREATED, EventType.CHANGED):
                watchers.extend(self.data_watchers.pop(path, ()))
                watchers.extend(self.persistent_watchers.get(path, ()))
                watchers.extend(self._find_persistent_recursive_locked(path))
            elif event_type == EventType.DELETED:
                watchers.extend(self.data_watchers.pop(path, ()))
                watchers.extend(self.child_watchers.pop(path, ()))
                watchers.extend(self.persistent_watchers.get(path, ()))
                watchers.extend(self._find_persistent_recursive_locked(path))
            elif event_type == EventType.CHILD:
                watchers.extend(self.child_watchers.pop(path, ()))
                watchers.extend(self.persistent_watchers.get(path, ()))
            else:
                return None
            return watchers

    def update_for_response(self, request: Any) -> None:
        """Register or remove watchers after a successful request response."""
        watcher = getattr(request, "watcher", None)
        is_remove = isinstance(request, RemoveWatches)
        if not watcher and not is_remove:
            return
        with self._lock:
            if watcher:
                if isinstance(request, AddWatch):
                    if request.mode == AddWatchMode.PERSISTENT:
                        self.persistent_watchers[request.path].add(watcher)
                    elif request.mode == AddWatchMode.PERSISTENT_RECURSIVE:
                        self.persistent_recursive_watchers[request.path].add(
                            watcher
                        )
                    else:
                        raise ValueError(
                            f"Unexpected AddWatchMode: {request.mode}"
                        )
                elif isinstance(request, (GetChildren, GetChildren2)):
                    self.child_watchers[request.path].add(watcher)
                else:
                    self.data_watchers[request.path].add(watcher)
            if is_remove:
                if request.watcher_type == WatcherType.CHILDREN:
                    self.child_watchers.pop(request.path, None)
                elif request.watcher_type == WatcherType.DATA:
                    self.data_watchers.pop(request.path, None)
                elif request.watcher_type == WatcherType.ANY:
                    self.child_watchers.pop(request.path, None)
                    self.data_watchers.pop(request.path, None)
                    self.persistent_watchers.pop(request.path, None)
                    self.persistent_recursive_watchers.pop(request.path, None)
                else:
                    raise ValueError(
                        f"Unexpected WatcherType: {request.watcher_type}"
                    )

    def reset(self) -> list[WatchFunc]:
        """Clear all watcher tables and return previously registered ones."""
        with self._lock:
            old_tables = (
                self.child_watchers,
                self.data_watchers,
                self.persistent_watchers,
                self.persistent_recursive_watchers,
            )
            self.child_watchers = defaultdict(set)
            self.data_watchers = defaultdict(set)
            self.persistent_watchers = defaultdict(set)
            self.persistent_recursive_watchers = defaultdict(set)

        watchers: list[WatchFunc] = []
        for table in old_tables:
            for wset in table.values():
                watchers.extend(wset)
        return watchers


class PacketRouter:
    """Sans-I/O dispatcher for decoded :data:`ServerPacket` instances."""

    __slots__ = (
        "_requests",
        "_watchers",
        "_get_state",
        "_set_last_zxid",
        "_unchroot",
        "_emit_event",
        "_dispatch_watch",
        "_on_ping",
        "_logger",
    )

    def __init__(
        self,
        *,
        requests: RequestManager,
        watchers: WatcherManager,
        get_state: Callable[[], ClientState],
        set_last_zxid: Callable[[int], None],
        unchroot: Callable[[str], str],
        emit_event: Callable[[ClientEvent], None],
        dispatch_watch: Callable[[Callback], None],
        logger: logging.Logger,
        on_ping: Callable[[], None] | None = None,
    ) -> None:
        self._requests = requests
        self._watchers = watchers
        self._get_state = get_state
        self._set_last_zxid = set_last_zxid
        self._unchroot = unchroot
        self._emit_event = emit_event
        self._dispatch_watch = dispatch_watch
        self._on_ping = on_ping
        self._logger = logger

    def unchroot(self, path: str) -> str:
        """Satisfy :class:`~kazoo.interfaces.HasUnchroot` for transactions."""
        return self._unchroot(path)

    _TRANSIENT_AUTH_ERRORS = (
        ConnectionLoss,
        OperationTimeoutError,
        SessionMovedError,
        ThrottledOpError,
    )

    def _classify_auth_error(
        self,
        err_code: int,
        *,
        label: str,
        xid: int | None = None,
    ) -> tuple[Exception, Exception]:
        """Classify a non-zero Auth or SASL error code.

        Returns ``(raw_err, action_err)`` where ``raw_err`` is the decoded
        ZooKeeper exception for failing caller completions and ``action_err``
        determines control flow (``SessionExpiredError``,
        ``ConnectionDropped``, ``SessionClosedRequireSaslError``, or
        ``AuthFailedError``).
        """
        if err_code not in EXCEPTIONS:
            err: Exception = AuthFailedError(f"{label} error {err_code}")
            return err, err
        raw_err: Exception = EXCEPTIONS[err_code]()
        if xid is not None and self._logger.isEnabledFor(logging.DEBUG):
            self._logger.debug("Received error(xid=%s) %r", xid, raw_err)
        if isinstance(
            raw_err,
            (
                AuthFailedError,
                SessionClosedRequireSaslError,
                SessionExpiredError,
            ),
        ):
            return raw_err, raw_err
        if isinstance(raw_err, self._TRANSIENT_AUTH_ERRORS):
            return (
                raw_err,
                ConnectionDropped(f"Transient {label} error: {raw_err!r}"),
            )
        return raw_err, AuthFailedError(f"{label} error: {raw_err!r}")

    def read_watch_event(
        self, watch: WatchPacket, state: ClientState | None = None
    ) -> None:
        """Collect matching watchers and dispatch a :class:`WatchedEvent`."""
        path = watch.path

        if self._logger.isEnabledFor(logging.DEBUG):
            self._logger.debug("Received EVENT: %s", watch)

        cur_state = self._get_state() if state is None else state
        # Ignore watches if we've been stopped, are closing, or terminated
        # so one-shot watchers stay registered for reset/CLOSED notification.
        if is_stopping_or_stopped(cur_state):
            return

        event_type = EVENT_TYPE_MAP.get(watch.type)
        if event_type is None:
            self._logger.warning("Received unknown event %r", watch.type)
            return
        watchers = self._watchers.collect_for_event(event_type, path)
        if not watchers:
            return

        # Strip the chroot if needed
        path = self._unchroot(path)
        ev = WatchedEvent(
            event_type,
            cur_state.keeper_state,
            path,
            watch.zxid,
        )

        for watch1 in watchers:
            self._dispatch_watch(Callback("watch", watch1, (ev,)))

    def read_response(
        self, packet: ResponsePacket, state: ClientState | None = None
    ) -> None:
        """Resolve a decoded request reply and update watchers."""
        header = packet.header
        request = packet.request
        async_object = packet.async_object
        xid = header.xid
        if header.zxid and header.zxid > 0:
            self._set_last_zxid(header.zxid)

        if packet.error is not None:
            if isinstance(packet.error, ReplyTooLargeError):
                self._logger.debug(
                    "Received error(xid=%s) %r", xid, packet.error
                )
            else:
                self._logger.error(
                    "Exception raised during deserialization of request: %s",
                    request,
                    exc_info=packet.error,
                )
            if async_object is not None:
                async_object.set_exception(packet.error)
            if isinstance(request, Close):
                self._logger.log(BLATHER, "Read close response")
                self._emit_event(SessionClosedEvent())
            return

        # Determine if it's an exists request and a no-node error
        exists_error = (
            header.err == NoNodeError.code and request.type == Exists.type
        )

        if header.err and not exists_error:
            callback_exception = _error_for_code(header.err)
            if self._logger.isEnabledFor(logging.DEBUG):
                self._logger.debug(
                    "Received error(xid=%s) %r", xid, callback_exception
                )
            if async_object:
                async_object.set_exception(callback_exception)
            if (
                header.err == SessionClosedRequireSaslError.code
                and not isinstance(request, Close)
            ):
                raise callback_exception
        elif request and async_object:
            if exists_error:
                response = None
            else:
                response = packet.response
                if self._logger.isEnabledFor(logging.DEBUG):
                    self._logger.debug(
                        "Received response(xid=%s): %r", xid, response
                    )

                req_type = request.type
                if req_type == Transaction.type:
                    response = Transaction.unchroot(self, response)
                elif req_type in _UNCHROOT_PATH_TYPES:
                    response = self._unchroot(response)
                elif req_type in _UNCHROOT_TUPLE_TYPES:
                    new_path, stat = response
                    response = (self._unchroot(new_path), stat)

            cur_state = self._get_state() if state is None else state
            if not is_stopping_or_stopped(cur_state):
                self._watchers.update_for_response(request)

            async_object.set(response)

        if isinstance(request, Close):
            self._logger.log(BLATHER, "Read close response")
            self._emit_event(SessionClosedEvent())

    def process_packet(self, packet: ServerPacket) -> None:
        """Validate state guards and route a decoded :data:`ServerPacket`."""
        state = self._get_state()
        is_active = state.is_connected
        match packet:
            case Connect():
                if not isinstance(state, Handshaking):
                    raise ConnectionDropped(
                        f"Unexpected Connect in {type(state).__name__}"
                    )
                self._emit_event(
                    ConnectResponseReceived(connect_result=packet)
                )
            case PingResponse(err=err_code):
                if not is_active:
                    raise ConnectionDropped(
                        f"Unexpected PingResponse in {type(state).__name__}"
                    )
                if err_code == SessionClosedRequireSaslError.code:
                    ping_err = SessionClosedRequireSaslError()
                    if self._logger.isEnabledFor(logging.DEBUG):
                        self._logger.debug(
                            "Received error(xid=%s) %r",
                            ReservedXID.PING,
                            ping_err,
                        )
                    raise ping_err
                if self._logger.isEnabledFor(BLATHER):
                    self._logger.log(BLATHER, "Received Ping")
                if self._on_ping is not None:
                    self._on_ping()
            case AuthResponse(zxid=zxid, err=err_code):
                if not (
                    is_active
                    or (
                        isinstance(state, Authenticating)
                        and state.stage == AuthStage.INITIAL_AUTH
                    )
                ):
                    raise ConnectionDropped(
                        f"Unexpected AuthResponse in {type(state).__name__}"
                    )
                self._logger.log(BLATHER, "Received AUTH")
                if zxid and zxid > 0:
                    self._set_last_zxid(zxid)
                async_object = self._requests.pop_auth_pending()
                if err_code:
                    raw_err, action_err = self._classify_auth_error(
                        err_code, label="auth"
                    )
                    if async_object is not None:
                        async_object.set_exception(raw_err)
                    if action_err is not raw_err:
                        raise action_err from raw_err
                    raise action_err
                if async_object is not None:
                    async_object.set(True)
                self._emit_event(AuthPacketCompleted())
            case WatchPacket():
                if not is_active:
                    raise ConnectionDropped(
                        f"Unexpected WatchPacket in {type(state).__name__}"
                    )
                self.read_watch_event(packet, state)
            case SASLResponse(
                xid=xid, zxid=zxid, err=err_code, challenge=challenge
            ):
                if not (
                    isinstance(state, Authenticating)
                    and state.stage == AuthStage.SASL
                ):
                    raise ConnectionDropped(
                        f"Unexpected SASLResponse in {type(state).__name__}"
                    )
                if zxid > 0:
                    self._set_last_zxid(zxid)
                if err_code:
                    raw_err, action_err = self._classify_auth_error(
                        err_code, label="SASL", xid=xid
                    )
                    if action_err is not raw_err:
                        raise action_err from raw_err
                    raise action_err
                self._emit_event(SASLChallengeReceived(challenge=challenge))
            case ResponsePacket():
                if not is_active:
                    raise ConnectionDropped(
                        f"Unexpected ResponsePacket in {type(state).__name__}"
                    )
                if self._logger.isEnabledFor(BLATHER):
                    self._logger.log(
                        BLATHER, "Reading for header %r", packet.header
                    )
                self.read_response(packet, state)


def _exception_to_event(
    exc: BaseException,
    session_id: int | None,
    rw_server: tuple[str, int] | None,
    logger: logging.Logger,
) -> tuple[ClientEvent, bool, bool] | None:
    """Map an I/O error to ``(event, reset_retry, stop_connecting)``.

    Returns ``None`` if ``exc`` is not a handled connection exception.
    """
    if isinstance(exc, KazooTimeoutError):
        logger.warning("Connection time-out: %s", exc)
        return ConnectionLostEvent(reason=str(exc)), False, False
    if isinstance(exc, (OSError, ConnectionDropped)):
        logger.warning("Connection dropped: %s", exc)
        return ConnectionLostEvent(reason=str(exc)), False, False
    if isinstance(
        exc,
        (AuthFailedError, SASLException, SessionClosedRequireSaslError),
    ):
        if isinstance(exc, SessionClosedRequireSaslError):
            logger.warning(
                "AUTH_FAILED closing (server requires SASL auth): %s", exc
            )
        else:
            logger.warning("AUTH_FAILED closing: %s", exc)
        return AuthFailedEvent(error=exc), True, True
    if isinstance(exc, SessionExpiredError):
        logger.warning("Session has expired")
        return SessionExpiredEvent(session_id=session_id), True, False
    if isinstance(exc, RWServerAvailable):
        logger.warning("Found a RW server, dropping connection")
        return RWServerFoundEvent(server=rw_server), True, False
    return None


__all__ = (
    "PacketRouter",
    "RequestManager",
    "RWServerAvailable",
    "STOP_CONNECTING",
    "WatcherManager",
)
