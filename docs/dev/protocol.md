# Wire Protocol, Framing & Packet Routing

This guide covers `kazoo/protocol/serialization.py` (jute wire packets), `kazoo/protocol/framing.py` (`FrameDecoder`, `JUTE_MAX_BUFFER`, and `encode_request*`), and the routing in `kazoo/protocol/session.py`. The buffer math and diagrams are in [design.md §5](design.md#5-wire-framing-serialization--memory-model-kazooprotocolframing--serialization).

## Jute encoding rules (must stay byte-compatible)

- Every frame is a 4-byte big-endian length followed by the payload. Requests carry `[xid:i32][type:i32][body]`. The initial `Connect` request has no xid or type.
- Strings: `_write_string_into` writes **−1 for both `None` and `""`**. This is a longstanding kazoo quirk (real jute writes 0 for `""`). Do not "fix" it without a compatibility plan.
- Buffers: −1 for `None`, 0 for `b""`.
- Multi/transaction: one `"!iBi"` header `(type, done=0, err=-1)` per op, terminated by `(-1, 1, -1)`.
- Request bytes must stay identical to `next`'s. When you change a serializer, compare its output against `git show next:kazoo/protocol/serialization.py` for the affected request types.
- Packets use `@_packet`, which is `@dataclass(slots=True)` under `@dataclass_transform(frozen_default=True)`. Type checkers treat them as frozen, but at runtime they are mutable and unhashable to avoid frozen `__setattr__` overhead. Don't rely on hashing them.
- Every `deserialize(buffer, offset)` returns `(value, end_offset)`. Decoders check that `end_offset` equals the frame size exactly.
- Bounds-check Jute sequence `count` against remaining bytes (`count * min_element_bytes <= len(buffer) - offset`) before looping so corrupt frames fail fast with `MarshallingError` instead of allocating objects until EOF.
- Error replies (`err != 0`) are not guaranteed to be bodyless 16-byte frames: ZooKeeper 3.5–3.9+ sends `ReplyHeader` (16 B) + `SetSASLResponse(null)` (4 B `-1`) = 20 B on SASL errors. Unless the wire spec guarantees a header-only frame (`PING`/`AUTH`), accept `size >= 16` when `err != 0` and ignore trailing bytes.

## Xids and in-flight bookkeeping

| xid | Meaning | Where it's tracked |
|---|---|---|
| > 0 | Normal requests, and SASL tokens (shared counter, `RequestManager.next_xid`, 31-bit wrap) | `RequestManager.pending` (strict FIFO) |
| 0 (`CONNECT`) | Connect reply. Its first body field, `protocol_version` (= 0), lands where the xid would be | Not tracked. Only legal in `Handshaking` |
| −1 (`WATCH`) | Watch notification | `WatcherManager` |
| −2 (`PING`) | Heartbeat reply | `ConnectionHandler._timers.ping_sent_at` |
| −4 (`AUTH`) | Auth reply | `RequestManager.auth_pending`. It is separate from `pending` because the server answers Auth out of order relative to pipelined requests |

- `FrameDecoder` matches every positive-xid reply against the head of `pending`. On a mismatch it fails that request with `RuntimeError` and raises `ConnectionDropped` so the connection drops and reconnects cleanly.
- A SASL reply is recognized because the pending head is a `SASL` request. There are no "is SASL" or "is connect" flags.
- `SetWatches` (xid −8) is not implemented, so watchers are reset, not restored, on reconnect (`InvalidateWatchers` on suspend).

## `FrameDecoder` contract

- **Sans-I/O.** The caller loops: `get_buffer()` → `sock.recv_into(buf)` → `buffer_updated(n)` → `pop_packet()` until it returns `None` and the socket would block. `frame_ready` lets `_poll_step` drain buffered frames without another `select()`.
- **Buffer.** It is allocated lazily at `min(capacity, READ_WINDOW + MOVE_MAX)` (320 KiB) and grows to at most `READ_WINDOW + 4 + max_buffer + REPLY_OVERHEAD`. Live bytes are compacted to offset 0 when the buffer grows or the space ahead runs short. It shrinks back after `_SHRINK_HYSTERESIS` (32) consecutive small frames that leave the buffer empty, and also on `reset()`. `release()` frees it entirely on `close()`.
- **Invariant:** an incomplete frame always starts below `READ_WINDOW`, so any legal frame fits contiguously once the buffer has grown. Resizing replaces the `bytearray` (it never resizes in place), so a live `memoryview` slice can never trigger `BufferError`.
- **Reply size cap.** `max_buffer` (default `JUTE_MAX_BUFFER = 0xFFFFF`) plus `REPLY_OVERHEAD = 88`.
  - An oversize reply to a normal request fails *that request* with `ReplyTooLargeError`. The rest of the frame is skipped and the session continues.
  - An oversize control frame (xid ≤ 0) or SASL reply raises `ConnectionDropped`.
  - `KazooClient(max_buffer=...)` must match the server's `jute.maxbuffer`.
- **Corruption policy.** Anything that desynchronizes the stream (a length below 16, an unknown reserved xid, an unexpected reply with nothing pending, a malformed connect/watch/SASL frame) raises `ConnectionDropped` → reconnect. A normal reply that doesn't decode but whose boundary is known becomes `ResponsePacket(error=...)`. That request fails with `MarshallingError`, and the session stays up.

## Routing (`PacketRouter.process_packet`)

Each packet type is legal only in certain states. Anything else raises `ConnectionDropped`.

| Packet | Legal in | Result |
|---|---|---|
| `Connect` | `Handshaking` | `ConnectResponseReceived` |
| `PingResponse` | connected (`Connected` / `Closing`) | clears `_timers.ping_sent_at` (no state-machine event) |
| `AuthResponse` | connected, or `Authenticating(INITIAL_AUTH)` | `AuthPacketCompleted` / `AuthFailedEvent`. Transient codes (`ConnectionLoss`, `OperationTimeout`, `SessionMoved`, `Throttled`) → `ConnectionDropped`. `SessionExpiredError` is re-raised |
| `SASLResponse` | `Authenticating(SASL)` | `SASLChallengeReceived`, with the same error triage as Auth |
| `WatchPacket` | connected | watcher dispatch (skipped once the client is terminal) |
| `ResponsePacket` | connected | resolves `async_object`, registers watchers on success, and `Close` → `SessionClosedEvent` |

`Exists` + `NoNodeError` resolves to `None` rather than raising. Transaction results are unchrooted through `Transaction.unchroot`.

## Loop exceptions → events (`session._exception_to_event`)

| Exception | Event | Effect on the loop |
|---|---|---|
| `KazooTimeoutError`, `OSError`, `ConnectionDropped` | `ConnectionLostEvent` | retry with backoff (`Suspended` or `Connecting`) |
| `AuthFailedError`, `SASLException`, `SessionClosedRequireSaslError` | `AuthFailedEvent` | stop connecting (terminal `AuthFailed`) |
| `SessionExpiredError` | `SessionExpiredEvent` | reset the retry counter, reconnect with a new session |
| `RWServerAvailable` | `RWServerFoundEvent` | reconnect to the read-write server that was found |
| anything else | — | logged as "Unhandled exception in connection loop". `zk_loop` dies and the client goes to `LOST` permanently. **Avoid this.** |

When adding a failure mode, choose its row on purpose. If it means "the stream or socket is broken", raise `ConnectionDropped`.
