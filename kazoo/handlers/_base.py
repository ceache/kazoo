"""Shared lifecycle base for sequential callback handlers."""

from __future__ import annotations

import atexit
import functools
import logging
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, cast

from kazoo.handlers import utils

if TYPE_CHECKING:
    import ssl
    from types import ModuleType

    from kazoo.interfaces import Event, Lockable, Socket, SpawnedFunc
    from kazoo.protocol.states import Callback

log = logging.getLogger(__name__)

# Sentinel placed on worker queues to signal shutdown.
_STOP = object()


class _SequentialHandlerBase:
    """Shared base class for sequential two-queue callback handlers.

    Subclasses provide ``_socket_module``, ``queue_impl``, ``event_object()``,
    ``lock_object()``, ``spawn()``, and ``_current_worker()``, and may
    override ``_spawn_worker()``, ``_join_worker()``, or ``yield_control()``
    when backend-specific behavior is needed.
    """

    _socket_module: ClassVar[ModuleType]
    queue_impl: Any

    def __init__(self) -> None:
        self.callback_queue: Any = self._make_internal_queue()
        self.completion_queue: Any = self._make_internal_queue()
        self._running = False
        self._stopping = False
        self._stop_done: Event | None = None
        self._state_change: Lockable = self.lock_object()
        self._workers: list[Any] = []

    def _make_internal_queue(self) -> Any:
        return self.queue_impl()

    def event_object(self) -> Event:
        raise NotImplementedError

    def lock_object(self) -> Lockable:
        raise NotImplementedError

    def spawn(self, func: SpawnedFunc, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError

    def _spawn_worker(self, target: Callable[[], None]) -> Any:
        return self.spawn(target)

    def _join_worker(self, worker: Any) -> None:
        worker.join()

    def _current_worker(self) -> Any:
        raise NotImplementedError

    def yield_control(self) -> None:
        return

    def getaddrinfo(
        self,
        host: str | bytes | None,
        port: str | bytes | int | None,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> list[Any]:
        return cast(
            "list[Any]",
            self._socket_module.getaddrinfo(
                host, port, family, type, proto, flags
            ),
        )

    def create_connection(
        self,
        address: tuple[str, str | int],
        timeout: float | None = None,
        ssl_context: ssl.SSLContext | None = None,
        server_hostname: str | None = None,
    ) -> Socket:
        return utils.create_tcp_connection(
            self._socket_module,
            address,
            timeout=timeout,
            ssl_context=ssl_context,
            server_hostname=server_hostname,
        )

    def create_socket_pair(self) -> tuple[Socket, Socket]:
        return utils.create_socket_pair(self._socket_module)

    @property
    def running(self) -> bool:
        return self._running

    def in_worker(self) -> bool:
        """Return whether the caller runs on one of this handler's workers."""
        with self._state_change:
            return self._current_worker() in self._workers

    def _enqueue_completions(
        self,
        async_result: Any,
        callbacks: Sequence[Callable[[Any], Any]],
    ) -> bool:
        """Atomically enqueue all *callbacks* onto ``completion_queue``.

        Synchronizes with :meth:`stop` under a single ``_state_change`` lock
        acquisition so either all callbacks precede the shutdown sentinel or
        none are enqueued (returning ``False`` for inline execution in order).
        """
        with self._state_change:
            if not self._running:
                return False
            put = self.completion_queue.put
            for callback in callbacks:
                put(functools.partial(callback, async_result))
            return True

    def _drain_queue(
        self, work_queue: Any, stop_done: Event | None = None
    ) -> None:
        while True:
            func = work_queue.get()
            if func is _STOP:
                break
            try:
                func()
            except Exception:
                log.exception("Exception in worker queue")
            finally:
                del func  # release before possible idle
            if stop_done is not None and stop_done.is_set():
                break
            if not work_queue.empty():
                self.yield_control()

    def _create_worker(self, work_queue: Any, stop_done: Event) -> Any:
        def _worker() -> None:
            self._drain_queue(work_queue, stop_done)

        return self._spawn_worker(_worker)

    def _finish_stop(
        self, stop_done: Event, *, unregister_atexit: bool
    ) -> None:
        try:
            with self._state_change:
                try:
                    self.callback_queue = self._make_internal_queue()
                    self.completion_queue = self._make_internal_queue()
                    if unregister_atexit:
                        atexit.unregister(self.stop)
                finally:
                    self._workers.clear()
                    self._stopping = False
                    self._stop_done = None
        finally:
            stop_done.set()

    def start(self) -> None:
        """Start the callback and completion worker routines."""
        while True:
            stop_done_to_wait: Event | None = None
            rollback_workers: list[Any] = []
            rollback_done: Event | None = None
            spawn_exc: BaseException | None = None

            with self._state_change:
                if self._stopping:
                    if self._current_worker() in self._workers:
                        # stop() is joining this worker; waiting for it to
                        # finish would deadlock both.
                        raise RuntimeError(
                            f"{type(self).__name__}.start() called from its "
                            "own worker while it is stopping"
                        )
                    stop_done_to_wait = self._stop_done
                elif self._running:
                    return
                else:
                    # Allocate the generation's stop_done event before spawning
                    # so neither stop() nor rollback can fail mid-transition
                    # and self-stopped workers exit immediately after func().
                    gen_stop_done = self.event_object()
                    # Spawn one worker for completion callbacks and one for
                    # watch callbacks so watch callbacks cannot block async
                    # completions.
                    spawned: list[tuple[Any, Any]] = []
                    try:
                        for work_queue in (
                            self.completion_queue,
                            self.callback_queue,
                        ):
                            worker = self._create_worker(
                                work_queue, gen_stop_done
                            )
                            spawned.append((worker, work_queue))
                    except BaseException as exc:
                        if not spawned:
                            raise
                        spawn_exc = exc
                        rollback_workers = [w for w, _ in spawned]
                        self._workers.extend(rollback_workers)
                        self._stopping = True
                        rollback_done = gen_stop_done
                        self._stop_done = rollback_done
                        for _worker, work_queue in spawned:
                            work_queue.put(_STOP)
                    else:
                        self._workers.extend(w for w, _ in spawned)
                        self._stop_done = gen_stop_done
                        self._running = True
                        atexit.register(self.stop)
                        return

            if stop_done_to_wait is not None:
                stop_done_to_wait.wait()
                continue

            assert rollback_done is not None and spawn_exc is not None
            try:
                current = self._current_worker()
                for worker in rollback_workers:
                    if worker is not current:
                        self._join_worker(worker)
            finally:
                self._finish_stop(rollback_done, unregister_atexit=False)
            raise spawn_exc

    def stop(self) -> None:
        """Stop all worker routines and clear both queues."""
        stop_done_to_wait: Event | None = None
        worker_queues: list[tuple[Any, Any]] = []
        stop_done: Event | None = None

        with self._state_change:
            if self._stopping:
                if self._current_worker() in self._workers:
                    log.warning(
                        "Skipping re-entrant stop() from worker in %s",
                        type(self).__name__,
                    )
                    return
                stop_done_to_wait = self._stop_done
            elif not self._running:
                return
            else:
                stop_done = self._stop_done
                assert stop_done is not None
                queues = (self.completion_queue, self.callback_queue)
                worker_queues = list(zip(self._workers, queues, strict=True))
                for work_queue in queues:
                    work_queue.put(_STOP)
                self._stopping = True
                self._running = False

        if stop_done_to_wait is not None:
            stop_done_to_wait.wait()
            return

        assert stop_done is not None
        try:
            current = self._current_worker()
            for worker, work_queue in worker_queues:
                if worker is current:
                    log.warning(
                        "Skipping self-join of current worker in %s.stop(); "
                        "draining its queue inline",
                        type(self).__name__,
                    )
                    self._drain_queue(work_queue)
                    continue
                self._join_worker(worker)
        finally:
            self._finish_stop(stop_done, unregister_atexit=True)

    def dispatch_callback(self, callback: Callback) -> None:
        """Dispatch a watch or state callback onto ``callback_queue``.

        Synchronizes with :meth:`stop` like :meth:`_enqueue_completions`. A
        callback dispatched while stopped is dropped: no worker would run it
        on the old queue, and on the new one it would fire in a later
        session.
        """
        with self._state_change:
            if self._running:
                item = (
                    functools.partial(callback.func, *callback.args)
                    if callback.args
                    else callback.func
                )
                self.callback_queue.put(item)
                return
        log.debug(
            "Dropping %s callback: %s is stopped",
            callback.type,
            type(self).__name__,
        )
