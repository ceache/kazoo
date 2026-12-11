"""Pure Functional Dataclass State Machine for KazooClient."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, ClassVar, TypeAlias

from kazoo.exceptions import (
    AuthFailedError,
    ConnectionClosedError,
    InvalidStateTransitionError,
    SessionExpiredError,
)
from kazoo.loggingsupport import BLATHER
from kazoo.protocol.serialization import Connect
from kazoo.protocol.states import KazooState, KeeperState

# =====================================================================
# 1. States (Immutable Dataclasses representing all valid configurations)
# =====================================================================


class AuthStage(Enum):
    """Sub-stages of session authentication during handshake."""

    SASL = "sasl"
    INITIAL_AUTH = "initial_auth"


@dataclass(frozen=True, slots=True)
class _BaseState:
    """Shared static metadata defaults for immutable client states."""

    is_terminal: ClassVar[bool] = False
    is_connected: ClassVar[bool] = False
    is_connecting_allowed: ClassVar[bool] = True
    accepts_requests: ClassVar[bool] = True


@dataclass(frozen=True, slots=True)
class Inactive(_BaseState):
    """Client is explicitly stopped or not yet started."""

    keeper_state: ClassVar[KeeperState] = KeeperState.CLOSED
    kazoo_state: ClassVar[KazooState] = KazooState.LOST
    is_connecting_allowed: ClassVar[bool] = False
    accepts_requests: ClassVar[bool] = False


@dataclass(frozen=True, slots=True)
class Connecting(_BaseState):
    """Initial connection attempt before a live session is established."""

    host: str | None = None
    port: int | None = None

    keeper_state: ClassVar[KeeperState] = KeeperState.CONNECTING
    kazoo_state: ClassVar[KazooState] = KazooState.LOST


@dataclass(frozen=True, slots=True)
class Handshaking(_BaseState):
    """Socket is connected; ZooKeeper Connect request in-flight."""

    host: str
    port: int
    session_id: int | None = None
    has_sasl: bool = False
    auth_data: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    num_hosts: int = 1
    kazoo_state: KazooState = KazooState.LOST

    keeper_state: ClassVar[KeeperState] = KeeperState.CONNECTING


@dataclass(frozen=True, slots=True)
class Authenticating(_BaseState):
    """TCP and ZK Connect succeeded; performing SASL or initial Auth."""

    stage: AuthStage = AuthStage.SASL
    host: str | None = None
    port: int | None = None
    session_id: int | None = None
    session_passwd: bytes = field(default=b"", repr=False)
    read_timeout: float = 10.0
    connect_timeout: float = 10.0
    read_only: bool = False
    pending_auth: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    kazoo_state: KazooState = KazooState.LOST

    keeper_state: ClassVar[KeeperState] = KeeperState.CONNECTING


@dataclass(frozen=True, slots=True)
class _ActiveSessionState(_BaseState):
    """Shared fields and metadata for live session states."""

    host: str | None = None
    port: int | None = None
    session_id: int | None = None
    session_passwd: bytes = field(default=b"", repr=False)
    read_only: bool = False

    kazoo_state: ClassVar[KazooState] = KazooState.CONNECTED
    is_connected: ClassVar[bool] = True

    @property
    def keeper_state(self) -> KeeperState:
        return (
            KeeperState.CONNECTED_RO
            if self.read_only
            else KeeperState.CONNECTED
        )


@dataclass(frozen=True, slots=True)
class Connected(_ActiveSessionState):
    """Active ZooKeeper session (read-write or read-only)."""


@dataclass(frozen=True, slots=True)
class Closing(_ActiveSessionState):
    """Graceful close in progress; draining in-flight replies and Close."""

    is_connecting_allowed: ClassVar[bool] = False
    accepts_requests: ClassVar[bool] = False


@dataclass(frozen=True, slots=True)
class Suspended(_BaseState):
    """Connection dropped while a session was active; attempting reconnect."""

    host: str | None = None
    port: int | None = None
    session_id: int | None = None

    keeper_state: ClassVar[KeeperState] = KeeperState.CONNECTING
    kazoo_state: ClassVar[KazooState] = KazooState.SUSPENDED


@dataclass(frozen=True, slots=True)
class ExpiredSession(_BaseState):
    """Session was invalidated by the ZooKeeper ensemble."""

    session_id: int | None = None

    keeper_state: ClassVar[KeeperState] = KeeperState.EXPIRED_SESSION
    kazoo_state: ClassVar[KazooState] = KazooState.LOST
    accepts_requests: ClassVar[bool] = False


@dataclass(frozen=True, slots=True)
class AuthFailed(_BaseState):
    """Authentication (SASL or Auth packet) permanently failed."""

    error: Exception | None = None

    keeper_state: ClassVar[KeeperState] = KeeperState.AUTH_FAILED
    kazoo_state: ClassVar[KazooState] = KazooState.LOST
    is_terminal: ClassVar[bool] = True
    is_connecting_allowed: ClassVar[bool] = False
    accepts_requests: ClassVar[bool] = False


ClientState: TypeAlias = (
    Inactive
    | Connecting
    | Handshaking
    | Authenticating
    | Connected
    | Closing
    | Suspended
    | ExpiredSession
    | AuthFailed
)


# =====================================================================
# 2. Events (Immutable Dataclasses representing all inputs to the machine)
# =====================================================================


@dataclass(frozen=True, slots=True)
class StartRequested:
    """Emitted when client/connection startup is explicitly requested."""


@dataclass(frozen=True, slots=True)
class ConnectAttemptStarted:
    """Emitted when ConnectionHandler begins a connection attempt to a host."""

    host: str
    port: int


@dataclass(frozen=True, slots=True)
class SocketConnected:
    """Emitted when transport socket connection is established."""

    host: str
    port: int = 2181
    num_hosts: int = 1
    session_id: int = 0
    session_passwd: bytes = field(default=b"", repr=False)
    session_timeout: int = 10000
    last_zxid: int = 0
    read_only: bool = False
    has_sasl: bool = False
    auth_data: tuple[tuple[str, str], ...] = field(default=(), repr=False)


@dataclass(frozen=True, slots=True)
class ConnectResponseReceived:
    """Emitted when Connect response packet is read from the server."""

    connect_result: Connect


@dataclass(frozen=True, slots=True)
class SASLChallengeReceived:
    """Emitted when a SASL challenge packet is read from the server."""

    challenge: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class SASLCompleted:
    """Emitted when the SASL handshake finishes all challenge steps."""


@dataclass(frozen=True, slots=True)
class AuthPacketCompleted:
    """Emitted when an XID.AUTH response with err=0 is received."""


@dataclass(frozen=True, slots=True)
class ConnectionLostEvent:
    """Emitted when an active socket connection is dropped or times out."""

    reason: str = ""


@dataclass(frozen=True, slots=True)
class SessionExpiredEvent:
    """Emitted when the server reports that the session has expired."""

    session_id: int | None = None


@dataclass(frozen=True, slots=True)
class AuthFailedEvent:
    """Emitted when SASL or Auth packet authentication fails."""

    error: Exception | None = None


@dataclass(frozen=True, slots=True)
class SessionClosedEvent:
    """Emitted when the session is explicitly closed."""


@dataclass(frozen=True, slots=True)
class CloseRequested:
    """Emitted when a graceful session stop is requested by the caller."""


@dataclass(frozen=True, slots=True)
class RWServerFoundEvent:
    """Emitted in read-only mode when a read-write server is discovered."""

    server: tuple[str, int] | None = None


ClientEvent: TypeAlias = (
    StartRequested
    | ConnectAttemptStarted
    | SocketConnected
    | ConnectResponseReceived
    | SASLChallengeReceived
    | SASLCompleted
    | AuthPacketCompleted
    | ConnectionLostEvent
    | SessionExpiredEvent
    | AuthFailedEvent
    | SessionClosedEvent
    | CloseRequested
    | RWServerFoundEvent
)


# =====================================================================
# 3. Side Effects (Descriptive commands returned by transition())
# =====================================================================


@dataclass(frozen=True, slots=True)
class LogStateTransition:
    """Log a message at the given logging level."""

    level: int
    message: str
    args: tuple[Any, ...] = ()


@dataclass(frozen=True, slots=True)
class ResolveConnectResult:
    """Resolve or fail the pending start_async() IAsyncResult."""

    success: bool
    exception: Exception | None = None


@dataclass(frozen=True, slots=True)
class EmitKazooStateChange:
    """Fire registered KazooState listeners if the KazooState changed."""

    new_state: KazooState


@dataclass(frozen=True, slots=True)
class FailPendingRequests:
    """Fail all pending and queued requests with the appropriate exception."""

    keeper_state: KeeperState


@dataclass(frozen=True, slots=True)
class InvalidateWatchers:
    """Clear registered watchers and notify them with a NONE WatchedEvent."""


@dataclass(frozen=True, slots=True)
class ResetSessionData:
    """Reset client watchers, session id/password, and zxid."""

    keeper_state: KeeperState


@dataclass(frozen=True, slots=True)
class StartSASLHandshake:
    """Initialize SASLExchange and send the first SASL token."""

    host: str


@dataclass(frozen=True, slots=True)
class StepSASLHandshake:
    """Process a server SASL challenge and send the next SASL token."""

    challenge: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class SendAuthPacket:
    """Submit a ZooKeeper Auth packet with xid=XID.AUTH."""

    scheme: str
    credential: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class CloseSocket:
    """Close the transport socket and unregister from selector."""


@dataclass(frozen=True, slots=True)
class SessionEstablished:
    """Instruct connection handler that the session is established."""


@dataclass(frozen=True, slots=True)
class StopConnectionLoop:
    """Instruct the connection handler loop to permanently stop connecting."""


@dataclass(frozen=True, slots=True)
class SendConnectPacket:
    """Submit initial ZooKeeper Connect request packet to socket."""

    connect: Connect
    timeout: float


@dataclass(frozen=True, slots=True)
class UpdateSessionData:
    """Update client session id and password."""

    session_id: int
    session_passwd: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ConfigureTimeouts:
    """Configure negotiated read and connect timeouts."""

    read_timeout: float
    connect_timeout: float


@dataclass(frozen=True, slots=True)
class ConfigureReadOnlyMode:
    """Enable or disable read-only server pinger mode."""

    read_only: bool


@dataclass(frozen=True, slots=True)
class EnqueueCloseRequest:
    """Enqueue a Close request to the send queue and wake the connection."""


SideEffect: TypeAlias = (
    LogStateTransition
    | ResolveConnectResult
    | EmitKazooStateChange
    | FailPendingRequests
    | InvalidateWatchers
    | ResetSessionData
    | StartSASLHandshake
    | StepSASLHandshake
    | SendAuthPacket
    | CloseSocket
    | SessionEstablished
    | StopConnectionLoop
    | SendConnectPacket
    | UpdateSessionData
    | ConfigureTimeouts
    | ConfigureReadOnlyMode
    | EnqueueCloseRequest
)

# Pre-allocated effect singletons.
_CLOSE_SOCKET = CloseSocket()
_ENQUEUE_CLOSE_REQUEST = EnqueueCloseRequest()

_EFFECTS_ENQUEUE_CLOSE: tuple[SideEffect, ...] = (_ENQUEUE_CLOSE_REQUEST,)
_NO_EFFECTS: tuple[SideEffect, ...] = ()


# =====================================================================
# 4. Pure Transition Matrix
# =====================================================================


def _build_auth_exception(error: Exception | None) -> AuthFailedError:
    if isinstance(error, AuthFailedError):
        return error
    err = AuthFailedError("Authentication failed")
    if error is not None:
        err.__cause__ = error
    return err


_SUSPEND_EFFECTS: tuple[SideEffect, ...] = (
    LogStateTransition(logging.INFO, "Zookeeper connection lost"),
    FailPendingRequests(KeeperState.CONNECTING),
    EmitKazooStateChange(KazooState.SUSPENDED),
    InvalidateWatchers(),
)


def _suspend_effects() -> tuple[SideEffect, ...]:
    return _SUSPEND_EFFECTS


def _reconnect_after_drop(
    state: Handshaking | Authenticating,
) -> Suspended | Connecting:
    if state.kazoo_state == KazooState.SUSPENDED:
        return Suspended(
            host=state.host,
            port=state.port,
            session_id=state.session_id,
        )
    return Connecting(
        host=state.host,
        port=state.port,
    )


_EXPIRED_EFFECTS: tuple[SideEffect, ...] = (
    LogStateTransition(
        logging.INFO,
        "Zookeeper session closed, state: %s",
        (KeeperState.EXPIRED_SESSION,),
    ),
    EmitKazooStateChange(KazooState.LOST),
    FailPendingRequests(KeeperState.EXPIRED_SESSION),
    _CLOSE_SOCKET,
    ResetSessionData(KeeperState.EXPIRED_SESSION),
)


def _expired_effects() -> tuple[SideEffect, ...]:
    return _EXPIRED_EFFECTS


def _closed_effects() -> tuple[SideEffect, ...]:
    return (
        _CLOSE_SOCKET,
        LogStateTransition(
            logging.INFO,
            "Zookeeper session closed, state: %s",
            (KeeperState.CLOSED,),
        ),
        ResolveConnectResult(
            success=False,
            exception=ConnectionClosedError("Connection closed"),
        ),
        EmitKazooStateChange(KazooState.LOST),
        FailPendingRequests(KeeperState.CLOSED),
        ResetSessionData(KeeperState.CLOSED),
        StopConnectionLoop(),
    )


def compute_connect_timeout(session_timeout_s: float, num_hosts: int) -> float:
    return min(
        session_timeout_s, max(1.0, session_timeout_s / max(num_hosts, 1))
    )


def _finalize_connected(
    host: str | None,
    port: int | None,
    session_id: int | None,
    read_timeout: float,
    connect_timeout: float,
    read_only: bool,
    session_passwd: bytes = b"",
) -> tuple[Connected, tuple[SideEffect, ...]]:
    next_state = Connected(
        host=host,
        port=port,
        session_id=session_id,
        session_passwd=session_passwd,
        read_only=read_only,
    )
    effects: tuple[SideEffect, ...] = (
        LogStateTransition(
            logging.INFO,
            "Zookeeper connection established, state: %s",
            (next_state.keeper_state,),
        ),
        LogStateTransition(
            BLATHER,
            "Session created, session_id: %r\n"
            "    connect timeout: %ss\n"
            "    read timeout: %ss",
            (session_id, connect_timeout, read_timeout),
        ),
        ResolveConnectResult(success=True),
        EmitKazooStateChange(KazooState.CONNECTED),
        SessionEstablished(),
    )
    return next_state, effects


def _advance_initial_auth(
    *,
    host: str | None,
    port: int | None,
    session_id: int | None,
    session_passwd: bytes,
    read_timeout: float,
    connect_timeout: float,
    read_only: bool,
    pending_auth: tuple[tuple[str, str], ...],
    kazoo_state: KazooState,
) -> tuple[ClientState, tuple[SideEffect, ...]]:
    if pending_auth:
        first_scheme, first_cred = pending_auth[0]
        return (
            Authenticating(
                stage=AuthStage.INITIAL_AUTH,
                host=host,
                port=port,
                session_id=session_id,
                session_passwd=session_passwd,
                read_timeout=read_timeout,
                connect_timeout=connect_timeout,
                read_only=read_only,
                pending_auth=pending_auth[1:],
                kazoo_state=kazoo_state,
            ),
            (SendAuthPacket(scheme=first_scheme, credential=first_cred),),
        )
    return _finalize_connected(
        host=host,
        port=port,
        session_id=session_id,
        session_passwd=session_passwd,
        read_timeout=read_timeout,
        connect_timeout=connect_timeout,
        read_only=read_only,
    )


def transition(
    state: ClientState, event: ClientEvent
) -> tuple[ClientState, tuple[SideEffect, ...]]:
    """Pure state transition function. Zero I/O happens inside here."""
    match (state, event):
        # -----------------------------------------------------------------
        # 1. Lifecycle & Connection Initialization Events
        # -----------------------------------------------------------------
        case (
            Inactive() | ExpiredSession() | AuthFailed(),
            StartRequested(),
        ):
            return Connecting(), _NO_EFFECTS

        case (
            Connecting()
            | Handshaking()
            | Authenticating()
            | Connected()
            | Closing()
            | Suspended(),
            StartRequested(),
        ):
            return state, _NO_EFFECTS

        # Inactive absorbs all other events except StartRequested.
        case (Inactive(), _):
            return state, _NO_EFFECTS

        case (state, ConnectAttemptStarted()) if (
            not state.is_connecting_allowed
        ):
            return state, _NO_EFFECTS

        case (
            Connecting() | ExpiredSession(),
            ConnectAttemptStarted(host=host, port=port),
        ):
            return Connecting(host=host, port=port), _NO_EFFECTS

        case (
            Suspended(session_id=session_id),
            ConnectAttemptStarted(host=host, port=port),
        ):
            return (
                Suspended(host=host, port=port, session_id=session_id),
                _NO_EFFECTS,
            )

        case (
            Connected(session_id=session_id),
            ConnectAttemptStarted(host=host, port=port),
        ):
            return (
                Suspended(host=host, port=port, session_id=session_id),
                (_CLOSE_SOCKET, *_suspend_effects()),
            )

        case (
            Authenticating() | Handshaking(),
            ConnectAttemptStarted(host=host, port=port),
        ):
            return (
                replace(_reconnect_after_drop(state), host=host, port=port),
                (_CLOSE_SOCKET,),
            )

        # -----------------------------------------------------------------
        # 3. SocketConnected & Handshake Negotiation
        # -----------------------------------------------------------------
        case (state, SocketConnected()) if not state.is_connecting_allowed:
            return state, _NO_EFFECTS

        case (
            Connecting() | Suspended() | Handshaking(),
            SocketConnected(
                host=host,
                port=port,
                num_hosts=num_hosts,
                session_id=session_id,
                session_passwd=session_passwd,
                session_timeout=session_timeout,
                last_zxid=last_zxid,
                read_only=read_only,
                has_sasl=has_sasl,
                auth_data=auth_data,
            ),
        ):
            connect_req = Connect(
                0,
                last_zxid,
                session_timeout,
                session_id,
                session_passwd,
                read_only,
            )
            connect_timeout = compute_connect_timeout(
                session_timeout / 1000.0, num_hosts
            )
            next_state = Handshaking(
                host=host,
                port=port,
                session_id=session_id,
                has_sasl=has_sasl,
                auth_data=auth_data,
                num_hosts=num_hosts,
                kazoo_state=state.kazoo_state,
            )
            return next_state, (
                SendConnectPacket(
                    connect=connect_req, timeout=connect_timeout
                ),
            )

        case (AuthFailed(), ConnectResponseReceived()):
            return state, _NO_EFFECTS

        case (
            Handshaking(
                host=host,
                port=port,
                has_sasl=has_sasl,
                auth_data=auth_data,
                num_hosts=num_hosts,
            ),
            ConnectResponseReceived(connect_result=connect_result),
        ):
            if connect_result.time_out <= 0:
                return (
                    ExpiredSession(session_id=connect_result.session_id),
                    _expired_effects(),
                )

            negotiated_session_timeout = connect_result.time_out / 1000.0
            connect_timeout = compute_connect_timeout(
                negotiated_session_timeout, num_hosts
            )
            read_timeout = negotiated_session_timeout * 2.0 / 3.0
            conn_session_id = connect_result.session_id
            eff_ro = bool(connect_result.read_only)

            common_effects: tuple[SideEffect, ...] = (
                UpdateSessionData(
                    session_id=conn_session_id,
                    session_passwd=connect_result.passwd,
                ),
                ConfigureTimeouts(
                    read_timeout=read_timeout,
                    connect_timeout=connect_timeout,
                ),
                ConfigureReadOnlyMode(read_only=eff_ro),
            )

            if has_sasl:
                return (
                    Authenticating(
                        stage=AuthStage.SASL,
                        host=host,
                        port=port,
                        session_id=conn_session_id,
                        session_passwd=connect_result.passwd,
                        read_timeout=read_timeout,
                        connect_timeout=connect_timeout,
                        read_only=eff_ro,
                        pending_auth=auth_data,
                        kazoo_state=state.kazoo_state,
                    ),
                    (*common_effects, StartSASLHandshake(host=host)),
                )

            auth_state, auth_effects = _advance_initial_auth(
                host=host,
                port=port,
                session_id=conn_session_id,
                session_passwd=connect_result.passwd,
                read_timeout=read_timeout,
                connect_timeout=connect_timeout,
                read_only=eff_ro,
                pending_auth=auth_data,
                kazoo_state=state.kazoo_state,
            )
            return auth_state, common_effects + auth_effects

        # -----------------------------------------------------------------
        # 4. Authentication Sub-Stages (SASL & Initial Auth)
        # -----------------------------------------------------------------
        case (
            Authenticating(stage=AuthStage.SASL),
            SASLChallengeReceived(challenge=challenge),
        ):
            return state, (StepSASLHandshake(challenge=challenge),)

        case (
            Authenticating(stage=AuthStage.SASL) as auth,
            SASLCompleted(),
        ) | (
            Authenticating(stage=AuthStage.INITIAL_AUTH) as auth,
            AuthPacketCompleted(),
        ):
            return _advance_initial_auth(
                host=auth.host,
                port=auth.port,
                session_id=auth.session_id,
                session_passwd=auth.session_passwd,
                read_timeout=auth.read_timeout,
                connect_timeout=auth.connect_timeout,
                read_only=auth.read_only,
                pending_auth=auth.pending_auth,
                kazoo_state=auth.kazoo_state,
            )

        case (Connected() | Closing(), AuthPacketCompleted()):
            return state, _NO_EFFECTS

        # -----------------------------------------------------------------
        # 5. Teardown, Failure, & Reconnection Events
        # -----------------------------------------------------------------
        case (AuthFailed(), AuthFailedEvent()):
            return state, _NO_EFFECTS

        case (_, AuthFailedEvent(error=error)):
            auth_exc = _build_auth_exception(error)
            auth_failed_effects: tuple[SideEffect, ...] = (
                LogStateTransition(
                    logging.INFO,
                    "Zookeeper session closed, state: %s",
                    (KeeperState.AUTH_FAILED,),
                ),
                ResolveConnectResult(success=False, exception=auth_exc),
                EmitKazooStateChange(KazooState.LOST),
                FailPendingRequests(KeeperState.AUTH_FAILED),
                _CLOSE_SOCKET,
                ResetSessionData(KeeperState.AUTH_FAILED),
                StopConnectionLoop(),
            )
            return AuthFailed(error=error), auth_failed_effects

        case (ExpiredSession() | AuthFailed(), SessionExpiredEvent()):
            return state, _NO_EFFECTS

        case (Closing(), SessionExpiredEvent()):
            return (
                Inactive(),
                _expired_effects()
                + (
                    ResolveConnectResult(
                        success=False, exception=SessionExpiredError()
                    ),
                    StopConnectionLoop(),
                ),
            )

        case (_, SessionExpiredEvent(session_id=session_id)):
            return ExpiredSession(session_id=session_id), _expired_effects()

        case (Closing(), CloseRequested()):
            return state, _NO_EFFECTS

        case (Connected(), CloseRequested()):
            return (
                Closing(
                    host=state.host,
                    port=state.port,
                    session_id=state.session_id,
                    session_passwd=state.session_passwd,
                    read_only=state.read_only,
                ),
                _EFFECTS_ENQUEUE_CLOSE,
            )

        case (_, SessionClosedEvent() | CloseRequested()):
            return Inactive(), _closed_effects()

        case (Closing(), ConnectionLostEvent()):
            return Inactive(), _closed_effects()

        case (
            Connected(host=host, port=port, session_id=session_id),
            ConnectionLostEvent(),
        ):
            return (
                Suspended(host=host, port=port, session_id=session_id),
                (_CLOSE_SOCKET, *_suspend_effects()),
            )

        case (
            Authenticating(stage=AuthStage.SASL),
            ConnectionLostEvent(reason=reason),
        ):
            return _reconnect_after_drop(state), (
                _CLOSE_SOCKET,
                LogStateTransition(
                    logging.WARNING,
                    "Connection dropped in SASL: %s",
                    (reason,),
                ),
            )

        case (Authenticating() | Handshaking(), ConnectionLostEvent()):
            return _reconnect_after_drop(state), (_CLOSE_SOCKET,)

        case (
            Connecting() | Suspended() | ExpiredSession() | AuthFailed(),
            ConnectionLostEvent(),
        ):
            return state, _NO_EFFECTS

        case (Closing(), RWServerFoundEvent()):
            return Inactive(), _closed_effects()

        case (
            Connected(session_id=session_id),
            RWServerFoundEvent(server=server),
        ):
            rw_host = server[0] if server else None
            rw_port = server[1] if server else None
            return (
                Suspended(host=rw_host, port=rw_port, session_id=session_id),
                (_CLOSE_SOCKET, *_suspend_effects()),
            )

        case (
            Connecting()
            | Handshaking()
            | Authenticating()
            | Suspended()
            | ExpiredSession()
            | AuthFailed(),
            RWServerFoundEvent(),
        ):
            return state, _NO_EFFECTS

        # Illegal state transition
        case _:
            raise InvalidStateTransitionError(state, event)


# =====================================================================
# 5. Serialized State Machine Driver & Compatibility Helpers
# =====================================================================


def is_stopping_or_stopped(state: ClientState) -> bool:
    """Return True if ``state`` forbids reconnection (stopping or stopped)."""
    return not state.is_connecting_allowed


class StateMachineDriver:
    """Serialized event driver for ClientState."""

    __slots__ = (
        "state",
        "_effect_executor",
        "_post_dispatch",
        "_event_queue",
        "_dispatch_lock",
        "_processing_events",
    )

    def __init__(
        self,
        effect_executor: Callable[[SideEffect], None],
        *,
        lock: AbstractContextManager[Any] | None = None,
        initial_state: ClientState | None = None,
        post_dispatch: Callable[[], None] | None = None,
    ) -> None:
        self.state: ClientState = initial_state or Inactive()
        self._effect_executor = effect_executor
        self._post_dispatch = post_dispatch
        self._event_queue: deque[ClientEvent] = deque()
        self._dispatch_lock: AbstractContextManager[Any] = (
            lock if lock is not None else nullcontext()
        )
        self._processing_events = False

    def locked(self) -> AbstractContextManager[Any]:
        """Return the context manager serializing state-machine dispatch."""
        return self._dispatch_lock

    def send_event(self, event: ClientEvent) -> None:
        """Process transitions sequentially with an inline fast-path.

        The machine state is updated *before* the transition's effects execute,
        so an effect that inspects self.state sees the post-transition state.
        Holding an RLock across the outermost dispatch ensures cross-thread
        callers wait synchronously rather than returning early or having their
        events cleared on exception, while same-thread re-entrant calls queue
        onto ``_event_queue``. If an effect raises, the remaining effects of
        that transition and any same-thread re-entrant events are discarded;
        the caller is expected to drop the connection.

        If ``post_dispatch`` was supplied, it is invoked *after* releasing
        ``_dispatch_lock`` when the outermost dispatch finishes (for example to
        deliver user state listeners without holding the driver lock).
        """
        is_outermost = False
        try:
            with self._dispatch_lock:
                if self._processing_events:
                    self._event_queue.append(event)
                    return
                self._processing_events = True
                is_outermost = True

                current_event: ClientEvent | None = event
                try:
                    while current_event is not None:
                        next_state, effects = transition(
                            self.state, current_event
                        )
                        self.state = next_state
                        for effect in effects:
                            self._effect_executor(effect)

                        if self._event_queue:
                            current_event = self._event_queue.popleft()
                        else:
                            current_event = None
                finally:
                    if current_event is not None:
                        self._event_queue.clear()
                    self._processing_events = False
        finally:
            if is_outermost and self._post_dispatch is not None:
                self._post_dispatch()
