"""One shared, non-prompting probe loop per host for the status bar."""

from __future__ import annotations

import types

import pytest

from sshpilot import host_status_monitor as module
from sshpilot.api.models.host_info import (
    HostInfoProbe,
    HostInfoSnapshot,
    LiveSample,
    MemoryInfo,
)


class _Controller:
    instances = []

    def __init__(self, client) -> None:
        self.calls = []
        self.closed = False
        self.cancelled = []
        _Controller.instances.append(self)

    def start(self, connection_id, probe, on_result, on_error, on_started=None,
              *, interactive=True):
        self.calls.append((probe, interactive, on_result, on_error))

    def cancel(self, probe):
        self.cancelled.append(probe)

    def close(self):
        self.closed = True


class _Window:
    client = object()

    def is_active(self):
        return True

    def connect(self, *_args):
        return 1

    def disconnect(self, *_args):
        pass


@pytest.fixture(autouse=True)
def _glib(monkeypatch):
    timers = {}
    counter = iter(range(1, 10_000))

    def timeout_add(_ms, func, *args):
        tid = next(counter)
        timers[tid] = func
        return tid

    fake = types.SimpleNamespace(
        idle_add=lambda func, *args: func(*args),
        timeout_add=timeout_add,
        timeout_add_seconds=timeout_add,
        source_remove=lambda tid: timers.pop(tid, None),
        get_monotonic_time=lambda: 0,
    )
    monkeypatch.setattr(module, "GLib", fake)
    monkeypatch.setattr(module, "connection_id_for", lambda c: c.id)
    _Controller.instances.clear()
    original = module.HostStatusMonitor.__init__

    def init(self, *args, **kwargs):
        kwargs["controller_factory"] = _Controller
        original(self, *args, **kwargs)

    monkeypatch.setattr(module.HostStatusMonitor, "__init__", init)
    return timers


def _connection(cid="c1"):
    return types.SimpleNamespace(id=cid, nickname=cid)


def _summary(snapshot=None, live=None, failure=None):
    return types.SimpleNamespace(
        snapshot=snapshot, live=live, failure=failure, counters=()
    )


def test_the_status_bar_gather_never_prompts():
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    probe, interactive, *_ = _Controller.instances[0].calls[0]
    assert probe is HostInfoProbe.FULL
    assert interactive is False
    assert monitor.state == monitor.GATHERING


def test_a_gather_then_live_samples_feed_listeners(_glib):
    window = _Window()
    seen = []
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: seen.append(m.state))
    controller = _Controller.instances[0]
    controller.calls[0][2](_summary(snapshot=HostInfoSnapshot(hostname="h")))
    assert monitor.state == monitor.READY
    # The live timer is armed; one tick asks for a LIVE sample.
    tick = next(iter(_glib.values()))
    assert tick() is True
    probe, interactive, on_result, _ = controller.calls[-1]
    assert probe is HostInfoProbe.LIVE
    on_result(_summary(live=LiveSample(memory=MemoryInfo(total_bytes=10, available_bytes=5))))
    assert monitor.payload()["memory"]["text"] == "50%"


def test_an_open_dashboard_feeds_the_bar_instead_of_a_second_probe(_glib):
    window = _Window()
    connection = _connection()
    feed = module.dashboard_feed(window, connection)
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(lambda m: None)
    # No probe at all while the Dashboard is open.
    assert not _Controller.instances or not _Controller.instances[0].calls
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    feed.live(LiveSample(memory=MemoryInfo(total_bytes=4, available_bytes=1)))
    assert monitor.payload()["memory"]["text"] == "75%"
    # Closing the Dashboard hands sampling back to the bar.
    feed.close()
    assert _glib, "the bar resumes its own live timer"


def test_the_monitor_goes_away_when_nothing_uses_it():
    window = _Window()
    connection = _connection()
    monitor = module.acquire_monitor(window, connection)
    listener = lambda m: None  # noqa: E731
    monitor.add_listener(listener)
    monitor.remove_listener(listener)
    module.release_if_idle(window, monitor)
    assert monitor.closed
    assert module.acquire_monitor(window, connection) is not monitor


def test_a_failed_gather_reports_unavailable_and_retries_later(_glib):
    window = _Window()
    seen = []
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: seen.append(m.state))
    _Controller.instances[0].calls[0][3](RuntimeError("boom"))
    assert monitor.state == monitor.UNAVAILABLE
    assert monitor._retry_timer_id in _glib
