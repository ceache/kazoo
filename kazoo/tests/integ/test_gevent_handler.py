from __future__ import annotations

import functools
import sys
from typing import TYPE_CHECKING, Any

import pytest

from kazoo.exceptions import NoNodeError
from kazoo.protocol.states import ZnodeStat
from kazoo.testing import common as testing_common
from kazoo.tests.integ import test_client

if TYPE_CHECKING:
    from kazoo.client import KazooClient


def _require_gevent() -> None:
    try:
        import gevent  # noqa: F401
    except ImportError:
        pytest.skip("gevent not available.")


def _make_gevent_handler() -> Any:
    from kazoo.handlers.gevent import SequentialGeventHandler

    return SequentialGeventHandler()


# The zkclient fixture is shadowed for this module so every test (including
# those inherited from kazoo.tests.integ.test_client.TestClient) talks to the
# ensemble through a gevent-handler client (handler-specific).
@pytest.fixture
def zkclient(zkensemble: Any, zkchroot: str) -> Any:
    # Guard against fixture-ordering: inherited autouse set-up fixtures (e.g.
    # TestKazooLock._setup) pull in ``zkclient`` before the class-level
    # `_skip_without_gevent` autouse fixture runs.
    _require_gevent()
    client = zkensemble.get_client(handler=_make_gevent_handler())
    client.harness_expire_session = functools.partial(
        zkensemble.expire_session,
        client=client,
        event_factory=client.handler.event_object,
    )
    try:
        client.start()
        client.ensure_path(zkchroot)
        client.chroot = zkchroot
        yield client
    finally:
        testing_common._close_client(client)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
class TestBasicGeventClient:
    @pytest.fixture(autouse=True)
    def _skip_without_gevent(self) -> None:
        _require_gevent()

    def test_start(self, zkclient: KazooClient) -> None:
        assert zkclient.state == "CONNECTED"

    def test_start_stop_double(self, zkclient: KazooClient) -> None:
        assert zkclient.state == "CONNECTED"
        zkclient.handler.start()
        zkclient.handler.stop()

    def test_basic_commands(self, zkclient: KazooClient) -> None:
        assert zkclient.state == "CONNECTED"
        zkclient.create("/anode", b"fred")
        assert zkclient.get("/anode")[0] == b"fred"
        assert zkclient.delete("/anode")
        assert zkclient.exists("/anode") is None

    def test_failures(self, zkclient: KazooClient) -> None:
        with pytest.raises(NoNodeError):
            zkclient.get("/none")

    def test_data_watcher(self, zkclient: KazooClient) -> None:
        zkclient.ensure_path("/some/node")
        from gevent.event import Event

        ev = Event()

        @zkclient.DataWatch("/some/node")
        def changed(d: bytes | None, stat: ZnodeStat | None) -> bool | None:
            ev.set()
            return None

        assert ev.wait(timeout=15.0)
        ev.clear()
        zkclient.set("/some/node", b"newvalue")
        assert ev.wait(timeout=15.0)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
class TestGeventClient(test_client.TestClient):
    @pytest.fixture(autouse=True)
    def _skip_without_gevent(self) -> None:
        _require_gevent()

    def _makeOne(self, *args: Any) -> Any:
        return _make_gevent_handler()
