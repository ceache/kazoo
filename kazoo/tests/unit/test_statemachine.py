from __future__ import annotations

import logging
import socket
import threading
import types
from dataclasses import FrozenInstanceError
from typing import Any, get_args
from unittest.mock import MagicMock

import pytest

from kazoo.client import KazooClient
from kazoo.exceptions import (
    AuthFailedError,
    ConfigurationError,
    ConnectionClosedError,
    ConnectionDropped,
    InvalidStateTransitionError,
    SASLException,
    SessionExpiredError,
)
from kazoo.handlers.threading import SequentialThreadingHandler
from kazoo.loggingsupport import BLATHER
from kazoo.protocol import sasl as sasl_mod
from kazoo.protocol.framing import FrameDecoder
from kazoo.protocol.sasl import SASLConfig, SASLExchange
from kazoo.protocol.serialization import (
    SASL,
    AddWatch,
    Auth,
    AuthResponse,
    Connect,
    GetChildren,
    GetData,
    PingResponse,
    RemoveWatches,
    ReplyHeader,
    ReservedXID,
    ResponsePacket,
    SASLResponse,
    int_int_long_struct,
    int_struct,
    reply_header_struct,
)
from kazoo.protocol.session import RequestManager, WatcherManager
from kazoo.protocol.statemachine import (
    Authenticating,
    AuthFailed,
    AuthFailedEvent,
    AuthPacketCompleted,
    AuthStage,
    ClientEvent,
    ClientState,
    CloseRequested,
    CloseSocket,
    Closing,
    ConfigureReadOnlyMode,
    ConfigureTimeouts,
    ConnectAttemptStarted,
    Connected,
    Connecting,
    ConnectionLostEvent,
    ConnectResponseReceived,
    EmitKazooStateChange,
    EnqueueCloseRequest,
    ExpiredSession,
    FailPendingRequests,
    Handshaking,
    Inactive,
    InvalidateWatchers,
    LogStateTransition,
    ResetSessionData,
    ResolveConnectResult,
    RWServerFoundEvent,
    SASLChallengeReceived,
    SASLCompleted,
    SendAuthPacket,
    SendConnectPacket,
    SessionClosedEvent,
    SessionEstablished,
    SessionExpiredEvent,
    SideEffect,
    SocketConnected,
    StartRequested,
    StartSASLHandshake,
    StateMachineDriver,
    StepSASLHandshake,
    StopConnectionLoop,
    Suspended,
    UpdateSessionData,
    transition,
)
from kazoo.protocol.states import (
    AddWatchMode,
    KazooState,
    KeeperState,
    WatcherType,
)


class TestDataclassImmutability:
    def test_states_are_frozen(self) -> None:
        states = [
            Inactive(),
            Connecting(host="127.0.0.1", port=2181),
            Handshaking(host="127.0.0.1", port=2181, session_id=123),
            Authenticating(
                stage=AuthStage.SASL,
                host="127.0.0.1",
                port=2181,
                session_id=123,
            ),
            Authenticating(
                stage=AuthStage.INITIAL_AUTH,
                host="127.0.0.1",
                port=2181,
                session_id=123,
            ),
            Connected(host="127.0.0.1", port=2181, session_id=123),
            Connected(
                host="127.0.0.1", port=2181, session_id=123, read_only=True
            ),
            Closing(host="127.0.0.1", port=2181, session_id=123),
            Suspended(host="127.0.0.1", port=2181, session_id=123),
            ExpiredSession(session_id=123),
            AuthFailed(),
        ]
        for state in states:
            assert state.__dataclass_params__.frozen is True  # type: ignore[attr-defined]
            if hasattr(state, "session_id"):
                with pytest.raises(FrozenInstanceError):
                    state.session_id = 999  # type: ignore[misc]
            elif hasattr(state, "host"):
                with pytest.raises(FrozenInstanceError):
                    state.host = "other"  # type: ignore[misc]
            elif hasattr(state, "error"):
                with pytest.raises(FrozenInstanceError):
                    state.error = None  # type: ignore[misc]
        assert Connected(read_only=False).keeper_state == KeeperState.CONNECTED
        assert (
            Connected(read_only=True).keeper_state == KeeperState.CONNECTED_RO
        )
        assert Closing(read_only=False).keeper_state == KeeperState.CONNECTED
        assert Closing(read_only=True).keeper_state == KeeperState.CONNECTED_RO

    def test_events_and_effects_are_frozen(self) -> None:
        ev = ConnectAttemptStarted(host="127.0.0.1", port=2181)
        with pytest.raises(FrozenInstanceError):
            ev.host = "other"  # type: ignore[misc]

        eff = EmitKazooStateChange(KazooState.CONNECTED)
        with pytest.raises(FrozenInstanceError):
            eff.new_state = KazooState.LOST  # type: ignore[misc]


class TestPureTransitionMatrix:
    def test_inactive_ignores_connect_attempt_without_start_requested(
        self,
    ) -> None:
        state = Inactive()
        next_state, effects = transition(
            state, ConnectAttemptStarted(host="127.0.0.1", port=2181)
        )
        assert next_state == Inactive()
        assert effects == ()

    def test_start_requested_then_connect_attempt_started(self) -> None:
        state = Inactive()
        s1, eff1 = transition(state, StartRequested())
        assert s1 == Connecting()
        assert eff1 == ()

        s2, eff2 = transition(
            s1, ConnectAttemptStarted(host="127.0.0.1", port=2181)
        )
        assert s2 == Connecting(host="127.0.0.1", port=2181)
        assert eff2 == ()

    def test_connecting_updates_target_without_effects(self) -> None:
        state = Connecting(host="10.0.0.1", port=2181)
        next_state, effects = transition(
            state, ConnectAttemptStarted(host="10.0.0.2", port=2181)
        )
        assert next_state == Connecting(host="10.0.0.2", port=2181)
        assert effects == ()

    def test_socket_connected_transitions_to_handshaking_and_sends_packet(
        self,
    ) -> None:
        state = Connecting(host="127.0.0.1", port=2181)
        next_state, effects = transition(
            state,
            SocketConnected(
                host="127.0.0.1",
                port=2181,
                num_hosts=2,
                session_id=123,
                session_passwd=b"pass",
                session_timeout=10000,
                last_zxid=50,
                read_only=False,
                has_sasl=False,
                auth_data=(),
            ),
        )
        assert next_state == Handshaking(
            host="127.0.0.1",
            port=2181,
            session_id=123,
            has_sasl=False,
            auth_data=(),
            num_hosts=2,
            kazoo_state=KazooState.LOST,
        )
        expected_connect = Connect(0, 50, 10000, 123, b"pass", False)
        assert effects == (
            SendConnectPacket(connect=expected_connect, timeout=5.0),
        )

    def test_handshaking_connect_response_success_transitions_to_connected(
        self,
    ) -> None:
        state = Handshaking(
            host="127.0.0.1",
            port=2181,
            num_hosts=2,
        )
        connect_res = Connect(
            protocol_version=0,
            last_zxid_seen=0,
            time_out=30000,
            session_id=999,
            passwd=b"newpass",
            read_only=False,
        )
        next_state, effects = transition(
            state, ConnectResponseReceived(connect_result=connect_res)
        )
        assert next_state == Connected(
            host="127.0.0.1",
            port=2181,
            session_id=999,
            session_passwd=b"newpass",
        )
        assert effects == (
            UpdateSessionData(
                session_id=999,
                session_passwd=b"newpass",
            ),
            ConfigureTimeouts(
                read_timeout=20.0,
                connect_timeout=15.0,
            ),
            ConfigureReadOnlyMode(read_only=False),
            LogStateTransition(
                logging.INFO,
                "Zookeeper connection established, state: %s",
                (KeeperState.CONNECTED,),
            ),
            LogStateTransition(
                BLATHER,
                "Session created, session_id: %r\n"
                "    connect timeout: %ss\n"
                "    read timeout: %ss",
                (999, 15.0, 20.0),
            ),
            ResolveConnectResult(success=True),
            EmitKazooStateChange(KazooState.CONNECTED),
            SessionEstablished(),
        )

    def test_handshaking_connect_response_expired(self) -> None:
        state = Handshaking(
            host="127.0.0.1",
            port=2181,
            num_hosts=1,
            kazoo_state=KazooState.SUSPENDED,
        )
        connect_res = Connect(
            protocol_version=0,
            last_zxid_seen=0,
            time_out=0,
            session_id=999,
            passwd=b"",
            read_only=False,
        )
        next_state, effects = transition(
            state, ConnectResponseReceived(connect_result=connect_res)
        )
        assert next_state == ExpiredSession(session_id=999)
        assert effects == (
            LogStateTransition(
                logging.INFO,
                "Zookeeper session closed, state: %s",
                (KeeperState.EXPIRED_SESSION,),
            ),
            EmitKazooStateChange(KazooState.LOST),
            FailPendingRequests(KeeperState.EXPIRED_SESSION),
            CloseSocket(),
            ResetSessionData(KeeperState.EXPIRED_SESSION),
        )

    def test_handshaking_connect_response_expired_initial_connect(
        self,
    ) -> None:
        state = Handshaking(
            host="127.0.0.1",
            port=2181,
            num_hosts=1,
            kazoo_state=KazooState.LOST,
        )
        connect_res = Connect(
            protocol_version=0,
            last_zxid_seen=0,
            time_out=0,
            session_id=999,
            passwd=b"",
            read_only=False,
        )
        next_state, effects = transition(
            state, ConnectResponseReceived(connect_result=connect_res)
        )
        assert next_state == ExpiredSession(session_id=999)
        assert effects == (
            LogStateTransition(
                logging.INFO,
                "Zookeeper session closed, state: %s",
                (KeeperState.EXPIRED_SESSION,),
            ),
            EmitKazooStateChange(KazooState.LOST),
            FailPendingRequests(KeeperState.EXPIRED_SESSION),
            CloseSocket(),
            ResetSessionData(KeeperState.EXPIRED_SESSION),
        )

    def test_handshaking_connect_response_with_sasl(self) -> None:
        state = Handshaking(
            host="127.0.0.1",
            port=2181,
            num_hosts=1,
            has_sasl=True,
            auth_data=(("digest", "u:p"),),
        )
        connect_res = Connect(
            protocol_version=0,
            last_zxid_seen=0,
            time_out=15000,
            session_id=555,
            passwd=b"pwd",
            read_only=False,
        )
        next_state, effects = transition(
            state, ConnectResponseReceived(connect_result=connect_res)
        )
        assert next_state == Authenticating(
            stage=AuthStage.SASL,
            host="127.0.0.1",
            port=2181,
            session_id=555,
            session_passwd=b"pwd",
            read_timeout=10.0,
            connect_timeout=15.0,
            read_only=False,
            pending_auth=(("digest", "u:p"),),
        )
        assert effects == (
            UpdateSessionData(
                session_id=555,
                session_passwd=b"pwd",
            ),
            ConfigureTimeouts(read_timeout=10.0, connect_timeout=15.0),
            ConfigureReadOnlyMode(read_only=False),
            StartSASLHandshake(host="127.0.0.1"),
        )

    def test_handshaking_connect_response_with_auth(self) -> None:
        state = Handshaking(
            host="127.0.0.1",
            port=2181,
            num_hosts=1,
            has_sasl=False,
            auth_data=(("digest", "u1:p1"), ("digest", "u2:p2")),
        )
        connect_res = Connect(
            protocol_version=0,
            last_zxid_seen=0,
            time_out=15000,
            session_id=555,
            passwd=b"pwd",
            read_only=False,
        )
        next_state, effects = transition(
            state, ConnectResponseReceived(connect_result=connect_res)
        )
        assert next_state == Authenticating(
            stage=AuthStage.INITIAL_AUTH,
            host="127.0.0.1",
            port=2181,
            session_id=555,
            session_passwd=b"pwd",
            read_timeout=10.0,
            connect_timeout=15.0,
            read_only=False,
            pending_auth=(("digest", "u2:p2"),),
        )
        assert effects == (
            UpdateSessionData(
                session_id=555,
                session_passwd=b"pwd",
            ),
            ConfigureTimeouts(read_timeout=10.0, connect_timeout=15.0),
            ConfigureReadOnlyMode(read_only=False),
            SendAuthPacket(scheme="digest", credential="u1:p1"),
        )

    def test_handshaking_connection_lost_transitions_to_connecting(
        self,
    ) -> None:
        state = Handshaking(
            host="127.0.0.1",
            port=2181,
            session_id=1,
            kazoo_state=KazooState.LOST,
        )
        next_state, effects = transition(
            state, ConnectionLostEvent(reason="drop")
        )
        assert next_state == Connecting(host="127.0.0.1", port=2181)
        assert effects == (CloseSocket(),)

    def test_authenticating_sasl_and_auth_packets_progression(self) -> None:
        state = Handshaking(
            host="127.0.0.1",
            port=2181,
            num_hosts=1,
            has_sasl=True,
            auth_data=(("digest", "u1:p1"), ("digest", "u2:p2")),
        )
        connect_res = Connect(
            protocol_version=0,
            last_zxid_seen=0,
            time_out=9000,
            session_id=999,
            passwd=b"pwd",
            read_only=False,
        )
        s1, eff1 = transition(
            state, ConnectResponseReceived(connect_result=connect_res)
        )
        assert s1 == Authenticating(
            stage=AuthStage.SASL,
            host="127.0.0.1",
            port=2181,
            session_id=999,
            session_passwd=b"pwd",
            read_timeout=6.0,
            connect_timeout=9.0,
            read_only=False,
            pending_auth=(("digest", "u1:p1"), ("digest", "u2:p2")),
        )
        assert eff1 == (
            UpdateSessionData(
                session_id=999,
                session_passwd=b"pwd",
            ),
            ConfigureTimeouts(read_timeout=6.0, connect_timeout=9.0),
            ConfigureReadOnlyMode(read_only=False),
            StartSASLHandshake(host="127.0.0.1"),
        )

        # Server challenge -> StepSASLHandshake
        s2, eff2 = transition(s1, SASLChallengeReceived(challenge=b"chal1"))
        assert s2 == s1
        assert eff2 == (StepSASLHandshake(challenge=b"chal1"),)

        # SASL completes -> enters INITIAL_AUTH stage and sends first Auth
        s3, eff3 = transition(s2, SASLCompleted())
        assert isinstance(s3, Authenticating)
        assert s3.stage == AuthStage.INITIAL_AUTH
        assert s3.pending_auth == (("digest", "u2:p2"),)
        assert eff3 == (SendAuthPacket(scheme="digest", credential="u1:p1"),)

        # First Auth packet reply arrives -> sends second pending Auth packet
        s4, eff4 = transition(s3, AuthPacketCompleted())
        assert isinstance(s4, Authenticating)
        assert s4.stage == AuthStage.INITIAL_AUTH
        assert s4.pending_auth == ()
        assert eff4 == (SendAuthPacket(scheme="digest", credential="u2:p2"),)

        # Second Auth packet reply arrives -> Connected!
        s5, eff5 = transition(s4, AuthPacketCompleted())
        assert s5 == Connected(
            host="127.0.0.1",
            port=2181,
            session_id=999,
            session_passwd=b"pwd",
        )
        assert eff5 == (
            LogStateTransition(
                logging.INFO,
                "Zookeeper connection established, state: %s",
                (KeeperState.CONNECTED,),
            ),
            LogStateTransition(
                BLATHER,
                "Session created, session_id: %r\n"
                "    connect timeout: %ss\n"
                "    read timeout: %ss",
                (999, 9.0, 6.0),
            ),
            ResolveConnectResult(success=True),
            EmitKazooStateChange(KazooState.CONNECTED),
            SessionEstablished(),
        )

    def test_connected_to_suspended_on_connection_lost(
        self,
    ) -> None:
        state = Connected(host="127.0.0.1", port=2181, session_id=42)
        next_state, effects = transition(
            state, ConnectionLostEvent(reason="socket broken")
        )
        assert next_state == Suspended(
            host="127.0.0.1", port=2181, session_id=42
        )
        assert effects == (
            CloseSocket(),
            LogStateTransition(logging.INFO, "Zookeeper connection lost"),
            FailPendingRequests(KeeperState.CONNECTING),
            EmitKazooStateChange(KazooState.SUSPENDED),
            InvalidateWatchers(),
        )

    def test_connected_ro_to_suspended_on_rw_server_found(self) -> None:
        state = Connected(
            host="127.0.0.1", port=2181, session_id=42, read_only=True
        )
        next_state, effects = transition(
            state, RWServerFoundEvent(server=("127.0.0.2", 2181))
        )
        assert next_state == Suspended(
            host="127.0.0.2", port=2181, session_id=42
        )
        assert effects == (
            CloseSocket(),
            LogStateTransition(logging.INFO, "Zookeeper connection lost"),
            FailPendingRequests(KeeperState.CONNECTING),
            EmitKazooStateChange(KazooState.SUSPENDED),
            InvalidateWatchers(),
        )

    def test_auth_states_connect_attempt_started(self) -> None:
        for stage in (AuthStage.SASL, AuthStage.INITIAL_AUTH):
            # 1. kazoo_state == LOST -> Connecting
            s_lost = Authenticating(
                stage=stage,
                host="127.0.0.1",
                port=2181,
                session_id=1,
                kazoo_state=KazooState.LOST,
            )
            next_s1, eff1 = transition(
                s_lost, ConnectAttemptStarted(host="127.0.0.2", port=2182)
            )
            assert next_s1 == Connecting(host="127.0.0.2", port=2182)
            assert eff1 == (CloseSocket(),)

            # 2. kazoo_state == SUSPENDED -> Suspended
            s_susp = Authenticating(
                stage=stage,
                host="127.0.0.1",
                port=2181,
                session_id=1,
                kazoo_state=KazooState.SUSPENDED,
            )
            next_s2, eff2 = transition(
                s_susp, ConnectAttemptStarted(host="127.0.0.2", port=2182)
            )
            assert next_s2 == Suspended(
                host="127.0.0.2", port=2182, session_id=1
            )
            assert eff2 == (CloseSocket(),)

    def test_auth_sasl_connection_lost_transitions_to_suspended_when_suspended(
        self,
    ) -> None:
        state = Authenticating(
            stage=AuthStage.SASL,
            host="127.0.0.1",
            port=2181,
            session_id=1,
            kazoo_state=KazooState.SUSPENDED,
        )
        next_state, effects = transition(
            state, ConnectionLostEvent(reason="Connection reset by peer")
        )
        assert next_state == Suspended(
            host="127.0.0.1",
            port=2181,
            session_id=1,
        )
        assert effects == (
            CloseSocket(),
            LogStateTransition(
                logging.WARNING,
                "Connection dropped in SASL: %s",
                ("Connection reset by peer",),
            ),
        )

    def test_auth_sasl_connection_lost_transitions_to_connecting_when_lost(
        self,
    ) -> None:
        state = Authenticating(
            stage=AuthStage.SASL,
            host="127.0.0.1",
            port=2181,
            session_id=1,
            kazoo_state=KazooState.LOST,
        )
        next_state, effects = transition(
            state, ConnectionLostEvent(reason="Connection reset by peer")
        )
        assert next_state == Connecting(
            host="127.0.0.1",
            port=2181,
        )
        assert effects == (
            CloseSocket(),
            LogStateTransition(
                logging.WARNING,
                "Connection dropped in SASL: %s",
                ("Connection reset by peer",),
            ),
        )

    def test_auth_initial_connection_lost_transitions_to_connecting(
        self,
    ) -> None:
        state_lost = Authenticating(
            stage=AuthStage.INITIAL_AUTH,
            host="127.0.0.1",
            port=2181,
            session_id=1,
            kazoo_state=KazooState.LOST,
        )
        next_s1, eff1 = transition(
            state_lost, ConnectionLostEvent(reason="network drop")
        )
        assert next_s1 == Connecting(host="127.0.0.1", port=2181)
        assert eff1 == (CloseSocket(),)

        state_susp = Authenticating(
            stage=AuthStage.INITIAL_AUTH,
            host="127.0.0.1",
            port=2181,
            session_id=1,
            kazoo_state=KazooState.SUSPENDED,
        )
        next_s2, eff2 = transition(
            state_susp, ConnectionLostEvent(reason="network drop")
        )
        assert next_s2 == Suspended(host="127.0.0.1", port=2181, session_id=1)
        assert eff2 == (CloseSocket(),)

    def test_terminal_states_ignore_connection_lost(self) -> None:
        for term_state in (
            Inactive(),
            ExpiredSession(session_id=10),
            AuthFailed(error=AuthFailedError()),
        ):
            next_state, effects = transition(
                term_state, ConnectionLostEvent(reason="drop")
            )
            assert next_state == term_state
            assert effects == ()

    def test_suspended_to_expired_session(self) -> None:
        state = Suspended(host="127.0.0.1", port=2181, session_id=42)
        next_state, effects = transition(
            state, SessionExpiredEvent(session_id=42)
        )
        assert next_state == ExpiredSession(session_id=42)
        assert effects == (
            LogStateTransition(
                logging.INFO,
                "Zookeeper session closed, state: %s",
                (KeeperState.EXPIRED_SESSION,),
            ),
            EmitKazooStateChange(KazooState.LOST),
            FailPendingRequests(KeeperState.EXPIRED_SESSION),
            CloseSocket(),
            ResetSessionData(KeeperState.EXPIRED_SESSION),
        )

    def test_connecting_to_auth_failed_preserves_cause(self) -> None:
        cause = RuntimeError("sasl failure")
        state = Connecting(host="127.0.0.1", port=2181)
        next_state, effects = transition(state, AuthFailedEvent(error=cause))
        assert next_state == AuthFailed(error=cause)
        resolve_effects = [
            e for e in effects if isinstance(e, ResolveConnectResult)
        ]
        assert len(resolve_effects) == 1
        assert resolve_effects[0].success is False
        assert isinstance(resolve_effects[0].exception, AuthFailedError)
        assert resolve_effects[0].exception.__cause__ is cause
        assert StopConnectionLoop() in effects

    def test_connected_to_inactive(self) -> None:
        state = Connected(host="127.0.0.1", port=2181, session_id=42)
        next_state, effects = transition(state, SessionClosedEvent())
        assert next_state == Inactive()
        assert effects == (
            CloseSocket(),
            LogStateTransition(
                logging.INFO,
                "Zookeeper session closed, state: %s",
                (KeeperState.CLOSED,),
            ),
            ResolveConnectResult(
                success=False,
                exception=effects[2].exception,  # type: ignore[union-attr]
            ),
            EmitKazooStateChange(KazooState.LOST),
            FailPendingRequests(KeeperState.CLOSED),
            ResetSessionData(KeeperState.CLOSED),
            StopConnectionLoop(),
        )
        assert isinstance(
            effects[2].exception,  # type: ignore[union-attr]
            ConnectionClosedError,
        )

    def test_inactive_session_closed_is_idempotent(self) -> None:
        state = Inactive()
        next_state, effects = transition(state, SessionClosedEvent())
        assert next_state == Inactive()
        assert effects == ()

    def test_close_requested_in_connected_forbids_reconnect_on_drop(
        self,
    ) -> None:
        state = Connected(
            host="127.0.0.1",
            port=2181,
            session_id=42,
        )
        s1, eff1 = transition(state, CloseRequested())
        assert isinstance(s1, Closing)
        assert s1.is_connecting_allowed is False
        assert eff1 == (EnqueueCloseRequest(),)

        # Second CloseRequested while closing must be a no-op
        s1_again, eff_again = transition(s1, CloseRequested())
        assert s1_again == s1
        assert eff_again == ()

        # Drop during graceful close transitions directly to Inactive
        # without emitting spurious SUSPENDED or InvalidateWatchers.
        s2, eff2 = transition(s1, ConnectionLostEvent(reason="dropped"))
        assert isinstance(s2, Inactive)
        assert EmitKazooStateChange(KazooState.LOST) in eff2
        assert EmitKazooStateChange(KazooState.SUSPENDED) not in eff2
        assert InvalidateWatchers() not in eff2

        # RWServerFoundEvent and SessionExpiredEvent while closing
        # transition directly to Inactive without reconnecting.
        closing_ro = Closing(
            host="127.0.0.1",
            port=2181,
            session_id=42,
            read_only=True,
        )
        s_rw, eff_rw = transition(
            closing_ro, RWServerFoundEvent(server=("127.0.0.2", 2181))
        )
        assert isinstance(s_rw, Inactive)
        assert EmitKazooStateChange(KazooState.SUSPENDED) not in eff_rw

        s_exp, eff_exp = transition(
            closing_ro, SessionExpiredEvent(session_id=42)
        )
        assert isinstance(s_exp, Inactive)
        assert FailPendingRequests(KeeperState.EXPIRED_SESSION) in eff_exp
        assert any(
            isinstance(e, ResolveConnectResult)
            and not e.success
            and isinstance(e.exception, SessionExpiredError)
            for e in eff_exp
        )
        assert StopConnectionLoop() in eff_exp

        # Terminal AuthFailed stays AuthFailed on SessionExpiredEvent and
        # ConnectionLostEvent.
        af = AuthFailed(error=AuthFailedError("bad"))
        assert transition(af, SessionExpiredEvent(session_id=42)) == (af, ())
        s_af, eff_af = transition(af, ConnectionLostEvent(reason="late"))
        assert s_af == af
        assert eff_af == ()

    def test_auth_failed_to_inactive(self) -> None:
        state = AuthFailed(error=AuthFailedError("Connection dropped in SASL"))
        next_state, effects = transition(state, SessionClosedEvent())
        assert next_state == Inactive()

    def test_closing_session_expired_emits_lost_once_and_fails_with_expired(
        self,
    ) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        seen: list[KazooState] = []
        client.add_listener(seen.append)

        client._state_machine.state = Handshaking(
            host="127.0.0.1", port=2181, num_hosts=1
        )
        client.send_event(
            ConnectResponseReceived(Connect(0, 0, 10000, 42, b"pwd", False))
        )
        assert seen == [KazooState.CONNECTED]

        pending_ar = client.handler.async_result()
        client._request_manager.enqueue(GetData("/x", None), pending_ar)

        # Graceful stop enters Closing.
        client.send_event(CloseRequested())
        assert isinstance(client.state_machine, Closing)

        # Expiry during Closing fails pending with SessionExpiredError,
        # moves directly to Inactive, and emits LOST once.
        client.send_event(SessionExpiredEvent(session_id=42))
        assert isinstance(client.state_machine, Inactive)
        assert isinstance(pending_ar.exception, SessionExpiredError)

        # Follow-up SessionClosedEvent from zk_loop exit must not re-emit LOST.
        client.send_event(SessionClosedEvent())
        assert isinstance(client.state_machine, Inactive)
        assert seen == [KazooState.CONNECTED, KazooState.LOST]

    def test_connect_timeout_respects_one_second_floor(self) -> None:
        # 20-host ensemble with 10s session timeout -> floored to 1.0s
        hs_state, hs_eff = transition(
            Connecting(host="127.0.0.1", port=2181),
            SocketConnected(
                host="127.0.0.1",
                port=2181,
                num_hosts=20,
                session_timeout=10000,
            ),
        )
        assert isinstance(hs_state, Handshaking)
        send_connect = next(
            e for e in hs_eff if isinstance(e, SendConnectPacket)
        )
        assert send_connect.timeout == pytest.approx(1.0)

        _, conn_eff = transition(
            hs_state,
            ConnectResponseReceived(
                connect_result=Connect(0, 0, 10000, 7, b"pwd", False)
            ),
        )
        cfg = next(e for e in conn_eff if isinstance(e, ConfigureTimeouts))
        assert cfg.connect_timeout == pytest.approx(1.0)

        # Short session timeout (< 1.0s) is not inflated above session_timeout
        short_hs, short_eff = transition(
            Connecting(host="127.0.0.1", port=2181),
            SocketConnected(
                host="127.0.0.1",
                port=2181,
                num_hosts=4,
                session_timeout=500,
            ),
        )
        short_send = next(
            e for e in short_eff if isinstance(e, SendConnectPacket)
        )
        assert short_send.timeout == pytest.approx(0.5)

        _, short_conn_eff = transition(
            short_hs,
            ConnectResponseReceived(
                connect_result=Connect(0, 0, 500, 8, b"pwd", False)
            ),
        )
        short_cfg = next(
            e for e in short_conn_eff if isinstance(e, ConfigureTimeouts)
        )
        assert short_cfg.connect_timeout == pytest.approx(0.5)


class _FakeSASLError(Exception):
    """Stands in for puresasl.SASLError."""


class _FakeSASLProtocolException(Exception):
    """Stands in for puresasl.SASLProtocolException.

    Like the real one, it is a sibling of SASLError, not a subclass.
    """


_FAKE_PURESASL = types.SimpleNamespace(
    SASLError=_FakeSASLError,
    SASLProtocolException=_FakeSASLProtocolException,
)


class _RaisingSASLClient:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    @property
    def complete(self) -> bool:
        return False

    def process(self, challenge: bytes | None = None) -> bytes | None:
        raise self.exc

    def dispose(self) -> None:
        pass


def _failing_sasl_exchange(exc: Exception) -> SASLExchange:
    cfg = SASLConfig(mechanism="PLAIN", username="u", password="p")
    return SASLExchange(
        cfg, "127.0.0.1", client_factory=lambda **kw: _RaisingSASLClient(exc)
    )


class TestSASLConfigAndExchange:
    def test_sasl_config_from_legacy_auth_data(self) -> None:
        auth_data = {("sasl", "alice:secret"), ("digest", "bob:pwd")}
        with pytest.deprecated_call():
            cfg, filtered = SASLConfig.from_client_options(None, auth_data)
        assert cfg == SASLConfig(
            mechanism="DIGEST-MD5",
            username="alice",
            password="secret",
            principal="zk-sasl-md5",
        )
        assert ("sasl", "alice:secret") not in filtered
        assert ("digest", "bob:pwd") in filtered
        assert cfg is not None
        assert cfg.effective_host("zk1.example.com") == "zk-sasl-md5"

    def test_sasl_config_conflict_raises(self) -> None:
        auth_data = {("sasl", "alice:secret")}
        with pytest.raises(ConfigurationError):
            SASLConfig.from_client_options(
                {"mechanism": "GSSAPI"},
                auth_data,
            )

    def test_sasl_exchange_lifecycle(self) -> None:
        class FakeSASLClient:
            def __init__(self, **kwargs: object) -> None:
                self.kwargs = kwargs
                self._complete = False
                self.disposed = False
                self.steps = 0

            @property
            def complete(self) -> bool:
                return self._complete

            def process(self, challenge: bytes | None = None) -> bytes | None:
                self.steps += 1
                if self.steps == 1:
                    return b"initial-token"
                self._complete = True
                return b"final-token"

            def dispose(self) -> None:
                self.disposed = True

        created: list[FakeSASLClient] = []

        def factory(**kwargs: object) -> FakeSASLClient:
            inst = FakeSASLClient(**kwargs)
            created.append(inst)
            return inst

        cfg = SASLConfig(mechanism="DIGEST-MD5", username="u", password="p")
        ex = SASLExchange(cfg, "127.0.0.1", client_factory=factory)
        assert ex.next_token() == b"initial-token"
        assert ex.is_complete is False
        assert ex.next_token(b"server-challenge") == b"final-token"
        assert ex.is_complete is True
        ex.dispose()
        assert created[0].disposed is True
        assert created[0].kwargs["host"] == "zk-sasl-md5"

    def test_sasl_config_gssapi_effective_host(self) -> None:
        cfg = SASLConfig(mechanism="GSSAPI", service="zookeeper")
        assert cfg.effective_host("zk1.example.com") == "zk1.example.com"
        cfg_custom = SASLConfig(
            mechanism="GSSAPI", principal="custom-host", service="zookeeper"
        )
        assert (
            cfg_custom.effective_host("zk1.example.com") == "zk1.example.com"
        )

    def test_sasl_config_from_client_options_validation(self) -> None:
        with pytest.raises(ConfigurationError, match="specify a mechanism"):
            SASLConfig.from_client_options({"mechanism": ""})
        cfg, _ = SASLConfig.from_client_options({"mechanism": "EXTERNAL"})
        assert cfg is not None and cfg.mechanism == "EXTERNAL"
        with pytest.raises(ConfigurationError, match="requires a password"):
            SASLConfig.from_client_options(
                {"mechanism": "DIGEST-MD5", "username": "alice"}
            )
        with pytest.raises(ConfigurationError, match="requires a username"):
            SASLConfig.from_client_options(
                {"mechanism": "PLAIN", "password": "pass"}
            )

    @pytest.mark.parametrize(
        "raised, expected_type, expected_match, wrapped",
        [
            (
                _FakeSASLProtocolException("bad packet"),
                AuthFailedError,
                "protocol error",
                True,
            ),
            (
                _FakeSASLError("internal lib error"),
                SASLException,
                "library error",
                True,
            ),
            (
                RuntimeError("something else"),
                SASLException,
                "SASL step failed",
                True,
            ),
            (
                AuthFailedError("direct auth fail"),
                AuthFailedError,
                "direct auth fail",
                False,
            ),
            (
                SASLException("direct sasl fail"),
                SASLException,
                "direct sasl fail",
                False,
            ),
        ],
    )
    def test_sasl_exchange_error_handling(
        self,
        monkeypatch: pytest.MonkeyPatch,
        raised: Exception,
        expected_type: type[Exception],
        expected_match: str,
        wrapped: bool,
    ) -> None:
        monkeypatch.setattr(sasl_mod, "PURESASL_AVAILABLE", True)
        monkeypatch.setattr(
            sasl_mod, "puresasl", _FAKE_PURESASL, raising=False
        )
        ex = _failing_sasl_exchange(raised)

        with pytest.raises(expected_type, match=expected_match) as exc_info:
            ex.next_token()

        if wrapped:
            assert exc_info.value.__cause__ is raised
        else:
            assert exc_info.value is raised

    def test_sasl_exchange_error_handling_without_puresasl(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # With a custom client_factory and no puresasl installed, the
        # puresasl name does not exist in the module and must not be touched.
        monkeypatch.setattr(sasl_mod, "PURESASL_AVAILABLE", False)
        monkeypatch.delattr(sasl_mod, "puresasl", raising=False)
        raised = RuntimeError("something else")
        ex = _failing_sasl_exchange(raised)

        with pytest.raises(
            SASLException, match="SASL step failed: something else"
        ) as exc_info:
            ex.next_token()

        assert exc_info.value.__cause__ is raised

    def test_sasl_config_direct_validation_and_normalization(self) -> None:
        cfg = SASLConfig(mechanism=" digest-md5 ", username="u", password="p")
        assert cfg.mechanism == "DIGEST-MD5"
        assert cfg.service == "zookeeper"

        # service=None defaults to "zookeeper" in direct and dict paths
        cfg_none_svc = SASLConfig(
            mechanism="gssapi",
            service=None,  # type: ignore[arg-type]
        )
        assert cfg_none_svc.mechanism == "GSSAPI"
        assert cfg_none_svc.service == "zookeeper"
        cfg_dict_svc = SASLConfig.from_dict(
            {"mechanism": "gssapi", "service": None}
        )
        assert cfg_dict_svc.service == "zookeeper"

        # mechanism=None or non-string rejected
        for bad_mech in (None, 123, "", "   "):
            with pytest.raises(
                ConfigurationError, match="specify a mechanism"
            ):
                SASLConfig(mechanism=bad_mech)  # type: ignore[arg-type]
            with pytest.raises(
                ConfigurationError, match="specify a mechanism"
            ):
                SASLConfig.from_dict({"mechanism": bad_mech})

        # non-string service rejected
        with pytest.raises(
            ConfigurationError, match="service must be a string"
        ):
            SASLConfig(
                mechanism="GSSAPI",
                service=123,  # type: ignore[arg-type]
            )

        # Direct DIGEST-MD5/PLAIN validation
        with pytest.raises(ConfigurationError, match="requires a username"):
            SASLConfig(mechanism="DIGEST-MD5", password="p")
        with pytest.raises(ConfigurationError, match="requires a password"):
            SASLConfig(mechanism="PLAIN", username="u")

        # Callback in extra_options satisfies DIGEST-MD5/PLAIN requirement
        cb_cfg = SASLConfig(
            mechanism="DIGEST-MD5", extra_options=(("callback", lambda: None),)
        )
        assert cb_cfg.mechanism == "DIGEST-MD5"

        # Legacy auth_data with empty username is rejected by __post_init__
        with (
            pytest.deprecated_call(),
            pytest.raises(ConfigurationError, match="requires a username"),
        ):
            SASLConfig.from_client_options(None, {("sasl", ":secret")})

    def test_sasl_error_detail_and_non_bytes_response_wrapping(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sasl_mod, "PURESASL_AVAILABLE", True)
        monkeypatch.setattr(
            sasl_mod, "puresasl", _FAKE_PURESASL, raising=False
        )

        # Detail preserved alongside prefix
        with pytest.raises(AuthFailedError, match="^protocol error: bad pkt$"):
            _failing_sasl_exchange(
                _FakeSASLProtocolException("bad pkt")
            ).next_token()
        with pytest.raises(
            SASLException, match="^library error: kerberos err$"
        ):
            _failing_sasl_exchange(_FakeSASLError("kerberos err")).next_token()
        with pytest.raises(SASLException, match="^library error$"):
            _failing_sasl_exchange(_FakeSASLError("")).next_token()

        # Non-bytes response from process() is normalized into SASLException
        class _BadResponseClient:
            complete = False

            def process(self, challenge: bytes | None = None) -> Any:
                return "not-bytes"

            def dispose(self) -> None:
                pass

        ex = SASLExchange(
            SASLConfig(mechanism="GSSAPI"),
            "127.0.0.1",
            client_factory=lambda **_kw: _BadResponseClient(),
        )
        with pytest.raises(SASLException, match="SASL step failed:") as info:
            ex.next_token()
        assert isinstance(info.value.__cause__, TypeError)

    def test_sasl_exchange_edge_cases(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Missing puresasl without client_factory raises SASLException
        monkeypatch.setattr(sasl_mod, "PURESASL_AVAILABLE", False)
        with pytest.raises(SASLException, match="Missing SASL support"):
            SASLExchange(
                SASLConfig(mechanism="GSSAPI"),
                "127.0.0.1",
                client_factory=None,
            )

        # 2. Dict config is normalized via SASLConfig.from_dict()
        captured_kwargs: dict[str, Any] = {}

        class _EdgeClient:
            def __init__(self, **kw: Any) -> None:
                captured_kwargs.update(kw)
                self._complete = False
                self.process_calls = 0
                self.next_return: Any = None

            @property
            def complete(self) -> bool:
                return self._complete

            def process(self, challenge: bytes | None = None) -> Any:
                self.process_calls += 1
                return self.next_return

            def dispose(self) -> None:
                raise RuntimeError("dispose failure must be swallowed")

        client_box: list[_EdgeClient] = []

        def factory(**kw: Any) -> _EdgeClient:
            inst = _EdgeClient(**kw)
            client_box.append(inst)
            return inst

        ex = SASLExchange(
            {
                "mechanism": "digest-md5",
                "username": "alice",
                "password": "secret",
                "principal": "p",
                "qop": "auth",
            },
            "zk.example.com",
            client_factory=factory,
        )
        assert ex.config.mechanism == "DIGEST-MD5"
        assert captured_kwargs["host"] == "zk-sasl-md5"
        assert captured_kwargs["qop"] == "auth"
        assert captured_kwargs["principal"] == "p"

        # 3. process() returning None while incomplete -> b""
        client_box[0].next_return = None
        assert ex.next_token() == b""

        # 4. process() returning bytearray -> bytes
        client_box[0].next_return = bytearray(b"step-bytes")
        assert ex.next_token(b"chal") == b"step-bytes"

        # 5. process() returning None when complete -> None
        def complete_none(challenge: bytes | None = None) -> None:
            client_box[0].process_calls += 1
            client_box[0]._complete = True
            return None

        client_box[0].process = complete_none  # type: ignore[method-assign]
        assert ex.next_token(b"final") is None

        # 6. Post-complete next_token() skips calling process()
        calls_before = client_box[0].process_calls
        assert calls_before == 3
        assert ex.next_token(b"extra") is None
        assert client_box[0].process_calls == calls_before

        # 7. dispose() swallows exceptions from underlying client
        ex.dispose()

        # 8. AuthFailedError / SASLException from client_factory pass through
        direct_auth = AuthFailedError("direct init auth fail")
        with pytest.raises(AuthFailedError) as auth_info:
            SASLExchange(
                SASLConfig(mechanism="GSSAPI"),
                "127.0.0.1",
                client_factory=lambda **_kw: (_ for _ in ()).throw(
                    direct_auth
                ),
            )
        assert auth_info.value is direct_auth

        direct_sasl = SASLException("direct init sasl fail")
        with pytest.raises(SASLException) as sasl_info:
            SASLExchange(
                SASLConfig(mechanism="GSSAPI"),
                "127.0.0.1",
                client_factory=lambda **_kw: (_ for _ in ()).throw(
                    direct_sasl
                ),
            )
        assert sasl_info.value is direct_sasl


class TestClientStateMachineDriver:
    def test_client_initial_dataclass_state(self) -> None:
        client = KazooClient()
        assert client.state_machine == Inactive()
        assert client.client_state == KeeperState.CLOSED
        assert client.state == KazooState.LOST

    def test_reentrant_send_event_in_listener_does_not_deadlock(self) -> None:
        client = KazooClient()
        observed_states: list[KazooState] = []

        def reentrant_listener(state: KazooState) -> None:
            observed_states.append(state)
            if state == KazooState.CONNECTED:
                # Re-entrantly inject a ConnectionLostEvent inside the listener
                client.send_event(ConnectionLostEvent(reason="simulated drop"))

        client.add_listener(reentrant_listener)
        client._state_machine.state = Handshaking(
            host="127.0.0.1", port=2181, num_hosts=1
        )
        client.send_event(
            ConnectResponseReceived(
                connect_result=Connect(0, 0, 10000, 100, b"pwd", False)
            )
        )

        # Both transitions must have processed sequentially without deadlock
        assert observed_states == [
            KazooState.CONNECTED,
            KazooState.SUSPENDED,
        ]
        assert isinstance(client.state_machine, Suspended)
        assert client.state == KazooState.SUSPENDED
        assert not client.connected

    def test_cross_thread_close_waits_and_survives_effect_exception(
        self,
    ) -> None:
        """Cross-thread CloseRequested waits for effect and is not lost."""
        import threading

        handler = SequentialThreadingHandler()
        entered_effect = threading.Event()
        release_effect = threading.Event()
        events_executed: list[str] = []

        def executor(effect: SideEffect) -> None:
            if isinstance(effect, SendConnectPacket):
                events_executed.append("connect_start")
                entered_effect.set()
                release_effect.wait(timeout=2.0)
                raise ConnectionDropped("connect failed")
            if isinstance(effect, StopConnectionLoop):
                events_executed.append("loop_stopped")

        driver = StateMachineDriver(
            executor,
            lock=handler.rlock_object(),
            initial_state=Connecting(host="127.0.0.1", port=2181),
        )

        connect_exc: list[BaseException] = []

        def run_connect() -> None:
            try:
                driver.send_event(SocketConnected(host="127.0.0.1", port=2181))
            except BaseException as exc:
                connect_exc.append(exc)

        t_connect = threading.Thread(target=run_connect)
        t_connect.start()
        assert entered_effect.wait(timeout=2.0)

        close_done = threading.Event()

        def run_close() -> None:
            driver.send_event(CloseRequested())
            close_done.set()

        t_close = threading.Thread(target=run_close)
        t_close.start()

        # Cross-thread CloseRequested must block until active effect finishes
        assert not close_done.wait(timeout=0.05)

        release_effect.set()
        t_connect.join(timeout=2.0)
        t_close.join(timeout=2.0)

        assert len(connect_exc) == 1
        assert isinstance(connect_exc[0], ConnectionDropped)
        assert close_done.is_set()
        assert events_executed == ["connect_start", "loop_stopped"]
        assert isinstance(driver.state, Inactive)
        assert driver.state.is_connecting_allowed is False

    def test_wakeup_stays_registered_and_drains_during_handshaking(
        self,
    ) -> None:
        client = KazooClient()
        conn = client._connection
        s_zk_a, s_zk_b = socket.socketpair()
        s_wk_a, s_wk_b = socket.socketpair()
        try:
            s_wk_a.setblocking(False)
            conn._transport.selector = client.handler.create_selector()
            conn._transport.socket = s_zk_a
            conn._transport.read_sock = s_wk_a
            conn._transport.write_sock = s_wk_b
            conn._setup_selector()

            client.send_event(StartRequested())
            client.send_event(
                ConnectAttemptStarted(host="127.0.0.1", port=2181)
            )
            s_wk_b.send(b"\0")
            assert conn._select(timeout=0.0) == {"wakeup"}

            # Dispatching wakeup drains the stray byte directly while keeping
            # wakeup registered so client.stop() can always interrupt select().
            conn._dispatch_ready_events({"wakeup"})
            assert conn._wakeup_registered is True
            assert conn._select(timeout=0.0) == set()
        finally:
            conn._close_selector()
            s_zk_a.close()
            s_zk_b.close()
            s_wk_a.close()
            s_wk_b.close()

    def test_select_respects_ssl_pending_bytes(self) -> None:
        client = KazooClient()
        conn = client._connection
        s_zk_a, s_zk_b = socket.socketpair()
        s_wk_a, s_wk_b = socket.socketpair()
        try:

            class FakeSSLSocket:
                def fileno(self) -> int:
                    return s_zk_a.fileno()

                def pending(self) -> int:
                    return 64

            fake_ssl = FakeSSLSocket()
            conn._transport.selector = client.handler.create_selector()
            conn._transport.socket = fake_ssl  # type: ignore[assignment]
            conn._transport.ssl_socket = fake_ssl  # type: ignore[assignment]
            conn._transport.read_sock = s_wk_a
            conn._setup_selector()

            # Even with nothing written to s_zk_b, pending() > 0 makes
            # "zk_socket" ready immediately without waiting for timeout
            ready = conn._select(timeout=5.0)
            assert ready == {"zk_socket"}
        finally:
            conn._close_selector()
            s_zk_a.close()
            s_zk_b.close()
            s_wk_a.close()
            s_wk_b.close()

    def test_read_socket_auth_xid_resolves_pending_add_auth_promise_success(
        self,
    ) -> None:
        from unittest.mock import patch

        from kazoo.protocol.connection import ConnectionHandler

        client = KazooClient()
        client._state_machine.state = Connected(host="127.0.0.1", port=2181)
        conn = client._connection
        async_result = client.handler.async_result()
        client._request_manager.record_pending(
            Auth(0, "digest", "u:p"), async_result, ReservedXID.AUTH
        )

        with patch.object(
            ConnectionHandler,
            "_read_packet",
            return_value=AuthResponse(zxid=10, err=0),
        ):
            conn._read_socket()
        assert len(client._request_manager.auth_pending) == 0
        assert async_result.successful() is True
        assert async_result.get() is True

    def test_read_socket_auth_xid_resolves_pending_add_auth_promise_failure(
        self,
    ) -> None:
        from unittest.mock import patch

        from kazoo.protocol.connection import ConnectionHandler

        client = KazooClient()
        client._state_machine.state = Authenticating(
            stage=AuthStage.INITIAL_AUTH, host="127.0.0.1", port=2181
        )
        conn = client._connection
        async_result = client.handler.async_result()
        client._request_manager.record_pending(
            Auth(0, "digest", "u:p"), async_result, ReservedXID.AUTH
        )

        # err=-115 (AuthFailed)
        with (
            patch.object(
                ConnectionHandler,
                "_read_packet",
                return_value=AuthResponse(zxid=10, err=-115),
            ),
            pytest.raises(AuthFailedError) as exc_info,
        ):
            conn._read_socket()
        assert len(client._request_manager.auth_pending) == 0
        assert async_result.successful() is False
        with pytest.raises(AuthFailedError):
            async_result.get()
        from kazoo.protocol.session import _exception_to_event

        mapped = _exception_to_event(
            exc_info.value, client._session_id, None, conn.logger
        )
        assert mapped is not None
        client.send_event(mapped[0])
        assert isinstance(client.state_machine, AuthFailed)

    def test_sasl_connection_dropped_retries_next_host(
        self,
    ) -> None:
        from unittest.mock import patch

        from kazoo.protocol.connection import ConnectionHandler

        client = KazooClient(
            sasl_options={
                "mechanism": "PLAIN",
                "username": "u",
                "password": "p",
            }
        )
        client._state_machine.state = Handshaking(
            host="127.0.0.1", port=2181, num_hosts=1, has_sasl=True
        )
        with patch.object(ConnectionHandler, "_start_sasl"):
            client.send_event(
                ConnectResponseReceived(
                    connect_result=Connect(0, 0, 10000, 1, b"pwd", False)
                )
            )
            assert isinstance(client.state_machine, Authenticating)
            assert client.state_machine.stage == AuthStage.SASL
            client.send_event(
                ConnectionLostEvent(reason="Connection reset by peer")
            )
        assert isinstance(client.state_machine, Connecting)
        assert client.state_machine.is_connecting_allowed is True
        assert client.state_machine.is_terminal is False

    def test_handshake_timeout_suspended_reconnect_lost_delivery(
        self,
    ) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        mock_sock = MagicMock()
        mock_sock.send.side_effect = lambda v: len(v)
        client._connection._transport.socket = mock_sock
        seen: list[KazooState] = []
        client.add_listener(lambda s: seen.append(s))

        # Establish session
        client._state_machine.state = Handshaking(
            host="127.0.0.1", port=2181, num_hosts=1
        )
        client.send_event(
            ConnectResponseReceived(Connect(0, 0, 10000, 42, b"pwd", False))
        )
        assert client.state == KazooState.CONNECTED
        assert seen == [KazooState.CONNECTED]

        # Drop connection -> transitions to Suspended
        client.send_event(ConnectionLostEvent(reason="network partition"))
        assert client.state == KazooState.SUSPENDED
        assert seen == [KazooState.CONNECTED, KazooState.SUSPENDED]

        # Reconnect attempt starts, socket connects -> Handshaking with
        # kazoo_state=SUSPENDED
        client.send_event(ConnectAttemptStarted(host="127.0.0.1", port=2181))
        client._connection._transport.socket = mock_sock
        client.send_event(
            SocketConnected(host="127.0.0.1", port=2181, session_id=42)
        )
        assert isinstance(client.state_machine, Handshaking)
        assert client.state == KazooState.SUSPENDED

        # Handshake times out: must remain Suspended, not silently drop to LOST
        client.send_event(
            ConnectionLostEvent(reason="socket time-out during handshake")
        )
        assert isinstance(client.state_machine, Suspended)
        assert client.state == KazooState.SUSPENDED
        assert seen == [KazooState.CONNECTED, KazooState.SUSPENDED]

        # Server subsequently reports session expired
        client.send_event(SessionExpiredEvent(session_id=42))
        assert isinstance(client.state_machine, ExpiredSession)
        assert client.state == KazooState.LOST
        # Exactly one LOST notification delivered
        assert seen == [
            KazooState.CONNECTED,
            KazooState.SUSPENDED,
            KazooState.LOST,
        ]

    def test_sasl_timeout_suspended_reconnect_lost_delivery(self) -> None:
        client = KazooClient(hosts="127.0.0.1:2181")
        mock_sock = MagicMock()
        mock_sock.send.side_effect = lambda v: len(v)
        client._connection._transport.socket = mock_sock
        seen: list[KazooState] = []
        client.add_listener(lambda s: seen.append(s))
        client._state_machine.state = Handshaking(
            host="127.0.0.1", port=2181, session_id=42
        )
        client.send_event(
            ConnectResponseReceived(Connect(0, 0, 10000, 42, b"pwd", False))
        )
        assert client.state == KazooState.CONNECTED
        assert seen == [KazooState.CONNECTED]

        # Drop connection -> transitions to Suspended
        client.send_event(ConnectionLostEvent(reason="network partition"))
        assert client.state == KazooState.SUSPENDED
        assert seen == [KazooState.CONNECTED, KazooState.SUSPENDED]

        # Reconnect starts SASL negotiation -> Authenticating(SASL)
        # with kazoo_state=SUSPENDED
        client.send_event(ConnectAttemptStarted(host="127.0.0.1", port=2181))
        client._connection._transport.socket = mock_sock
        client.send_event(
            SocketConnected(host="127.0.0.1", port=2181, session_id=42)
        )
        client._state_machine.state = Authenticating(
            stage=AuthStage.SASL,
            host="127.0.0.1",
            port=2181,
            session_id=42,
            kazoo_state=KazooState.SUSPENDED,
        )
        assert client.state == KazooState.SUSPENDED

        # SASL times out: must remain Suspended, not drop to LOST
        client.send_event(
            ConnectionLostEvent(reason="socket time-out during authentication")
        )
        assert isinstance(client.state_machine, Suspended)
        assert client.state == KazooState.SUSPENDED
        assert seen == [KazooState.CONNECTED, KazooState.SUSPENDED]

        # Server subsequently reports session expired
        client.send_event(SessionExpiredEvent(session_id=42))
        assert isinstance(client.state_machine, ExpiredSession)
        assert client.state == KazooState.LOST
        assert seen == [
            KazooState.CONNECTED,
            KazooState.SUSPENDED,
            KazooState.LOST,
        ]

    def test_driver_discards_queued_events_on_effect_failure(
        self,
    ) -> None:
        class BoomError(Exception):
            pass

        def reentrant_exploding_executor(effect: SideEffect) -> None:
            if isinstance(effect, CloseSocket):
                # Real re-entrant call queues the event because driver is
                # actively processing
                driver.send_event(
                    SASLChallengeReceived(challenge=b"challenge_data")
                )
            elif isinstance(effect, LogStateTransition):
                raise BoomError("Effect failed")

        handler = SequentialThreadingHandler()
        driver = StateMachineDriver(
            reentrant_exploding_executor, lock=handler.rlock_object()
        )
        driver.state = Authenticating(
            stage=AuthStage.SASL, host="127.0.0.1", port=2181
        )

        # When effect raises BoomError, queued events must be discarded
        with pytest.raises(BoomError):
            driver.send_event(ConnectionLostEvent(reason="boom"))

        assert len(driver._event_queue) == 0
        assert driver._processing_events is False

        # Next event succeeds without replaying the discarded event
        driver.send_event(ConnectionLostEvent())
        assert isinstance(driver.state, Connecting)

    def test_driver_without_lock_serializes_reentrant_events(self) -> None:
        """StateMachineDriver works with lock=None (no IHandler dependency)."""
        seen: list[str] = []

        def executor(effect: SideEffect) -> None:
            if isinstance(effect, SendConnectPacket):
                seen.append("connect")
                driver.send_event(ConnectionLostEvent(reason="reentrant"))
            elif isinstance(effect, CloseSocket):
                seen.append("close")

        driver = StateMachineDriver(executor, initial_state=Connecting())
        driver.send_event(SocketConnected(host="127.0.0.1", port=2181))
        assert seen == ["connect", "close"]
        assert isinstance(driver.state, Connecting)

    def test_inactive_absorbs_late_events(self) -> None:
        inactive = Inactive()
        for event in (
            SessionExpiredEvent(session_id=1),
            AuthFailedEvent(),
            SASLChallengeReceived(challenge=b"late"),
            SASLCompleted(),
            AuthPacketCompleted(),
            ConnectionLostEvent(),
        ):
            next_state, effects = transition(inactive, event)
            assert isinstance(next_state, Inactive)
            assert effects == ()

    def test_execute_effect_session_established_resets_retry(
        self,
    ) -> None:
        client = KazooClient()
        conn = client._connection
        mock_retry = MagicMock()
        conn._loop.current_retry = mock_retry
        assert client.state_machine.is_connected is False

        client._state_machine.state = Handshaking(
            host="127.0.0.1", port=2181, num_hosts=1
        )
        client.send_event(
            ConnectResponseReceived(
                connect_result=Connect(0, 0, 10000, 1, b"pwd", False)
            )
        )
        assert client.state_machine.is_connected is True
        mock_retry.reset.assert_called_once()

    def test_execute_effect_stop_connection_loop(self) -> None:
        client = KazooClient()
        conn = client._connection
        client.send_event(StartRequested())
        assert conn._is_terminal is False

        client.send_event(SessionClosedEvent())
        assert conn._is_terminal is True

    def test_execute_effect_update_session_data(self) -> None:
        client = KazooClient()
        client._execute_effect(
            UpdateSessionData(
                session_id=888,
                session_passwd=b"mysecret",
            )
        )
        assert client._session_id == 888
        assert client._session_passwd == b"mysecret"

    def test_execute_effect_configure_timeouts(self) -> None:
        client = KazooClient()
        conn = client._connection
        conn.execute_effect(
            ConfigureTimeouts(read_timeout=8.0, connect_timeout=4.0)
        )
        assert conn._timers.read_timeout == 8.0
        assert conn._timers.connect_timeout == 4.0

    def test_execute_effect_configure_ro_mode(self) -> None:
        client = KazooClient()
        conn = client._connection
        assert bool(conn._loop.ro_mode) is False
        conn.execute_effect(ConfigureReadOnlyMode(read_only=True))
        assert bool(conn._loop.ro_mode) is True
        conn.execute_effect(ConfigureReadOnlyMode(read_only=False))
        assert bool(conn._loop.ro_mode) is False


class TestFrameDecoderAndRequestManager:
    def test_frame_decoder_incremental_and_pipelined_frames(self) -> None:
        from collections import deque

        from kazoo.protocol.serialization import Delete

        pending: deque[tuple[object, object, int]] = deque(
            [
                (Delete("/1", -1), None, 1),
                (Delete("/1b", -1), None, 1),
                (Delete("/2", -1), None, 2),
            ]
        )
        decoder = FrameDecoder(pop_pending=pending.popleft)
        assert decoder.frame_ready is False

        # Build two ReplyHeader frames
        f1 = reply_header_struct.pack(1, 100, 0)
        f2 = reply_header_struct.pack(2, 101, 0)
        wire = int_struct.pack(len(f1)) + f1 + int_struct.pack(len(f2)) + f2

        # Feed 1 byte at a time for the first frame
        first_frame_wire = wire[: 4 + len(f1)]
        for b in first_frame_wire[:-1]:
            decoder._feed(bytes([b]))
            assert decoder.pop_packet() is None
        decoder._feed(first_frame_wire[-1:])
        p1 = decoder.pop_packet()
        assert isinstance(p1, ResponsePacket)
        assert p1.header == ReplyHeader(xid=1, zxid=100, err=0)
        assert decoder.pop_packet() is None

        # Feed both frames concatenated at once
        decoder._feed(wire)
        p_both_1 = decoder.pop_packet()
        p_both_2 = decoder.pop_packet()
        assert isinstance(p_both_1, ResponsePacket)
        assert isinstance(p_both_2, ResponsePacket)
        assert p_both_1.header == ReplyHeader(xid=1, zxid=100, err=0)
        assert p_both_2.header == ReplyHeader(xid=2, zxid=101, err=0)
        assert decoder.pop_packet() is None

    def test_frame_decoder_connect_and_typed_packets(self) -> None:
        from collections import deque

        pending: deque[tuple[object, object, int]] = deque(
            [(SASL(b"tok"), None, 3)]
        )
        decoder = FrameDecoder(pop_pending=pending.popleft)
        body = bytearray()
        body.extend(int_int_long_struct.pack(0, 30000, 12345))
        body.extend(int_struct.pack(16) + b"password12345678")
        body.extend([0])
        wire = int_struct.pack(len(body)) + bytes(body)

        decoder._feed(wire[:3])
        assert decoder.pop_packet() is None
        decoder._feed(wire[3:])
        conn_res = decoder.pop_packet()
        assert isinstance(conn_res, Connect)
        assert conn_res.session_id == 12345

        # Ping (-2), Auth (-4), SASL (xid=3)
        f_ping = reply_header_struct.pack(-2, 200, 0)
        f_auth = reply_header_struct.pack(-4, 201, 0)
        f_sasl = reply_header_struct.pack(3, 202, 0) + int_struct.pack(3)
        f_sasl += b"tok"
        for f in (f_ping, f_auth, f_sasl):
            decoder._feed(int_struct.pack(len(f)) + f)

        assert decoder.pop_packet() == PingResponse(zxid=200, err=0)
        assert decoder.pop_packet() == AuthResponse(zxid=201, err=0)
        assert decoder.pop_packet() == SASLResponse(
            xid=3, zxid=202, err=0, challenge=b"tok"
        )

        decoder.reset()
        decoder._feed(int_struct.pack(-5))
        with pytest.raises(ConnectionDropped, match="Invalid frame length"):
            decoder.pop_packet()

    def test_request_manager_lifecycle(self) -> None:
        mgr = RequestManager(lock=threading.Lock())
        mgr.reset_xid(0)
        assert mgr.peek_next_xid() == 1
        assert mgr.next_xid() == 1
        assert mgr.peek_next_xid() == 2
        assert mgr.next_xid() == 2

        assert mgr.pop_queued() is None

        r1, a1 = MagicMock(), MagicMock()
        mgr.enqueue(r1, a1)
        assert mgr.has_send_capacity(1) is True

        popped = mgr.pop_queued()
        assert popped == (r1, a1)
        mgr.record_pending(r1, a1, xid=10)
        assert mgr.has_send_capacity(1) is False
        assert mgr.pop_pending() == (r1, a1, 10)
        assert mgr.has_send_capacity(1) is True


_MATRIX_STATES: list[tuple[str, ClientState]] = [
    ("Inactive", Inactive()),
    ("Connecting", Connecting()),
    ("Handshaking", Handshaking(host="127.0.0.1", port=2181)),
    (
        "Handshaking[SUSPENDED]",
        Handshaking(
            host="127.0.0.1",
            port=2181,
            session_id=1,
            kazoo_state=KazooState.SUSPENDED,
        ),
    ),
    (
        "Authenticating.SASL",
        Authenticating(stage=AuthStage.SASL, host="127.0.0.1", port=2181),
    ),
    (
        "Authenticating.SASL[SUSPENDED]",
        Authenticating(
            stage=AuthStage.SASL,
            host="127.0.0.1",
            port=2181,
            session_id=1,
            kazoo_state=KazooState.SUSPENDED,
        ),
    ),
    (
        "Authenticating.INITIAL_AUTH",
        Authenticating(
            stage=AuthStage.INITIAL_AUTH, host="127.0.0.1", port=2181
        ),
    ),
    (
        "Authenticating.INITIAL_AUTH[SUSPENDED]",
        Authenticating(
            stage=AuthStage.INITIAL_AUTH,
            host="127.0.0.1",
            port=2181,
            session_id=1,
            kazoo_state=KazooState.SUSPENDED,
        ),
    ),
    (
        "Connected",
        Connected(host="127.0.0.1", port=2181, session_id=1),
    ),
    (
        "Connected[RO]",
        Connected(host="127.0.0.1", port=2181, session_id=1, read_only=True),
    ),
    (
        "Closing",
        Closing(host="127.0.0.1", port=2181, session_id=1),
    ),
    ("Suspended", Suspended(host="127.0.0.1", port=2181, session_id=1)),
    ("ExpiredSession", ExpiredSession(session_id=1)),
    ("AuthFailed", AuthFailed()),
]

_MATRIX_EVENTS: list[tuple[str, ClientEvent]] = [
    ("StartRequested", StartRequested()),
    (
        "ConnectAttemptStarted",
        ConnectAttemptStarted(host="127.0.0.1", port=2181),
    ),
    ("SocketConnected", SocketConnected(host="127.0.0.1", port=2181)),
    (
        "ConnectResponseReceived",
        ConnectResponseReceived(
            connect_result=Connect(0, 0, 10000, 1, b"pwd", False)
        ),
    ),
    ("SASLChallengeReceived", SASLChallengeReceived(challenge=b"token")),
    ("SASLCompleted", SASLCompleted()),
    ("AuthPacketCompleted", AuthPacketCompleted()),
    ("ConnectionLostEvent", ConnectionLostEvent()),
    ("SessionExpiredEvent", SessionExpiredEvent(session_id=1)),
    ("AuthFailedEvent", AuthFailedEvent()),
    ("SessionClosedEvent", SessionClosedEvent()),
    ("CloseRequested", CloseRequested()),
    ("RWServerFoundEvent", RWServerFoundEvent(server=("127.0.0.1", 2182))),
]

_SAME = "_SAME"
_RAISE = "_RAISE"

_EFF_SUSPEND = (
    LogStateTransition,
    FailPendingRequests,
    EmitKazooStateChange,
    InvalidateWatchers,
)
_EFF_CLOSE_SUSPEND = (CloseSocket,) + _EFF_SUSPEND
_EFF_FINALIZE = (
    LogStateTransition,
    LogStateTransition,
    ResolveConnectResult,
    EmitKazooStateChange,
    SessionEstablished,
)
_EFF_CONNECT_OK = (
    UpdateSessionData,
    ConfigureTimeouts,
    ConfigureReadOnlyMode,
) + _EFF_FINALIZE
_EFF_EXPIRED = (
    LogStateTransition,
    EmitKazooStateChange,
    FailPendingRequests,
    CloseSocket,
    ResetSessionData,
)
_EFF_EXPIRED_CLOSING = _EFF_EXPIRED + (
    ResolveConnectResult,
    StopConnectionLoop,
)
_EFF_AUTH_FAILED = (
    LogStateTransition,
    ResolveConnectResult,
    EmitKazooStateChange,
    FailPendingRequests,
    CloseSocket,
    ResetSessionData,
    StopConnectionLoop,
)
_EFF_CLOSED = (
    CloseSocket,
    LogStateTransition,
    ResolveConnectResult,
    EmitKazooStateChange,
    FailPendingRequests,
    ResetSessionData,
    StopConnectionLoop,
)

_EXPECTED_MATRIX: dict[
    str, dict[str, str | tuple[str | type[ClientState], tuple[type[Any], ...]]]
] = {
    "StartRequested": {
        "Inactive": (Connecting, ()),
        "Connecting": (_SAME, ()),
        "Handshaking": (_SAME, ()),
        "Handshaking[SUSPENDED]": (_SAME, ()),
        "Authenticating.SASL": (_SAME, ()),
        "Authenticating.SASL[SUSPENDED]": (_SAME, ()),
        "Authenticating.INITIAL_AUTH": (_SAME, ()),
        "Authenticating.INITIAL_AUTH[SUSPENDED]": (_SAME, ()),
        "Connected": (_SAME, ()),
        "Connected[RO]": (_SAME, ()),
        "Closing": (_SAME, ()),
        "Suspended": (_SAME, ()),
        "ExpiredSession": (Connecting, ()),
        "AuthFailed": (Connecting, ()),
    },
    "ConnectAttemptStarted": {
        "Inactive": (_SAME, ()),
        "Connecting": (Connecting, ()),
        "Handshaking": (Connecting, (CloseSocket,)),
        "Handshaking[SUSPENDED]": (Suspended, (CloseSocket,)),
        "Authenticating.SASL": (Connecting, (CloseSocket,)),
        "Authenticating.SASL[SUSPENDED]": (Suspended, (CloseSocket,)),
        "Authenticating.INITIAL_AUTH": (Connecting, (CloseSocket,)),
        "Authenticating.INITIAL_AUTH[SUSPENDED]": (Suspended, (CloseSocket,)),
        "Connected": (Suspended, _EFF_CLOSE_SUSPEND),
        "Connected[RO]": (Suspended, _EFF_CLOSE_SUSPEND),
        "Closing": (_SAME, ()),
        "Suspended": (Suspended, ()),
        "ExpiredSession": (Connecting, ()),
        "AuthFailed": (_SAME, ()),
    },
    "SocketConnected": {
        "Inactive": (_SAME, ()),
        "Connecting": (Handshaking, (SendConnectPacket,)),
        "Handshaking": (Handshaking, (SendConnectPacket,)),
        "Handshaking[SUSPENDED]": (Handshaking, (SendConnectPacket,)),
        "Authenticating.SASL": _RAISE,
        "Authenticating.SASL[SUSPENDED]": _RAISE,
        "Authenticating.INITIAL_AUTH": _RAISE,
        "Authenticating.INITIAL_AUTH[SUSPENDED]": _RAISE,
        "Connected": _RAISE,
        "Connected[RO]": _RAISE,
        "Closing": (_SAME, ()),
        "Suspended": (Handshaking, (SendConnectPacket,)),
        "ExpiredSession": _RAISE,
        "AuthFailed": (_SAME, ()),
    },
    "ConnectResponseReceived": {
        "Inactive": (_SAME, ()),
        "Connecting": _RAISE,
        "Handshaking": (Connected, _EFF_CONNECT_OK),
        "Handshaking[SUSPENDED]": (Connected, _EFF_CONNECT_OK),
        "Authenticating.SASL": _RAISE,
        "Authenticating.SASL[SUSPENDED]": _RAISE,
        "Authenticating.INITIAL_AUTH": _RAISE,
        "Authenticating.INITIAL_AUTH[SUSPENDED]": _RAISE,
        "Connected": _RAISE,
        "Connected[RO]": _RAISE,
        "Closing": _RAISE,
        "Suspended": _RAISE,
        "ExpiredSession": _RAISE,
        "AuthFailed": (_SAME, ()),
    },
    "SASLChallengeReceived": {
        "Inactive": (_SAME, ()),
        "Connecting": _RAISE,
        "Handshaking": _RAISE,
        "Handshaking[SUSPENDED]": _RAISE,
        "Authenticating.SASL": (_SAME, (StepSASLHandshake,)),
        "Authenticating.SASL[SUSPENDED]": (_SAME, (StepSASLHandshake,)),
        "Authenticating.INITIAL_AUTH": _RAISE,
        "Authenticating.INITIAL_AUTH[SUSPENDED]": _RAISE,
        "Connected": _RAISE,
        "Connected[RO]": _RAISE,
        "Closing": _RAISE,
        "Suspended": _RAISE,
        "ExpiredSession": _RAISE,
        "AuthFailed": _RAISE,
    },
    "SASLCompleted": {
        "Inactive": (_SAME, ()),
        "Connecting": _RAISE,
        "Handshaking": _RAISE,
        "Handshaking[SUSPENDED]": _RAISE,
        "Authenticating.SASL": (Connected, _EFF_FINALIZE),
        "Authenticating.SASL[SUSPENDED]": (Connected, _EFF_FINALIZE),
        "Authenticating.INITIAL_AUTH": _RAISE,
        "Authenticating.INITIAL_AUTH[SUSPENDED]": _RAISE,
        "Connected": _RAISE,
        "Connected[RO]": _RAISE,
        "Closing": _RAISE,
        "Suspended": _RAISE,
        "ExpiredSession": _RAISE,
        "AuthFailed": _RAISE,
    },
    "AuthPacketCompleted": {
        "Inactive": (_SAME, ()),
        "Connecting": _RAISE,
        "Handshaking": _RAISE,
        "Handshaking[SUSPENDED]": _RAISE,
        "Authenticating.SASL": _RAISE,
        "Authenticating.SASL[SUSPENDED]": _RAISE,
        "Authenticating.INITIAL_AUTH": (Connected, _EFF_FINALIZE),
        "Authenticating.INITIAL_AUTH[SUSPENDED]": (Connected, _EFF_FINALIZE),
        "Connected": (_SAME, ()),
        "Connected[RO]": (_SAME, ()),
        "Closing": (_SAME, ()),
        "Suspended": _RAISE,
        "ExpiredSession": _RAISE,
        "AuthFailed": _RAISE,
    },
    "ConnectionLostEvent": {
        "Inactive": (_SAME, ()),
        "Connecting": (_SAME, ()),
        "Handshaking": (Connecting, (CloseSocket,)),
        "Handshaking[SUSPENDED]": (Suspended, (CloseSocket,)),
        "Authenticating.SASL": (
            Connecting,
            (CloseSocket, LogStateTransition),
        ),
        "Authenticating.SASL[SUSPENDED]": (
            Suspended,
            (CloseSocket, LogStateTransition),
        ),
        "Authenticating.INITIAL_AUTH": (Connecting, (CloseSocket,)),
        "Authenticating.INITIAL_AUTH[SUSPENDED]": (Suspended, (CloseSocket,)),
        "Connected": (Suspended, _EFF_CLOSE_SUSPEND),
        "Connected[RO]": (Suspended, _EFF_CLOSE_SUSPEND),
        "Closing": (Inactive, _EFF_CLOSED),
        "Suspended": (_SAME, ()),
        "ExpiredSession": (_SAME, ()),
        "AuthFailed": (_SAME, ()),
    },
    "SessionExpiredEvent": {
        "Inactive": (_SAME, ()),
        "Connecting": (ExpiredSession, _EFF_EXPIRED),
        "Handshaking": (ExpiredSession, _EFF_EXPIRED),
        "Handshaking[SUSPENDED]": (ExpiredSession, _EFF_EXPIRED),
        "Authenticating.SASL": (ExpiredSession, _EFF_EXPIRED),
        "Authenticating.SASL[SUSPENDED]": (ExpiredSession, _EFF_EXPIRED),
        "Authenticating.INITIAL_AUTH": (ExpiredSession, _EFF_EXPIRED),
        "Authenticating.INITIAL_AUTH[SUSPENDED]": (
            ExpiredSession,
            _EFF_EXPIRED,
        ),
        "Connected": (ExpiredSession, _EFF_EXPIRED),
        "Connected[RO]": (ExpiredSession, _EFF_EXPIRED),
        "Closing": (Inactive, _EFF_EXPIRED_CLOSING),
        "Suspended": (ExpiredSession, _EFF_EXPIRED),
        "ExpiredSession": (_SAME, ()),
        "AuthFailed": (_SAME, ()),
    },
    "AuthFailedEvent": {
        "Inactive": (_SAME, ()),
        "Connecting": (AuthFailed, _EFF_AUTH_FAILED),
        "Handshaking": (AuthFailed, _EFF_AUTH_FAILED),
        "Handshaking[SUSPENDED]": (AuthFailed, _EFF_AUTH_FAILED),
        "Authenticating.SASL": (AuthFailed, _EFF_AUTH_FAILED),
        "Authenticating.SASL[SUSPENDED]": (AuthFailed, _EFF_AUTH_FAILED),
        "Authenticating.INITIAL_AUTH": (AuthFailed, _EFF_AUTH_FAILED),
        "Authenticating.INITIAL_AUTH[SUSPENDED]": (
            AuthFailed,
            _EFF_AUTH_FAILED,
        ),
        "Connected": (AuthFailed, _EFF_AUTH_FAILED),
        "Connected[RO]": (AuthFailed, _EFF_AUTH_FAILED),
        "Closing": (AuthFailed, _EFF_AUTH_FAILED),
        "Suspended": (AuthFailed, _EFF_AUTH_FAILED),
        "ExpiredSession": (AuthFailed, _EFF_AUTH_FAILED),
        "AuthFailed": (_SAME, ()),
    },
    "SessionClosedEvent": {
        "Inactive": (_SAME, ()),
        "Connecting": (Inactive, _EFF_CLOSED),
        "Handshaking": (Inactive, _EFF_CLOSED),
        "Handshaking[SUSPENDED]": (Inactive, _EFF_CLOSED),
        "Authenticating.SASL": (Inactive, _EFF_CLOSED),
        "Authenticating.SASL[SUSPENDED]": (Inactive, _EFF_CLOSED),
        "Authenticating.INITIAL_AUTH": (Inactive, _EFF_CLOSED),
        "Authenticating.INITIAL_AUTH[SUSPENDED]": (Inactive, _EFF_CLOSED),
        "Connected": (Inactive, _EFF_CLOSED),
        "Connected[RO]": (Inactive, _EFF_CLOSED),
        "Closing": (Inactive, _EFF_CLOSED),
        "Suspended": (Inactive, _EFF_CLOSED),
        "ExpiredSession": (Inactive, _EFF_CLOSED),
        "AuthFailed": (Inactive, _EFF_CLOSED),
    },
    "CloseRequested": {
        "Inactive": (_SAME, ()),
        "Connecting": (Inactive, _EFF_CLOSED),
        "Handshaking": (Inactive, _EFF_CLOSED),
        "Handshaking[SUSPENDED]": (Inactive, _EFF_CLOSED),
        "Authenticating.SASL": (Inactive, _EFF_CLOSED),
        "Authenticating.SASL[SUSPENDED]": (Inactive, _EFF_CLOSED),
        "Authenticating.INITIAL_AUTH": (Inactive, _EFF_CLOSED),
        "Authenticating.INITIAL_AUTH[SUSPENDED]": (Inactive, _EFF_CLOSED),
        "Connected": (Closing, (EnqueueCloseRequest,)),
        "Connected[RO]": (Closing, (EnqueueCloseRequest,)),
        "Closing": (_SAME, ()),
        "Suspended": (Inactive, _EFF_CLOSED),
        "ExpiredSession": (Inactive, _EFF_CLOSED),
        "AuthFailed": (Inactive, _EFF_CLOSED),
    },
    "RWServerFoundEvent": {
        "Inactive": (_SAME, ()),
        "Connecting": (_SAME, ()),
        "Handshaking": (_SAME, ()),
        "Handshaking[SUSPENDED]": (_SAME, ()),
        "Authenticating.SASL": (_SAME, ()),
        "Authenticating.SASL[SUSPENDED]": (_SAME, ()),
        "Authenticating.INITIAL_AUTH": (_SAME, ()),
        "Authenticating.INITIAL_AUTH[SUSPENDED]": (_SAME, ()),
        "Connected": (Suspended, _EFF_CLOSE_SUSPEND),
        "Connected[RO]": (Suspended, _EFF_CLOSE_SUSPEND),
        "Closing": (Inactive, _EFF_CLOSED),
        "Suspended": (_SAME, ()),
        "ExpiredSession": (_SAME, ()),
        "AuthFailed": (_SAME, ()),
    },
}


class TestExhaustiveTransitionMatrix:
    def test_matrix_covers_all_states_and_events(self) -> None:
        state_types = {type(s) for _, s in _MATRIX_STATES}
        assert state_types == set(get_args(ClientState))
        assert len(_MATRIX_STATES) == 14

        event_types = {type(e) for _, e in _MATRIX_EVENTS}
        assert event_types == set(get_args(ClientEvent))
        assert len(_MATRIX_EVENTS) == 13

        assert set(_EXPECTED_MATRIX.keys()) == {n for n, _ in _MATRIX_EVENTS}
        state_names = {n for n, _ in _MATRIX_STATES}
        for ev_name, row in _EXPECTED_MATRIX.items():
            assert set(row.keys()) == state_names, ev_name

    @pytest.mark.parametrize(
        "state_name,state",
        _MATRIX_STATES,
        ids=[n for n, _ in _MATRIX_STATES],
    )
    @pytest.mark.parametrize(
        "event_name,event",
        _MATRIX_EVENTS,
        ids=[n for n, _ in _MATRIX_EVENTS],
    )
    def test_transition_matrix_cell(
        self,
        state_name: str,
        state: ClientState,
        event_name: str,
        event: ClientEvent,
    ) -> None:
        expected = _EXPECTED_MATRIX[event_name][state_name]
        if expected == _RAISE:
            with pytest.raises(InvalidStateTransitionError):
                transition(state, event)
            return

        assert isinstance(expected, tuple)
        exp_state, exp_effects = expected
        next_state, effects = transition(state, event)
        assert isinstance(effects, tuple)
        if exp_state == _SAME:
            assert next_state == state
        else:
            assert type(next_state) is exp_state
        assert tuple(type(e) for e in effects) == exp_effects

    def test_secondary_matrix_branches(self) -> None:
        # InvalidStateTransitionError reports both state and event names
        with pytest.raises(InvalidStateTransitionError) as exc_info:
            transition(
                Connected(session_id=1),
                ConnectResponseReceived(
                    connect_result=MagicMock(time_out=4000, session_id=1),
                ),
            )
        assert "ConnectResponseReceived" in str(exc_info.value)
        assert "Connected" in str(exc_info.value)

        # ConnectResponseReceived(time_out <= 0) expires immediately
        s_exp, eff_exp = transition(
            Handshaking(host="127.0.0.1", port=2181),
            ConnectResponseReceived(
                connect_result=Connect(0, 0, 0, 99, b"pwd", False)
            ),
        )
        assert isinstance(s_exp, ExpiredSession)
        assert [type(e) for e in eff_exp] == [
            LogStateTransition,
            EmitKazooStateChange,
            FailPendingRequests,
            CloseSocket,
            ResetSessionData,
        ]

        # CloseRequested while already closing is idempotent
        closing_state = Closing(host="127.0.0.1", port=2181)
        s_idem, eff_idem = transition(closing_state, CloseRequested())
        assert s_idem == closing_state
        assert eff_idem == ()

        # ConnectionLostEvent in Connecting stays Connecting without effects.
        c_state = Connecting(host="127.0.0.1", port=2181)
        c_next, c_eff = transition(
            c_state, ConnectionLostEvent(reason="closed")
        )
        assert c_next == c_state
        assert c_eff == ()

        # ConnectionLostEvent in Suspended stays Suspended without effects.
        susp = Suspended(host="10.0.0.1", port=2181, session_id=77)
        susp_next, susp_eff = transition(
            susp, ConnectionLostEvent(reason="closed")
        )
        assert susp_next == susp
        assert susp_eff == ()

        # ConnectResponseReceived populates Connected.session_passwd
        # atomically so KazooClient.client_id never observes a torn pair.
        s_conn, _ = transition(
            Handshaking(host="127.0.0.1", port=2181),
            ConnectResponseReceived(
                connect_result=Connect(0, 0, 10000, 42, b"secret16bytes!!!", 0)
            ),
        )
        assert isinstance(s_conn, Connected)
        assert s_conn.session_id == 42
        assert s_conn.session_passwd == b"secret16bytes!!!"

    def test_dataclasses_use_slots(self) -> None:
        instances = [
            Inactive(),
            Connecting(),
            Handshaking(host="127.0.0.1", port=2181),
            Authenticating(stage=AuthStage.SASL),
            Connected(),
            Closing(),
            Suspended(),
            ExpiredSession(),
            AuthFailed(),
            EnqueueCloseRequest(),
            CloseSocket(),
            SASLConfig(mechanism="DIGEST-MD5", username="u", password="p"),
        ]
        for obj in instances:
            assert not hasattr(obj, "__dict__")


class TestWatcherManager:
    def test_update_and_collect_watchers(self) -> None:
        mgr = WatcherManager()
        w_data = MagicMock()
        w_child = MagicMock()
        w_pers = MagicMock()
        w_prec = MagicMock()

        mgr.update_for_response(GetData("/a/b", w_data))
        mgr.update_for_response(GetChildren("/a/b", w_child))
        mgr.update_for_response(
            AddWatch("/a/b", w_pers, AddWatchMode.PERSISTENT)
        )
        mgr.update_for_response(
            AddWatch("/a", w_prec, AddWatchMode.PERSISTENT_RECURSIVE)
        )

        # CHANGED (3) pops data watcher, keeps persistent & recursive
        collected = mgr.collect_for_event(3, "/a/b")
        assert collected is not None
        assert set(collected) == {w_data, w_pers, w_prec}
        assert len(mgr.data_watchers["/a/b"]) == 0

        # CHILD (4) pops child watcher, keeps persistent (no recursive)
        collected_child = mgr.collect_for_event(4, "/a/b")
        assert collected_child is not None
        assert set(collected_child) == {w_child, w_pers}
        assert len(mgr.child_watchers["/a/b"]) == 0

        # DELETED (2) collects persistent & recursive
        collected_del = mgr.collect_for_event(2, "/a/b")
        assert collected_del is not None
        assert set(collected_del) == {w_pers, w_prec}

        # Unknown event returns None
        assert mgr.collect_for_event(999, "/a/b") is None

        # RemoveWatches ANY clears all tables for path
        mgr.update_for_response(RemoveWatches("/a/b", WatcherType.ANY))
        assert "/a/b" not in mgr.persistent_watchers

        # Reset returns remaining watchers and clears all tables
        remaining = mgr.reset()
        assert remaining == [w_prec]
        assert len(mgr.persistent_recursive_watchers) == 0


def test_driver_post_dispatch_and_is_stopping_or_stopped() -> None:
    """post_dispatch runs after _dispatch_lock is released."""
    import threading

    from kazoo.protocol.statemachine import is_stopping_or_stopped

    lock = threading.RLock()
    lock_held_in_effect: list[bool] = []
    lock_held_in_post: list[bool] = []

    def check_held_from_other_thread() -> bool:
        acquired: list[bool] = []

        def probe() -> None:
            got = lock.acquire(blocking=False)
            acquired.append(got)
            if got:
                lock.release()

        t = threading.Thread(target=probe)
        t.start()
        t.join()
        return not acquired[0]

    def executor(_effect: SideEffect) -> None:
        lock_held_in_effect.append(check_held_from_other_thread())

    def post_dispatch() -> None:
        lock_held_in_post.append(check_held_from_other_thread())

    driver = StateMachineDriver(
        executor,
        lock=lock,
        initial_state=Connecting(),
        post_dispatch=post_dispatch,
    )
    driver.send_event(CloseRequested())
    assert len(lock_held_in_effect) > 0
    assert all(lock_held_in_effect)
    assert lock_held_in_post == [False]

    assert is_stopping_or_stopped(Inactive()) is True
    assert is_stopping_or_stopped(AuthFailed()) is True
    assert is_stopping_or_stopped(Closing()) is True
    assert is_stopping_or_stopped(Connected()) is False
    assert is_stopping_or_stopped(Connecting()) is False


def test_statemachine_credential_fields_omitted_from_repr() -> None:
    """Session passwords, auth credentials, and SASL challenges stay hidden."""
    secret_str = "top-secret-cred"
    secret_bytes = b"top-secret-passwd"
    auth_tuple = (("digest", f"user:{secret_str}"),)

    objs = (
        Handshaking(host="127.0.0.1", port=2181, auth_data=auth_tuple),
        Authenticating(
            stage=AuthStage.INITIAL_AUTH,
            host="127.0.0.1",
            port=2181,
            session_id=1,
            session_passwd=secret_bytes,
            pending_auth=auth_tuple,
        ),
        Connected(
            host="127.0.0.1",
            port=2181,
            session_id=1,
            session_passwd=secret_bytes,
        ),
        Connected(
            host="127.0.0.1",
            port=2181,
            session_id=1,
            session_passwd=secret_bytes,
            read_only=True,
        ),
        Closing(
            host="127.0.0.1",
            port=2181,
            session_id=1,
            session_passwd=secret_bytes,
        ),
        SocketConnected(
            host="127.0.0.1",
            port=2181,
            session_id=1,
            session_passwd=secret_bytes,
            auth_data=auth_tuple,
        ),
        SASLChallengeReceived(challenge=secret_bytes),
        StepSASLHandshake(challenge=secret_bytes),
        SendAuthPacket(scheme="digest", credential=f"user:{secret_str}"),
        UpdateSessionData(session_id=1, session_passwd=secret_bytes),
    )

    for obj in objs:
        rendered = repr(obj)
        assert secret_str not in rendered
        assert secret_bytes.decode() not in rendered

    # Fields remain part of equality and attribute access.
    assert Connected(session_passwd=secret_bytes) != Connected(
        session_passwd=b"other"
    )
    assert (
        SendAuthPacket(scheme="digest", credential=secret_str).credential
        == secret_str
    )


def test_request_failures_run_off_dispatch_lock_before_lost_listeners() -> (
    None
):
    """FailPendingRequests and on-loop CloseSocket run callbacks off-lock."""
    import threading

    from kazoo.client import KazooClient
    from kazoo.protocol.serialization import GetData

    client = KazooClient(hosts="127.0.0.1:2181")
    client._state_machine.state = Connected(host="127.0.0.1", port=2181)
    client._last_notified_state = KazooState.CONNECTED

    events_order: list[str] = []
    lock_held_in_cb: list[bool] = []

    def check_dispatch_lock_held() -> bool:
        acquired: list[bool] = []

        def probe() -> None:
            got = client._state_machine._dispatch_lock.acquire(blocking=False)  # type: ignore[attr-defined]
            if got:
                client._state_machine._dispatch_lock.release()  # type: ignore[attr-defined]
            acquired.append(got)

        t = threading.Thread(target=probe)
        t.start()
        t.join(timeout=5.0)
        return not acquired[0]

    # Handler is stopped, so rawlink runs inline when set_exception() fires.
    async_obj = client.handler.async_result()
    async_obj.rawlink(
        lambda _r: (
            lock_held_in_cb.append(check_dispatch_lock_held()),
            events_order.append("request_failed"),
        )
    )
    client._request_manager.record_pending(GetData("/x", None), async_obj, 1)

    client.add_listener(
        lambda st: (
            events_order.append(f"listener:{st.value}"),
            None,
        )[1]
    )

    client.send_event(SessionExpiredEvent())

    assert lock_held_in_cb == [False]
    assert events_order == ["request_failed", "listener:LOST"]
