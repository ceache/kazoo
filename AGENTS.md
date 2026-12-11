# AGENTS.md — Kazoo

Kazoo is a pure-Python, production ZooKeeper client library: the `KazooClient` API, recipes (locks, elections, caches, queues…), and pluggable concurrency handlers (OS threads, gevent, eventlet). The library is consumed by a large community, so **backward compatibility and handler parity matter as much as correctness**.

This file is the entry point. The detailed guides live in [`docs/dev/`](docs/dev/); read the one that matches your task before changing code in that area.

| Guide | Read it when you… |
|---|---|
| [architecture.md](docs/dev/architecture.md) | need to know which module owns a behavior, or are adding/moving code |
| [concurrency.md](docs/dev/concurrency.md) | touch `client.py`, `connection.py`, the state machine driver, listeners, `start`/`stop`, or anything cross-thread |
| [protocol.md](docs/dev/protocol.md) | touch `serialization.py`, `framing.py`, `FrameDecoder`, xids, packet routing, or error → event mapping |
| [states.md](docs/dev/states.md) | add or change a state, event, effect, or transition (formal catalog) |
| [design.md](docs/dev/design.md) | want the full design narrative (end-to-end flows, buffer math, handler table) |
| [testing.md](docs/dev/testing.md) | write or run tests (unit vs. Docker integration harness) |
| [compatibility.md](docs/dev/compatibility.md) | change anything public, a handler, or supported Python versions, or wonder where the public boundary is |
| [pitfalls.md](docs/dev/pitfalls.md) | are reviewing a change, or before calling a core change done |
| [workflow.md](docs/dev/workflow.md) | commit, update `CHANGES.md`, or wonder which docs are stale |

## Quick commands

Use the repo virtualenv (`.venv`, Python 3.12) for fast local checks; `tox` reproduces CI.

```bash
.venv/bin/ruff check kazoo && .venv/bin/ruff format --check kazoo   # lint + format (line length 79)
.venv/bin/mypy --config-file pyproject.toml kazoo                    # needs .[gevent,eventlet,sasl]; else use tox -e mypy
.venv/bin/pytest -q kazoo/tests/unit                                 # ~seconds, no Docker needed
.venv/bin/pytest -q kazoo/tests/integ                                # needs `docker compose`; see testing.md
tox -e ruff,mypy                                                     # what the CI "validate" job runs
```

## Non-negotiable rules

1. **`transition()` is pure.** `kazoo/protocol/statemachine.py` performs no I/O, reads no clocks, and touches no handler. Behavior goes into a `SideEffect` that `KazooClient._execute_effect` / `ConnectionHandler.execute_effect` executes. `session.py` stays socket-free as well.
2. **All lifecycle state lives in the state machine.** Do not add flags such as `_live`, `_stopped`, or a cached "connected" boolean. Derive it from `client._state_machine.state` (see "No Phantom State" in [states.md](docs/dev/states.md)).
3. **Only the connection routine touches the socket, selector, and `FrameDecoder`.** Effects that run on another thread (for example `CloseSocket` from `stop()`) must check `_is_on_loop_routine()` and otherwise call `wake()`. See [concurrency.md](docs/dev/concurrency.md).
4. **Never block or call user code while holding `_dispatch_lock`.** Request failure completions, state listeners, and connect-result resolution are deferred to `post_dispatch`. Keep it that way.
5. **Every queued request must end up completed.** Any path that enqueues, drains, resets, or removes requests must leave each `async_object` set or failed exactly once. Orphaned `AsyncResult`s hang users forever.
6. **Stream corruption must drop the connection, not kill the loop.** Raise `ConnectionDropped` (which reconnects). Do not let arbitrary exceptions escape `_connect_attempt`, because that permanently stops the client.
7. **Keep the three handlers equivalent.** `threading`, `gevent`, and `eventlet` must behave the same. Use handler primitives (`event_object`, `rlock_object`, `create_selector`, `spawn`, `yield_control`), never `threading`/`time.sleep` directly in core code.
8. **Public API changes go in `CHANGES.md`** (under *Breaking Changes* when applicable). That includes behavior visible through `client.state`, exceptions raised, and the names in `kazoo.client.__all__`. `kazoo.protocol.*` and handler methods are internal; see [compatibility.md](docs/dev/compatibility.md) for the boundary.
9. **Docs follow code.** If you change a transition, an effect, or a buffer rule, update [states.md](docs/dev/states.md) / [design.md](docs/dev/design.md) in the same change. Drift between them has been a recurring review finding.

## Codebase at a glance

```text
kazoo/client.py              KazooClient facade: API, _call(), start/stop, effect routing, listeners
kazoo/protocol/statemachine.py  states, events, effects, pure transition(), StateMachineDriver
kazoo/protocol/connection.py ConnectionHandler: zk_loop, selector I/O, wakeup pipe, effect executor
kazoo/protocol/session.py    RequestManager, WatcherManager, PacketRouter, RW probe schedule
kazoo/protocol/framing.py    FrameDecoder (linear framing buffer + xid decode), JUTE_MAX_BUFFER, encode_request*
kazoo/protocol/serialization.py  jute wire packets and deserializers
kazoo/protocol/{sasl,tls,paths,states}.py  SASL exchange, TLSConfig & SSLContextCache, chroot paths, enums (client-facing ones re-exported by kazoo.client)
kazoo/handlers/              threading / gevent / eventlet runtimes + utils (sockets, AsyncResult)
kazoo/recipe/                high-level recipes built on the public client API
kazoo/testing/               Docker-compose ZooKeeper harness + pytest fixtures (public status undecided)
kazoo/tests/unit|integ       unit tests (no server) / integration tests (real ensemble)
```

The root may also hold untracked local scratch files (review notes, plans) that are not part of the repository. Don't reference them from committed code or docs. The code and `docs/dev/` are the source of truth.
