# Compatibility Contract

Kazoo is stable production software with a large user base. Treat every observable behavior as potentially relied on.

## Supported matrix

- **Python** `>= 3.10` (`requires-python` in `pyproject.toml`), CPython 3.10–3.14 and PyPy 3.11. The 3.10 floor exists for `match`/`case` in the state machine. Code must also work on 3.10's `enum` semantics. For example, `~Permissions.X` gives a negative value on 3.10 and an in-range one on 3.11+.
- **Handlers:** `SequentialThreadingHandler` (default), `SequentialGeventHandler`, `SequentialEventletHandler`. gevent and eventlet are CPython-only extras, and CI runs eventlet only on 3.10–3.12.
- **ZooKeeper servers:** 3.7, 3.8 and 3.9 are exercised in CI. Reply decoders check frame lengths exactly, so a future server field appended to a reply would be rejected. Weigh that when touching decoders.

## What counts as public

The public API is what a user touches through the client, nothing more:

- **The client:** `KazooClient` (constructor arguments, methods, and its public attributes such as `state`, `client_state`, `client_id`, `connected`, `chroot`, `retry`), `TransactionRequest`, and the recipes reached through it (`client.Lock()`, `client.DataWatch()`, …) or imported from `kazoo.recipe.*`.
- **What the client takes and returns:** the hosts string format, `auth_data` pairs, `SASLConfig`, `KazooRetry`, `ACL`/`Id`/`Permissions` and the ACL helpers in `kazoo.security`, `ZnodeStat`, `WatchedEvent`, `KazooState`, `KeeperState`, `EventType`, `AddWatchMode`, `WatcherType`, the `IAsyncResult` surface of `*_async` results (`get`, `get_nowait`, `wait`, `ready`, `successful`, `exception`, `value`, `rawlink`), and the signatures of watch and listener callbacks.
- **Exceptions:** everything in `kazoo.exceptions`.
- **Handlers, by name only:** users pick `SequentialThreadingHandler`, `SequentialGeventHandler` or `SequentialEventletHandler`, instantiate it, and pass it as `handler=`. None of a handler's methods or attributes are public, and neither is `client.handler`.
- **Type signatures** of all of the above, because kazoo ships `py.typed`.
- **Observable behavior.** That covers which exception a call raises in each state, the order and deduplication of listener notifications, the `KeeperState` carried by watcher `NONE` events, the timing of `start()` returning relative to listeners, and the `client_state` after an auth failure.

Each public name has one documented home: `kazoo.client` for the client and the client-facing types defined under `kazoo.protocol` (listed in `kazoo.client.__all__`); `kazoo.recipe.<name>`, `kazoo.exceptions`, `kazoo.security` and `kazoo.retry` for their own names; `kazoo.handlers.<name>` for each handler class. Document and import them from there, not from the module that defines them.

Everything else is internal, including `kazoo.protocol.*` (beyond the re-exported types), `kazoo.interfaces.IHandler`, `kazoo.handlers.utils`, handler internals, `kazoo.hosts`, and all private client attributes. The status of `kazoo.testing` is not decided yet; make no promises about it.

## Internal contracts

These are internal, but in-tree code depends on them. Change them together with their callers:

- **`IHandler`** is an internal correctness protocol shared by the three bundled handlers, not an extension point. Third-party handlers are not supported. It still pins down what core code may rely on: `create_selector()`, `yield_control()`, `create_socket_pair()`, `create_connection(..., ssl_context=, server_hostname=)` returning sockets with `recv_into()` and non-blocking `send(memoryview)` (TLS `.write()` raising `SSLWantRead/WriteError`), `getaddrinfo()`, `ssl_context_cls`, `in_worker()`, the synchronization primitives, `async_result()`, `spawn()`, `dispatch_callback()`, and `start()`/`stop()`.
- **Recipes** use the handler primitives through `client.handler` (`event_object`, `lock_object`, `rlock_object`, `spawn`, `sleep_func`, `async_result`, `queue_impl`) and `TreeCache` reads `client._watcher_manager.data_watchers`/`child_watchers`.

## Deliberate behavior changes (documented in `CHANGES.md`)

These are deliberate. Don't revert them by accident, and don't extend them without a `CHANGES.md` entry:

- `ACL`/`Id` are frozen slotted dataclasses, not tuples. Tuple equality and the namedtuple helpers are gone. Sequence access still works but emits `DeprecationWarning`. `Permissions` is an `IntFlag`, and negative perms are rejected. `OPEN_ACL_UNSAFE`, `CREATOR_ALL_ACL`, and `READ_ACL_UNSAFE` are immutable `tuple[ACL, ...]` constants, and `kazoo.security` declares `__all__`.
- `deserialize()` returns `(value, end_offset)`. Several legacy helpers were removed (`read_string`, `write_string`, `CloseInstance`, `PingInstance`, …). `IHandler.select()` was removed.
- The state machine derives `client.state`, and listeners run off-lock after the transition. `start()` resolves after `CONNECTED`/`LOST` listeners have run.
- `max_buffer` caps reply size and fails oversize replies with `ReplyTooLargeError`.
- `KazooClient` caches its `SSLContext` and rebuilds it when the config or the files on disk change.
- `AuthFailed` now persists after the connection loop exits (on `next` the client fell back to `CLOSED`). `client_state` stays `AUTH_FAILED` and later calls raise `AuthFailedError` instead of `ConnectionClosedError`.
- `KazooClient(use_ssl=True, check_hostname=True, verify_certs=False)` raises `ValueError` at construction.
- When the handler is stopped, exceptions from `AsyncResult` callbacks are logged and swallowed instead of propagating out of `set()`.
- `client.connected` is `False` during a graceful close, and `start_async()` returns a fresh, already-resolved result when connected.
- `Watch` and `read_acl` were removed from `kazoo.protocol.serialization`.

## Rules

1. If behavior changes in a way a user could notice, add a `CHANGES.md` entry. Put breaking ones under `#### Breaking Changes`, grouped by area (`python`, `security`, `client`, `protocol`, `handlers`).
2. Prefer deprecation (warn, keep working) to removal. Removing things belongs to a major release.
3. Shims exist only for public names on their way to removal: keep them small and forwarding-only, mark them clearly, and don't add setters or logic. Internal names get no shims; update their call sites (see [workflow.md](workflow.md)).
4. A changed default or a new validation error at construction time (such as `TLSConfig` rejecting `check_hostname=True` with `verify_certs=False`) is a behavior change.
5. Pickling: ACLs pickled by older versions don't load correctly into the dataclasses. Mention this whenever you change persisted types.
