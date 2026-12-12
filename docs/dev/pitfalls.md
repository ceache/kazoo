# Known Pitfalls & Review Checklist

These are the bug classes found repeatedly in core reviews. Check a core change against each one before calling it done.

## Lifecycle and state machine

- **Closing is not open.** `Closing` means "graceful `Close` in flight". It still has `is_connected=True` but `is_connecting_allowed=False`. Every event in that state must lead to `Inactive` (or stay put), never to `Suspended`, or listeners see a spurious `SUSPENDED` and watchers get `CONNECTING`. Code that asks "are we connected?" usually also needs `and state.is_connecting_allowed` (as `client.connected` does).
- **Terminal states must not be resurrected.** A catch-all `case (_, SomeEvent())` placed after the specific arms can move `AuthFailed` or `Inactive` back into a reconnecting state. Put the explicit absorbing arms first. `Inactive` absorbs everything it doesn't handle explicitly.
- **Fields carried across transitions.** When building a new state, decide on purpose which fields (`host`/`port`, `session_id`, `session_passwd`, `read_only`, `Suspended.kazoo_state`) to carry over. Defaults silently reset them.
- **Effect order is semantic.** For example, `FailPendingRequests` must run before `CloseSocket` on session expiry so in-flight requests get `SessionExpiredError` rather than `ConnectionLoss`. When you reorder effects, check what each request ends up failed with.
- **Carry transition context on the effect, not via post-transition `self.state`.** `StateMachineDriver` commits `self.state = new_state` *before* running effects. An effect that reads `self.client_state` sees the destination state (e.g., `CLOSED` after `Closing + SessionExpiredEvent -> Inactive`), not the reason for the transition. Put any required context (such as `keeper_state`) directly on the effect dataclass.
- **Don't stack overlapping effects.** Each piece of cleanup belongs to one effect. Combining `FailPendingRequests`, `ResetSessionData` and `CloseSocket` once drained the request queues two or three times and reset the decoder twice in a single transition.
- **Effect tuples are shared singletons.** Return the immutable tuples (`_NO_EFFECTS`, `_EFFECTS_*`) and never mutate them. An earlier version used mutable module-level lists, and they leaked between calls.
- **Docs drift.** When you change transitions or effects, update [states.md](states.md) and [design.md](design.md) in the same change.

## Concurrency

- **Check-then-act on state.** Anything that reads `state`, then acts (enqueue, assign `_conn_result`, start a loop), needs either a re-check after the act or the check-and-act done under `_dispatch_lock`. See `_call`'s post-enqueue check and `start_async`'s re-check under the lock.
- **Orphaned `AsyncResult`s.** Clearing a queue instead of failing its entries hangs callers forever. Fail entries, then clear.
- **Effects on the wrong thread.** An effect running on a `stop()` caller thread must not touch the socket, selector or decoder. Check `_is_on_loop_routine()`, otherwise `wake()`.
- **Blocking or user code under the dispatch lock** stalls `stop()`/`start_async()` and can deadlock. Remember that on a stopped handler, `AsyncResult.set*()` runs callbacks inline — drain pending completions under lock and resolve them at the *front* of `post_dispatch` (ahead of `LOST` state listeners so ordering is preserved).
- **Cross-thread collections that are iterated or checked-then-acted on need `handler.lock_object()`.** Never use stdlib `threading.Lock()` in core code. Even a read-only `tuple(client.auth_data)` from `zk_loop` can race with `auth_data.add()` on an app thread, raise `RuntimeError: Set changed size during iteration`, and permanently kill `zk_loop`. The deliberate exception is a `deque` touched only through single `append()`/`popleft()` calls, such as the state machine's event queue and the client's pending state-change queues.
- **Handler `stop()` invariants:**
  - Enqueue all callbacks of an `AsyncResult` under one lock acquisition; per-callback enqueueing lets a concurrent `stop()` split callbacks across queue and inline execution out of order.
  - Enqueue `_STOP` sentinels onto both worker queues *before* clearing `self._running = False` under `_state_change`, so an unsynchronized reader that observes `not h.running` cannot observe the old queues before `_STOP` is present.
  - A worker that calls `stop()` skips self-join and will keep draining its closure-captured old queue unless explicitly flagged to break after the current callback.
  - `eventlet`'s `GreenThread.wait()` re-raises worker `BaseException`/`GreenletExit`, unlike `Thread.join()` and `Greenlet.join()`; swallow worker death so remaining workers are still joined.
- **Handler primitive sentinel & `AsyncResult` parity:** `threading.Lock.acquire(timeout=-1)` blocks forever, whereas `gevent`'s semaphore fails immediately on negative timeouts — verify `timeout=-1`, `0`, and `None` across all three handlers. On `AsyncResult`, `set()`/`set_exception()` must be first-write-wins, `rawlink()` on an already-settled result must fire only the new callback, and inline callbacks must run outside `_condition`.
- **Allocate before mutating lifecycle flags; bind resources before configuring them.** Don't flip `_running`/`_stopping` before allocating the completion event, and store a new socket on the transport before calling `setblocking(False)` so an exception cannot wedge state or leak an FD.
- **One serialized teardown path.** Every entry point that tears the connection down (`stop()`, the restart in `start_async()`, `start()` after an auth failure, `close()`) must go through the same single-flight `_start_lock` / `_closing_done` path. Each special case that bypassed it has reopened a start/stop race.
- **Own only what you started.** `KazooClient` stops its handler only if it started it (`_handler_started`). A handler passed in already running belongs to the caller and must survive `client.stop()`.
- **Lifecycle calls from handler workers.** A watch or completion callback may call `start()`/`stop()` on the client or the handler. Joining the current worker deadlocks: `start()` from a stopping worker raises, and `stop()` from a worker returns early. Detect this with `handler.in_worker()`, not by reaching into handler internals.
- **Roll back partial starts.** A multi-step start (socketpair, then selector, then spawn) must undo every step that succeeded when a later one fails. Leaked socketpair FDs and a half-started connection both came from skipping this.
- **Lost or stray wakeups.** Every enqueue must `wake()`. Every wake byte must be drained or released when there's no `select()` to interrupt, or gevent spins.
- **Re-read state after yielding.** After `yield_control()` or any blocking call, other routines may have transitioned the client. Read the state again before branching on it. For mypy, re-check with `_check_is_terminal()`, not the `_is_terminal` property, which mypy narrows and then flags as unreachable.

## I/O loop

- **Never let an unexpected exception escape `_connect_attempt`.** It ends `zk_loop` permanently. Corruption → `ConnectionDropped`. Bad user input should be rejected in the `*_async` method, before it reaches `_send_request`.
- **Normalize third-party exceptions, including from properties.** Calls into `puresasl` and `ssl` on the loop must map their exceptions to `ConnectionDropped` or an auth failure. Property reads count: a `puresasl` property that raises escapes the loop just like a method call.
- **Keep `_read_packet` non-blocking.** All waiting happens in the selector. Blocking reads have previously hung `stop()` and stalled on TLS 1.3 control records.
- **Bound every synchronous socket call on `zk_loop`.** Helpers that open or probe a socket inline (such as the read-write server probe) stall heartbeats for as long as they block. Give them one cumulative deadline below the remaining ping budget, or move them off the loop.
- **Burst paths must stay fair.** A fast path that drains many buffered frames without calling `select()` must still check I/O deadlines and give pending writes a turn, or a stream of small replies starves both.
- **TLS buffers plaintext invisibly.** Check `ssl_sock.pending()` before selecting, and treat `SSL_ERROR_WANT_READ/WRITE` as "wait in the opposite direction", not as an error.
- **OpenSSL `SSL_write` retry invariance.** Python's `ssl` does not enable `SSL_MODE_ENABLE_PARTIAL_WRITE`. Appending to a write buffer while `SSLWantWriteError` repeats can prevent `write()` from ever returning a byte count and starve write watermarks. Cap TLS writes to a single record (`16 KiB`) and keep the in-flight slice length fixed until `write()` succeeds.
- **Keep timeout computation and enforcement coupled.** Whenever `_compute_poll_timeout()` can return `0.0`, `_check_session_health()` must fire and make progress; otherwise the loop spins at 100% CPU. Never clamp an imminent or overdue deadline above `0.0` (e.g., to `jitter_time`). Conversely, never drop a connection merely because `selector.select()` returned an empty `ready` list — always verify the monotonic deadline actually elapsed — and refresh write deadlines whenever a write makes forward progress (`sent > 0`).
- **Socket timeouts are sticky across phases.** Track one cumulative `deadline = time.monotonic() + timeout` across connect, TLS handshake, send, and multi-chunk recv, and restore the caller's timeout before returning a socket from helpers like `create_tcp_connection()`.
- **Heartbeat starvation.** Constant outbound traffic must not postpone pings or hide a dead peer. Dead-peer detection keys off `_timers.last_recv`, and an outstanding ping's deadline is anchored on `max(_timers.ping_sent_at, _timers.last_recv)`: a large reply still streaming in keeps the connection alive, but outbound writes never push the deadline back.
- **Spinning.** A loop condition that stays true while nothing makes progress (for example, the state allows I/O but the socket is gone) busy-loops. `_run_io_loop` requires both a socket state and an open socket.
- **Pre-session packets.** Packets legal only when connected (watch, ping, normal reply) must be rejected during `Handshaking`/`Authenticating`.

## Data modeling and validation

- **Keep strict `__slots__` (without `"__dict__"`) on core classes and state containers.** Dropping `__slots__` lets typoed or stale attribute writes (for example `setattr(conn, "_old_attr", ...)` in tests) succeed silently instead of failing immediately at runtime and under `mypy`.
- **Redact secrets in dataclass `repr()`.** Auto-generated dataclass `__repr__` dumps every field into logs and tracebacks. Mark password/token fields (`session_passwd`, `password`, `keyfile_password`) with `repr=False` and mask free-form option dicts (such as `SASLConfig.extra_options`) that may hold credentials.
- **Preserve subclasses and deadlines in retry helpers.** `KazooRetry.copy()` must instantiate `type(self)` so user subclasses survive per-call copies, and callers invoking `reset()` inside a loop with a cumulative `deadline` must re-arm `_cur_stoptime` afterward.
- **Beware `NaN` in numeric guards.** `float("nan") < 0` and `nan <= 0` both evaluate `False`, letting `NaN` bypass range checks and deadlines. Validate floats with `math.isfinite(x)` and positive guards (`not (x > 0)` / `not (x >= 0)`).
- **Reject trailing garbage and embedded whitespace in parsers.** When parsing host strings or configuration options, reject any whitespace (`any(c.isspace() for c in s)`) and validate the full suffix rather than slicing up to a delimiter.

## FrameDecoder and wire format

- **Deliver valid frames before failing.** When a bad header follows valid coalesced replies, the earlier replies must still pop first.
- **Bounded memory.** Allocate lazily, keep shrink hysteresis to avoid alloc/free thrash on mixed large and small replies, and release on `close()`. Never grow past the capacity derived from `max_buffer`.
- **memoryview lifetimes.** Replace buffers, don't resize them. Release slices in `finally`. Don't return memoryviews out of deserializers.
- **Byte compatibility.** Compare serializer output against `next` (see [protocol.md](protocol.md)).

## Efficiency (the hot path)

The steady-state data path is `_poll_step` → `_read_socket`/`_send_request` → `FrameDecoder` → `PacketRouter`. Keep it free of:

- extra `transition()` calls or locks per reply (only lifecycle packets emit events; check cheap float deadline guards before calling lock-acquiring helpers such as `has_in_flight`, and batch-pop/record outbound frames under one `_queue_lock` acquisition);
- per-reply allocations that can be avoided (use the pre-allocated event singletons, guard debug logging with `isEnabledFor`);
- extra syscalls (`select()` per reply, `send()` per request, a second `recv()` per wakeup);
- extra copies (`bytes(memoryview)`, `bytearray` slices before copying).
