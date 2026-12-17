"""One shared, non-prompting probe loop per host for the status bar."""

from __future__ import annotations

import functools
import types

import pytest

from sshpilot import host_status_monitor as module
from sshpilot.api.errors import ErrorCode, SshPilotError
from sshpilot.api.models.host_info import (
    HostInfoFailure,
    HostInfoFailureCode,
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
        timers[tid] = functools.partial(func, *args)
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


def test_an_unused_monitor_is_kept_for_a_while_then_goes_away(_glib):
    window = _Window()
    connection = _connection()
    monitor = module.acquire_monitor(window, connection)
    listener = lambda m: None  # noqa: E731
    monitor.add_listener(listener)
    monitor.remove_listener(listener)
    module.release_if_idle(window, monitor)
    assert not monitor.closed
    assert module.acquire_monitor(window, connection) is monitor
    _glib[monitor._linger_timer_id]()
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


def test_a_subscription_failure_retries_instead_of_escaping(_glib, monkeypatch):
    def refuse(self, *args, **kwargs):
        raise RuntimeError("host information events are unavailable")

    monkeypatch.setattr(_Controller, "start", refuse)
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    assert monitor.state == monitor.UNAVAILABLE
    assert monitor._retry_timer_id in _glib


def test_a_subscription_failure_on_a_live_tick_stops_the_timer(_glib, monkeypatch):
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    _Controller.instances[0].calls[0][2](_summary(snapshot=HostInfoSnapshot(hostname="h")))
    tick = _glib[monitor._live_timer_id]

    def refuse(self, *args, **kwargs):
        raise RuntimeError("host information events are unavailable")

    monkeypatch.setattr(_Controller, "start", refuse)
    assert tick() is False
    assert monitor._live_timer_id == 0
    assert monitor.state == monitor.UNAVAILABLE
    assert monitor._retry_timer_id in _glib


def test_a_failed_refresh_does_not_show_old_readings_as_current(_glib):
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    controller = _Controller.instances[0]
    controller.calls[0][2](_summary(snapshot=HostInfoSnapshot(hostname="h")))
    _glib[monitor._live_timer_id]()
    controller.calls[-1][2](
        _summary(live=LiveSample(memory=MemoryInfo(total_bytes=10, available_bytes=5)))
    )
    assert monitor.payload()["memory"]["text"] == "50%"
    # The periodic full refresh fails.
    monitor._start_full()
    controller.calls[-1][3](RuntimeError("boom"))
    assert monitor.state == monitor.UNAVAILABLE
    assert monitor._live_timer_id == 0
    assert monitor._snapshot is None and monitor._sample is None
    assert monitor._retry_timer_id in _glib


def test_a_failed_dashboard_gather_hands_probing_back_to_the_bar(_glib):
    window = _Window()
    connection = _connection()
    feed = module.dashboard_feed(window, connection)
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(lambda m: None)
    assert not _Controller.instances or not _Controller.instances[0].calls
    feed.failed()
    # The bar gathers on its own again instead of waiting on the Dashboard.
    probe, interactive, *_ = _Controller.instances[0].calls[-1]
    assert probe is HostInfoProbe.FULL and interactive is False
    # A later successful Dashboard gather (Refresh) takes over again.
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    assert monitor._feeders == 1
    assert monitor.state == monitor.READY
    feed.close()
    assert monitor._feeders == 0


def _leave(window, monitor, listener):
    monitor.remove_listener(listener)
    module.release_if_idle(window, monitor)


def test_returning_to_a_tab_shows_its_readings_without_a_new_gather(_glib):
    window = _Window()
    connection = _connection()
    listener = lambda m: None  # noqa: E731
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(listener)
    controller = _Controller.instances[0]
    controller.calls[0][2](_summary(snapshot=HostInfoSnapshot(hostname="h")))
    _leave(window, monitor, listener)
    assert controller.closed and monitor._live_timer_id == 0

    back = module.acquire_monitor(window, connection)
    back.add_listener(listener)
    assert back.state == back.READY
    assert back._linger_timer_id == 0 and back._live_timer_id in _glib
    assert sum(len(c.calls) for c in _Controller.instances) == 1


def test_a_gather_under_way_survives_a_quick_tab_switch(_glib):
    window = _Window()
    connection = _connection()
    listener = lambda m: None  # noqa: E731
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(listener)
    _leave(window, monitor, listener)
    _Controller.instances[0].calls[0][2](
        _summary(snapshot=HostInfoSnapshot(hostname="h"))
    )
    assert monitor.state == monitor.READY
    assert monitor._live_timer_id == 0, "nothing is sampled while nobody looks"


def test_switching_tabs_does_not_retry_a_failed_host_early(_glib, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(module, "_clock", lambda: now[0])
    window = _Window()
    connection = _connection()
    listener = lambda m: None  # noqa: E731
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(listener)
    _Controller.instances[0].calls[0][3](RuntimeError("no password"))
    for _ in range(5):
        _leave(window, monitor, listener)
        now[0] += 1
        module.acquire_monitor(window, connection).add_listener(listener)
    assert sum(len(c.calls) for c in _Controller.instances) == 1
    assert monitor._retry_timer_id in _glib

    _leave(window, monitor, listener)
    now[0] += module.RETRY_SECONDS
    module.acquire_monitor(window, connection).add_listener(listener)
    assert sum(len(c.calls) for c in _Controller.instances) == 2


def test_a_daemon_that_cannot_sample_here_is_not_asked_again(_glib):
    window = _Window()
    connection = _connection()
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(lambda m: None)
    refusal = SshPilotError(ErrorCode.UNSUPPORTED_CAPABILITY, "no multiplexing")
    _Controller.instances[0].calls[0][3](refusal)
    assert monitor.state == monitor.UNSUPPORTED
    assert monitor._retry_timer_id == 0

    # A Dashboard still feeds it; closing that ends the readings again.
    feed = module.dashboard_feed(window, connection)
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    assert monitor.state == monitor.READY
    feed.close()
    _glib[monitor._live_timer_id]()
    _Controller.instances[-1].calls[-1][3](refusal)
    assert monitor.state == monitor.UNSUPPORTED
    assert monitor._live_timer_id == 0


def test_closing_the_window_closes_kept_monitors():
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    listener = lambda m: None  # noqa: E731
    monitor.add_listener(listener)
    _leave(window, monitor, listener)
    module.close_all(window)
    assert monitor.closed and _Controller.instances[0].closed

def test_a_live_sample_that_never_returns_does_not_freeze_the_bar(_glib, monkeypatch):
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    _Controller.instances[0].calls[0][2](_summary(snapshot=HostInfoSnapshot(hostname="h")))
    tick = _glib[monitor._live_timer_id]

    def busy(self, *args, **kwargs):
        raise module.HostInfoProbeBusy("live")

    monkeypatch.setattr(_Controller, "start", busy)
    for _ in range(module.MAX_LIVE_STALLS - 1):
        assert tick() is True
    assert monitor.state == monitor.READY
    assert tick() is False
    assert monitor.state == monitor.UNAVAILABLE
    assert _Controller.instances[0].closed


def test_a_dashboard_opening_mid_gather_drops_the_bars_own_result(_glib):
    window = _Window()
    connection = _connection()
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(lambda m: None)
    controller = _Controller.instances[0]
    late_full = controller.calls[0][2]
    feed = module.dashboard_feed(window, connection)
    assert controller.closed
    feed.snapshot(HostInfoSnapshot(hostname="dashboard"))
    late_full(_summary(snapshot=HostInfoSnapshot(hostname="stale")))
    assert monitor._snapshot.hostname == "dashboard"
    feed.close()


def test_a_dashboard_whose_live_samples_keep_failing_frees_the_bar(_glib):
    window = _Window()
    connection = _connection()
    feed = module.dashboard_feed(window, connection)
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(lambda m: None)
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    for _ in range(module.MAX_LIVE_FAILURES):
        feed.live_failed()
    assert monitor._feeders == 0
    assert monitor._snapshot is None
    probe, interactive, *_ = _Controller.instances[-1].calls[-1]
    assert probe is HostInfoProbe.FULL and interactive is False
    # A stray sample does not take the bar back; only a fresh snapshot does.
    feed.live(LiveSample(memory=MemoryInfo(total_bytes=4, available_bytes=1)))
    assert monitor._feeders == 0
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    assert monitor._feeders == 1
    feed.close()


def test_a_detached_feed_reattaches_to_the_current_monitor(_glib):
    window = _Window()
    connection = _connection()
    feed = module.dashboard_feed(window, connection)
    first = module.acquire_monitor(window, connection)
    feed.failed()
    module.release_if_idle(window, first)
    _glib[first._linger_timer_id]()
    assert first.closed
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    current = module.acquire_monitor(window, connection)
    assert current is not first
    assert current._feeders == 1
    feed.close()


def test_a_new_daemon_client_gets_a_new_controller(_glib):
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    first = _Controller.instances[0]
    window.client = object()
    monitor._start_full()
    assert first.closed
    assert len(_Controller.instances) == 2


def test_a_gather_that_never_answers_gives_up(_glib):
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    deadline = _glib[monitor._deadline_timer_id]
    deadline()
    assert monitor.state == monitor.UNAVAILABLE
    assert _Controller.instances[0].closed
    assert monitor._retry_timer_id in _glib


def test_sampling_carries_on_when_the_client_is_replaced_mid_tick(_glib):
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    _Controller.instances[0].calls[0][2](_summary(snapshot=HostInfoSnapshot(hostname="h")))
    timer_id = monitor._live_timer_id
    window.client = object()
    assert _glib[timer_id]() is True
    assert monitor._live_timer_id == timer_id
    assert timer_id in _glib
    assert _Controller.instances[0].closed
    probe, *_ = _Controller.instances[1].calls[-1]
    assert probe is HostInfoProbe.LIVE


def test_a_dashboard_that_goes_quiet_hands_the_bar_back(_glib, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(module, "_clock", lambda: now[0])
    window = _Window()
    connection = _connection()
    feed = module.dashboard_feed(window, connection)
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(lambda m: None)
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    check = _glib[monitor._feed_timer_id]
    now[0] = module.FEED_STALL_SECONDS - 1
    assert check() is True
    assert monitor._feeders == 1
    now[0] = module.FEED_STALL_SECONDS + 1
    assert check() is False
    assert monitor._feeders == 0
    assert monitor._snapshot is None
    probe, interactive, *_ = _Controller.instances[-1].calls[-1]
    assert probe is HostInfoProbe.FULL and interactive is False
    # The dropped feed's late sample is ignored; closing it does not
    # double-count, and a fresh snapshot takes the bar back.
    feed.live(LiveSample(memory=MemoryInfo(total_bytes=4, available_bytes=1)))
    assert monitor._feeders == 0
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    assert monitor._feeders == 1
    feed.close()
    assert monitor._feeders == 0


def test_an_open_dashboard_does_not_leave_disk_and_uptime_stale(_glib, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(module, "_clock", lambda: now[0])
    window = _Window()
    connection = _connection()
    feed = module.dashboard_feed(window, connection)
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(lambda m: None)
    feed.snapshot(HostInfoSnapshot(hostname="old"))
    check = _glib[monitor._feed_timer_id]
    now[0] = module.FULL_REFRESH_SECONDS + 1
    feed.live(LiveSample(memory=MemoryInfo(total_bytes=4, available_bytes=1)))
    assert check() is True
    probe, interactive, on_result, _ = _Controller.instances[-1].calls[-1]
    assert probe is HostInfoProbe.FULL and interactive is False
    on_result(_summary(snapshot=HostInfoSnapshot(
        hostname="new", memory=MemoryInfo(total_bytes=10, available_bytes=1)
    )))
    assert monitor._snapshot.hostname == "new"
    # The Dashboard's samples stay the baseline: a sample that was out
    # while the top-up ran still lands, and memory is not rolled back.
    assert monitor.payload()["memory"]["text"] == "75%"
    feed.live(LiveSample(memory=MemoryInfo(total_bytes=4, available_bytes=2)))
    assert monitor.payload()["memory"]["text"] == "50%"
    assert monitor._feeders == 1
    assert monitor._live_timer_id == 0
    feed.close()


def test_a_full_stranded_on_a_replaced_client_is_retried_at_once(_glib):
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    first = _Controller.instances[0]
    stranded = first.calls[0][2]
    assert monitor._deadline_timer_id
    monitor.check_client()  # same client: nothing to do
    assert len(_Controller.instances) == 1
    window.client = object()
    monitor.check_client()
    assert first.closed
    probe, interactive, *_ = _Controller.instances[1].calls[-1]
    assert probe is HostInfoProbe.FULL and interactive is False
    # The old FULL's late answer is ignored.
    stranded(_summary(snapshot=HostInfoSnapshot(hostname="old")))
    assert monitor._snapshot is None


def test_a_client_replaced_while_a_retry_waits_is_used_at_once(_glib):
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    _glib[monitor._deadline_timer_id]()
    assert monitor.state == monitor.UNAVAILABLE
    assert monitor._retry_timer_id
    window.client = object()
    monitor.check_client()
    assert monitor._retry_timer_id == 0
    probe, interactive, *_ = _Controller.instances[-1].calls[-1]
    assert probe is HostInfoProbe.FULL and interactive is False
    assert len(_Controller.instances) == 2


def test_a_recovered_dashboard_takes_the_bar_back_once_it_has_a_gather(_glib):
    window = _Window()
    connection = _connection()
    feed = module.dashboard_feed(window, connection)
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(lambda m: None)
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    for _ in range(module.MAX_LIVE_FAILURES):
        feed.live_failed()
    assert monitor._feeders == 0
    # The bar gathers on its own; its FULL lands.
    _Controller.instances[-1].calls[-1][2](_summary(snapshot=HostInfoSnapshot(hostname="h")))
    assert monitor.state == monitor.READY
    # The Dashboard samples fine again and takes over without a Refresh.
    feed.live(LiveSample(memory=MemoryInfo(total_bytes=4, available_bytes=1)))
    assert monitor._feeders == 1
    assert monitor._live_timer_id == 0
    assert monitor.payload()["memory"]["text"] == "75%"
    feed.close()


def test_a_dashboard_refresh_supersedes_a_top_up_still_out(_glib, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(module, "_clock", lambda: now[0])
    window = _Window()
    connection = _connection()
    feed = module.dashboard_feed(window, connection)
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(lambda m: None)
    feed.snapshot(HostInfoSnapshot(hostname="old"))
    check = _glib[monitor._feed_timer_id]
    now[0] = module.FULL_REFRESH_SECONDS + 1
    feed.live(LiveSample(memory=MemoryInfo(total_bytes=4, available_bytes=1)))
    check()
    top_up = _Controller.instances[-1].calls[-1][2]
    feed.snapshot(HostInfoSnapshot(hostname="refreshed"))
    top_up(_summary(snapshot=HostInfoSnapshot(hostname="top-up")))
    assert monitor._snapshot.hostname == "refreshed"
    feed.close()


@pytest.mark.parametrize("checked_while_gone", [False, True])
def test_sampling_comes_back_after_the_daemon_client_was_gone(_glib, checked_while_gone):
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    _Controller.instances[0].calls[0][2](
        _summary(snapshot=HostInfoSnapshot(hostname="h"))
    )
    window.client = None
    if checked_while_gone:
        monitor.check_client()
    if monitor._live_timer_id:
        _glib[monitor._live_timer_id]()
    assert monitor.state != monitor.READY, "old readings must not look current"

    monitor.check_client()
    window.client = object()
    monitor.check_client()
    assert len(_Controller.instances) == 2
    probe, _interactive, on_result, _on_error = _Controller.instances[-1].calls[-1]
    assert probe is HostInfoProbe.FULL
    on_result(_summary(snapshot=HostInfoSnapshot(hostname="h")))
    assert monitor.state == monitor.READY
    assert monitor._live_timer_id in _glib

    # Nothing is started over while the client stays the same.
    monitor.check_client()
    assert len(_Controller.instances) == 2


def _login_failure():
    return _summary(failure=HostInfoFailure(
        HostInfoFailureCode.LOGIN_FAILED, ErrorCode.REMOTE_COMMAND_FAILED
    ))


def _probes():
    return sum(len(c.calls) for c in _Controller.instances)


def test_a_failed_login_is_not_repeated_until_something_changes(_glib):
    """Every retry is another failed login, and servers ban for those."""
    window = _Window()
    connection = _connection()
    listener = lambda m: None  # noqa: E731
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(listener)
    _Controller.instances[0].calls[0][2](_login_failure())
    assert monitor.state == monitor.UNAVAILABLE
    assert monitor.reason == "Could not log in to the host."
    assert monitor._retry_timer_id == 0

    # Neither switching tabs nor the end of the keeping time tries again.
    _leave(window, monitor, listener)
    _glib[monitor._linger_timer_id]()
    assert module.acquire_monitor(window, connection) is monitor
    monitor.add_listener(listener)
    assert _probes() == 1

    module.allow_login(window, connection)
    assert monitor.state == monitor.GATHERING and _probes() == 2
    _Controller.instances[-1].calls[-1][2](
        _summary(snapshot=HostInfoSnapshot(hostname="h"))
    )
    module.allow_login(window, connection)
    assert monitor.state == monitor.READY and _probes() == 2


def test_a_live_sample_that_cannot_log_in_stops_sampling(_glib):
    window = _Window()
    monitor = module.acquire_monitor(window, _connection())
    monitor.add_listener(lambda m: None)
    controller = _Controller.instances[0]
    controller.calls[0][2](_summary(snapshot=HostInfoSnapshot(hostname="h")))
    _glib[monitor._live_timer_id]()
    controller.calls[-1][2](_login_failure())
    assert monitor.state == monitor.UNAVAILABLE
    assert monitor._live_timer_id == 0 and monitor._retry_timer_id == 0


def test_a_dashboard_login_brings_the_readings_back(_glib):
    window = _Window()
    connection = _connection()
    monitor = module.acquire_monitor(window, connection)
    monitor.add_listener(lambda m: None)
    _Controller.instances[0].calls[0][2](_login_failure())
    feed = module.dashboard_feed(window, connection)
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    assert monitor.state == monitor.READY and not monitor.login_failed
    feed.close()
    assert monitor._live_timer_id in _glib


def test_a_recovered_dashboard_finds_the_bars_new_monitor(_glib):
    """The bar drops an unused monitor; the Dashboard must not keep feeding it."""
    window = _Window()
    connection = _connection()
    listener = lambda m: None  # noqa: E731
    feed = module.dashboard_feed(window, connection)
    first = module.acquire_monitor(window, connection)
    first.add_listener(listener)
    feed.snapshot(HostInfoSnapshot(hostname="h"))
    for _ in range(module.MAX_LIVE_FAILURES):
        feed.live_failed()
    _leave(window, first, listener)
    _glib[first._linger_timer_id]()
    assert first.closed

    sample = LiveSample(memory=MemoryInfo(total_bytes=4, available_bytes=1))
    feed.live(sample)
    assert module.monitor_key(connection) not in module._registry(window), (
        "a feed starts no monitor of its own"
    )

    second = module.acquire_monitor(window, connection)
    second.add_listener(listener)
    _Controller.instances[-1].calls[-1][2](
        _summary(snapshot=HostInfoSnapshot(hostname="h"))
    )
    assert second._live_timer_id
    feed.live(sample)
    assert second._feeders == 1
    assert second._live_timer_id == 0, "the host is sampled once, not twice"
    assert second.payload()["memory"]["text"] == "75%"
    feed.close()
