# Testing

## Layout

| Path | What it covers | Needs |
|---|---|---|
| `kazoo/tests/unit/` | Pure transitions, `FrameDecoder`, serializers, `ConnectionHandler` with fake sockets and selectors, client admission and lifecycle, handlers, TLS, SASL config, security types | Nothing. Runs in seconds |
| `kazoo/tests/integ/` | The real client against a real 3-node ZooKeeper ensemble: recipes, auth, SASL, TLS, read-only, reconnects, handler suites | A `docker compose` v2 CLI and a running daemon |
| `kazoo/testing/` | Docker-compose ZooKeeper harness: `ZkEnsemble`, compose files, pytest fixtures (`zkensemble`, `zkclient`, `zkchroot`, `zksuperadmin_client`); public API status undecided (see [compatibility.md](compatibility.md)) | Keep `docs/testing.rst` and `CHANGES.md` in sync when changing harness behavior |

`docs/testing.rst` is the user-facing reference for the harness.

## Running

```bash
.venv/bin/pytest -q kazoo/tests/unit                         # fast inner loop
.venv/bin/pytest -q kazoo/tests/unit/test_statemachine.py -k close
.venv/bin/pytest -q kazoo/tests/integ                        # plain auth, standard features, ZK 3.9.5
.venv/bin/pytest -q kazoo/tests/integ --zk-version 3.8.6 --zk-auth tls
.venv/bin/pytest -q kazoo/tests/integ --zk-auth sasl_gssapi --zk-features readonly
tox                                                          # full matrix: ruff, mypy, gevent, eventlet, sasl, docs, pypy3
```

- **Axes:** `--zk-version`, `--zk-auth` (`plain`, `digest`, `sasl_digest`, `sasl_gssapi`, `tls`), `--zk-features` (`standard`, `ttl`, `readonly`, `reconfig`, `capture`). Each one also reads `KAZOO_TESTING_ZK_*` environment variables. Note that the `readonly` feature sets `localSessionsEnabled=true` in `zoo.cfg` so a partitioned node can serve read-only clients; under local sessions, clients without ephemeral nodes receive node-local sessions that expire on peer failover or node restart, so integration tests that assert session recovery without ephemeral nodes must carry `@pytest.mark.zk_features(skip=["readonly"])`.
- **CI** (`.github/workflows/testing.yml`):
  - The `validate` job runs `tox -e ruff,mypy`.
  - The test job runs unit and integration tests on Python 3.10–3.14 and PyPy × ZK 3.7.2/3.8.6/3.9.5 on the plain axis.
  - The auth and feature axes run on the newest Python.
  - A Windows sanity job runs on Python 3.12 and ZK 3.9.5.
  - gevent is installed on CPython only. eventlet only on 3.10–3.12, so eventlet never runs on the TLS/SASL axes.
- **CI Docker caches:** key each cache on the image version and on a hash of the Dockerfiles it builds from. Don't add broad `restore-keys` prefixes: a miss would then load a different ZooKeeper version and test against the wrong server.
- **Container teardown:** PID-1 `sleep` containers ignore `SIGTERM` and stall `docker compose down` for the full 10s grace period; set `init: true` on any compose service whose entrypoint sleeps as PID 1.
- Greenlet handler suites (`test_gevent_handler.py`, `test_eventlet_handler.py`) skip when the extra isn't installed. Install `.[gevent]`/`.[eventlet]` locally before claiming handler parity.

## Conventions in the unit suite

- **State machine:** call `transition(state, event)` directly and assert on the returned state and the exact effect tuple. Every new transition arm needs a test, including the `Closing` and read-only (`Connected(read_only=True)`) variants.
- **Connection handler:** `test_connection.py` builds a mock client (`_make_mock_client`) and attaches a fake selector (`_attach_fake_selector`). Never patch stdlib `time.monotonic`/`time.sleep` globally (that breaks `pytest-timeout`, logging, and background threads); scope time patches to the test thread with `patch_module_time` in `kazoo/tests/unit/_helpers.py` (or `_patch_connection_monotonic` in `test_connection.py`) and patch jitter through the `patch_connection_random` fixture. Reuse these helpers instead of writing new ones. With strict `ConnectionHandler.__slots__`, patch methods on the class (`patch.object(ConnectionHandler, ...)`) rather than on instances — and avoid eagerly binding mockable methods in `__init__` (e.g., on `PacketRouter`) because that bypasses class-level patching.
- **`FrameDecoder`:** feed byte strings that match the wire layout exactly, including split reads, coalesced frames, and frames exactly at `READ_WINDOW`/`MOVE_MAX` boundaries.
- **Concurrency races:** reproduce them deterministically, for example by holding `client._state_machine.locked()` or by driving transitions between two steps. Don't rely on `sleep`. For handler races, reuse `_DelayedLock` and the bounded `_wait_until` in `test_handlers.py`. When a test waits on an unsynchronized flag such as `not h.running` and then touches handler internals directly (for example pushing onto `old_cb_q`), synchronize on `with h._state_change:` afterwards so `stop()` has released the lock before the test acts.
- **Windows portability:** on Windows, `sock.fileno()` returns a WinSock `SOCKET` handle rather than a CRT file descriptor, so `os.get_inheritable(sock.fileno())` raises `EBADF`; use `sock.get_inheritable()` instead. The Windows CI job also talks to a WSL2 Docker daemon via `DOCKER_HOST`, so `fixtures.docker_env` translates `KAZOO_TESTING_ZK_WORK_DIR` through `common._daemon_mount_path(tmp_path)` (`/mnt/<drive>/...`) — assert against `_daemon_mount_path(tmp_path)` rather than raw `tmp_path.as_posix()`.
- **Subprocesses:** launch Python with `sys.executable`, never a bare `python3`, so tests run under the interpreter tox or CI selected.
- No fixed sleeps in new tests. Integration tests poll with the client handler's `sleep_func`, so green handlers yield to the hub. See `_wait_until` in `kazoo/tests/integ/test_client.py`.

## What a good test here looks like

- It asserts observable behavior (state, effects, the exception on an `AsyncResult`, bytes on the wire), not private call order.
- It asserts the **specific** expected exception — wide `pytest.raises` clauses (such as accepting `KazooTimeoutError` as "auth rejected") mask real protocol failures.
- It picks inputs where a plausible wrong implementation fails. Examples: a closing vs. an open `Connected`, a reply split across reads, an oversize frame of exactly `max_payload + 1`, two threads racing `start_async()`.
- It makes runtime assertions rather than relying on type annotations alone: `pyproject.toml` sets `ignore_errors = true` for `kazoo.tests.*`, so type-only tests are invisible to `mypy`.
- When gating an integration test with `@pytest.mark.zk_auth` / `@pytest.mark.zk_features`, verify at least one CI matrix leg in `.github/workflows/testing.yml` actually runs that combination.
- When changing packaging or `kazoo/testing/` assets, inspect the built wheel and sdist explicitly — `tox` imports from the repo checkout via pytest's prepend mode, which hides missing `package-data`.
- A bug fix comes with one regression test that fails without the fix.
- Wire-format changes are compared against `next`'s bytes.
