"""Shared, per-connection host readings for the status bar under the tabs.

The status bar shows the same numbers as the Dashboard, so it gets them the
same way: :class:`~sshpilot.gtk.host_info_controller.HostInfoController`
starts the daemon's ``FULL`` and ``LIVE`` host-info probes, and the
GTK-free :func:`~sshpilot.host_info_payload.status_bar_payload` turns two
readings into what is shown, with the Dashboard's rate arithmetic and
severity thresholds.  Nothing here runs a command or parses output.

One :class:`HostStatusMonitor` exists per connection while something wants
it, and three rules keep it cheap:

* it samples only while a listener is attached, and the status bar attaches
  only for the connection of the tab on screen;
* while a Dashboard for the same connection is open it does not probe at all:
  the Dashboard *feeds* it the readings it already takes (see
  :func:`dashboard_feed`), so the host sees one probe per tick, not two;
* its full gather never prompts (``interactive=False``).  A host that needs a
  password nobody stored simply reports no stats in the bar; the Dashboard is
  where a prompt belongs.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from gi.repository import GLib

from .api.connection_identity import connection_id_for
from .api.models.host_info import HostInfoProbe, HostInfoSnapshot, LiveSample
from .gtk.host_info_controller import HostInfoController, HostInfoProbeBusy
from .host_info_payload import status_bar_payload

logger = logging.getLogger(__name__)

#: Same cadence as the Dashboard: every two seconds while the window has
#: focus, every ten while it sits in the background.
LIVE_INTERVAL_MS = 2000
BACKGROUND_INTERVAL_MS = 10000

#: Disk usage and uptime come from the full gather; disks fill slowly, so it
#: is repeated rarely.  Uptime keeps counting locally in between.
FULL_REFRESH_SECONDS = 600

#: After a failed gather, try again this much later rather than on every tick.
RETRY_SECONDS = 120

#: Consecutive failed live samples before the monitor gives up and retries a
#: full gather later (a host that stopped answering, a master that died).
MAX_LIVE_FAILURES = 3

_REGISTRY_ATTR = "_sshpilot_host_status_monitors"


def _clock() -> float:
    try:
        from .machine_info_dialog import _elapsed_clock

        return _elapsed_clock()
    except Exception:
        return GLib.get_monotonic_time() / 1_000_000


class HostStatusMonitor:
    """Readings for one connection, shared by every status bar that shows it."""

    #: States a listener can render.
    GATHERING = "gathering"
    READY = "ready"
    UNAVAILABLE = "unavailable"

    def __init__(self, window, connection, key: str, *, controller_factory=None) -> None:
        self._window = window
        self._connection = connection
        self.key = key
        self._controller_factory = controller_factory or HostInfoController
        self._controller: Optional[HostInfoController] = None
        self._listeners: List[Callable[["HostStatusMonitor"], None]] = []
        self._feeders = 0
        self._closed = False

        self.state = self.GATHERING
        self.reason = ""
        self._snapshot: Optional[HostInfoSnapshot] = None
        self._snapshot_time = 0.0
        self._baseline: Optional[LiveSample] = None
        self._baseline_time = 0.0
        self._previous: Optional[LiveSample] = None
        self._sample: Optional[LiveSample] = None
        self._elapsed = 0.0
        self._live_failures = 0
        self._generation = 0

        self._live_timer_id = 0
        self._retry_timer_id = 0
        self._live_interval_ms = LIVE_INTERVAL_MS
        self._active_handler_id = 0
        self._payload_cache: Optional[Dict[str, Any]] = None

    # -- identity -------------------------------------------------------

    @property
    def connection(self):
        return self._connection

    @property
    def closed(self) -> bool:
        return self._closed

    # -- listeners ------------------------------------------------------

    def add_listener(self, listener: Callable[["HostStatusMonitor"], None]) -> None:
        if self._closed or listener in self._listeners:
            return
        self._listeners.append(listener)
        if len(self._listeners) == 1:
            self._watch_window_focus()
            self._resume()

    def remove_listener(self, listener: Callable[["HostStatusMonitor"], None]) -> None:
        try:
            self._listeners.remove(listener)
        except ValueError:
            return
        if not self._listeners:
            self._pause()

    @property
    def idle(self) -> bool:
        """True when nothing listens and no Dashboard feeds it."""

        return not self._listeners and self._feeders == 0

    def _notify(self) -> None:
        self._payload_cache = None
        for listener in list(self._listeners):
            try:
                listener(self)
            except Exception:
                logger.debug("Status bar listener failed", exc_info=True)

    # -- readings -------------------------------------------------------

    def payload(self) -> Dict[str, Any]:
        """The bar's readings; recomputed only after a new reading arrives."""

        if self._payload_cache is None:
            offset = _clock() - self._snapshot_time if self._snapshot is not None else 0.0
            self._payload_cache = status_bar_payload(
                self._snapshot,
                self._previous,
                self._sample,
                self._elapsed,
                uptime_offset=offset,
            )
        return self._payload_cache

    def accept_snapshot(self, snapshot: HostInfoSnapshot, counters=()) -> None:
        """Take a full gather (own or a Dashboard's) as the new baseline."""

        if self._closed or snapshot is None:
            return
        now = _clock()
        self._snapshot = snapshot
        self._snapshot_time = now
        # The gather read the same counters as a live sample, so it is the
        # baseline the next sample is measured against.
        self._baseline = LiveSample(
            counters=tuple(counters or ()),
            cpu_times=snapshot.cpu_times,
            memory=snapshot.memory,
            load_average=snapshot.load_average,
        )
        self._baseline_time = now
        self._generation += 1
        self._live_failures = 0
        self.state = self.READY
        self.reason = ""
        self._notify()

    def accept_live(self, sample: LiveSample) -> None:
        """Take one live reading (own or a Dashboard's)."""

        if self._closed or sample is None:
            return
        now = _clock()
        if self._baseline is not None:
            self._previous = self._baseline
            self._elapsed = now - self._baseline_time
        self._sample = sample
        self._baseline = sample
        self._baseline_time = now
        self._live_failures = 0
        if self._snapshot is not None:
            self.state = self.READY
            self.reason = ""
        self._notify()

    # -- probing --------------------------------------------------------

    def _probing_allowed(self) -> bool:
        return not self._closed and bool(self._listeners) and self._feeders == 0

    def _resume(self) -> None:
        if not self._probing_allowed():
            if self._listeners and self._snapshot is not None:
                self._notify()
            return
        stale = (
            self._snapshot is None
            or _clock() - self._snapshot_time > FULL_REFRESH_SECONDS
        )
        if self.state == self.UNAVAILABLE and self._retry_timer_id:
            self._notify()
            return
        if stale:
            self._start_full()
        else:
            self._notify()
            self._start_live_timer()

    def _pause(self) -> None:
        self._stop_live_timer()
        self._stop_retry_timer()
        self._unwatch_window_focus()

    def _ensure_controller(self) -> Optional[HostInfoController]:
        if self._controller is not None:
            return self._controller
        client = getattr(self._window, "client", None)
        if client is None:
            return None
        try:
            self._controller = self._controller_factory(client)
        except Exception:
            logger.debug("Status bar host-info controller unavailable", exc_info=True)
            return None
        return self._controller

    def _submit(self, probe: HostInfoProbe, on_result, on_error) -> bool:
        controller = self._ensure_controller()
        if controller is None:
            return False
        try:
            connection_id = connection_id_for(self._connection)
        except Exception:
            logger.debug("Status bar connection identity unavailable", exc_info=True)
            return False
        controller.start(
            connection_id,
            probe,
            lambda summary: GLib.idle_add(on_result, summary),
            lambda error: GLib.idle_add(on_error, error),
            interactive=False,
        )
        return True

    def _start_full(self) -> None:
        if self._snapshot is None:
            self.state = self.GATHERING
            self._notify()
        try:
            started = self._submit(HostInfoProbe.FULL, self._on_full, self._on_full_error)
        except HostInfoProbeBusy:
            return
        except Exception:
            # The daemon's event stream is unavailable (the controller could
            # not subscribe): treat it like a failed gather and retry later.
            logger.debug("Status bar full gather could not start", exc_info=True)
            started = False
        if not started:
            self._fail("")

    def _on_full(self, summary) -> bool:
        if self._closed:
            return False
        if summary.failure is not None or summary.snapshot is None:
            reason = ""
            if summary.failure is not None:
                try:
                    from .gtk.host_info_failure_messages import host_info_failure_reason

                    reason = host_info_failure_reason(summary.failure) or ""
                except Exception:
                    reason = ""
            self._fail(reason)
            return False
        self.accept_snapshot(summary.snapshot, summary.counters)
        if self._probing_allowed():
            self._start_live_timer()
        return False

    def _on_full_error(self, error: BaseException) -> bool:
        if self._closed:
            return False
        logger.debug("Status bar full gather failed: %s", error)
        self._fail("")
        return False

    def _fail(self, reason: str) -> None:
        """Show the host as unavailable and try a full gather again later.

        Readings from before the failure are dropped, not kept on screen: with
        live sampling stopped they would freeze and look current.
        """

        if self._feeders:
            # A Dashboard owns the readings now; a late failure of an own
            # probe must not wipe what it feeds.
            return
        self._stop_live_timer()
        self._snapshot = None
        self._baseline = None
        self._previous = None
        self._sample = None
        self._elapsed = 0.0
        self._live_failures = 0
        self._generation += 1
        self.state = self.UNAVAILABLE
        self.reason = reason
        self._notify()
        self._schedule_retry()

    def _schedule_retry(self) -> None:
        if self._retry_timer_id or not self._probing_allowed():
            return
        self._retry_timer_id = GLib.timeout_add_seconds(RETRY_SECONDS, self._on_retry)

    def _on_retry(self) -> bool:
        self._retry_timer_id = 0
        if self._probing_allowed():
            self._start_full()
        return False

    def _stop_retry_timer(self) -> None:
        if self._retry_timer_id:
            GLib.source_remove(self._retry_timer_id)
            self._retry_timer_id = 0

    def _preferred_interval(self) -> int:
        try:
            active = bool(self._window.is_active())
        except Exception:
            active = True
        return LIVE_INTERVAL_MS if active else BACKGROUND_INTERVAL_MS

    def _start_live_timer(self) -> None:
        if self._live_timer_id or not self._probing_allowed():
            return
        self._live_interval_ms = self._preferred_interval()
        self._live_timer_id = GLib.timeout_add(self._live_interval_ms, self._tick_live)

    def _stop_live_timer(self) -> None:
        if self._live_timer_id:
            GLib.source_remove(self._live_timer_id)
            self._live_timer_id = 0

    def _tick_live(self) -> bool:
        if not self._probing_allowed():
            self._live_timer_id = 0
            return False
        if _clock() - self._snapshot_time > FULL_REFRESH_SECONDS:
            self._live_timer_id = 0
            self._start_full()
            return False
        generation = self._generation
        try:
            started = self._submit(
                HostInfoProbe.LIVE,
                lambda summary: self._on_live(summary, generation),
                self._on_live_error,
            )
        except HostInfoProbeBusy:
            # The previous sample has not come back; skip rather than queue.
            return True
        except Exception:
            logger.debug("Status bar live sample could not start", exc_info=True)
            self._live_timer_id = 0
            self._fail("")
            return False
        if not started:
            self._live_timer_id = 0
            return False
        return True

    def _on_live(self, summary, generation: int) -> bool:
        if self._closed or generation != self._generation:
            return False
        if summary.failure is not None or summary.live is None:
            return self._on_live_error(RuntimeError("live sample failed"))
        if self._feeders:
            # A Dashboard opened while this sample was out; it owns sampling now.
            return False
        self.accept_live(summary.live)
        return False

    def _on_live_error(self, error: BaseException) -> bool:
        if self._closed:
            return False
        self._live_failures += 1
        logger.debug("Status bar live sample failed (%d): %s", self._live_failures, error)
        if self._live_failures >= MAX_LIVE_FAILURES:
            self._fail("")
        return False

    # -- focus ----------------------------------------------------------

    def _watch_window_focus(self) -> None:
        if self._active_handler_id:
            return
        try:
            self._active_handler_id = self._window.connect(
                "notify::is-active", self._on_window_active
            )
        except Exception:
            self._active_handler_id = 0

    def _unwatch_window_focus(self) -> None:
        if self._active_handler_id:
            try:
                self._window.disconnect(self._active_handler_id)
            except Exception:
                pass
            self._active_handler_id = 0

    def _on_window_active(self, *_args) -> None:
        interval = self._preferred_interval()
        if interval == self._live_interval_ms or not self._live_timer_id:
            return
        self._stop_live_timer()
        self._start_live_timer()

    # -- Dashboard feed -------------------------------------------------

    def _attach_feeder(self) -> None:
        self._feeders += 1
        if self._feeders == 1:
            self._stop_live_timer()
            self._stop_retry_timer()
            if self._controller is not None:
                try:
                    self._controller.cancel(HostInfoProbe.LIVE)
                except Exception:
                    pass

    def _detach_feeder(self) -> None:
        self._feeders = max(0, self._feeders - 1)
        if self._feeders == 0 and self._listeners:
            self._resume()

    # -- teardown -------------------------------------------------------

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._listeners.clear()
        self._pause()
        if self._controller is not None:
            try:
                self._controller.close()
            except Exception:
                logger.debug("Status bar controller close failed", exc_info=True)
            self._controller = None


# -- registry ---------------------------------------------------------------


def _registry(window) -> Dict[str, HostStatusMonitor]:
    registry = getattr(window, _REGISTRY_ATTR, None)
    if registry is None:
        registry = {}
        try:
            setattr(window, _REGISTRY_ATTR, registry)
        except Exception:
            pass
    return registry


def monitor_key(connection) -> Optional[str]:
    try:
        return str(connection_id_for(connection))
    except Exception:
        return None


def acquire_monitor(window, connection) -> Optional[HostStatusMonitor]:
    """The monitor for ``connection``, created on first use."""

    key = monitor_key(connection)
    if key is None or window is None:
        return None
    registry = _registry(window)
    monitor = registry.get(key)
    if monitor is None or monitor.closed:
        monitor = HostStatusMonitor(window, connection, key)
        registry[key] = monitor
    return monitor


def release_if_idle(window, monitor: Optional[HostStatusMonitor]) -> None:
    """Close and forget ``monitor`` once nothing uses it."""

    if monitor is None or not monitor.idle:
        return
    registry = _registry(window)
    if registry.get(monitor.key) is monitor:
        del registry[monitor.key]
    monitor.close()


def close_all(window) -> None:
    for monitor in list(_registry(window).values()):
        monitor.close()
    _registry(window).clear()


class DashboardFeed:
    """Hands a Dashboard's own readings to the status bar's monitor.

    While a feed is open the monitor stops probing, so a host with a Dashboard
    open and a terminal on screen still sees a single probe per tick.
    """

    def __init__(self, window, connection) -> None:
        self._window = window
        self._monitor = acquire_monitor(window, connection)
        self._attached = False
        self._attach()

    def _attach(self) -> None:
        if self._monitor is not None and not self._attached:
            self._attached = True
            self._monitor._attach_feeder()

    def snapshot(self, snapshot, counters=()) -> None:
        if self._monitor is not None:
            self._attach()
            self._monitor.accept_snapshot(snapshot, counters)

    def live(self, sample) -> None:
        if self._monitor is not None:
            self._attach()
            self._monitor.accept_live(sample)

    def failed(self) -> None:
        """The Dashboard's gather failed and it is not sampling.

        The monitor goes back to its own (non-prompting) probes and retries,
        so the bar does not wait on a Dashboard that has nothing to give.  The
        Dashboard's next successful reading takes over again.
        """

        if self._monitor is not None and self._attached:
            self._attached = False
            self._monitor._detach_feeder()

    def close(self) -> None:
        monitor, self._monitor = self._monitor, None
        if monitor is None:
            return
        if self._attached:
            self._attached = False
            monitor._detach_feeder()
        release_if_idle(self._window, monitor)


def dashboard_feed(window, connection) -> Optional[DashboardFeed]:
    """Open a feed for a Dashboard; ``None`` when the connection has no id."""

    try:
        feed = DashboardFeed(window, connection)
    except Exception:
        logger.debug("Status bar feed unavailable", exc_info=True)
        return None
    return feed
