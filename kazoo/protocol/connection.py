"""Zookeeper Protocol Connection Handler"""

from __future__ import annotations

import contextvars
import logging
import random
import selectors
import socket
import ssl
import threading
import time
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    cast,
)

from kazoo.exceptions import (
    AuthFailedError,
    ConfigurationError,
    ConnectionDropped,
    ConnectionLoss,
    InvalidStateTransitionError,
    KazooTimeoutError,
    SASLException,
    SessionClosedRequireSaslError,
    SessionExpiredError,
)
from kazoo.loggingsupport import BLATHER
from kazoo.protocol.framing import (
    JUTE_MAX_BUFFER,
    FrameDecoder,
    encode_request,
    encode_request_into,
)
from kazoo.protocol.sasl import (
    SASLConfig,
    SASLExchange,
)
from kazoo.protocol.serialization import (
    SASL,
    Auth,
    Close,
    Connect,
    Ping,
    ReservedXID,
)
from kazoo.protocol.session import (
    _CONNECTION_DROP,
    _SESSION_EXPIRED,
    STOP_CONNECTING,
    PacketRouter,
    RequestManager,
    RWServerAvailable,
    WatcherManager,
    _exception_to_event,
)
from kazoo.protocol.statemachine import (
    Authenticating,
    AuthFailed,
    ClientEvent,
    ClientState,
    CloseSocket,
    Closing,
    ConfigureReadOnlyMode,
    ConfigureTimeouts,
    ConnectAttemptStarted,
    Connected,
    ConnectionLostEvent,
    EnqueueCloseRequest,
    Handshaking,
    Inactive,
    ResetSessionData,
    SASLCompleted,
    SendAuthPacket,
    SendConnectPacket,
    SessionClosedEvent,
    SessionEstablished,
    SideEffect,
    SocketConnected,
    StartRequested,
    StartSASLHandshake,
    StepSASLHandshake,
    StopConnectionLoop,
    compute_connect_timeout,
    is_stopping_or_stopped,
)
from kazoo.retry import (
    ForceRetryError,
    KazooRetry,
    RetryFailedError,
)
from kazoo.retry import (
    InterruptedError as RetryInterruptedError,
)

if TYPE_CHECKING:
    from kazoo.client import KazooClient
    from kazoo.interfaces import ICompletion, Socket, Threadlike
    from kazoo.protocol.serialization import ServerPacket
    from kazoo.protocol.statemachine import StateMachineDriver


log = logging.getLogger(__name__)

__all__ = (
    "ConnectionHandler",
    "RWPinger",
)

# Micro-optimization: reuse ping instance and pre-encoded ping wire frame
_PingInstance = Ping()
_PING_FRAME = encode_request(_PingInstance, ReservedXID.PING)
# Cap per-write coalesced outbound frame batch size at 64 KiB
_SEND_BATCH_MAX = 64 * 1024
# Cap each non-blocking TLS write to one 16 KiB TLS record so SSL_write
# retries never grow unboundedly when partial-write mode is disabled.
_SSL_WRITE_CHUNK = 16 * 1024
_WRITE_WOULD_BLOCK = -1
_WRITE_WANT_READ = -2


def _write_nonblocking_chunk(
    write_fn: Callable[[Any], int],
    chunk: Any,
) -> int:
    """Send ``chunk`` non-blockingly.

    Returns positive ``bytes_sent``, ``_WRITE_WOULD_BLOCK``, or
    ``_WRITE_WANT_READ``. Raises :exc:`ConnectionDropped` on EOF or fatal
    socket/SSL errors.
    """
    try:
        bytes_sent = write_fn(chunk)
    except BlockingIOError:
        return _WRITE_WOULD_BLOCK
    except ssl.SSLError as e:
        if e.errno == ssl.SSL_ERROR_WANT_READ:
            return _WRITE_WANT_READ
        if e.errno == ssl.SSL_ERROR_WANT_WRITE:
            return _WRITE_WOULD_BLOCK
        raise ConnectionDropped(f"socket connection error: {e}") from e
    except OSError as e:
        raise ConnectionDropped(f"socket connection error: {e}") from e

    if not bytes_sent:
        raise ConnectionDropped("socket connection broken")
    return bytes_sent


# Pre-allocated selector readiness singletons (0 allocations per poll)
_READY_EMPTY: frozenset[str] = frozenset()
_READY_ZK: frozenset[str] = frozenset(("zk_socket",))
_READY_WAKEUP: frozenset[str] = frozenset(("wakeup",))
_READY_BOTH: frozenset[str] = frozenset(("zk_socket", "wakeup"))
_READY_ZK_WRITE: frozenset[str] = frozenset(("zk_write",))
_READY_ZK_RW: frozenset[str] = frozenset(("zk_socket", "zk_write"))
_READY_WRITE_WAKEUP: frozenset[str] = frozenset(("zk_write", "wakeup"))
_READY_ALL: frozenset[str] = frozenset(("zk_socket", "zk_write", "wakeup"))

_READY_TABLE: tuple[frozenset[str], ...] = (
    _READY_EMPTY,
    _READY_ZK,
    _READY_WAKEUP,
    _READY_BOTH,
    _READY_ZK_WRITE,
    _READY_ZK_RW,
    _READY_WRITE_WAKEUP,
    _READY_ALL,
)

# Tracks which (ConnectionHandler, OS thread ident) owns the currently
# executing zk_loop routine. Pairing the handler with threading.get_ident()
# distinguishes both greenlets (separate ContextVar contexts) and child OS
# threads spawned with inherited contexts (e.g. Python 3.14t).
_ACTIVE_CONNECTION_LOOP: contextvars.ContextVar[
    tuple[ConnectionHandler, int] | None
] = contextvars.ContextVar("_ACTIVE_CONNECTION_LOOP", default=None)


class RWPinger:
    """Read/Write server probe scheduler with exponential backoff.

    Initialized with resolved ``(host, hostip, port)`` tuples and a socket
    creation function. Each call to :meth:`probe_next` probes at most one
    endpoint and returns either ``None`` or the discovered
    ``(host, hostip, port)`` tuple if a read/write ZooKeeper node responds
    to ``isro`` with ``b"rw"``.

    After each full pass through ``hosts``, an exponential backoff delay
    (capped at 60s plus jitter) elapses before starting the next pass.
    """

    __slots__ = (
        "hosts",
        "connection",
        "timeout",
        "logger",
        "delay",
        "_last_attempt",
        "_idx",
        "_waiting_backoff",
        "_backoff_until",
    )

    def __init__(
        self,
        hosts: list[tuple[str, str, int]],
        connection_func: Callable[[str, str, int, float | None], Socket],
        timeout: float = 1.0,
        logger: logging.Logger | None = None,
    ):
        self.hosts = hosts
        self.connection = connection_func
        self.timeout = timeout
        self.logger = logger or log
        self.delay: float = 0.5
        self._last_attempt: float | None = None
        self._idx: int = 0
        self._waiting_backoff: bool = False
        self._backoff_until: float | None = None

    @property
    def last_attempt(self) -> float | None:
        return self._last_attempt

    @last_attempt.setter
    def last_attempt(self, value: float | None) -> None:
        self._last_attempt = value
        self._backoff_until = None

    def probe_next(
        self,
        *,
        now: float | None = None,
        jitter_fn: Callable[[], float] | None = None,
        max_timeout: float | None = None,
    ) -> tuple[str, str, int] | None:
        """Probe the next endpoint or return ``None`` during backoff."""
        if not self.hosts:
            return None

        budget = (
            self.timeout
            if max_timeout is None
            else min(self.timeout, max_timeout)
        )
        if budget <= 0.0:
            return None

        cur_now = time.monotonic() if now is None else now
        if self._waiting_backoff:
            if self._backoff_until is None:
                assert self._last_attempt is not None
                jitter = (
                    random.randint(0, 100) / 100.0
                    if jitter_fn is None
                    else jitter_fn()
                )
                self._backoff_until = self._last_attempt + self.delay + jitter
            if cur_now < self._backoff_until:
                return None
            self.delay = min(self.delay * 2, 60.0)
            self._waiting_backoff = False
            self._backoff_until = None
            self._idx = 0

        host, hostip, port = self.hosts[self._idx]
        self._idx += 1
        self._last_attempt = cur_now
        self.logger.debug(
            "Pinging server for r/w: %s(%s):%s",
            host,
            hostip,
            port,
        )
        rw_host: tuple[str, str, int] | None = None
        deadline = cur_now + budget
        try:
            sock = self.connection(host, hostip, port, budget)
            try:
                remaining = (
                    deadline - time.monotonic() if now is None else budget
                )
                if remaining <= 0.0:
                    raise TimeoutError("r/w probe timed out")
                sock.settimeout(remaining)
                sock.sendall(b"isro")
                chunks = bytearray()
                while len(chunks) < 2:
                    remaining = (
                        deadline - time.monotonic() if now is None else budget
                    )
                    if remaining <= 0.0:
                        raise TimeoutError("r/w probe timed out")
                    sock.settimeout(remaining)
                    chunk = sock.recv(8192)
                    if not chunk:
                        break
                    chunks.extend(chunk)
            finally:
                sock.close()
            if chunks == b"rw":
                rw_host = (host, hostip, port)
        except (OSError, ConnectionDropped):
            pass

        if rw_host is not None:
            self.delay = 0.5
            self._idx = 0
            self._waiting_backoff = False
            self._backoff_until = None
        elif self._idx >= len(self.hosts):
            self._last_attempt = time.monotonic() if now is None else now
            self._waiting_backoff = True
            self._backoff_until = None
        return rw_host


@dataclass(slots=True)
class _SessionTimers:
    """Session, handshake/auth phase, and heartbeat timing state."""

    last_send: float = 0.0
    last_recv: float = 0.0
    read_timeout: float = 10.0
    connect_timeout: float = 10.0
    phase_deadline: float | None = None
    heartbeat_jitter: float = 0.0
    ping_outstanding: bool = False
    ping_sent_at: float = 0.0

    def reset_for_close(self) -> None:
        self.phase_deadline = None
        self.heartbeat_jitter = 0.0
        self.ping_outstanding = False
        self.ping_sent_at = 0.0

    def configure(
        self, read_timeout: float, connect_timeout: float, now: float
    ) -> None:
        self.read_timeout = read_timeout
        self.connect_timeout = connect_timeout
        self.roll_heartbeat_jitter()
        self.last_send = now
        self.last_recv = now

    def on_session_established(self) -> None:
        self.phase_deadline = None
        self.ping_outstanding = False
        self.ping_sent_at = 0.0

    def roll_heartbeat_jitter(self) -> float:
        """Roll a fresh heartbeat jitter capped to ``read_timeout / 4``."""
        # Cap jitter to read_timeout / 4 so read_timeout / 2 - jitter stays
        # strictly positive even for short session timeouts (<= 1.2s).
        self.heartbeat_jitter = min(
            random.randint(1, 40) / 100.0, self.read_timeout / 4.0
        )
        return self.heartbeat_jitter

    def _effective_jitter(self) -> float:
        jitter = self.heartbeat_jitter
        if jitter <= 0.0:
            return self.roll_heartbeat_jitter()
        cap = self.read_timeout / 4.0
        return cap if jitter > cap else jitter

    def heartbeat_deadline(self) -> tuple[float, float]:
        """Return ``(deadline, jitter)`` for the current activity."""
        jitter = self._effective_jitter()
        ref_time = (
            min(self.last_send, self.last_recv)
            if self.last_recv > 0.0
            else self.last_send
        )
        return ref_time + self.read_timeout / 2.0 - jitter, jitter

    def ping_deadline(self, jitter: float) -> float:
        """Return when an outstanding ping counts as lost.

        Anchored on the ping itself or the latest receive: bytes still
        arriving, such as a large reply queued ahead of the ping reply, prove
        the server alive. Later sends do not: they only fill the local socket
        buffer.
        """
        ref_time = max(self.ping_sent_at, self.last_recv)
        return ref_time + self.read_timeout / 2.0 - jitter

    def on_ping_received(self) -> None:
        self.ping_outstanding = False
        self.ping_sent_at = 0.0


@dataclass(slots=True)
class _IOState:
    """Outbound write buffers, TLS want-read/write flags, and burst state."""

    send_buf: bytearray = field(default_factory=bytearray)
    write_buf: bytearray = field(default_factory=bytearray)
    write_offset: int = 0
    write_deadline: float | None = None
    write_batch_remaining: int = 0
    write_timeout: float = 0.0
    write_want_read: bool = False
    ssl_write_chunk: int = 0
    read_want_write: bool = False
    read_write_deadline: float | None = None
    replies_since_select: int = 0

    @property
    def pending_write_bytes(self) -> int:
        return len(self.write_buf) - self.write_offset

    @property
    def has_pending_write(self) -> bool:
        return self.write_offset < len(self.write_buf)

    @property
    def has_write_capacity(self) -> bool:
        return self.pending_write_bytes < _SEND_BATCH_MAX

    def reset_for_close(self) -> None:
        self.write_buf = bytearray()
        self.write_offset = 0
        self.write_deadline = None
        self.write_batch_remaining = 0
        self.write_timeout = 0.0
        self.write_want_read = False
        self.ssl_write_chunk = 0
        self.read_want_write = False
        self.read_write_deadline = None
        self.replies_since_select = 0

    def release(self) -> None:
        self.send_buf = bytearray()
        self.reset_for_close()


@dataclass(slots=True)
class _TransportState:
    """Active TCP/TLS socket, wakeup pipe, and persistent selector state."""

    socket: Socket | None = None
    ssl_socket: ssl.SSLSocket | None = None
    selector: selectors.BaseSelector | None = None
    read_sock: Socket | None = None
    write_sock: Socket | None = None
    wakeup_signaled: bool = False
    zk_interest: int = 0
    _write_fn_sock: Socket | None = None
    _write_fn: Callable[[Any], int] | None = None


@dataclass(slots=True)
class _LoopState:
    """Connection-loop lifecycle, host discovery, RO probe, and SASL state."""

    host_ports: list[tuple[str, str, int]] = field(default_factory=list)
    rw_server: tuple[str, str, int] | None = None
    ro_mode: RWPinger | None = None
    probe_rw_pending: bool = False
    routine: Threadlike | None = None
    sasl_exchange: SASLExchange | None = None
    current_retry: KazooRetry | None = None

    def clear_ro_mode(self) -> None:
        self.ro_mode = None
        self.probe_rw_pending = False

    def reset_for_close(self) -> None:
        self.clear_ro_mode()


class ConnectionHandler:
    """Zookeeper connection handler"""

    __slots__ = (
        "client",
        "handler",
        "retry_sleeper",
        "logger",
        "connection_closed",
        "connection_stopped",
        "sasl_config",
        "_state_machine",
        "_requests",
        "_watchers",
        "_packet_router",
        "_frame_decoder",
        "_yield_control",
        "_transport",
        "_timers",
        "_io",
        "_loop",
    )

    _REPLIES_PER_YIELD = 64

    def __init__(
        self,
        client: KazooClient,
        retry_sleeper: KazooRetry,
        logger: logging.Logger | None = None,
        sasl_config: SASLConfig | None = None,
        max_buffer: int = JUTE_MAX_BUFFER,
    ):
        self.client = client
        self.handler = client.handler
        self.retry_sleeper = retry_sleeper
        self.retry_sleeper.interrupt = lambda: self._is_terminal
        self.logger = logger or log

        # Our event objects
        self.connection_closed = client.handler.event_object()
        self.connection_closed.set()
        self.connection_stopped = client.handler.event_object()
        self.connection_stopped.set()

        self._state_machine: StateMachineDriver = client._state_machine
        self._transport = _TransportState()
        self._requests: RequestManager = client._request_manager
        self._watchers: WatcherManager = client._watcher_manager
        self._timers = _SessionTimers()
        self._packet_router = PacketRouter(
            requests=self._requests,
            watchers=self._watchers,
            get_state=lambda: self._state_machine.state,
            set_last_zxid=lambda zxid: setattr(self.client, "last_zxid", zxid),
            unchroot=lambda path: self.client.unchroot(path),
            emit_event=lambda ev: self._emit_event(ev),
            dispatch_watch=lambda cb: self.client.handler.dispatch_callback(
                cb
            ),
            on_ping=self._timers.on_ping_received,
            logger=self.logger,
        )
        self._frame_decoder = FrameDecoder(
            max_buffer=max_buffer,
            pop_pending=self._requests.pop_pending,
        )
        self._io = _IOState()
        self._loop = _LoopState()
        self._yield_control = client.handler.yield_control
        self.sasl_config: SASLConfig | None = sasl_config

    @property
    def has_active_routine(self) -> bool:
        """Return True if a connection loop routine handle is present."""
        return self._loop.routine is not None

    def peer_address(self) -> tuple[str, int] | None:
        """Return ``(host, port)`` of the active transport socket, if any."""
        sock = self._transport.socket
        if sock is None:
            return None
        try:
            host, port = sock.getpeername()[:2]
            return (host, port)
        except OSError:
            return None

    @property
    def _is_terminal(self) -> bool:
        return self._check_is_terminal()

    def _check_is_terminal(self) -> bool:
        # A method, not only the property above, on purpose: code that
        # re-checks after a blocking call must use this form. mypy narrows
        # a bool property to False after ``if self._is_terminal: return``
        # and then reports the later re-check as unreachable, although
        # another thread can change the state in between.
        return is_stopping_or_stopped(self._state_machine.state)

    @property
    def _wakeup_registered(self) -> bool:
        """Return True if the wakeup socket is registered on the selector."""
        transport = self._transport
        if transport.selector is None or transport.read_sock is None:
            return False
        try:
            transport.selector.get_key(transport.read_sock)
            return True
        except (KeyError, ValueError):
            return False

    def _emit_event(self, event: ClientEvent) -> None:
        """Send an event to the client state machine."""
        try:
            self.client.send_event(event)
        except InvalidStateTransitionError as exc:
            self.logger.warning(
                "Unexpected event %r in state %r; dropping connection",
                event,
                self.client.state_machine,
            )
            raise ConnectionDropped(
                f"unexpected event {event!r} in {self.client.state_machine!r}"
            ) from exc

    def _setup_selector(self) -> None:
        """Register active sockets on the persistent selector."""
        self._transport.zk_interest = 0
        self._sync_zk_interest()
        self._update_io_interest(selectors.EVENT_READ, "wakeup")

    def _close_selector(self) -> None:
        """Close the persistent selector if active."""
        transport = self._transport
        if transport.selector is not None:
            try:
                transport.selector.close()
            except Exception:
                pass
            transport.selector = None
        transport.zk_interest = 0

    def _is_on_loop_routine(self) -> bool:
        """Return True if safe to mutate socket, selector, and decoder."""
        if self.connection_stopped.is_set():
            return True
        active = _ACTIVE_CONNECTION_LOOP.get()
        return (
            active is not None
            and active[0] is self
            and active[1] == threading.get_ident()
        )

    def _close_socket(
        self, *, fail_inline: bool = True
    ) -> list[ICompletion[Any]]:
        """Unregister and close the active transport socket.

        When ``fail_inline`` is False, in-flight completions are drained and
        returned so the caller can fail them outside ``_dispatch_lock``.
        """
        self._update_io_interest(0, "zk_socket")
        transport = self._transport
        transport.zk_interest = 0
        transport._write_fn_sock = None
        transport._write_fn = None
        if transport.socket is not None:
            try:
                transport.socket.close()
            except Exception:
                pass
            transport.socket = None
        transport.ssl_socket = None
        self._dispose_sasl()
        self._io.reset_for_close()
        self._timers.reset_for_close()
        self._loop.reset_for_close()
        self._frame_decoder.reset()
        objs = self._requests.drain_in_flight()
        if fail_inline:
            exc = ConnectionLoss()
            for async_object in objs:
                async_object.set_exception(exc)
            return []
        return objs

    def close_socket_for_effect(self) -> list[ICompletion[Any]]:
        """Execute a ``CloseSocket`` effect, returning drained completions.

        On the loop routine, closes the socket and returns drained in-flight
        completions for off-lock failure in ``post_dispatch``. Off-loop,
        wakes the loop routine and returns an empty list.
        """
        if self._is_on_loop_routine():
            return self._close_socket(fail_inline=False)
        self.wake()
        return []

    def _update_io_interest(
        self,
        interest_mask: int,
        target: Literal["zk_socket", "wakeup"],
        *,
        registered: bool = False,
    ) -> None:
        """Set the selector registration for the target socket.

        Called exclusively from the connection routine (and in stop() only
        after the connection routine has exited).
        """
        transport = self._transport
        sock = transport.read_sock if target == "wakeup" else transport.socket
        sel = transport.selector
        if sock is None or sel is None:
            return
        if interest_mask:
            if registered:
                try:
                    sel.modify(sock, interest_mask, data=target)
                except KeyError:
                    sel.register(sock, interest_mask, data=target)
            else:
                try:
                    sel.register(sock, interest_mask, data=target)
                except KeyError:
                    sel.modify(sock, interest_mask, data=target)
        else:
            try:
                sel.unregister(sock)
            except (KeyError, ValueError):
                pass

    def _sync_zk_interest(self) -> None:
        """Sync ``zk_socket`` selector interest with read/write needs."""
        transport = self._transport
        if transport.socket is None or transport.selector is None:
            transport.zk_interest = 0
            return
        io = self._io
        need_write = (
            io.has_pending_write and not io.write_want_read
        ) or io.read_want_write
        desired = (
            selectors.EVENT_READ | selectors.EVENT_WRITE
            if need_write
            else selectors.EVENT_READ
        )
        if desired != transport.zk_interest:
            self._update_io_interest(
                desired, "zk_socket", registered=bool(transport.zk_interest)
            )
            transport.zk_interest = desired

    def _select(self, timeout: float) -> frozenset[str]:
        """Wait for ready events on the persistent selector."""
        transport = self._transport
        ssl_sock = transport.ssl_socket
        has_ssl_pending = ssl_sock is not None and ssl_sock.pending() > 0
        assert transport.selector is not None
        events = transport.selector.select(0.0 if has_ssl_pending else timeout)

        mask = 1 if has_ssl_pending else 0
        for key, ev_mask in events:
            data = key.data
            if data == "zk_socket":
                if ev_mask & selectors.EVENT_READ:
                    mask |= 1
                if ev_mask & selectors.EVENT_WRITE:
                    mask |= 4
            elif data == "wakeup":
                mask |= 2
        return _READY_TABLE[mask]

    def _dispose_sasl(self) -> None:
        """Dispose of active SASL exchange if present."""
        if self._loop.sasl_exchange is not None:
            self._loop.sasl_exchange.dispose()
            self._loop.sasl_exchange = None

    def _start_sasl(self, host: str) -> None:
        """Initialize the SASL exchange and send the initial token."""
        self._dispose_sasl()
        if not self.sasl_config:
            self._emit_event(SASLCompleted())
            return
        self._loop.sasl_exchange = SASLExchange(self.sasl_config, host)
        self._step_sasl(challenge=None)

    def _step_sasl(self, challenge: bytes | None) -> None:
        """Advance the SASL exchange by one step."""
        exchange = self._loop.sasl_exchange
        if exchange is None:
            return
        token = exchange.next_token(challenge)
        if token is None:
            self._dispose_sasl()
            self._emit_event(SASLCompleted())
            return
        req = SASL(token)
        xid = self._requests.next_xid()
        self._requests.record_pending(req, None, xid)
        self._submit(req, self._timers.connect_timeout, xid)

    def execute_effect(self, effect: SideEffect) -> None:
        """Execute I/O and selector side effects from the state machine."""
        match effect:
            case StartSASLHandshake(host=host):
                self._timers.phase_deadline = (
                    time.monotonic() + self._timers.connect_timeout
                )
                self._start_sasl(host)

            case StepSASLHandshake(challenge=challenge):
                self._timers.phase_deadline = (
                    time.monotonic() + self._timers.connect_timeout
                )
                self._step_sasl(challenge)

            case SendAuthPacket(scheme=scheme, credential=credential):
                self._timers.phase_deadline = (
                    time.monotonic() + self._timers.connect_timeout
                )
                self._submit(
                    Auth(0, scheme, credential),
                    self._timers.connect_timeout,
                    ReservedXID.AUTH,
                )

            case EnqueueCloseRequest():
                self._requests.enqueue(Close(), None)
                self.wake()

            case CloseSocket():
                if self._is_on_loop_routine():
                    self._close_socket()
                else:
                    self.wake()

            case SessionEstablished():
                self._timers.on_session_established()
                if self._loop.current_retry is not None:
                    self._loop.current_retry.reset()
                if self._requests.queue:
                    self.wake()

            case ResetSessionData():
                if self._is_on_loop_routine():
                    if self._loop.current_retry is not None:
                        self._loop.current_retry.reset()
                else:
                    self.wake()

            case StopConnectionLoop():
                self.wake()

            case SendConnectPacket(connect=connect, timeout=timeout):
                self._timers.connect_timeout = timeout
                self._timers.phase_deadline = time.monotonic() + timeout
                self._submit(connect, timeout)

            case ConfigureTimeouts(
                read_timeout=r_timeout, connect_timeout=c_timeout
            ):
                self._timers.configure(r_timeout, c_timeout, time.monotonic())

            case ConfigureReadOnlyMode(read_only=ro_enabled):
                if ro_enabled:
                    self._loop.ro_mode = self._server_pinger()
                else:
                    self._loop.clear_ro_mode()

    def start(self) -> None:
        """Start the connection up"""
        if self.connection_closed.is_set():
            read_sock, write_sock = self.handler.create_socket_pair()
            try:
                read_sock.setblocking(False)
                write_sock.setblocking(False)
                # The wakeup socket is registered per connection attempt, by
                # _setup_selector, and not here: see _release_wakeup.
                selector = self.handler.create_selector()
            except BaseException:
                try:
                    read_sock.close()
                finally:
                    write_sock.close()
                raise
            transport = self._transport
            transport.read_sock, transport.write_sock = read_sock, write_sock
            transport.selector = selector
            self.connection_closed.clear()
        if self._loop.routine:
            raise Exception(
                "Unable to start, connection routine already active."
            )
        self.connection_stopped.clear()
        self._emit_event(StartRequested())
        try:
            self._loop.routine = self.handler.spawn(self.zk_loop)
        except BaseException:
            # No loop will run to undo StartRequested; do what its exit does.
            self._close_session_and_mark_stopped()
            raise

    def stop(self, timeout: float | None = None) -> bool:
        """Ensure the writer has stopped, wait to see if it does."""
        if not self.connection_stopped.wait(timeout):
            return False
        routine = self._loop.routine
        if routine is not None:
            routine.join()
            self._loop.routine = None
        # client.stop() runs StopConnectionLoop on this thread. When the
        # routine had already returned, nothing consumed that wake-up.
        self._release_wakeup()
        return True

    def close(self) -> None:
        """Release resources held by the connection

        The connection can be restarted afterwards.
        """
        if not self.connection_stopped.is_set():
            raise Exception("Cannot close connection until it is stopped")
        self.connection_closed.set()
        self._close_selector()
        self._frame_decoder.release()
        self._io.release()
        transport = self._transport
        ws, rs = transport.write_sock, transport.read_sock
        transport.write_sock = transport.read_sock = None
        try:
            if ws is not None:
                ws.close()
        finally:
            if rs is not None:
                rs.close()

    def _open_socket(
        self,
        host: str,
        hostip: str,
        port: int,
        timeout: float | None,
    ) -> Socket:
        client = self.client
        ssl_context: ssl.SSLContext | None = None
        if client.use_ssl:
            ssl_context = client._get_ssl_context()
            if ssl_context is None:
                raise ConfigurationError(
                    "TLS is enabled but no SSLContext was created"
                )
        return self.handler.create_connection(
            address=(hostip, port),
            timeout=timeout,
            ssl_context=ssl_context,
            server_hostname=host,
        )

    def wake(self) -> bool:
        """Wake the connection loop by sending a byte on the wakeup pipe.

        Returns True if the byte was sent successfully, False otherwise.
        """
        transport = self._transport
        sock = transport.write_sock
        if sock is None:
            return False
        transport.wakeup_signaled = True
        try:
            sock.send(b"\0")
            return True
        except BlockingIOError:
            return True
        except OSError:
            return False

    def _drain_wakeup(self, *, drain_all: bool = False) -> None:
        """Drain bytes from the non-blocking wakeup pipe.

        When ``drain_all`` is False (hot path), stops after a short read
        (``< 4096`` bytes) to avoid a second ``recv()`` + ``BlockingIOError``
        syscall on every wakeup. Pass ``drain_all=True`` during teardown.
        """
        transport = self._transport
        transport.wakeup_signaled = False
        sock = transport.read_sock
        if sock is None:
            return
        while True:
            try:
                chunk = sock.recv(4096)
                if not chunk or not isinstance(chunk, (bytes, bytearray)):
                    break
                if not drain_all and len(chunk) < 4096:
                    break
            except (BlockingIOError, OSError):
                break

    def _release_wakeup(self) -> None:
        """Unregister the wakeup socket and discard pending wake bytes.

        The wakeup socket is registered only while a connection attempt
        is selecting. _setup_selector registers it for each attempt; this
        releases it when a wake byte has nothing to interrupt: outside a
        session, at the end of every attempt, when the connection routine
        exits and in stop(). The bytes carry no information; the routine
        reads the state machine and the request queue itself.

        This must not be left to the next select(). A selector may keep
        watching a registered socket between select() calls. gevent's
        does, and a wake byte that arrives while the routine sleeps in
        the retry back-off, or after it has returned, then makes the hub
        loop spin until the next select() or until close().
        """
        self._update_io_interest(0, "wakeup")
        self._drain_wakeup(drain_all=True)

    def _server_pinger(self) -> RWPinger:
        """Return a server pinger that probes endpoints with backoff."""
        return RWPinger(
            list(self._loop.host_ports),
            self._open_socket,
            timeout=min(self.client._session_timeout / 3000.0, 1.0),
            logger=self.logger,
        )

    def _clear_read_want_write(self) -> None:
        io = self._io
        if io.read_want_write or io.read_write_deadline is not None:
            io.read_want_write = False
            io.read_write_deadline = None
            self._sync_zk_interest()

    def _read_packet(
        self, timeout: float | None = None
    ) -> ServerPacket | None:
        """Read and decode the next typed server packet via FrameDecoder.

        Non-blocking: returns ``None`` when the socket would block before a
        complete frame is available so all waiting happens in the unified
        selector loop (including oversize-frame skipping and TLS control
        records).
        """
        packet = self._frame_decoder.pop_packet()
        if packet is not None:
            return packet

        transport = self._transport
        sock = transport.socket
        if sock is None:
            raise ConnectionDropped("socket closed")

        io = self._io
        while True:
            buf = self._frame_decoder.get_buffer()
            try:
                nbytes = sock.recv_into(buf)
            except (BlockingIOError, ssl.SSLError) as e:
                if isinstance(e, BlockingIOError) or (
                    e.errno == ssl.SSL_ERROR_WANT_READ
                ):
                    self._clear_read_want_write()
                    return None
                if e.errno == ssl.SSL_ERROR_WANT_WRITE:
                    now = time.monotonic()
                    if io.read_write_deadline is None:
                        eff = (
                            self._timers.read_timeout
                            if timeout is None
                            else timeout
                        )
                        io.read_write_deadline = now + eff
                    elif now >= io.read_write_deadline:
                        self._clear_read_want_write()
                        raise KazooTimeoutError("socket time-out during read")
                    io.read_want_write = True
                    self._sync_zk_interest()
                    return None
                raise

            self._clear_read_want_write()

            if nbytes == 0:
                raise ConnectionDropped("socket connection broken")
            self._timers.last_recv = time.monotonic()
            self._frame_decoder.buffer_updated(nbytes)
            packet = self._frame_decoder.pop_packet()
            if packet is not None:
                return packet

    def _submit(
        self,
        request: Auth | Connect | Ping | SASL,
        timeout: float | None,
        xid: int | None = None,
    ) -> None:
        """Submit a request object with a timeout value and optional
        xid"""
        level = BLATHER if isinstance(request, Ping) else logging.DEBUG
        if self.logger.isEnabledFor(level):
            self.logger.log(
                level,
                "Sending request(xid=%s): %s",
                xid,
                request,
            )
        self._write(encode_request(request, xid), timeout)

    def _get_write_fn(self) -> Callable[[Any], int]:
        transport = self._transport
        sock = transport.socket
        assert sock is not None
        if (
            transport._write_fn_sock is sock
            and transport._write_fn is not None
        ):
            return transport._write_fn
        # Use .write() on SSL sockets so non-blocking gevent.ssl.SSLSocket
        # re-raises SSLWantReadError/SSLWantWriteError instead of returning 0.
        ssl_sock = transport.ssl_socket
        fn: Callable[[Any], int] = (
            ssl_sock.write
            if ssl_sock is not None and hasattr(ssl_sock, "write")
            else sock.send
        )
        transport._write_fn_sock = sock
        transport._write_fn = fn
        return fn

    @property
    def _has_pending_write(self) -> bool:
        return self._io.has_pending_write

    @property
    def _has_write_capacity(self) -> bool:
        return self._io.has_write_capacity

    def _write(
        self, msg: bytes | bytearray, timeout: float | None = None
    ) -> None:
        """Enqueue outbound bytes and attempt a non-blocking flush.

        Attempts an optimistic direct non-blocking send when the outbound
        buffer is empty. Any unsent tail is retained in ``_io.write_buf`` and
        drained asynchronously by the persistent selector via ``EVENT_WRITE``
        (or ``EVENT_READ`` on ``SSL_ERROR_WANT_READ``), bounded by ``timeout``.
        """
        if self._transport.socket is None:
            raise ConnectionDropped("socket closed")
        if not msg:
            return

        io = self._io
        eff_timeout = (
            self._timers.connect_timeout if timeout is None else timeout
        )
        if io.has_pending_write:
            io.write_buf.extend(msg)
            if io.write_deadline is None:
                io.write_batch_remaining = io.pending_write_bytes
                io.write_timeout = eff_timeout
                io.write_deadline = time.monotonic() + eff_timeout
            self._sync_zk_interest()
            return

        write_fn = self._get_write_fn()
        is_tls = self._transport.ssl_socket is not None
        msg_length = len(msg)
        sent = 0
        want_read = False
        pinned_chunk = 0

        if not is_tls or msg_length <= _SSL_WRITE_CHUNK:
            # Fast path: send plain TCP or a single TLS record directly
            # without memoryview slicing overhead.
            bytes_sent = _write_nonblocking_chunk(write_fn, msg)
            if bytes_sent > 0:
                self._timers.last_send = time.monotonic()
                if bytes_sent >= msg_length:
                    return
                sent = bytes_sent
            elif is_tls:
                want_read = bytes_sent == _WRITE_WANT_READ
                pinned_chunk = msg_length
            if sent == 0:
                tail_len = msg_length
                io.write_buf.extend(msg)
            else:
                with memoryview(msg) as view, view[sent:] as tail:
                    tail_len = len(tail)
                    io.write_buf.extend(tail)
        else:
            with memoryview(msg) as view:
                while sent < msg_length:
                    attempt_len = min(msg_length - sent, _SSL_WRITE_CHUNK)
                    with view[sent : sent + attempt_len] as slice_view:
                        bytes_sent = _write_nonblocking_chunk(
                            write_fn, slice_view
                        )
                    if bytes_sent <= 0:
                        want_read = bytes_sent == _WRITE_WANT_READ
                        pinned_chunk = attempt_len
                        break
                    sent += bytes_sent
                    self._timers.last_send = time.monotonic()
                    if bytes_sent < attempt_len:
                        break

                if sent >= msg_length:
                    return

                with view[sent:] as tail:
                    tail_len = len(tail)
                    io.write_buf.extend(tail)

        io.write_offset = 0
        io.write_want_read = want_read
        io.ssl_write_chunk = pinned_chunk
        io.write_batch_remaining = tail_len
        io.write_timeout = eff_timeout
        io.write_deadline = time.monotonic() + eff_timeout
        self._sync_zk_interest()

    def _flush_write_buf(self) -> None:
        """Non-blocking flush of buffered outbound bytes."""
        io = self._io
        if not io.has_pending_write:
            self._sync_zk_interest()
            return
        if self._transport.socket is None:
            raise ConnectionDropped("socket closed")

        write_fn = self._get_write_fn()
        is_tls = self._transport.ssl_socket is not None
        buf = io.write_buf
        buf_len = len(buf)
        with memoryview(buf) as full_view:
            while io.write_offset < buf_len:
                if is_tls:
                    chunk_len = io.ssl_write_chunk or min(
                        buf_len - io.write_offset, _SSL_WRITE_CHUNK
                    )
                else:
                    chunk_len = buf_len - io.write_offset
                if io.write_offset == 0 and chunk_len == buf_len:
                    bytes_sent = _write_nonblocking_chunk(write_fn, full_view)
                else:
                    with full_view[
                        io.write_offset : io.write_offset + chunk_len
                    ] as chunk:
                        bytes_sent = _write_nonblocking_chunk(write_fn, chunk)
                if bytes_sent <= 0:
                    io.write_want_read = bytes_sent == _WRITE_WANT_READ
                    if is_tls:
                        io.ssl_write_chunk = chunk_len
                    break
                io.write_want_read = False
                io.ssl_write_chunk = 0
                io.write_offset += bytes_sent
                self._timers.last_send = time.monotonic()
                io.write_batch_remaining -= bytes_sent
                if io.write_batch_remaining <= 0 and io.write_offset < buf_len:
                    io.write_batch_remaining = buf_len - io.write_offset
                    io.write_deadline = (
                        self._timers.last_send + io.write_timeout
                    )

        if io.write_offset >= buf_len:
            if buf_len > _SEND_BATCH_MAX:
                io.write_buf = bytearray()
            else:
                buf.clear()
            io.write_offset = 0
            io.write_deadline = None
            io.write_batch_remaining = 0
            io.write_timeout = 0.0
            io.write_want_read = False
            io.ssl_write_chunk = 0
        elif io.write_offset >= _SEND_BATCH_MAX:
            del buf[: io.write_offset]
            io.write_offset = 0

        self._sync_zk_interest()

    def _read_socket(
        self,
        read_timeout: float | None = None,
    ) -> None:
        """Called when there's something to read on the socket"""
        eff_timeout = (
            self._timers.read_timeout if read_timeout is None else read_timeout
        )
        packet = self._read_packet(eff_timeout)
        if packet is None:
            return
        self._packet_router.process_packet(packet)

    def _send_request(
        self,
        connect_timeout: float,
    ) -> None:
        """Called when we have something to send out on the socket.

        Coalesces queued requests into contiguous send batches (up to
        ``_SEND_BATCH_MAX - pending_write_bytes`` per ``_write``) to reduce
        per-request ``send()`` syscalls while preserving wire order.

        When terminal (e.g. during client.stop()), all queued requests bypass
        the concurrent request limit window so that shutdown completes promptly
        without waiting behind a saturated pipeline.
        """
        limit = self.client.concurrent_request_limit
        terminal = self._is_terminal
        io = self._io
        batch = io.send_buf
        batch.clear()
        encode_into = encode_request_into
        requests = self._requests
        queue = requests.queue
        popped: list[tuple[Any, ICompletion[Any] | None]] = []
        pending_batch: list[tuple[Any, ICompletion[Any] | None, int]] = []
        idx = 0

        try:
            while queue and (terminal or self._has_write_capacity):
                popped = requests.pop_queued_batch(
                    limit, bypass_limit=terminal
                )
                if not popped:
                    break
                idx = 0
                batch_limit = (
                    _SEND_BATCH_MAX
                    if terminal
                    else max(1, _SEND_BATCH_MAX - io.pending_write_bytes)
                )
                while idx < len(popped):
                    request, async_object = popped[idx]
                    idx += 1

                    # Special case for testing, if this is a _SessionExpire
                    # object then throw a SessionExpiration error as if we
                    # were dropped
                    if request is _SESSION_EXPIRED:
                        try:
                            if pending_batch:
                                requests.record_pending_batch(pending_batch)
                                pending_batch.clear()
                            if batch:
                                self._write(batch, connect_timeout)
                        finally:
                            if async_object is not None:
                                async_object.set_exception(
                                    SessionExpiredError()
                                )
                        raise SessionExpiredError("Session expired: Testing")
                    if request is _CONNECTION_DROP:
                        try:
                            if pending_batch:
                                requests.record_pending_batch(pending_batch)
                                pending_batch.clear()
                            if batch:
                                self._write(batch, connect_timeout)
                        finally:
                            if async_object is not None:
                                async_object.set_exception(ConnectionLoss())
                        raise ConnectionDropped("Connection dropped: Testing")

                    # Encode into the outbound batch before advancing the XID
                    # counter or recording the request as pending, so a
                    # serialization error fails only this request without
                    # corrupting prior frames or pending state.
                    try:
                        is_auth = request.type == Auth.type
                        xid: int = (
                            ReservedXID.AUTH
                            if is_auth
                            else requests.peek_next_xid()
                        )
                        encode_into(batch, request, xid)
                    except Exception as exc:
                        self.logger.error(
                            "Failed to serialize request %r: %s",
                            request,
                            exc,
                            exc_info=True,
                        )
                        if async_object is not None:
                            async_object.set_exception(exc)
                        continue

                    if not is_auth:
                        requests.xid = xid
                    pending_batch.append((request, async_object, xid))
                    level = (
                        BLATHER if isinstance(request, Ping) else logging.DEBUG
                    )
                    if self.logger.isEnabledFor(level):
                        self.logger.log(
                            level, "Sending request(xid=%s): %s", xid, request
                        )
                    if len(batch) >= batch_limit:
                        if pending_batch:
                            requests.record_pending_batch(pending_batch)
                            pending_batch.clear()
                        self._write(batch, connect_timeout)
                        if len(batch) > _SEND_BATCH_MAX:
                            batch = io.send_buf = bytearray()
                        else:
                            batch.clear()
                        if self._has_pending_write and not terminal:
                            break
                        batch_limit = (
                            _SEND_BATCH_MAX
                            if terminal
                            else max(
                                1, _SEND_BATCH_MAX - io.pending_write_bytes
                            )
                        )

                if pending_batch:
                    requests.record_pending_batch(pending_batch)
                    pending_batch.clear()
                if idx < len(popped):
                    break

            if batch:
                self._write(batch, connect_timeout)
        finally:
            if pending_batch:
                requests.record_pending_batch(pending_batch)
                pending_batch.clear()
            if idx < len(popped):
                requests.requeue_front(popped[idx:])
                cur_state = self._state_machine.state
                if isinstance(cur_state, (Inactive, AuthFailed)):
                    requests.fail_all(cur_state.keeper_state)
            if len(batch) > _SEND_BATCH_MAX:
                io.send_buf = bytearray()
            else:
                batch.clear()

    def _send_ping(self, connect_timeout: float) -> None:
        if self.logger.isEnabledFor(BLATHER):
            self.logger.log(
                BLATHER,
                "Sending request(xid=%s): %s",
                ReservedXID.PING,
                _PingInstance,
            )
        self._write(_PING_FRAME, connect_timeout)
        self._timers.roll_heartbeat_jitter()

    def _maybe_probe_rw(self) -> None:
        """Probe for a read/write server outside the state-machine lock."""
        loop = self._loop
        if not loop.probe_rw_pending:
            return
        loop.probe_rw_pending = False
        if (
            loop.ro_mode is not None
            and self._state_machine.state.is_connecting_allowed
        ):
            max_timeout: float | None = None
            timers = self._timers
            if timers.ping_outstanding and timers.ping_sent_at > 0.0:
                now = time.monotonic()
                _, jitter_time = timers.heartbeat_deadline()
                remaining = timers.ping_deadline(jitter_time) - now
                if timers.last_recv > 0.0:
                    recv_rem = (timers.last_recv + timers.read_timeout) - now
                    if recv_rem < remaining:
                        remaining = recv_rem
                max_timeout = max(0.0, remaining * 0.5)
            result = loop.ro_mode.probe_next(max_timeout=max_timeout)
            if (
                result is not None
                and self._state_machine.state.is_connecting_allowed
            ):
                loop.rw_server = result
                raise RWServerAvailable()

    def zk_loop(self) -> None:
        """Main Zookeeper handling loop"""
        self.logger.log(BLATHER, "ZK loop started")

        self.connection_stopped.clear()
        loop_token = _ACTIVE_CONNECTION_LOOP.set((self, threading.get_ident()))

        retry = self.retry_sleeper.copy()
        try:
            while not self._is_terminal:
                # If the connect_loop returns STOP_CONNECTING, stop retrying
                if retry(self._connect_loop, retry) is STOP_CONNECTING:
                    break
        except RetryInterruptedError:
            pass
        except RetryFailedError:
            self.logger.warning(
                "Failed connecting to Zookeeper "
                "within the connection retry policy."
            )
        finally:
            try:
                self._close_session_and_mark_stopped()
            finally:
                _ACTIVE_CONNECTION_LOOP.reset(loop_token)
                self.logger.log(BLATHER, "Connection stopped")

    def _close_session_and_mark_stopped(self) -> None:
        """Close the session unless already closed, then mark stopped."""
        try:
            if not isinstance(
                self.client.state_machine, (Inactive, AuthFailed)
            ):
                self._emit_event(SessionClosedEvent())
        finally:
            # StopConnectionLoop wrote a wake byte; nothing selects after
            # the loop routine returns.
            self._loop.rw_server = None
            self._release_wakeup()
            self.connection_stopped.set()

    def _expand_client_hosts(self) -> list[tuple[str, str, int]]:
        # Expand the entire list in advance so we can randomize it if needed
        host_ports: list[tuple[str, str, int]] = []
        for host, port in self.client.hosts:
            try:
                host = host.strip()
                for rhost in self.handler.getaddrinfo(
                    host, port, 0, 0, socket.IPPROTO_TCP
                ):
                    host_ports.append(
                        (
                            host,
                            cast("str", rhost[4][0]),
                            cast("int", rhost[4][1]),
                        )
                    )
            except socket.gaierror as e:
                # Skip hosts that don't resolve
                self.logger.warning("Cannot resolve %s: %s", host, e)
                pass
        if self.client.randomize_hosts:
            random.shuffle(host_ports)
        return host_ports

    def _connect_loop(self, retry: KazooRetry) -> object:
        # Iterate through the hosts a full cycle before starting over
        status = None
        loop = self._loop
        host_ports = loop.host_ports = self._expand_client_hosts()

        # Check for an empty hostlist, indicating none resolved
        if len(host_ports) == 0:
            raise ForceRetryError("No host resolved. Reconnecting")

        for host, hostip, port in host_ports:
            if self._is_terminal:
                status = STOP_CONNECTING
                break
            status = self._connect_attempt(host, hostip, port, retry)
            if status is STOP_CONNECTING:
                break
            while loop.rw_server is not None:
                if self._check_is_terminal():
                    status = STOP_CONNECTING
                    break
                rw_host, rw_hostip, rw_port = loop.rw_server
                loop.rw_server = None
                self.logger.log(
                    BLATHER,
                    "Found r/w server to use, %s(%s):%s",
                    rw_host,
                    rw_hostip,
                    rw_port,
                )
                status = self._connect_attempt(
                    rw_host, rw_hostip, rw_port, retry
                )
                if status is STOP_CONNECTING:
                    break
            if status is STOP_CONNECTING:
                break

        if status is STOP_CONNECTING:
            return STOP_CONNECTING
        else:
            raise ForceRetryError("Reconnecting")

    def _read_handshake_packet(self) -> None:
        """Read and process a Connect response packet during Handshaking."""
        packet = self._read_packet(self._timers.connect_timeout)
        if packet is None:
            return
        if not isinstance(packet, Connect):
            raise ConnectionDropped(
                f"Unexpected packet during handshake: {type(packet).__name__}"
            )
        self._packet_router.process_packet(packet)

    def _handle_poll_timeout(self, state: ClientState) -> None:
        """Handle an expired handshake or authentication phase deadline."""
        if isinstance(state, Handshaking):
            reason = "socket time-out during handshake"
            self.logger.warning("Connection time-out: %s", reason)
            self._emit_event(ConnectionLostEvent(reason=reason))
        elif isinstance(state, Authenticating):
            reason = "socket time-out during authentication"
            self.logger.warning("Connection time-out: %s", reason)
            self._emit_event(ConnectionLostEvent(reason=reason))

    def _check_io_deadlines(self, now: float | None = None) -> None:
        """Raise KazooTimeoutError if buffered write or TLS read timed out."""
        io = self._io
        if io.write_deadline is None and io.read_write_deadline is None:
            return
        cur = time.monotonic() if now is None else now
        if io.write_deadline is not None and cur >= io.write_deadline:
            raise KazooTimeoutError("socket time-out during write")
        if (
            io.read_write_deadline is not None
            and cur >= io.read_write_deadline
        ):
            raise KazooTimeoutError("socket time-out during read")

    def _compute_poll_timeout(
        self,
        state: ClientState | None = None,
        now: float | None = None,
    ) -> float:
        """Compute the next selector timeout in seconds."""
        if state is None:
            state = self._state_machine.state
        timers = self._timers
        cur: float | None = now
        if not state.is_connected:
            if timers.phase_deadline is not None:
                if cur is None:
                    cur = time.monotonic()
                timeout = max(0.0, timers.phase_deadline - cur)
            else:
                timeout = timers.connect_timeout
        elif isinstance(state, Closing):
            if timers.last_recv > 0.0:
                if cur is None:
                    cur = time.monotonic()
                timeout = max(
                    0.0, (timers.last_recv + timers.read_timeout) - cur
                )
            else:
                timeout = timers.read_timeout
        else:
            if cur is None:
                cur = time.monotonic()
            deadline, jitter_time = timers.heartbeat_deadline()
            if timers.ping_outstanding:
                ping_rem = max(0.0, timers.ping_deadline(jitter_time) - cur)
                if timers.last_recv > 0.0:
                    recv_rem = max(
                        0.0, (timers.last_recv + timers.read_timeout) - cur
                    )
                    timeout = min(ping_rem, recv_rem)
                else:
                    timeout = ping_rem
            else:
                timeout = (
                    max(0.0, deadline - cur)
                    if timers.last_send > 0.0
                    else timers.read_timeout
                )
                if timers.last_recv > 0.0:
                    recv_rem = max(
                        0.0, (timers.last_recv + timers.read_timeout) - cur
                    )
                    if recv_rem < timeout and self._requests.has_in_flight:
                        timeout = recv_rem

        io = self._io
        if io.write_deadline is not None:
            if cur is None:
                cur = time.monotonic()
            write_rem = max(0.0, io.write_deadline - cur)
            if write_rem < timeout:
                timeout = write_rem
        if io.read_write_deadline is not None:
            if cur is None:
                cur = time.monotonic()
            rw_rem = max(0.0, io.read_write_deadline - cur)
            if rw_rem < timeout:
                timeout = rw_rem
        return timeout

    def _check_session_health(
        self,
        now: float | None = None,
        state: ClientState | None = None,
    ) -> None:
        """Send heartbeat pings and drop half-open connections past timeout."""
        if state is None:
            state = self._state_machine.state
        if not state.is_connected:
            return
        if now is None:
            now = time.monotonic()
        timers = self._timers
        if (
            timers.last_recv > 0.0
            and now - timers.last_recv >= timers.read_timeout
            and (
                isinstance(state, Closing)
                or timers.ping_outstanding
                or self._requests.has_in_flight
            )
        ):
            raise KazooTimeoutError("socket time-out: no response from server")
        if (
            isinstance(state, Connected)
            and timers.ping_outstanding
            and timers.ping_sent_at > 0.0
        ):
            _, jitter_time = timers.heartbeat_deadline()
            if now >= timers.ping_deadline(jitter_time):
                reason = "outstanding heartbeat ping not received"
                self.logger.warning("Connection dropped: %s", reason)
                self._emit_event(ConnectionLostEvent(reason=reason))
                return
        if (
            isinstance(state, Connected)
            and not timers.ping_outstanding
            and timers.last_send > 0.0
        ):
            fresh_deadline, _ = timers.heartbeat_deadline()
            if now >= fresh_deadline:
                timers.ping_outstanding = True
                self._send_ping(timers.connect_timeout)
                timers.ping_sent_at = now
                if self._loop.ro_mode is not None:
                    self._loop.probe_rw_pending = True

    def _read_for_state(self, state: ClientState) -> ClientState | None:
        """Read one packet for ``state``; return updated state or ``None``."""
        if isinstance(state, Handshaking):
            self._read_handshake_packet()
        elif isinstance(state, Authenticating) or state.is_connected:
            self._read_socket()
        else:
            self._clear_read_want_write()
        post_state = self._state_machine.state
        if isinstance(post_state, (Inactive, AuthFailed)):
            return None
        if state.is_connected and not post_state.is_connected:
            return None
        return post_state

    def _dispatch_ready_events(self, ready: AbstractSet[str]) -> None:
        """Process ready selector handles and enforce session/phase timers."""
        state = self._state_machine.state
        io = self._io
        if "zk_write" in ready:
            if io.read_want_write:
                next_state = self._read_for_state(state)
                if next_state is None:
                    return
                state = next_state
            if io.has_pending_write and not io.write_want_read:
                self._flush_write_buf()

        if "zk_socket" in ready:
            if io.write_want_read and io.has_pending_write:
                self._flush_write_buf()
            next_state = self._read_for_state(state)
            if next_state is None:
                return
            state = next_state

        # Check if any requests need sending before proceeding
        # to process more responses. Otherwise the responses
        # may choke out the requests. See PR#633.
        if "wakeup" in ready:
            self._drain_wakeup()
            if state.is_connected:
                self._send_request(self._timers.connect_timeout)

        state = self._state_machine.state
        now = time.monotonic()
        self._check_io_deadlines(now)
        if state.is_connected:
            self._check_session_health(now=now, state=state)
        elif (
            self._timers.phase_deadline is not None
            and now >= self._timers.phase_deadline
        ):
            self._handle_poll_timeout(state)

    def _poll_step(self) -> None:
        """Execute a single cycle of the selector I/O loop."""
        state = self._state_machine.state
        if (
            state.is_connected
            and self._requests.queue
            and (
                is_stopping_or_stopped(state)
                or (
                    self._requests.has_send_capacity(
                        self.client.concurrent_request_limit
                    )
                    and self._has_write_capacity
                )
            )
        ):
            if self._transport.wakeup_signaled:
                self._drain_wakeup()
            self._send_request(self._timers.connect_timeout)
            state = self._state_machine.state

        io = self._io
        if self._frame_decoder.frame_ready:
            io.replies_since_select += 1
            should_yield = io.replies_since_select >= self._REPLIES_PER_YIELD
            if should_yield:
                io.replies_since_select = 0
                self._yield_control()
                state = self._state_machine.state
                if not isinstance(
                    state, (Handshaking, Authenticating, Connected, Closing)
                ):
                    return
                now = time.monotonic()
                self._check_io_deadlines(now)
                if (
                    not state.is_connected
                    and self._timers.phase_deadline is not None
                    and now >= self._timers.phase_deadline
                ):
                    self._handle_poll_timeout(state)
                    return
                if io.has_pending_write and not io.write_want_read:
                    self._flush_write_buf()
            if isinstance(state, Handshaking):
                self._read_handshake_packet()
            elif isinstance(state, Authenticating) or state.is_connected:
                self._read_socket()
                if state.is_connected and should_yield:
                    post_state = self._state_machine.state
                    if post_state.is_connected:
                        self._check_session_health(state=post_state)
                        self._maybe_probe_rw()
            return

        io.replies_since_select = 0
        timeout = self._compute_poll_timeout(state)
        ready = self._select(timeout)
        self._dispatch_ready_events(ready)
        self._maybe_probe_rw()

    def _run_io_loop(self) -> None:
        """Drive selector loop while in an active-socket state."""
        while (
            isinstance(
                self._state_machine.state,
                (Handshaking, Authenticating, Connected, Closing),
            )
            and self._transport.socket is not None
        ):
            self._poll_step()

    def _connect_attempt(
        self,
        host: str,
        hostip: str,
        port: int,
        retry: KazooRetry,
    ) -> object:
        client = self.client

        if self._is_terminal:
            return STOP_CONNECTING

        self._transport.socket = None
        self._frame_decoder.reset()
        self._loop.current_retry = retry

        self._emit_event(ConnectAttemptStarted(host=host, port=port))

        try:
            self._requests.reset_xid(0)
            self.logger.info(
                "Connecting to %s(%s):%s, use_ssl: %r",
                host,
                hostip,
                port,
                client.use_ssl,
            )
            self.logger.log(
                BLATHER,
                "    Using session_id: %r",
                client._session_id,
            )

            session_timeout = client._session_timeout
            num_hosts = max(len(client.hosts), 1)
            socket_timeout = compute_connect_timeout(
                session_timeout / 1000.0, num_hosts
            )

            sock = self._open_socket(
                host,
                hostip,
                port,
                socket_timeout,
            )
            self._transport.socket = sock
            sock.setblocking(False)
            self._transport.ssl_socket = (
                cast("ssl.SSLSocket", sock)
                if hasattr(sock, "pending")
                else None
            )
            if self._check_is_terminal():
                return STOP_CONNECTING
            self._setup_selector()

            has_sasl = self.sasl_config is not None
            auth_tuple = client._snapshot_auth_data()

            self._emit_event(
                SocketConnected(
                    host=host,
                    port=port,
                    num_hosts=num_hosts,
                    session_id=client._session_id or 0,
                    session_passwd=client._session_passwd,
                    session_timeout=session_timeout,
                    last_zxid=client.last_zxid,
                    read_only=bool(client.read_only),
                    has_sasl=has_sasl,
                    auth_data=auth_tuple,
                )
            )

            self._run_io_loop()

            if self._check_is_terminal():
                self.logger.info(
                    "Closing connection to %s(%s):%s", host, hostip, port
                )
                return STOP_CONNECTING
        except (
            OSError,
            ConnectionDropped,
            KazooTimeoutError,
            AuthFailedError,
            SASLException,
            SessionClosedRequireSaslError,
            SessionExpiredError,
            RWServerAvailable,
        ) as exc:
            rw_server = self._loop.rw_server
            rw_server_addr = (
                (rw_server[0], rw_server[2]) if rw_server else None
            )
            mapped = _exception_to_event(
                exc,
                client._session_id,
                rw_server_addr,
                self.logger,
            )
            assert mapped is not None
            event, reset_retry, stop_connecting = mapped
            if reset_retry:
                retry.reset()
            self._emit_event(event)
            if stop_connecting or self._is_terminal:
                return STOP_CONNECTING
        except Exception:
            self.logger.exception("Unhandled exception in connection loop")
            raise
        finally:
            self._loop.current_retry = None
            self._dispose_sasl()
            self._close_socket()
            # The retry back-off sleep and the next connect do not
            # select; _setup_selector registers the wakeup socket again.
            self._release_wakeup()
        return None
