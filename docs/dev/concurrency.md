# Concurrency Model & Invariants

Most review findings on this code base have been concurrency or lifecycle bugs. Read this guide before touching `client.py`, `connection.py`, or `StateMachineDriver`.

## Actors

- **Caller threads/greenlets.** These run the public API (`_call`, `start`, `start_async`, `stop`, `add_listener`, …). There can be many of them at once.
- **The connection routine.** One `zk_loop` per `ConnectionHandler.start()`, spawned through `handler.spawn`. It owns the socket, selector, `FrameDecoder`, heartbeat timers, and the send buffer.
- **Handler workers.** The callback and completion queues run watch callbacks and `rawlink` completions sequentially. When the handler is *stopped*, `utils.AsyncResult` runs callbacks inline on whichever thread calls `set()`/`set_exception()`.

## `StateMachineDriver.send_event`

- It is serialized by an RLock from `handler.rlock_object()`. Callers on other threads block until the outermost dispatch finishes. A re-entrant call on the same thread (an effect that emits an event) is appended to `_event_queue` and processed after the current transition's effects.
- `self.state` is updated **before** the effects run, so an effect that reads the state sees the new one.
- If an effect raises, the rest of that transition's effects and any queued same-thread events are discarded. The caller (normally `_connect_attempt`) is expected to drop the connection.
- `post_dispatch` (`KazooClient._drain_state_changes`) runs **after the lock is released**. It drains, in FIFO order with a single drainer:
  1. request failure batches `(exc, completions)` queued by `FailPendingRequests` (`RequestManager.drain_all`) and `CloseSocket` (`ConnectionHandler.close_socket_for_effect`);
  2. state notifications `(state, listeners snapshot)` queued by `EmitKazooStateChange`;
  3. connect-result resolutions queued by `ResolveConnectResult`.

  So pending requests fail before state listeners run, and `start()` returns only after `CONNECTED`/`LOST` listeners have run.
- `client.state` / `client.client_state` / `client.connected` are derived from `self._state_machine.state`. They can already show the new state before listeners have been notified. This is documented in `CHANGES.md`.

**Rule:** do not put blocking I/O or user callbacks inside effects without thinking about the lock. Heartbeats and read-only server probes run directly on `zk_loop` outside `_dispatch_lock`, and request failures drain off-lock in `post_dispatch`. Today only the slow path of `_write` during handshake/auth effects (`SendConnectPacket`, `StartSASLHandshake`, `StepSASLHandshake`, `SendAuthPacket`) can block while holding it. Don't add more.

## Thread affinity of effects

Effects run on the thread that sent the event. `stop()` runs `CloseRequested` on the caller's thread, and its effects can include `CloseSocket`, `ResetSessionData`, and `StopConnectionLoop`.

- `ConnectionHandler._is_on_loop_routine()` is `True` when the caller is the current `zk_loop` (tracked with a `ContextVar` paired with `threading.get_ident()`), or when the loop has stopped.
- Effects that mutate transport state (`CloseSocket`, retry-backoff reset in `ResetSessionData`) do the work only on the loop routine. Otherwise they call `wake()` and let the loop notice the new state.
- New transport effects must follow the same pattern.

## Request admission (`KazooClient._call`)

1. Pre-check: fast-path `state.accepts_requests`; otherwise `_terminal_call_exception(state)` fast-fails `AuthFailed` → `AuthFailedError`, `ExpiredSession` → `SessionExpiredError`, and `Inactive` or `Closing` (`not is_connecting_allowed`) → `ConnectionClosedError`.
2. `RequestManager.enqueue`.
3. **Post-check** of the same predicate. If the client became terminal, `remove_queued`. If removal succeeds, fail the request and return `False`. If it fails, the draining side already completed it, so return `None`.
4. `wake()` unconditionally. Skipping it re-opens lost-wakeup races. If `wake()` fails (the pipe is closed), remove the entry and fail it.

`False` means "short-circuited, the exception is already set on `async_object`". `create_async` and other wrappers depend on the difference between `False` and `None`.

Every state change that empties queues must fail the entries rather than clear them. `FailPendingRequests` drains `RequestManager.drain_all(keeper_state)` and `CloseSocket` drains `ConnectionHandler.close_socket_for_effect()` into `KazooClient._pending_request_failures` so their `set_exception()` calls run off-lock in `post_dispatch`.

## Wakeup socketpair and selector

- They are created in `ConnectionHandler.start()` and closed in `close()`. The selector persists across attempts.
- The `"wakeup"` socket is registered **only while an attempt is selecting** (`_setup_selector`). `_release_wakeup()` unregisters and drains it at the end of every attempt, at `zk_loop` exit, and in `stop()`. gevent's selector keeps watching registered fds between `select()` calls, so a stray byte would make the hub spin.
- `wake()` sets `_wakeup_signaled` before sending. The loop drains the pipe only when the flag is set (fast path) or when the selector reports it.
- `_socket_io_wait()` temporarily unregisters `"wakeup"` while blocking on a partial write or a TLS want-read/want-write, and restores it afterwards.

## Lifecycle

- **`start_async()`**, **`stop()`**, and **`close()`** serialize through `_start_lock` and `_closing_done` (single-flight teardown). Calling `start()`/`start_async()` from a handler worker callback while a close is in progress raises `RuntimeError`; calling `stop()` from a worker returns early.
- **`start_async()`**
  - If connected and not closing, returns a fresh resolved result (or the pending `_conn_result` if `CONNECTED` listeners are still draining).
  - If a reconnect is in progress (`is_connecting_allowed` and the loop is running), returns the pending `_conn_result`. It re-checks under `_state_machine.locked()` so concurrent callers share one result.
  - Otherwise it tears down any leftover connection via `_stop_connection_locked()`, creates a new `_conn_result`, and starts the handler (recording `_handler_started`) and the connection.
- **`stop()`**
  - Sends `CloseRequested`, then runs `_safe_close()` under `_start_lock` / `_closing_done`.
  - In `Connected`, `CloseRequested` transitions to `Closing` (`is_connecting_allowed=False`) and enqueues `Close`. The loop sends it (bypassing `concurrent_request_limit`). The reply emits `SessionClosedEvent` → `Inactive`.
  - Any drop in `Closing` goes straight to `Inactive`, never through `Suspended`.
  - In other states it goes straight to `Inactive`.
- **`_safe_close()`** stops the handler only if `self._handler_started` is true, fails a pending `_conn_result`, and waits on `connection.stop(timeout)` where `timeout = max(10, session_timeout_s)`. A close cannot hang: `Close` sits in `pending`, so `_check_session_health` times out within `read_timeout`.
- **`zk_loop` `finally`**
  - Emits `SessionClosedEvent` unless the state is already `Inactive` or `AuthFailed`. `AuthFailed` deliberately persists.
  - Releases the wakeup.
  - **Then** sets `connection_stopped`, so `stop()` returns only after teardown.
- **`is_stopped`** means `Inactive` **and** `connection_stopped` is set. **`close()`** releases the socketpair, selector, and decoder buffer, and requires a stopped connection.

## `is_connecting_allowed` and terminal states

- `is_stopping_or_stopped(state)` = `state.is_terminal or not state.is_connecting_allowed`. `Inactive` and `AuthFailed` are terminal; `Closing` has `is_connecting_allowed=False`.
- `ExpiredSession` is **not** terminal. The loop keeps reconnecting with a new session, while `_call` fast-fails with `SessionExpiredError`.
- `mypy` narrows a bool *property* after `if self._is_terminal: return` and then flags a later re-check as unreachable. After a blocking call, re-check with `self._check_is_terminal()` (a method), as `_connect_attempt` does.

## Handlers

- Core code gets every primitive from `self.handler`: `event_object`, `lock_object`, `rlock_object`, `async_result`, `spawn`, `create_selector`, `create_socket_pair`, `create_connection`, `getaddrinfo`, `ssl_context_cls`, `in_worker`, `sleep_func`, `yield_control`. Timeouts use `kazoo.exceptions.KazooTimeoutError` across all handlers.
- gevent and eventlet need cooperative yields. `_poll_step` calls `yield_control()` every 64 replies drained from the buffer without a `select()`. Threading is a no-op.
- All three handlers dispatch `AsyncResult.rawlink()` callbacks on a dedicated `completion_queue` worker while running (`SequentialGeventHandler` subclasses `gevent.event.AsyncResult` and routes callbacks through `completion_queue` so blocking callbacks do not raise `BlockingSwitchOutError`).
- See the handler table in [design.md](design.md#6-concurrency-handlers-kazoointerfaces--kazoohandlers).

## Checklist for a concurrency change

- [ ] Which threads can run this code at the same time? What happens if a state transition happens between any two lines?
- [ ] Can any `async_object` be left neither set nor failed? Can it be completed twice?
- [ ] Does anything block, or call user code, while holding `_dispatch_lock`?
- [ ] If this runs on a caller thread, does it touch the socket, selector, or decoder? It must wake the loop instead.
- [ ] Is a wake byte written for every new reason the loop must notice? Is it drained or released when there's nothing to interrupt?
- [ ] Does it behave the same on threading, gevent, and eventlet?
