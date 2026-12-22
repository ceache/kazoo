"""Kazoo Zookeeper Client"""

from __future__ import annotations

import inspect
import logging
import math
import re
import ssl
import time
import warnings
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import partial
from posixpath import split
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast, overload

from typing_extensions import ParamSpec, Unpack, deprecated

from kazoo.exceptions import (
    AuthFailedError,
    ConfigurationError,
    ConnectionClosedError,
    ConnectionLoss,
    KazooException,
    NodeExistsError,
    NoNodeError,
    ReplyTooLargeError,
    SessionExpiredError,
    WriterNotClosedException,
)
from kazoo.handlers._base import _SequentialHandlerBase
from kazoo.handlers.threading import SequentialThreadingHandler
from kazoo.handlers.utils import capture_exceptions, wrap
from kazoo.hosts import collect_hosts
from kazoo.interfaces import (
    ListenerFunc as ListenerFunc,
)
from kazoo.interfaces import (
    WatchFunc as WatchFunc,
)
from kazoo.loggingsupport import BLATHER
from kazoo.protocol.connection import ConnectionHandler
from kazoo.protocol.framing import JUTE_MAX_BUFFER
from kazoo.protocol.paths import _prefix_root, normpath
from kazoo.protocol.paths import unchroot as _unchroot
from kazoo.protocol.sasl import SASLConfig
from kazoo.protocol.serialization import (
    AddWatch,
    Auth,
    CheckVersion,
    Create,
    Create2,
    CreateContainer,
    CreateTTL,
    Delete,
    Exists,
    GetACL,
    GetChildren,
    GetChildren2,
    GetData,
    Reconfig,
    RemoveWatches,
    SetACL,
    SetData,
    Sync,
    Transaction,
)
from kazoo.protocol.session import RequestManager, WatcherManager
from kazoo.protocol.statemachine import (
    AuthFailed,
    ClientEvent,
    ClientState,
    CloseRequested,
    CloseSocket,
    Closing,
    Connected,
    EmitKazooStateChange,
    ExpiredSession,
    FailPendingRequests,
    Inactive,
    InvalidateWatchers,
    LogStateTransition,
    ResetSessionData,
    ResolveConnectResult,
    SideEffect,
    StateMachineDriver,
    UpdateSessionData,
)
from kazoo.protocol.states import (
    AddWatchMode,
    Callback,
    EventType,
    KazooState,
    KeeperState,
    WatchedEvent,
    WatcherType,
    ZnodeStat,
)
from kazoo.protocol.tls import SSLContextCache, TLSConfig

# convenience API
from kazoo.recipe.barrier import Barrier, DoubleBarrier
from kazoo.recipe.counter import Counter
from kazoo.recipe.election import Election
from kazoo.recipe.lease import MultiNonBlockingLease, NonBlockingLease
from kazoo.recipe.lock import Lock, ReadLock, Semaphore, WriteLock
from kazoo.recipe.partitioner import SetPartitioner
from kazoo.recipe.party import Party, ShallowParty
from kazoo.recipe.queue import LockingQueue, Queue
from kazoo.recipe.watchers import ChildrenWatch, DataWatch, ExistingDataWatch
from kazoo.retry import KazooRetry
from kazoo.security import ACL, OPEN_ACL_UNSAFE

if TYPE_CHECKING:
    from types import TracebackType
    from typing import Annotated

    from kazoo.interfaces import Event, IAsyncResult, ICompletion, IHandler

    class _Gt:
        def __init__(self, gt: int) -> None:
            self.gt = gt

    PositiveInt = Annotated[int, _Gt(0)]


__all__ = [
    "AddWatchMode",
    "EventType",
    "KazooClient",
    "KazooRetryParams",
    "KazooState",
    "KeeperState",
    "SASLConfig",
    "TransactionRequest",
    "WatchedEvent",
    "WatcherType",
    "ZnodeStat",
]

ENVI_VERSION = re.compile(r"([\d\.]*).*", re.DOTALL)
ENVI_VERSION_KEY = "zookeeper.version"
log = logging.getLogger(__name__)


_RETRY_COMPAT_DEFAULTS = dict(
    max_retries=None,
    retry_delay=0.1,
    retry_backoff=2,
    retry_max_delay=3600,
)

_RETRY_COMPAT_MAPPING = dict(
    max_retries="max_tries",
    retry_delay="delay",
    retry_backoff="backoff",
    retry_max_delay="max_delay",
)


class LegacyRetryParams(TypedDict, total=False):
    max_retries: int | None
    retry_delay: float
    retry_backoff: float
    retry_max_delay: float


GenericArgs = ParamSpec("GenericArgs")


# Kazoo retry parameters
class KazooRetryParams(TypedDict, total=False):
    max_tries: int | None
    delay: float
    backoff: float
    max_jitter: float
    max_delay: float
    ignore_expire: bool
    sleep_func: Callable[[float], None]
    deadline: float | None
    interrupt: Callable[[], bool] | None


class KazooClient:
    """An Apache Zookeeper Python client supporting alternate callback
    handlers and high-level functionality.

    Watch functions registered with this class will not get session
    events, unlike the default Zookeeper watches. They will also be
    called with a single argument, a
    :class:`~kazoo.client.WatchedEvent` instance.

    """

    @overload
    def __init__(
        self,
        hosts: str | list[str] = "127.0.0.1:2181",
        timeout: float = 10.0,
        client_id: tuple[int | None, bytes] | None = None,
        handler: IHandler | None = None,
        default_acl: Sequence[ACL] | None = None,
        auth_data: Iterable[tuple[str, str]] | None = None,
        sasl_options: Mapping[str, Any] | SASLConfig | None = None,
        read_only: bool | None = None,
        randomize_hosts: bool = True,
        connection_retry: KazooRetry | KazooRetryParams | None = None,
        command_retry: KazooRetry | KazooRetryParams | None = None,
        logger: logging.Logger | None = None,
        keyfile: str | None = None,
        keyfile_password: str | None = None,
        certfile: str | None = None,
        ca: str | None = None,
        use_ssl: bool = False,
        verify_certs: bool = True,
        check_hostname: bool = False,
        concurrent_request_limit: PositiveInt | None = None,
        max_buffer: PositiveInt = JUTE_MAX_BUFFER,
    ) -> None: ...

    # FIXME This should be deprecated then killed
    @overload
    @deprecated(
        "Passing retry configuration parameters directly to the client"
        " is deprecated, please pass a configured retry object (using param"
        " connection_retry or command_retry)"
    )
    def __init__(
        self,
        hosts: str | list[str] = "127.0.0.1:2181",
        timeout: float = 10.0,
        client_id: tuple[int | None, bytes] | None = None,
        handler: IHandler | None = None,
        default_acl: Sequence[ACL] | None = None,
        auth_data: Iterable[tuple[str, str]] | None = None,
        sasl_options: Mapping[str, Any] | SASLConfig | None = None,
        read_only: bool | None = None,
        randomize_hosts: bool = True,
        connection_retry: KazooRetry | KazooRetryParams | None = None,
        command_retry: KazooRetry | KazooRetryParams | None = None,
        logger: logging.Logger | None = None,
        keyfile: str | None = None,
        keyfile_password: str | None = None,
        certfile: str | None = None,
        ca: str | None = None,
        use_ssl: bool = False,
        verify_certs: bool = True,
        check_hostname: bool = False,
        concurrent_request_limit: PositiveInt | None = None,
        max_buffer: PositiveInt = JUTE_MAX_BUFFER,
        **kwargs: Unpack[LegacyRetryParams],
    ) -> None: ...

    def __init__(
        self,
        hosts: str | list[str] = "127.0.0.1:2181",
        timeout: float = 10.0,
        client_id: tuple[int | None, bytes] | None = None,
        handler: IHandler | None = None,
        default_acl: Sequence[ACL] | None = None,
        auth_data: Iterable[tuple[str, str]] | None = None,
        sasl_options: Mapping[str, Any] | SASLConfig | None = None,
        read_only: bool | None = None,
        randomize_hosts: bool = True,
        connection_retry: KazooRetry | KazooRetryParams | None = None,
        command_retry: KazooRetry | KazooRetryParams | None = None,
        logger: logging.Logger | None = None,
        keyfile: str | None = None,
        keyfile_password: str | None = None,
        certfile: str | None = None,
        ca: str | None = None,
        use_ssl: bool = False,
        verify_certs: bool = True,
        check_hostname: bool = False,
        concurrent_request_limit: PositiveInt | None = None,
        max_buffer: PositiveInt = JUTE_MAX_BUFFER,
        **kwargs: Unpack[LegacyRetryParams],
    ) -> None:
        """Create a :class:`KazooClient` instance. All time arguments
        are in seconds.

        :param hosts: Comma-separated list of hosts to connect to
                      (e.g. 127.0.0.1:2181,127.0.0.1:2182,[::1]:2183).
        :param timeout: The longest to wait for a Zookeeper connection.
        :param client_id: A Zookeeper client id, used when
                          re-establishing a prior session connection.
        :param handler:
            An instance of one of the bundled handlers:
            :class:`~kazoo.handlers.threading.SequentialThreadingHandler`
            (the default),
            :class:`~kazoo.handlers.gevent.SequentialGeventHandler`, or
            :class:`~kazoo.handlers.eventlet.SequentialEventletHandler`.
        :param default_acl: A default ACL used on node creation.
        :param auth_data:
            A list of authentication credentials to use for the
            connection. Should be a list of (scheme, credential)
            tuples as :meth:`add_auth` takes.
        :param sasl_options:
            SASL options for the connection, if SASL support is to be used.
            May be a :class:`~kazoo.client.SASLConfig` instance or a mapping
            of SASL options passed to the underlying
            `pure-sasl <https://pypi.org/project/pure-sasl>`_ library.

            For example using the DIGEST-MD5 mechanism:

            .. code-block:: python

                sasl_options = {
                    'mechanism': 'DIGEST-MD5',
                    'username': 'myusername',
                    'password': 'mypassword'
                }

            For GSSAPI, using the running process' ticket cache:

            .. code-block:: python

                sasl_options = {
                    'mechanism': 'GSSAPI',
                    'service': 'myzk',                  # optional
                    'principal': 'client@EXAMPLE.COM'   # optional
                }

        :param read_only: Allow connections to read only servers.
        :param randomize_hosts: By default randomize host selection.
        :param connection_retry:
            A :class:`kazoo.retry.KazooRetry` object to use for
            retrying the connection to Zookeeper. Also can be a dict of
            options which will be used for creating one.
        :param command_retry:
            A :class:`kazoo.retry.KazooRetry` object to use for
            the :meth:`KazooClient.retry` method. Also can be a dict of
            options which will be used for creating one.
        :param logger: A custom logger to use instead of the module
            global `log` instance.
        :param keyfile: SSL keyfile to use for authentication
        :param keyfile_password: SSL keyfile password
        :param certfile: SSL certfile to use for authentication
        :param ca: SSL CA file to use for authentication
        :param use_ssl: argument to control whether SSL is used or not
        :param verify_certs: when using SSL, argument to bypass
            certs verification
        :param check_hostname: when using SSL, check the hostname
            against the hostname in the cert
        :param concurrent_request_limit:
            Maximum number of concurrent in-flight requests permitted on the
            connection to the ZooKeeper server. Must be a positive integer,
            or ``None`` (the default) to disable rate limiting.
        :param max_buffer:
            Maximum reply size in bytes accepted from the ZooKeeper server
            (before the 88-byte reply header, length, and stat overhead).
            Defaults to :data:`~kazoo.protocol.framing.JUTE_MAX_BUFFER`
            (``0xFFFFF``) and must match the server's ``jute.maxbuffer`` when
            that is raised.

        Basic Example:

        .. code-block:: python

            zk = KazooClient()
            zk.start()
            children = zk.get_children('/')
            zk.stop()

        As a convenience all recipe classes are available as attributes
        and get automatically bound to the client. For example::

            zk = KazooClient()
            zk.start()
            lock = zk.Lock('/lock_path')

        .. versionadded:: 0.6
            The read_only option. Requires Zookeeper 3.4+

        .. versionadded:: 0.6
            The retry_max_delay option.

        .. versionadded:: 0.6
            The randomize_hosts option.

        .. versionchanged:: 0.8
            Removed the unused watcher argument (was second argument).

        .. versionadded:: 1.2
            The connection_retry, command_retry and logger options.

        .. versionadded:: 2.7
            The sasl_options option.

        """
        extra_kwargs: dict[str, Any] = dict(kwargs)
        unknown_kwargs = extra_kwargs.keys() - _RETRY_COMPAT_DEFAULTS.keys()
        if unknown_kwargs:
            raise TypeError(
                "__init__() got unexpected keyword arguments: %s"
                % (sorted(unknown_kwargs),)
            )

        self.logger = logger or log

        # Record the handler strategy used
        self.handler: IHandler = (
            handler if handler else SequentialThreadingHandler()
        )
        if inspect.isclass(self.handler):
            raise ConfigurationError(
                "Handler must be an instance of a class, "
                "not the class: %s" % self.handler
            )

        self._auth_lock = self.handler.lock_object()
        self.auth_data = set(auth_data if auth_data else [])
        if default_acl is not None:
            _validate_acl_sequence(default_acl, name="default_acl")
        self.default_acl = default_acl
        self.randomize_hosts = randomize_hosts
        self.hosts, self.chroot = self._parse_hosts(hosts)

        self.use_ssl = use_ssl
        self.verify_certs = verify_certs
        self.check_hostname = check_hostname
        self.certfile = certfile
        self.keyfile = keyfile
        self.keyfile_password = keyfile_password
        self.ca = ca
        self._ssl_context_cache = SSLContextCache()
        # Validate TLS configuration eagerly on construction.
        _ = self.tls_config
        if concurrent_request_limit is not None:
            _require_positive_int(
                concurrent_request_limit, "concurrent_request_limit"
            )
        self.concurrent_request_limit = concurrent_request_limit
        if concurrent_request_limit is not None:
            self.logger.debug(
                "Zookeeper client rate-limited to %d concurrent requests",
                concurrent_request_limit,
            )
        _require_positive_int(max_buffer, "max_buffer")
        self.max_buffer = max_buffer

        # Curator like simplified state tracking, and listeners for
        # state transitions
        self._listener_lock = self.handler.lock_object()
        self._pending_state_changes: deque[
            tuple[KazooState, tuple[ListenerFunc, ...]]
        ] = deque()
        self._pending_connect_resolutions: deque[
            tuple[IAsyncResult, bool, Exception | None]
        ] = deque()
        self._pending_request_failures: deque[
            tuple[Exception, list[ICompletion[Any]]]
        ] = deque()
        self._notifying_listeners: bool = False
        self._state_machine = StateMachineDriver(
            self._execute_effect,
            lock=self.handler.rlock_object(),
            post_dispatch=self._drain_state_changes,
        )
        self._request_manager = RequestManager(lock=self.handler.lock_object())
        self._watcher_manager = WatcherManager(lock=self.handler.lock_object())
        self._last_notified_state: KazooState = KazooState.LOST
        self.state_listeners: set[ListenerFunc] = set()
        self.last_zxid = 0
        self.read_only = read_only

        if client_id:
            self._session_id = client_id[0]
            self._session_passwd = client_id[1]
        else:
            self._reset_session()

        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
            or int(timeout * 1000) <= 0
        ):
            raise ConfigurationError(
                "timeout must be a finite positive number of at least 0.001s"
            )
        # ZK uses milliseconds
        self._session_timeout = int(timeout * 1000)

        self._conn_result: IAsyncResult | None = None
        self._start_lock = self.handler.lock_object()
        self._closing_done: Event | None = None
        # Whether this client started the handler and so owns stopping it.
        self._handler_started = False

        self._conn_retry, self._retry = self._build_retry_policies(
            connection_retry, command_retry, extra_kwargs
        )

        # Managing legacy SASL options
        sasl_config, self.auth_data = SASLConfig.from_client_options(
            sasl_options, self.auth_data
        )

        self._connection = ConnectionHandler(
            self,
            self._conn_retry.copy(),
            logger=self.logger,
            sasl_config=sasl_config,
            max_buffer=max_buffer,
        )

        self.Barrier = partial(Barrier, self)
        self.Counter = partial(Counter, self)
        self.DoubleBarrier = partial(DoubleBarrier, self)
        self.ChildrenWatch = partial(ChildrenWatch, self)
        self.DataWatch = partial(DataWatch, self)
        self.ExistingDataWatch = partial(ExistingDataWatch, self)
        self.Election = partial(Election, self)
        self.NonBlockingLease = partial(NonBlockingLease, self)
        self.MultiNonBlockingLease = partial(MultiNonBlockingLease, self)
        self.Lock = partial(Lock, self)
        self.ReadLock = partial(ReadLock, self)
        self.WriteLock = partial(WriteLock, self)
        self.Party = partial(Party, self)
        self.Queue = partial(Queue, self)
        self.LockingQueue = partial(LockingQueue, self)
        self.SetPartitioner = partial(SetPartitioner, self)
        self.Semaphore = partial(Semaphore, self)
        self.ShallowParty = partial(ShallowParty, self)

    def _build_retry_policies(
        self,
        connection_retry: object,
        command_retry: object,
        kwargs: dict[str, Any],
    ) -> tuple[KazooRetry, KazooRetry]:
        def _resolve(
            value: object, param_name: str, mismatch_message: str
        ) -> KazooRetry | None:
            if value is None:
                return None
            if isinstance(value, Mapping):
                retry_kwargs: dict[str, Any] = dict(value)
                retry_kwargs.setdefault("sleep_func", self.handler.sleep_func)
                retry_obj = KazooRetry(**retry_kwargs)
            elif isinstance(value, KazooRetry):
                retry_obj = value
            else:
                raise ConfigurationError(
                    "%s must be a KazooRetry instance, mapping, or None, "
                    "got %s" % (param_name, type(value).__name__)
                )
            if self.handler.sleep_func != retry_obj.sleep_func:
                raise ConfigurationError(mismatch_message)
            return retry_obj

        conn_retry = _resolve(
            connection_retry,
            "connection_retry",
            "Retry handler and event handler must use the same sleep func",
        )
        cmd_retry = _resolve(
            command_retry,
            "command_retry",
            "Command retry handler and event handler "
            "must use the same sleep func",
        )

        legacy_provided = [
            key for key in _RETRY_COMPAT_DEFAULTS if key in kwargs
        ]
        if (
            legacy_provided
            and conn_retry is not None
            and cmd_retry is not None
        ):
            raise ConfigurationError(
                "Cannot specify legacy retry parameters (%s) when both "
                "connection_retry and command_retry are provided"
                % ", ".join(legacy_provided)
            )

        if conn_retry is None or cmd_retry is None:
            old_retry_keys: dict[str, Any] = dict(_RETRY_COMPAT_DEFAULTS)
            for key in old_retry_keys:
                if key in kwargs:
                    old_retry_keys[key] = kwargs.pop(key)
                    warnings.warn(
                        "Passing retry configuration param %s to the "
                        "client directly is deprecated, please pass a "
                        "configured retry object (using param %s)"
                        % (key, _RETRY_COMPAT_MAPPING[key]),
                        DeprecationWarning,
                        stacklevel=3,
                    )

            retry_keys = {
                _RETRY_COMPAT_MAPPING[oldname]: value
                for oldname, value in old_retry_keys.items()
            }

            if conn_retry is None:
                conn_retry = KazooRetry(
                    sleep_func=self.handler.sleep_func,
                    **retry_keys,
                )
            if cmd_retry is None:
                cmd_retry = KazooRetry(
                    sleep_func=self.handler.sleep_func,
                    **retry_keys,
                )

        return conn_retry, cmd_retry

    def retry(
        self,
        func: Callable[GenericArgs, KazooRetry.RETRY_RETURN],
        *args: GenericArgs.args,
        **kwargs: GenericArgs.kwargs,
    ) -> KazooRetry.RETRY_RETURN:
        """Runs the given function with the provided arguments, retrying
        if it fails because the ZooKeeper connection is lost.

        Every retry call uses its own copy of the retry helper to avoid
        shared retry counts.

        :param func: Function to call.
        :param args: Positional arguments to call the function with.
        :param kwargs: Keyword arguments to call the function with.

        """
        return self._retry.copy()(func, *args, **kwargs)

    def _reset(self, keeper_state: KeeperState | None = None) -> None:
        """Resets a variety of client states for a new connection."""
        self._reset_watchers(keeper_state)
        self._reset_session()
        self.last_zxid = 0

    def _reset_watchers(self, keeper_state: KeeperState | None = None) -> None:
        watchers = self._watcher_manager.reset()
        if not watchers:
            return
        state = self.client_state if keeper_state is None else keeper_state
        ev = WatchedEvent(EventType.NONE, state, None)
        for watch in watchers:
            self.handler.dispatch_callback(Callback("watch", watch, (ev,)))

    def _reset_session(self) -> None:
        self._session_id = None
        self._session_passwd = b"\x00" * 16

    @property
    def state_machine(self) -> ClientState:
        """Returns the current immutable dataclass state instance."""
        return self._state_machine.state

    @property
    def state(self) -> KazooState:
        """Returns the current KazooState (LOST, SUSPENDED, or CONNECTED)."""
        return self._state_machine.state.kazoo_state

    @property
    def client_state(self) -> KeeperState:
        """Returns the last Zookeeper client state

        This is the non-simplified state information and is generally
        not as useful as the simplified KazooState information.

        """
        return self._state_machine.state.keeper_state

    @property
    def tls_config(self) -> TLSConfig:
        """Typed TLS configuration derived dynamically from client fields."""
        return TLSConfig(
            use_ssl=self.use_ssl,
            ca=self.ca,
            certfile=self.certfile,
            keyfile=self.keyfile,
            keyfile_password=self.keyfile_password,
            verify_certs=self.verify_certs,
            check_hostname=self.check_hostname,
        )

    def _get_ssl_context(self) -> ssl.SSLContext | None:
        """Return a cached :class:`ssl.SSLContext` for current TLS settings.

        Automatically rebuilds the context if any TLS attribute changes or if
        the ``ca``, ``certfile``, or ``keyfile`` on disk is modified/rotated.
        """
        if not self.use_ssl:
            return None
        return self._ssl_context_cache.get(
            self.tls_config, ssl_context_cls=self.handler.ssl_context_cls
        )

    @property
    def client_id(self) -> tuple[int | None, bytes] | None:
        """Returns the client id for this Zookeeper session if
        connected.

        :returns: client id which consists of the session id and
                  password.
        :rtype: tuple
        """
        state = self._state_machine.state
        if isinstance(state, (Connected, Closing)):
            return (state.session_id, state.session_passwd)
        return None

    @property
    def connected(self) -> bool:
        """Returns whether the Zookeeper connection has been
        established."""
        state = self._state_machine.state
        return state.is_connected and state.is_connecting_allowed

    @property
    def is_stopped(self) -> bool:
        """Returns whether the client is stopped/closed."""
        return (
            isinstance(self._state_machine.state, Inactive)
            and self._connection.connection_stopped.is_set()
        )

    @property
    def is_terminal(self) -> bool:
        """Returns whether the client is in a terminal state."""
        return self._state_machine.state.is_terminal

    @staticmethod
    def _parse_hosts(
        hosts: str | list[str],
    ) -> tuple[list[tuple[str, int]], str]:
        parsed_hosts, chroot = collect_hosts(hosts)
        if chroot:
            normalized_chroot = normpath(chroot)
            if normalized_chroot == "/":
                normalized_chroot = ""
        else:
            normalized_chroot = ""
        return parsed_hosts, normalized_chroot

    def set_hosts(
        self,
        hosts: str | list[str],
        randomize_hosts: bool | None = None,
    ) -> None:
        """sets the list of hosts used by this client.

        This function accepts the same format hosts parameter as the init
        function and sets the client to use the new hosts the next time it
        needs to look up a set of hosts. This function does not affect the
        current connected status.

        It is not currently possible to change the chroot with this function,
        setting a host list with a new chroot will raise a ConfigurationError.

        :param hosts: see description in :meth:`KazooClient.__init__`
        :param randomize_hosts: override client default for host randomization
        :raises:
            :exc:`ConfigurationError` if the hosts argument changes the chroot

        .. versionadded:: 1.4

        .. warning::

            Using this function to point a client to a completely disparate
            zookeeper server cluster has undefined behavior.

        """
        parsed_hosts, new_chroot = self._parse_hosts(hosts)
        if new_chroot != self.chroot:
            raise ConfigurationError(
                "Changing chroot at runtime is not currently supported"
            )

        # Randomizing the list will be done at connect time
        self.hosts = parsed_hosts
        if randomize_hosts is not None:
            self.randomize_hosts = randomize_hosts

    def add_listener(self, listener: ListenerFunc) -> None:
        """Add a function to be called for connection state changes.

        This function will be called with a
        :class:`~kazoo.client.KazooState` instance indicating
        the new connection state on state transitions.

        .. warning::

            This function must not block. If it might need data or a
            value that could block, hand that work to your own thread or
            greenlet so the listener can return immediately.
            Listeners execute synchronously on whichever thread/greenlet
            triggered the state transition (for example the connection
            loop or a thread calling :meth:`stop`), after Kazoo releases
            its internal state-machine dispatch lock.

        """
        if not callable(listener):
            raise ConfigurationError("listener must be callable")
        with self._listener_lock:
            self.state_listeners.add(listener)

    def remove_listener(self, listener: ListenerFunc) -> None:
        """Remove a listener function"""
        with self._listener_lock:
            self.state_listeners.discard(listener)

    def _enqueue_state_change(self, state: KazooState) -> None:
        with self._listener_lock:
            if state == self._last_notified_state:
                return
            self._last_notified_state = state
            self._pending_state_changes.append(
                (state, tuple(self.state_listeners))
            )

    def _enqueue_connect_resolution(
        self, success: bool, exc: Exception | None = None
    ) -> None:
        conn_result = self._conn_result
        if conn_result is None or conn_result.ready():
            return
        if not success and exc is None:
            return
        with self._listener_lock:
            self._pending_connect_resolutions.append(
                (conn_result, success, exc)
            )

    @staticmethod
    def _apply_connect_resolution(
        conn_result: IAsyncResult,
        success: bool,
        exc: Exception | None,
    ) -> None:
        if conn_result.ready():
            return
        if success:
            conn_result.set(True)
        elif exc is not None:
            conn_result.set_exception(exc)

    def _dispatch_state_change(
        self, state: KazooState, listeners: tuple[ListenerFunc, ...]
    ) -> None:
        for listener in listeners:
            with self._listener_lock:
                if listener not in self.state_listeners:
                    continue
            try:
                remove = listener(state)
                if remove is True:
                    self.remove_listener(listener)
            except Exception:
                self.logger.exception("Error in connection state listener")

    def _enqueue_request_failures(
        self, exc: Exception, completions: list[ICompletion[Any]]
    ) -> None:
        if not completions:
            return
        with self._listener_lock:
            self._pending_request_failures.append((exc, completions))

    def _drain_state_changes(self) -> None:
        if (
            not self._pending_request_failures
            and not self._pending_state_changes
            and not self._pending_connect_resolutions
        ):
            return
        with self._listener_lock:
            if self._notifying_listeners:
                return
            self._notifying_listeners = True
        try:
            while True:
                failure_item: (
                    tuple[Exception, list[ICompletion[Any]]] | None
                ) = None
                state_item: (
                    tuple[KazooState, tuple[ListenerFunc, ...]] | None
                ) = None
                conn_item: (
                    tuple[IAsyncResult, bool, Exception | None] | None
                ) = None
                with self._listener_lock:
                    if self._pending_request_failures:
                        failure_item = self._pending_request_failures.popleft()
                    elif self._pending_state_changes:
                        state_item = self._pending_state_changes.popleft()
                    elif self._pending_connect_resolutions:
                        conn_item = self._pending_connect_resolutions.popleft()
                    else:
                        self._notifying_listeners = False
                        return
                if failure_item is not None:
                    exc, completions = failure_item
                    for async_object in completions:
                        async_object.set_exception(exc)
                elif state_item is not None:
                    self._dispatch_state_change(*state_item)
                elif conn_item is not None:
                    self._apply_connect_resolution(*conn_item)
        except BaseException:
            with self._listener_lock:
                self._notifying_listeners = False
            raise

    def send_event(self, event: ClientEvent) -> None:
        """Thread/Greenlet-safe entry point for state machine events."""
        self._state_machine.send_event(event)

    def _execute_effect(self, effect: SideEffect) -> None:
        """Route and execute descriptive side effects."""
        match effect:
            case LogStateTransition(level=level, message=message, args=args):
                self.logger.log(level, message, *args)

            case ResolveConnectResult(success=True):
                self._enqueue_connect_resolution(True)

            case ResolveConnectResult(success=False, exception=exc):
                self._enqueue_connect_resolution(False, exc)

            case EmitKazooStateChange(new_state=new_state):
                self._enqueue_state_change(new_state)

            case FailPendingRequests(keeper_state=keeper_state):
                exc, completions = self._request_manager.drain_all(
                    keeper_state
                )
                self._enqueue_request_failures(exc, completions)

            case CloseSocket():
                completions = self._connection.close_socket_for_effect()
                self._enqueue_request_failures(ConnectionLoss(), completions)

            case InvalidateWatchers():
                self._reset_watchers()

            case ResetSessionData(keeper_state=keeper_state):
                self._reset(keeper_state)
                self._connection.execute_effect(effect)

            case UpdateSessionData(session_id=sid, session_passwd=passwd):
                self._session_id = sid
                self._session_passwd = passwd

            case _:
                self._connection.execute_effect(effect)

    def _needs_close(self) -> bool:
        conn_result = self._conn_result
        return (
            not self.is_stopped
            or self._connection.has_active_routine
            or self._handler_started
            or (conn_result is not None and not conn_result.ready())
        )

    def _safe_close(self) -> None:
        timeout = self._session_timeout // 1000
        if timeout < 10:
            timeout = 10
        stopped = False
        try:
            stopped = self._connection.stop(timeout)
        finally:
            conn_result = self._conn_result
            if conn_result is not None and not conn_result.ready():
                conn_result.set_exception(
                    ConnectionClosedError("Connection closed")
                )
            try:
                if self._handler_started:
                    self.handler.stop()
            finally:
                self._handler_started = False
        if not stopped:
            raise WriterNotClosedException(
                "Writer still open from prior connection "
                "and wouldn't close after %s seconds" % timeout
            )

    def start(self, timeout: float = 15.0) -> None:
        """Initiate connection to ZK.

        :param timeout: Time in seconds to wait for connection to
                        succeed.
        :raises: :exc:`~kazoo.exceptions.KazooTimeoutError`
                 if the connection wasn't established within `timeout`
                 seconds.
        :raises: :exc:`~kazoo.exceptions.AuthFailedError` if authentication
                 failed during connection establishment.

        """
        if self.connected:
            conn_result = self._conn_result
            if conn_result is None or conn_result.ready():
                return

        async_result = self.start_async()
        try:
            async_result.get(timeout=timeout)
        except BaseException:
            self._close_single_flight(
                send_close=not isinstance(
                    self._state_machine.state, AuthFailed
                ),
                close_transport=True,
            )
            raise

        if self.chroot and not self.exists("/"):
            warnings.warn(
                "No chroot path exists, the chroot path "
                "should be created before normal use.",
                stacklevel=2,
            )

    def _reuse_active_conn_result(self) -> IAsyncResult | None:
        """Return a completed or in-flight connect result if already active."""
        state = self._state_machine.state
        if state.is_connected and state.is_connecting_allowed:
            conn_result = self._conn_result
            if conn_result is None or conn_result.ready():
                result = self.handler.async_result()
                result.set(True)
                return result
            return conn_result

        if (
            state.is_connecting_allowed
            and not self._connection.connection_stopped.is_set()
        ):
            conn_result = self._conn_result
            if conn_result is not None and not conn_result.ready():
                return conn_result
            with self._state_machine.locked():
                cur_state = self._state_machine.state
                if cur_state.is_connected and cur_state.is_connecting_allowed:
                    conn_result = self._conn_result
                    if conn_result is None or conn_result.ready():
                        result = self.handler.async_result()
                        result.set(True)
                        return result
                    return conn_result
                if (
                    cur_state.is_connecting_allowed
                    and not self._connection.connection_stopped.is_set()
                ):
                    conn_result = self._conn_result
                    if conn_result is not None and not conn_result.ready():
                        return conn_result
                    conn_result = self.handler.async_result()
                    self._conn_result = conn_result
                    return conn_result
        return None

    def _start_connection_locked(self) -> IAsyncResult:
        """Start handler and connection loop while holding ``_start_lock``."""
        conn_result = self.handler.async_result()
        self._conn_result = conn_result
        handler_started = False
        try:
            self.handler.start()
            handler_started = True
            self._handler_started = True
            self._connection.start()
        except BaseException as exc:
            try:
                if handler_started:
                    try:
                        self.handler.stop()
                    finally:
                        self._handler_started = False
            finally:
                if self._conn_result is conn_result:
                    self._conn_result = None
                if not conn_result.ready():
                    conn_result.set_exception(
                        exc
                        if isinstance(exc, Exception)
                        else ConnectionClosedError("Connection start failed")
                    )
            raise
        return conn_result

    def start_async(self) -> IAsyncResult:
        """Asynchronously initiate connection to ZK.

        :returns: An :class:`~kazoo.interfaces.IAsyncResult` instance that
                  resolves to `True` when connected or fails with an
                  exception on terminal failure.

        """
        existing = self._reuse_active_conn_result()
        if existing is not None:
            return existing

        while True:
            close_event: Event | None = None
            do_close = False
            with self._start_lock:
                if self._closing_done is not None:
                    close_event = self._closing_done
                else:
                    existing = self._reuse_active_conn_result()
                    if existing is not None:
                        return existing

                    if not self._needs_close():
                        return self._start_connection_locked()

                    close_event = self.handler.event_object()
                    self._closing_done = close_event
                    do_close = True

            if not do_close:
                assert close_event is not None
                if self._in_handler_worker():
                    # The closer joins this worker in handler.stop(), so
                    # waiting for it here would deadlock both.
                    raise RuntimeError(
                        "start_async() called from a handler callback while "
                        "the client is closing"
                    )
                close_event.wait()
                continue

            # Clean up any prior session/worker outside _start_lock so
            # _safe_close() (which may join for up to 10s and invoke
            # listeners/callbacks) is never called while holding _start_lock.
            cleared = False
            try:
                if not self.is_stopped:
                    self.send_event(CloseRequested())
                self._safe_close()

                with self._start_lock:
                    existing = self._reuse_active_conn_result()
                    if existing is not None:
                        if self._closing_done is close_event:
                            self._closing_done = None
                            cleared = True
                        return existing
                    if (
                        not self._connection.has_active_routine
                        and not self._handler_started
                    ):
                        if self._closing_done is close_event:
                            self._closing_done = None
                            cleared = True
                        return self._start_connection_locked()
            finally:
                try:
                    if not cleared:
                        with self._start_lock:
                            if self._closing_done is close_event:
                                self._closing_done = None
                finally:
                    assert close_event is not None
                    close_event.set()

    def _close_single_flight(
        self,
        *,
        send_close: bool = True,
        close_transport: bool = False,
    ) -> None:
        """Coordinate stopping the session and handler via ``_closing_done``.

        When *send_close* is ``False``, ``CloseRequested`` is skipped while
        the client is in ``AuthFailed`` so the terminal auth-failed state is
        preserved. When *close_transport* is ``True``, transport resources
        are released under ``_start_lock`` only if the connection remained
        stopped (avoiding clobbering a concurrent restart or masking
        ``WriterNotClosedException``).
        """
        while True:
            with self._start_lock:
                close_event = self._closing_done
                if close_event is None:
                    if not self._needs_close():
                        if (
                            close_transport
                            and self._connection.connection_stopped.is_set()
                        ):
                            self._connection.close()
                        return
                    close_event = self.handler.event_object()
                    self._closing_done = close_event
                    break
            if self._in_handler_worker():
                # A close is already in progress, and its closer joins this
                # worker in handler.stop(): waiting would deadlock both.
                return
            # Wait for the other close, then re-check: a start_async() that
            # owned it may have started a new session to stop.
            close_event.wait()

        try:
            if (
                send_close
                or not isinstance(self._state_machine.state, AuthFailed)
            ) and not self.is_stopped:
                self.send_event(CloseRequested())
            self._safe_close()
        finally:
            try:
                with self._start_lock:
                    try:
                        if (
                            close_transport
                            and self._connection.connection_stopped.is_set()
                        ):
                            self._connection.close()
                    finally:
                        if self._closing_done is close_event:
                            self._closing_done = None
            finally:
                close_event.set()

    def stop(self) -> None:
        """Gracefully stop this Zookeeper session.

        This method can be called while a reconnection attempt is in
        progress, which will then be halted.

        Once the connection is closed, its session becomes invalid. All
        the ephemeral nodes in the ZooKeeper server associated with the
        session will be removed. The watches left on those nodes (and
        on their parents) will be triggered.

        """
        self._close_single_flight(send_close=True, close_transport=False)

    def _in_handler_worker(self) -> bool:
        handler = self.handler
        return (
            isinstance(handler, _SequentialHandlerBase) and handler.in_worker()
        )

    def restart(self) -> None:
        """Stop and restart the Zookeeper session."""
        self.stop()
        self.start()

    def close(self) -> None:
        """Free any transport resources held by the client.

        Releases the wakeup socketpair and selector. This method should
        be called on a stopped client before it is discarded; call stop()
        first. Not doing so may result in filehandles being leaked.

        .. versionadded:: 1.0
        """
        with self._start_lock:
            self._connection.close()

    @staticmethod
    def _terminal_call_exception(state: ClientState) -> Exception:
        """Return the fast-fail exception for a non-accepting state."""
        if isinstance(state, AuthFailed):
            return AuthFailedError()
        if isinstance(state, ExpiredSession):
            return SessionExpiredError()
        return ConnectionClosedError("Connection has been closed")

    def _call(
        self, request: object, async_object: IAsyncResult | None
    ) -> bool | None:
        """Ensure the client is in a valid state and put the request
        in the queue.

        Returns ``False`` when the request was not sent and has been failed
        locally (either fast-failed before enqueue, or removed from the queue
        after a concurrent terminal/close transition or wake failure).

        Returns ``None`` when the request remains queued or was already
        popped/drained by the connection loop (in which case the loop owns
        resolving or failing ``async_object``).
        """
        state = self._state_machine.state
        if not state.accepts_requests:
            if async_object is not None:
                async_object.set_exception(
                    KazooClient._terminal_call_exception(state)
                )
            return False

        self._request_manager.enqueue(request, async_object)

        # Re-check after enqueue so a concurrent stop()/AuthFailed/Expired
        # transition cannot leave the entry orphaned in the queue.
        post_state = self._state_machine.state
        if not post_state.accepts_requests:
            if self._request_manager.remove_queued(request, async_object):
                if async_object is not None:
                    async_object.set_exception(
                        KazooClient._terminal_call_exception(post_state)
                    )
                return False
            return None

        # Wake connection unconditionally on every enqueue to prevent
        # lost-wakeup races. If profiling high-throughput workloads
        # warrants saving send() syscalls, use test-and-set via _wake_lock
        # (producer acquires non-blocking, consumer releases after
        # _drain_wakeup).
        if not self._connection.wake():
            if self._request_manager.remove_queued(request, async_object):
                if async_object is not None:
                    async_object.set_exception(
                        ConnectionClosedError("Connection has been closed")
                    )
                return False
        return None

    def _call_async(self, request: object) -> IAsyncResult:
        """Create an async result, enqueue ``request``, and return it."""
        async_result = self.handler.async_result()
        self._call(request, async_result)
        return async_result

    def _call_async_mapped(
        self, request: object, transform: Callable[[Any], Any]
    ) -> IAsyncResult:
        """Enqueue ``request`` and transform its result on completion."""
        async_result = self.handler.async_result()
        inner_result = self.handler.async_result()

        @wrap(async_result)
        def _on_complete(result: IAsyncResult) -> Any:
            return transform(result.get())

        if self._call(request, inner_result) is False:
            async_result.set_exception(
                cast("Exception", inner_result.exception)
            )
            return async_result
        inner_result.rawlink(_on_complete)
        return async_result

    _MAX_COMMAND_RESPONSE_BYTES = 16 * 1024 * 1024

    def command(self, cmd: bytes | bytearray = b"ruok") -> str:
        """Send a management command to the current ZK server.

        Examples are `ruok`, `envi` or `stat`.

        :returns: An unstructured textual response.
        :rtype: str

        :raises:
            :exc:`TypeError` if `cmd` is not bytes or bytearray,
            :exc:`ConnectionLoss` if there is no connection open, or
            possibly a :exc:`socket.error` if there's a problem with
            the connection used just for this command.

        .. versionadded:: 0.5

        """
        if not isinstance(cmd, (bytes, bytearray)):
            raise TypeError("cmd must be bytes or bytearray")

        state = self._state_machine.state
        if not (state.is_connected and state.is_connecting_allowed):
            raise ConnectionLoss("No connection to server")

        peer = self._connection.peer_address()
        if peer is None:
            raise ConnectionLoss("No connection to server")

        server_hostname = getattr(state, "host", None) or peer[0]
        ssl_context: ssl.SSLContext | None = None
        if self.use_ssl:
            ssl_context = self._get_ssl_context()
            if ssl_context is None:
                raise ConfigurationError(
                    "TLS is enabled but no SSLContext was created"
                )
        timeout = self._session_timeout / 1000.0
        deadline = time.monotonic() + timeout
        sock = self.handler.create_connection(
            peer,
            timeout=timeout,
            ssl_context=ssl_context,
            server_hostname=server_hostname,
        )
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise TimeoutError("command timed out")
            sock.settimeout(remaining)
            sock.sendall(bytes(cmd))
            chunks: list[bytes] = []
            total = 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise TimeoutError("command timed out")
                sock.settimeout(remaining)
                chunk = sock.recv(8192)
                if not chunk:
                    break
                total += len(chunk)
                if total > self._MAX_COMMAND_RESPONSE_BYTES:
                    raise ReplyTooLargeError(
                        "Command response exceeds maximum size "
                        f"({self._MAX_COMMAND_RESPONSE_BYTES} bytes)"
                    )
                chunks.append(chunk)
        finally:
            sock.close()
        return b"".join(chunks).decode("utf-8", "replace")

    def server_version(self, retries: int = 3) -> tuple[int, ...]:
        """Get the version of the currently connected ZK server.

        :returns: The server version, for example (3, 4, 3).
        :rtype: tuple

        .. versionadded:: 0.5

        """

        def _try_fetch() -> tuple[int, ...] | None:
            data = self.command(b"envi")
            data_parsed = {}
            for line in data.splitlines():
                try:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip()
                except ValueError:
                    pass
                else:
                    if k:
                        data_parsed[k] = v
            version = data_parsed.get(ENVI_VERSION_KEY, "")
            match = ENVI_VERSION.match(version)
            if match is None:
                return None
            version_digits = match.group(1)
            try:
                return tuple(int(d) for d in version_digits.split("."))
            except ValueError:
                return None

        # Try 1 + retries times to get a version with at least major.minor.
        attempts = 1 + max(0, retries)
        for _ in range(attempts):
            version = _try_fetch()
            if version is not None and len(version) > 1:
                return version
        raise KazooException(
            "Unable to fetch usable server"
            f" version after trying {attempts} times"
        )

    def add_auth(self, scheme: str, credential: str) -> bool:
        """Send credentials to server.

        :param scheme: authentication scheme (default supported:
                       "digest").
        :param credential: the credential -- value depends on scheme.

        :returns: True if it was successful.
        :rtype: bool

        :raises:
            :exc:`~kazoo.exceptions.AuthFailedError` if it failed though
            the session state will be set to AUTH_FAILED as well.

        """
        return cast("bool", self.add_auth_async(scheme, credential).get())

    def add_auth_async(self, scheme: str, credential: str) -> IAsyncResult:
        """Asynchronously send credentials to server. Takes the same
        arguments as :meth:`add_auth`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        _require_str(scheme, "scheme")
        _require_str(credential, "credential")

        # we need this auth data to re-authenticate on reconnect
        with self._auth_lock:
            self.auth_data.add((scheme, credential))

        return self._call_async(Auth(0, scheme, credential))

    def _snapshot_auth_data(self) -> tuple[tuple[str, str], ...]:
        """Return a consistent snapshot of ``auth_data`` for reconnect."""
        with self._auth_lock:
            while True:
                try:
                    return tuple(self.auth_data)
                except RuntimeError:
                    # External code may mutate client.auth_data directly
                    # without going through add_auth_async().
                    continue

    def unchroot(self, path: str) -> str:
        """Strip the chroot if applicable from the path."""
        return _unchroot(self.chroot, path)

    def sync_async(self, path: str) -> IAsyncResult:
        """Asynchronous sync.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        _require_str(path, "path")

        return self._call_async(Sync(_prefix_root(self.chroot, path)))

    def sync(self, path: str) -> str:
        """Sync, blocks until response is acknowledged.

        Flushes channel between process and leader.

        :param path: path of node.
        :returns: The node path that was synced.
        :raises:
            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code.

        .. versionadded:: 0.5

        """
        return cast("str", self.sync_async(path).get())

    @overload
    def create(
        self,
        path: str,
        value: bytes | None = b"",
        acl: Sequence[ACL] | None = None,
        ephemeral: bool = False,
        sequence: bool = False,
        makepath: bool = False,
        include_data: Literal[False] = False,
        container: bool = False,
        ttl: int = 0,
    ) -> str: ...

    @overload
    def create(
        self,
        path: str,
        value: bytes | None = b"",
        acl: Sequence[ACL] | None = None,
        ephemeral: bool = False,
        sequence: bool = False,
        makepath: bool = False,
        include_data: Literal[True] = True,
        container: bool = False,
        ttl: int = 0,
    ) -> tuple[str, ZnodeStat]: ...

    def create(
        self,
        path: str,
        value: bytes | None = b"",
        acl: Sequence[ACL] | None = None,
        ephemeral: bool = False,
        sequence: bool = False,
        makepath: bool = False,
        include_data: bool = False,
        container: bool = False,
        ttl: int = 0,
    ) -> str | tuple[str, ZnodeStat]:
        """Create a node with the given value as its data. Optionally
        set an ACL on the node.

        The ephemeral and sequence arguments determine the type of the
        node.

        An ephemeral node will be automatically removed by ZooKeeper
        when the session associated with the creation of the node
        expires.

        A sequential node will be given the specified path plus a
        suffix `i` where i is the current sequential number of the
        node. The sequence number is always fixed length of 10 digits,
        0 padded. Once such a node is created, the sequential number
        will be incremented by one.

        If a node with the same actual path already exists in
        ZooKeeper, a NodeExistsError will be raised. Note that since a
        different actual path is used for each invocation of creating
        sequential nodes with the same path argument, the call will
        never raise NodeExistsError.

        If the parent node does not exist in ZooKeeper, a NoNodeError
        will be raised. Setting the optional `makepath` argument to
        `True` will create all missing parent nodes instead.

        An ephemeral node cannot have children. If the parent node of
        the given path is ephemeral, a NoChildrenForEphemeralsError
        will be raised.

        This operation, if successful, will trigger all the watches
        left on the node of the given path by :meth:`exists` and
        :meth:`get` API calls, and the watches left on the parent node
        by :meth:`get_children` API calls.

        The maximum allowable size of the node value is 1 MB. Values
        larger than this will cause a ZookeeperError to be raised.

        :param path: Path of node.
        :param value: Initial bytes value of node.
        :param acl: :class:`~kazoo.security.ACL` list.
        :param ephemeral: Boolean indicating whether node is ephemeral
                          (tied to this session).
        :param sequence: Boolean indicating whether path is suffixed
                         with a unique index.
        :param makepath: Whether the path should be created if it
                         doesn't exist.
        :param include_data:
            Include the :class:`~kazoo.client.ZnodeStat` of
            the node in addition to its real path. This option changes
            the return value to be a tuple of (path, stat).
        :param container:
            Boolean indicating whether to create a container node
            (automatically removed by ZooKeeper once its last child is
            deleted; requires ZooKeeper 3.6+).
        :param ttl:
            Time-to-live in milliseconds for a TTL node (``0`` disables
            TTL; requires ZooKeeper 3.6+ with ``extendedTypesEnabled``).

        :returns: Real path of the new node, or tuple if `include_data`
                  is `True`
        :rtype: str

        :raises:
            :exc:`~kazoo.exceptions.NodeExistsError` if the node
            already exists.

            :exc:`~kazoo.exceptions.NoNodeError` if parent nodes are
            missing.

            :exc:`~kazoo.exceptions.NoChildrenForEphemeralsError` if
            the parent node is an ephemeral node.

            :exc:`~kazoo.exceptions.ZookeeperError` if the provided
            value is too large.

            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code.

        .. versionadded:: 1.1
            The `makepath` option.
        .. versionadded:: 2.7
            The `include_data` option.
        .. versionadded:: 2.9
            The `container` and `ttl` options.

        """
        return cast(
            "str | tuple[str, ZnodeStat]",
            self.create_async(
                path,
                value,
                acl=acl,
                ephemeral=ephemeral,
                sequence=sequence,
                makepath=makepath,
                include_data=include_data,
                container=container,
                ttl=ttl,
            ).get(),
        )

    def create_async(
        self,
        path: str,
        value: bytes | None = b"",
        acl: Sequence[ACL] | None = None,
        ephemeral: bool = False,
        sequence: bool = False,
        makepath: bool = False,
        include_data: bool = False,
        container: bool = False,
        ttl: int = 0,
    ) -> IAsyncResult:
        """Asynchronously create a ZNode. Takes the same arguments as
        :meth:`create`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        .. versionadded:: 1.1
            The makepath option.
        .. versionadded:: 2.7
            The `include_data` option.
        .. versionadded:: 2.9
            The `container` and `ttl` options.
        """
        _require_bool(makepath, "makepath")

        opcode = _create_opcode(
            path,
            value,
            acl,
            self.chroot,
            ephemeral,
            sequence,
            include_data,
            container,
            ttl,
            default_acl=self.default_acl,
        )
        strip_stat = not include_data and opcode.type != Create.type
        if not makepath:
            if not strip_stat:
                return self._call_async(opcode)
            return self._call_async_mapped(opcode, lambda res: res[0])
        resolved_acl = opcode.acl
        async_result = self.handler.async_result()

        @capture_exceptions(async_result)
        def do_create() -> None:
            inner_async_result = self.handler.async_result()

            call_result = self._call(opcode, inner_async_result)
            if call_result is False:
                # We hit a short-circuit exit on the _call. Because we are
                # not using the original async_result here, we bubble the
                # exception upwards to the do_create function in
                # KazooClient.create so that it gets set on the correct
                # async_result object
                raise cast("Exception", inner_async_result.exception)
            inner_async_result.rawlink(create_completion)

        @capture_exceptions(async_result)
        def retry_completion(result: IAsyncResult) -> None:
            result.get()
            do_create()

        @wrap(async_result)
        def create_completion(
            result: IAsyncResult,
        ) -> str | tuple[str, ZnodeStat] | None:
            try:
                value = result.get()
                if strip_stat:
                    new_path, _ = value
                    return cast("str", new_path)
                return cast("str | tuple[str, ZnodeStat]", value)
            except NoNodeError:
                if sequence and path.endswith("/"):
                    parent = path.rstrip("/")
                else:
                    parent, _ = split(path.rstrip("/"))
                self.ensure_path_async(parent, resolved_acl).rawlink(
                    retry_completion
                )
                return None

        do_create()
        return async_result

    def ensure_path(
        self, path: str, acl: Sequence[ACL] | None = None
    ) -> str | Literal[True]:
        """Recursively create a path if it doesn't exist.

        :param path: Path of node.
        :param acl: Permissions for node.
        :returns: The created path as a ``str`` if the node was created, or
                  ``True`` if the node already existed.

        """
        return cast(
            "str | Literal[True]", self.ensure_path_async(path, acl).get()
        )

    def ensure_path_async(
        self, path: str, acl: Sequence[ACL] | None = None
    ) -> IAsyncResult:
        """Recursively create a path asynchronously if it doesn't
        exist. Takes the same arguments as :meth:`ensure_path`.

        The returned :class:`~kazoo.interfaces.IAsyncResult` resolves to the
        created path as a ``str`` if the node was created, or ``True`` if the
        node already existed.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        .. versionadded:: 1.1

        """
        _require_str(path, "path")
        path = normpath(path)
        resolved_acl = _resolve_acl(acl, self.default_acl)
        async_result = self.handler.async_result()

        @wrap(async_result)
        def create_completion(result: IAsyncResult) -> str | Literal[True]:
            try:
                return cast("str", result.get())
            except NodeExistsError:
                return True

        @capture_exceptions(async_result)
        def prepare_completion(result: IAsyncResult) -> None:
            result.get()
            self.create_async(path, acl=resolved_acl).rawlink(
                create_completion
            )

        @wrap(async_result)
        def exists_completion(result: IAsyncResult) -> Literal[True] | None:
            if result.get():
                return True
            parent, node = split(path)
            if node:
                self.ensure_path_async(parent, acl=resolved_acl).rawlink(
                    prepare_completion
                )
            else:
                self.create_async(path, acl=resolved_acl).rawlink(
                    create_completion
                )
            return None

        self.exists_async(path).rawlink(exists_completion)

        return async_result

    def exists(
        self, path: str, watch: WatchFunc | None = None
    ) -> ZnodeStat | None:
        """Check if a node exists.

        If a watch is provided, it will be left on the node with the
        given path. The watch will be triggered by a successful
        operation that creates/deletes the node or sets the data on the
        node.

        :param path: Path of node.
        :param watch: Optional watch callback to set for future changes
                      to this path.
        :returns: ZnodeStat of the node if it exists, else None if the
                  node does not exist.
        :rtype: :class:`~kazoo.client.ZnodeStat` or `None`.

        :raises:
            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code.

        """
        return cast(
            "ZnodeStat | None", self.exists_async(path, watch=watch).get()
        )

    def exists_async(
        self, path: str, watch: WatchFunc | None = None
    ) -> IAsyncResult:
        """Asynchronously check if a node exists. Takes the same
        arguments as :meth:`exists`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        _require_str(path, "path")
        _require_watch(watch)

        return self._call_async(Exists(_prefix_root(self.chroot, path), watch))

    def get(
        self, path: str, watch: WatchFunc | None = None
    ) -> tuple[bytes | None, ZnodeStat]:
        """Get the value of a node.

        If a watch is provided, it will be left on the node with the
        given path. The watch will be triggered by a successful
        operation that sets data on the node, or deletes the node.

        :param path: Path of node.
        :param watch: Optional watch callback to set for future changes
                      to this path.
        :returns:
            Tuple (value, :class:`~kazoo.client.ZnodeStat`) of
            node.
        :rtype: tuple

        :raises:
            :exc:`~kazoo.exceptions.NoNodeError` if the node doesn't
            exist

            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code

        """
        return cast(
            "tuple[bytes | None, ZnodeStat]",
            self.get_async(path, watch=watch).get(),
        )

    def get_async(
        self, path: str, watch: WatchFunc | None = None
    ) -> IAsyncResult:
        """Asynchronously get the value of a node. Takes the same
        arguments as :meth:`get`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        _require_str(path, "path")
        _require_watch(watch)

        return self._call_async(
            GetData(_prefix_root(self.chroot, path), watch)
        )

    @overload
    def get_children(
        self,
        path: str,
        watch: WatchFunc | None = None,
        include_data: Literal[False] = False,
    ) -> list[str]: ...

    @overload
    def get_children(
        self,
        path: str,
        watch: WatchFunc | None = None,
        include_data: Literal[True] = True,
    ) -> tuple[list[str], ZnodeStat]: ...

    def get_children(
        self,
        path: str,
        watch: WatchFunc | None = None,
        include_data: bool = False,
    ) -> list[str] | tuple[list[str], ZnodeStat]:
        """Get a list of child nodes of a path.

        If a watch is provided it will be left on the node with the
        given path. The watch will be triggered by a successful
        operation that deletes the node of the given path or
        creates/deletes a child under the node.

        The list of children returned is not sorted and no guarantee is
        provided as to its natural or lexical order.

        :param path: Path of node to list.
        :param watch: Optional watch callback to set for future changes
                      to this path.
        :param include_data:
            Include the :class:`~kazoo.client.ZnodeStat` of
            the node in addition to the children. This option changes
            the return value to be a tuple of (children, stat).

        :returns: List of child node names, or tuple if `include_data`
                  is `True`.
        :rtype: list

        :raises:
            :exc:`~kazoo.exceptions.NoNodeError` if the node doesn't
            exist.

            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code.

        .. versionadded:: 0.5
            The `include_data` option.

        """
        return cast(
            "list[str] | tuple[list[str], ZnodeStat]",
            self.get_children_async(
                path, watch=watch, include_data=include_data
            ).get(),
        )

    def get_children_async(
        self,
        path: str,
        watch: WatchFunc | None = None,
        include_data: bool = False,
    ) -> IAsyncResult:
        """Asynchronously get a list of child nodes of a path. Takes
        the same arguments as :meth:`get_children`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        _require_str(path, "path")
        _require_watch(watch)
        _require_bool(include_data, "include_data")

        req_cls = GetChildren2 if include_data else GetChildren
        return self._call_async(
            req_cls(_prefix_root(self.chroot, path), watch)
        )

    def get_acls(self, path: str) -> tuple[list[ACL], ZnodeStat]:
        """Return the ACL and stat of the node of the given path.

        :param path: Path of the node.
        :returns: The ACL array of the given node and its
            :class:`~kazoo.client.ZnodeStat`.
        :rtype: tuple of (:class:`~kazoo.security.ACL` list,
                :class:`~kazoo.client.ZnodeStat`)
        :raises:
            :exc:`~kazoo.exceptions.NoNodeError` if the node doesn't
            exist.

            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code

        .. versionadded:: 0.5

        """
        return cast(
            "tuple[list[ACL], ZnodeStat]", self.get_acls_async(path).get()
        )

    def get_acls_async(self, path: str) -> IAsyncResult:
        """Return the ACL and stat of the node of the given path. Takes
        the same arguments as :meth:`get_acls`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        _require_str(path, "path")

        return self._call_async(GetACL(_prefix_root(self.chroot, path)))

    def set_acls(
        self, path: str, acls: Sequence[ACL], version: int = -1
    ) -> ZnodeStat:
        """Set the ACL for the node of the given path.

        Set the ACL for the node of the given path if such a node
        exists and the given version matches the version of the node.

        :param path: Path for the node.
        :param acls: List of :class:`~kazoo.security.ACL` objects to
                     set.
        :param version: The expected node version that must match.
        :returns: The stat of the node.
        :raises:
            :exc:`~kazoo.exceptions.BadVersionError` if version doesn't
            match.

            :exc:`~kazoo.exceptions.NoNodeError` if the node doesn't
            exist.

            :exc:`~kazoo.exceptions.InvalidACLError` if the ACL is
            invalid.

            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code.

        .. versionadded:: 0.5

        """
        return cast(
            "ZnodeStat", self.set_acls_async(path, acls, version).get()
        )

    def set_acls_async(
        self, path: str, acls: Sequence[ACL], version: int = -1
    ) -> IAsyncResult:
        """Set the ACL for the node of the given path. Takes the same
        arguments as :meth:`set_acls`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        _require_str(path, "path")
        _validate_acl_sequence(acls)
        _require_int(version, "version")

        return self._call_async(
            SetACL(_prefix_root(self.chroot, path), acls, version)
        )

    def set(
        self, path: str, value: bytes | None, version: int = -1
    ) -> ZnodeStat:
        """Set the value of a node.

        If the version of the node being updated is newer than the
        supplied version (and the supplied version is not -1), a
        BadVersionError will be raised.

        This operation, if successful, will trigger all the watches on
        the node of the given path left by :meth:`get` API calls.

        The maximum allowable size of the value is 1 MB. Values larger
        than this will cause a ZookeeperError to be raised.

        :param path: Path of node.
        :param value: New data value.
        :param version: Version of node being updated, or -1.
        :returns: Updated :class:`~kazoo.client.ZnodeStat` of
                  the node.

        :raises:
            :exc:`~kazoo.exceptions.BadVersionError` if version doesn't
            match.

            :exc:`~kazoo.exceptions.NoNodeError` if the node doesn't
            exist.

            :exc:`~kazoo.exceptions.ZookeeperError` if the provided
            value is too large.

            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code.

        """
        return cast("ZnodeStat", self.set_async(path, value, version).get())

    def set_async(
        self, path: str, value: bytes | None, version: int = -1
    ) -> IAsyncResult:
        """Set the value of a node. Takes the same arguments as
        :meth:`set`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        _require_str(path, "path")
        _require_bytes_or_none(value, "value")
        _require_int(version, "version")

        return self._call_async(
            SetData(_prefix_root(self.chroot, path), value, version)
        )

    def transaction(self) -> TransactionRequest:
        """Create and return a :class:`TransactionRequest` object

        Creates a :class:`TransactionRequest` object. A Transaction can
        consist of multiple operations which can be committed as a
        single atomic unit. Either all of the operations will succeed
        or none of them.

        :returns: A TransactionRequest.
        :rtype: :class:`TransactionRequest`

        .. versionadded:: 0.6
            Requires Zookeeper 3.4+

        """
        return TransactionRequest(self)

    # This should not return anything. No return value is documented, and the
    # two called functions return different things. AFAICT. But for now I
    # want to minimise code changes
    def delete(
        self, path: str, version: int = -1, recursive: bool = False
    ) -> Any:
        """Delete a node.

        The call will succeed if such a node exists, and the given
        version matches the node's version (if the given version is -1,
        the default, it matches any node's versions).

        This operation, if successful, will trigger all the watches on
        the node of the given path left by `exists` API calls, and the
        watches on the parent node left by `get_children` API calls.

        :param path: Path of node to delete.
        :param version: Version of node to delete, or -1 for any.
        :param recursive: Recursively delete node and all its children,
                          defaults to False.
        :type recursive: bool

        :raises:
            :exc:`~kazoo.exceptions.BadVersionError` if version doesn't
            match.

            :exc:`~kazoo.exceptions.NoNodeError` if the node doesn't
            exist.

            :exc:`~kazoo.exceptions.NotEmptyError` if the node has
            children.

            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code.

        """
        _require_bool(recursive, "recursive")
        if recursive:
            _require_int(version, "version")
            if version != -1:
                raise ValueError(
                    "Cannot specify 'version' when 'recursive' is True"
                )
            return self._delete_recursive(path)
        else:
            return self.delete_async(path, version).get()

    def delete_async(self, path: str, version: int = -1) -> IAsyncResult:
        """Asynchronously delete a node. Takes the same arguments as
        :meth:`delete`, with the exception of `recursive`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        _require_str(path, "path")
        _require_int(version, "version")
        return self._call_async(
            Delete(_prefix_root(self.chroot, path), version)
        )

    def _delete_recursive(self, path: str) -> Literal[True] | None:
        _require_str(path, "path")
        root = normpath(path)
        try:
            children = self.get_children(root)
        except NoNodeError:
            return True

        # Explicit stack of (node_path, expanded) for iterative post-order.
        stack: list[tuple[str, bool]] = [(root, True)]
        prefix = "/" if root == "/" else root + "/"
        for child in reversed(children):
            stack.append((prefix + child, False))

        while stack:
            cur, expanded = stack.pop()
            if expanded:
                try:
                    self.delete(cur)
                except NoNodeError:  # pragma: nocover
                    pass
                continue
            try:
                sub_children = self.get_children(cur)
            except NoNodeError:
                continue
            stack.append((cur, True))
            sub_prefix = "/" if cur == "/" else cur + "/"
            for child in reversed(sub_children):
                stack.append((sub_prefix + child, False))
        return None

    def reconfig(
        self,
        joining: str | None,
        leaving: str | None,
        new_members: str | None,
        from_config: int = -1,
    ) -> tuple[bytes | None, ZnodeStat]:
        """Reconfig a cluster.

        This call will succeed if the cluster was reconfigured accordingly.

        :param joining: a comma separated list of servers being added
                        (see example for format) (incremental reconfiguration)
        :param leaving: a comma separated list of servers being removed
                        (see example for format) (incremental reconfiguration)
        :param new_members: a comma separated list of new membership
                            (non-incremental reconfiguration)
        :param from_config: version of the current configuration (optional -
                           causes reconfiguration to throw an exception if
                           configuration is no longer current)
        :type from_config: int
        :returns:
            Tuple (value, :class:`~kazoo.client.ZnodeStat`) of
            node.
        :rtype: tuple

        Basic Example:

        .. code-block:: python

            zk = KazooClient()
            zk.start()

            # first add an observer (incremental reconfiguration)
            joining = 'server.100=10.0.0.10:2889:3888:observer;0.0.0.0:2181'
            data, _ = zk.reconfig(
              joining=joining, leaving=None, new_members=None)

            # wait and then remove it (just by using its id) (incremental)
            data, _ = zk.reconfig(joining=None, leaving='100',
                                  new_members=None)

            # now do a full change of the cluster (non-incremental)
            new = [
              'server.100=10.0.0.10:2889:3888:observer;0.0.0.0:2181',
              'server.101=10.0.0.11:2889:3888:observer;0.0.0.0:2181',
              'server.102=10.0.0.12:2889:3888:observer;0.0.0.0:2181',
            ]
            data, _ = zk.reconfig(
              joining=None, leaving=None, new_members=','.join(new))

            zk.stop()

        :raises:
            :exc:`~kazoo.exceptions.UnimplementedError` if not supported.

            :exc:`~kazoo.exceptions.NewConfigNoQuorumError` if no quorum of new
            config is connected and up-to-date with the leader of last
            committed config - try invoking reconfiguration after new servers
            are connected and synced.

            :exc:`~kazoo.exceptions.ReconfigInProcessError` if another
            reconfiguration is in progress.

            :exc:`~kazoo.exceptions.BadVersionError` if version doesn't
            match.

            :exc:`~kazoo.exceptions.BadArgumentsError` if any of the given
            lists of servers has a bad format.

            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code.

        """
        result = self.reconfig_async(
            joining, leaving, new_members, from_config
        )
        return cast("tuple[bytes | None, ZnodeStat]", result.get())

    def reconfig_async(
        self,
        joining: str | None,
        leaving: str | None,
        new_members: str | None,
        from_config: int = -1,
    ) -> IAsyncResult:
        """Asynchronously reconfig a cluster. Takes the same arguments as
        :meth:`reconfig`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        if joining is not None:
            _require_str(joining, "joining")
        if leaving is not None:
            _require_str(leaving, "leaving")
        if new_members is not None:
            _require_str(new_members, "new_members")
        _require_int(from_config, "from_config")

        return self._call_async(
            Reconfig(joining, leaving, new_members, from_config)
        )

    def add_watch(
        self,
        path: str,
        watch: WatchFunc,
        mode: AddWatchMode | int,
    ) -> None:
        """Add a watch.

        This method adds persistent watches.  Unlike the data and
        child watches which may be set by calls to
        :meth:`KazooClient.exists`, :meth:`KazooClient.get`, and
        :meth:`KazooClient.get_children`, persistent watches are not
        removed after being triggered.

        To remove a persistent watch, use
        :meth:`KazooClient.remove_all_watches` with an argument of
        :attr:`~kazoo.client.WatcherType.ANY`.

        The `mode` argument determines whether or not the watch is
        recursive.  To set a persistent watch, use
        :class:`~kazoo.client.AddWatchMode.PERSISTENT`.  To set a
        persistent recursive watch, use
        :class:`~kazoo.client.AddWatchMode.PERSISTENT_RECURSIVE`.

        :param path: Path of node to watch.
        :param watch: Watch callback to set for future changes
        :param mode: The mode to use
                      (:class:`~kazoo.client.AddWatchMode.PERSISTENT`
                      or
                      :class:`~kazoo.client.AddWatchMode.PERSISTENT_RECURSIVE`).
        :type mode: :class:`~kazoo.client.AddWatchMode` | int

        :raises:
            :exc:`TypeError` if arguments have invalid types.

            :exc:`ValueError` if mode is not a valid
            :class:`~kazoo.client.AddWatchMode`.

            :exc:`~kazoo.exceptions.UnimplementedError` if the connected
            ZooKeeper server does not support persistent watches
            (requires ZooKeeper 3.6.0+).

            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code.
        """
        self.add_watch_async(path, watch, mode).get()

    def add_watch_async(
        self,
        path: str,
        watch: WatchFunc,
        mode: AddWatchMode | int,
    ) -> IAsyncResult:
        """Asynchronously add a watch. Takes the same arguments as
        :meth:`add_watch`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`
        """
        _require_str(path, "path")
        _require_watch(watch, required=True)
        _require_int(mode, "mode")
        if mode not in (
            AddWatchMode.PERSISTENT,
            AddWatchMode.PERSISTENT_RECURSIVE,
        ):
            raise ValueError("Invalid value for 'mode'")

        return self._call_async(
            AddWatch(_prefix_root(self.chroot, path), watch, mode)
        )

    def remove_all_watches(
        self,
        path: str,
        watcher_type: WatcherType | int,
    ) -> None:
        """Remove watches from a path.

        This removes all watches of a specified type (data, child,
        any) from a given path.

        The `watcher_type` argument specifies which type to use.  It
        may be one of:

        * :attr:`~kazoo.client.WatcherType.DATA`
        * :attr:`~kazoo.client.WatcherType.CHILDREN`
        * :attr:`~kazoo.client.WatcherType.ANY`

        To remove persistent watches, specify a watcher type of
        :attr:`~kazoo.client.WatcherType.ANY`.

        :param path: Path of watch to remove.
        :param watcher_type: The type of watch to remove.
        :type watcher_type: :class:`~kazoo.client.WatcherType` | int

        :raises:
            :exc:`TypeError` if arguments have invalid types.

            :exc:`ValueError` if watcher_type is not a valid
            :class:`~kazoo.client.WatcherType`.

            :exc:`~kazoo.exceptions.NoWatcherError` if no watcher exists
            matching the criteria.

            :exc:`~kazoo.exceptions.UnimplementedError` if the connected
            ZooKeeper server does not support removing watches
            (requires ZooKeeper 3.5.0+).

            :exc:`~kazoo.exceptions.ZookeeperError` if the server
            returns a non-zero error code.
        """
        self.remove_all_watches_async(path, watcher_type).get()

    def remove_all_watches_async(
        self,
        path: str,
        watcher_type: WatcherType | int,
    ) -> IAsyncResult:
        """Asynchronously remove watches. Takes the same arguments as
        :meth:`remove_all_watches`.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`
        """
        _require_str(path, "path")
        _require_int(watcher_type, "watcher_type")
        if watcher_type not in (
            WatcherType.ANY,
            WatcherType.CHILDREN,
            WatcherType.DATA,
        ):
            raise ValueError("Invalid value for 'watcher_type'")

        return self._call_async(
            RemoveWatches(_prefix_root(self.chroot, path), watcher_type)
        )


class TransactionRequest:
    """A Zookeeper Transaction Request

    A Transaction provides a builder object that can be used to
    construct and commit an atomic set of operations. The transaction
    must be committed before its sent.

    Transactions are not thread-safe and should not be accessed from
    multiple threads at once.

    .. note::

        The ``committed`` attribute only indicates whether this
        transaction has been sent to Zookeeper and is used to prevent
        duplicate commits of the same transaction. The result should be
        checked to determine if the transaction executed as desired.

    .. versionadded:: 0.6
        Requires Zookeeper 3.4+

    """

    def __init__(self, client: KazooClient):
        self.client = client
        self.operations: list[Any] = []
        self.committed = False
        self._strip_stat_indices: set[int] = set()

    def create(
        self,
        path: str,
        value: bytes | None = b"",
        acl: Sequence[ACL] | None = None,
        ephemeral: bool = False,
        sequence: bool = False,
        include_data: bool = False,
        container: bool = False,
        ttl: int = 0,
    ) -> None:
        """Add a create ZNode to the transaction. Takes the same
        arguments as :meth:`KazooClient.create`, with the exception
        of `makepath`.

        When committed, the corresponding result entry is the created path
        string if ``include_data`` is ``False``, or ``(path, stat)`` if
        ``include_data`` is ``True``.

        :returns: None
        """
        opcode = _create_opcode(
            path,
            value,
            acl,
            self.client.chroot,
            ephemeral,
            sequence,
            include_data,
            container,
            ttl,
            default_acl=self.client.default_acl,
        )
        self._add(opcode)
        if not include_data and opcode.type != Create.type:
            self._strip_stat_indices.add(len(self.operations) - 1)

    def delete(self, path: str, version: int = -1) -> None:
        """Add a delete ZNode to the transaction. Takes the same
        arguments as :meth:`KazooClient.delete`, with the exception of
        `recursive`.

        """
        _require_str(path, "path")
        _require_int(version, "version")
        self._add(Delete(_prefix_root(self.client.chroot, path), version))

    def set_data(
        self, path: str, value: bytes | None, version: int = -1
    ) -> None:
        """Add a set ZNode value to the transaction. Takes the same
        arguments as :meth:`KazooClient.set`.

        """
        _require_str(path, "path")
        _require_bytes_or_none(value, "value")
        _require_int(version, "version")
        self._add(
            SetData(_prefix_root(self.client.chroot, path), value, version)
        )

    def check(self, path: str, version: int) -> None:
        """Add a Check Version to the transaction.

        This command will fail and abort a transaction if the path
        does not match the specified version.

        """
        _require_str(path, "path")
        _require_int(version, "version")
        self._add(
            CheckVersion(_prefix_root(self.client.chroot, path), version)
        )

    def commit_async(self) -> IAsyncResult:
        """Commit the transaction asynchronously.

        :rtype: :class:`~kazoo.interfaces.IAsyncResult`

        """
        self._check_tx_state()
        self.committed = True
        if not self._strip_stat_indices:
            return self.client._call_async(Transaction(self.operations))

        strip_indices = frozenset(self._strip_stat_indices)
        return self.client._call_async_mapped(
            Transaction(self.operations),
            lambda responses: [
                res[0]
                if idx in strip_indices and isinstance(res, tuple)
                else res
                for idx, res in enumerate(responses)
            ],
        )

    def commit(self) -> list[Any]:
        """Commit the transaction.

        :returns: A list of the results for each operation in the
                  transaction.

        """
        return cast("list[Any]", self.commit_async().get())

    def __enter__(self) -> TransactionRequest:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> bool | None:
        """Commit and cleanup accumulated transaction data."""
        if not exc_type:
            self.commit()
        return None

    def _check_tx_state(self) -> None:
        if self.committed:
            raise ValueError("Transaction already committed")

    def _add(self, request: Any) -> None:
        self._check_tx_state()
        self.client.logger.log(BLATHER, "Added %r to %r", request, self)
        self.operations.append(request)


def _require_str(value: object, name: str) -> None:
    if not isinstance(value, str):
        raise TypeError(f"Invalid type for {name!r} (string expected)")


def _require_int(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"Invalid type for {name!r} (int expected)")


def _require_bool(value: object, name: str) -> None:
    if not isinstance(value, bool):
        raise TypeError(f"Invalid type for {name!r} (bool expected)")


def _require_bytes_or_none(value: object, name: str) -> None:
    if value is not None and not isinstance(value, bytes):
        raise TypeError(f"Invalid type for {name!r} (must be a byte string)")


def _require_watch(watch: object, *, required: bool = False) -> None:
    if (required or watch is not None) and not callable(watch):
        raise TypeError("Invalid type for 'watch' (must be a callable)")


def _require_positive_int(value: object, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigurationError(f"{name} must be an int greater than 0")


def _validate_acl_sequence(acl: object, *, name: str = "acl") -> Sequence[ACL]:
    if (
        isinstance(acl, ACL)
        or not isinstance(acl, (tuple, list))
        or not all(isinstance(entry, ACL) for entry in acl)
    ):
        raise TypeError(
            f"Invalid type for {name!r} (acl must be a tuple/list of ACL's)"
        )
    return acl


def _resolve_acl(
    acl: Sequence[ACL] | None,
    default_acl: Sequence[ACL] | None = None,
) -> Sequence[ACL]:
    """Validate ``acl`` and resolve ``None`` or empty sequences to default."""
    if acl is not None:
        validated = _validate_acl_sequence(acl)
        if validated:
            return validated
    if default_acl is not None:
        validated_default = _validate_acl_sequence(
            default_acl, name="default_acl"
        )
        if validated_default:
            return validated_default
    return OPEN_ACL_UNSAFE


def _create_opcode(
    path: str,
    value: bytes | None,
    acl: Sequence[ACL] | None,
    chroot: str | None,
    ephemeral: bool,
    sequence: bool,
    include_data: bool,
    container: bool,
    ttl: int,
    *,
    default_acl: Sequence[ACL] | None = None,
) -> Create | Create2 | CreateContainer | CreateTTL:
    """Helper function.
    Creates the create OpCode for regular `client.create()` operations as
    well as in a `client.transaction()` context.
    """
    _require_str(path, "path")
    resolved_acl = _resolve_acl(acl, default_acl)
    _require_bytes_or_none(value, "value")
    _require_bool(ephemeral, "ephemeral")
    _require_bool(sequence, "sequence")
    _require_bool(include_data, "include_data")
    _require_bool(container, "container")
    if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 0:
        raise TypeError("Invalid 'ttl' (integer >= 0 expected)")
    if ttl and ephemeral:
        raise TypeError("Invalid node creation: ephemeral & ttl")
    if container and (ephemeral or sequence or ttl):
        raise TypeError(
            "Invalid node creation: container & ephemeral/sequence/ttl"
        )

    # Should match Zookeeper's CreateMode fromFlag
    # https://github.com/apache/zookeeper/blob/master/zookeeper-server/
    # src/main/java/org/apache/zookeeper/CreateMode.java#L112
    flags = 0
    if ephemeral:
        flags |= 1
    if sequence:
        flags |= 2
    if container:
        flags = 4
    if ttl:
        flags = 6 if sequence else 5

    # Figure out the OpCode we are going to send
    full_path = _prefix_root(chroot or "", path, trailing=sequence)
    if container:
        return CreateContainer(full_path, value, resolved_acl, flags)
    if ttl:
        return CreateTTL(full_path, value, resolved_acl, flags, ttl)
    if include_data:
        return Create2(full_path, value, resolved_acl, flags)
    return Create(full_path, value, resolved_acl, flags)
