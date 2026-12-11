# Architecture & Module Ownership

This guide covers where code lives and why. For the full design narrative see [design.md](design.md), and for the formal state catalog see [states.md](states.md).

## Layers

```text
┌──────────────────────────────────────────────────────────────────────┐
│ KazooClient (client.py)                                              │
│  public API · _call() · start/stop · listeners · _execute_effect     │
└───────┬──────────────────────────────┬───────────────────────────────┘
        │ send_event(event)            │ enqueue(request) + wake()
        ▼                              ▼
┌──────────────────────────┐   ┌──────────────────────────────────────┐
│ StateMachineDriver       │   │ RequestManager / WatcherManager      │
│ transition(state, event) │   │ (session.py, socket-free)            │
│ → (state, effects)       │   └──────────────┬───────────────────────┘
│ (statemachine.py, pure)  │                  │ pop_pending / watchers
└───────┬──────────────────┘                  │
        │ SideEffects                         │
        ▼                                     ▼
┌──────────────────────────────────────────────────────────────────────┐
│ ConnectionHandler (connection.py)                                    │
│  zk_loop · _connect_attempt · _poll_step · _read_packet · _write     │
│  wakeup socketpair · persistent selector · execute_effect            │
└───────┬──────────────────────────────┬───────────────────────────────┘
        │ recv_into / send             │ decoded ServerPacket
        ▼                              ▼
┌──────────────────────────┐   ┌──────────────────────────────────────┐
│ IHandler (handlers/*)    │   │ FrameDecoder (framing.py) + packets  │
│ sockets, selector, locks │   │ (serialization.py) → PacketRouter    │
│ AsyncResult, spawn       │   │ (session.py) → events / completions  │
└──────────────────────────┘   └──────────────────────────────────────┘
```

## Who owns what

| Concern | Owner | Notes |
|---|---|---|
| Public API, argument validation, chroot prefixing | `kazoo/client.py` (`*_async` methods) | Validate user input here. The connection loop assumes requests serialize cleanly (see [pitfalls.md](pitfalls.md)). |
| Request admission | `KazooClient._call` | Fast-path `state.accepts_requests`, enqueue, post-check state, `wake()`. See [concurrency.md](concurrency.md). |
| Session lifecycle rules | `statemachine.transition` | Every lifecycle decision is a `case` arm here. No I/O. |
| Effect execution | `KazooClient._execute_effect`, which delegates transport effects to `ConnectionHandler.execute_effect` | Client side: logging, listener queueing, connect result, deferred request failure draining, watcher reset, session reset. |
| Request queue, in-flight FIFO, xids | `session.RequestManager` | `queue` (not sent), `pending` (positive xids, FIFO), `auth_pending` (xid −4, separate because the server answers Auth out of band). |
| Watch registration and dispatch | `session.WatcherManager` + `PacketRouter.read_watch_event` | Lock-protected watcher maps (`handler.lock_object()`); watchers are registered on a successful *reply*, not when the request is sent. |
| Reply validation and routing | `session.PacketRouter.process_packet` | Rejects packets that are illegal in the current state with `ConnectionDropped`. |
| Mapping I/O exceptions to events | `session._exception_to_event` | The only place that decides reconnect vs. terminal for loop exceptions. |
| Sockets, selector, wakeup, timeouts, heartbeats | `ConnectionHandler` | Single owner, the connection routine. Grouped into slotted `_TransportState`, `_SessionTimers`, `_IOState`, and `_LoopState` containers. |
| Framing, wire encode/decode, reply size cap | `framing.py` (`FrameDecoder`, `JUTE_MAX_BUFFER`, `encode_request*`), `serialization.py` packets | Sans-I/O: the connection feeds bytes and pops `ServerPacket`s. |
| SASL negotiation | `sasl.SASLConfig` / `SASLExchange` (sans-I/O), driven by `ConnectionHandler._start_sasl/_step_sasl` | |
| TLS context | `tls.TLSConfig` / `build_ssl_context` / `SSLContextCache` | The cache is keyed on config plus file `(mtime_ns, inode, size)` so rotated certs are picked up. |
| Concurrency primitives | `kazoo/handlers/*` behind `kazoo.interfaces.IHandler` | Core code must not import `threading`/`gevent` primitives directly. |
| Retry/backoff | `kazoo/retry.KazooRetry` | The connection loop uses a copy whose `interrupt` checks `_is_terminal`. |
| Public enums and event types | `kazoo/protocol/states.py` (`KazooState`, `KeeperState`, `WatchedEvent`, `Callback`, …) | The client-facing ones are public through their re-export in `kazoo.client.__all__`; `kazoo.protocol.states` itself is internal. |
| Error code → exception | `kazoo/exceptions.py` (`EXCEPTIONS`, `_error_for_code`) | |

## Layering rules

- `statemachine.py` imports only data types (`Connect` from serialization, enums, exceptions). It must never import `connection.py`, `client.py`, or handlers.
- `session.py` may import `statemachine` and `serialization`, but no sockets or handlers. It takes callables such as `get_state`, `emit_event`, and `dispatch_watch` through its constructor (and avoids eagerly binding mockable methods on `ConnectionHandler`).
- `connection.py` exports only `ConnectionHandler` and `RWPinger`; internal session helpers live in `session.py` and framing lives in `framing.py`.
- Recipes (`kazoo/recipe/`) should use the public client API (currently `TreeCache` reads `client._watcher_manager.data_watchers`/`child_watchers`). Treat any new dependency on client privates as a compatibility liability.

## Data flow in one paragraph

A user call builds a request packet, and `_call` enqueues it on `RequestManager.queue` and writes a byte to the wakeup socketpair. `zk_loop` → `_poll_step` sees the queue (or the wakeup) and `_send_request` pops a batch under one lock (`pop_queued_batch`) and coalesces queued requests into ≤ 64 KiB batches written via `_flush_write_buf` (non-blocking, with selector `EVENT_WRITE` fallback). Each request is moved to `pending` with a fresh xid. Replies are `recv_into`'d straight into `FrameDecoder`'s buffer. `pop_packet` frames and decodes them (matching each reply against the head of `pending`) and hands a `ServerPacket` to `PacketRouter`, which resolves the `async_object`, updates watchers, or emits a state-machine event. In the steady state, data-plane replies and heartbeats never go through `transition()`. Only lifecycle packets (connect, auth, SASL, close) and drops emit events.
