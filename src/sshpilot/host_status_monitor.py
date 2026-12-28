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

Once nothing uses a monitor it is kept, paused, for a while, so switching back
to a tab neither gathers again nor skips the retry delay of a failing host.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Callable, Dict, List, Optional, Tuple

from gi.repository import GLib

from .api.connection_identity import connection_id_for
from .api.errors import ErrorCode
from .api.models.host_info import (
    HostInfoFailureCode,
    HostInfoProbe,
    HostInfoSnapshot,
    LiveSample,
)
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

#: How long a monitor nothing uses is kept, paused.  Coming back to a tab
#: then shows its last readings at once, without a new full gather, and a host
#: that just failed keeps its retry delay instead of getting another login.
LINGER_SECONDS = 600

#: Consecutive failed live samples before the monitor gives up and retries a
#: full gather later (a host that stopped answering, a master that died).
MAX_LIVE_FAILURES = 3

#: A full gather that has not answered by now is abandoned and retried: its
#: completion event may have been lost (a daemon restart, a reconnect), and
#: the bar must not say "Loading" forever.  Past the daemon's own 60 s
#: probe timeout, so a slow but live gather is never cut short.
FULL_DEADLINE_SECONDS = 90

#: Live ticks skipped because the previous sample never came back, before
#: that sample is treated as lost.
MAX_LIVE_STALLS = 5

# While a Dashboard feeds the bar, how often to check that it still does,
# how long it may go quiet before the bar takes over again (it samples at
# least every 10 s), and when the bar tops up disk and uptime itself because
# the Dashboard has not run a full gather for that long.
FEED_CHECK_SECONDS = 15
FEED_STALL_SECONDS = 60

_REGISTRY_ATTR = "_sshpilot_host_status_monitors"


def _clock() -> float:
    try:
        from .machine_info_dialog import _elapsed_clock

        return _elapsed_clock()
    except Exception:
        return GLib.get_monotonic_time() / 1_000_000


def _is_unsupported(error: BaseException) -> bool:
    return getattr(error, "code", None) is ErrorCode.UNSUPPORTED_CAPABILITY


def _is_login_failure(failure) -> bool:
    return getattr(failure, "code", None) is HostInfoFailureCode.LOGIN_FAILED


def _failure_reason(failure) -> str:
    if failure is None:
        return ""
    try:
        from .gtk.host_info_failure_messages import host_info_failure_reason

        return host_info_failure_reason(failure) or ""
    except Exception:
        return ""


class HostStatusMonitor:
    """Readings for one connection, shared by every status bar that shows it."""

    #: States a listener can render.
    GATHERING = "gathering"
    READY = "ready"
    UNAVAILABLE = "unavailable"
    #: The daemon refused background sampling (an older daemon without a
    #: way to share one login, as on Windows).  Final for this daemon client;
    #: readings appear only while a Dashboard feeds them.
    UNSUPPORTED = "unsupported"

    def __init__(self, window, connection, key: str, *, controller_factory=None) -> None:
        self._window = window
        self._connection = connection
        self.key = key
        self._controller_factory = controller_factory or HostInfoController
        self._controller: Optional[HostInfoController] = None
        self._controller_client = None
        #: The daemon client last seen, ``None`` while there is none.  Kept
        #: after the controller is retired, so a replacement is noticed while
        #: a retry is pending too.
        self._bound_client = None
        #: Bumped whenever the monitor stops owning its probes (a Dashboard
        #: takes over, the daemon client changes, a probe is abandoned):
        #: results of probes started under an older epoch are ignored, even
        #: ones already queued for the main loop.
        self._epoch = 0
        self._deadline_timer_id = 0
        self._live_stalls = 0
        self._listeners: List[Callable[["HostStatusMonitor"], None]] = []
        self._feeders = 0
        #: Bumped when the monitor drops a Dashboard that stopped delivering;
        #: a feed attached under an older value is no longer counted.
        self._feed_epoch = 0
        self._last_feed_time = 0.0
        self._feed_timer_id = 0
        self._topup_time = 0.0
        self._linger_timer_id = 0
        self._failed_time: Optional[float] = None
        #: The last probe could not log in.  Trying again unchanged would only
        #: pile up failed logins until the server bans the user's address, so
        #: nothing is probed until :meth:`allow_login`.
        self._login_failed = False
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
        self._stop_linger_timer()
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

    def linger(self, on_expired: Callable[[], None]) -> None:
        """Keep the readings for a while after the last user left.

        Nothing is sampled meanwhile.  A full gather already under way may
        finish, so quick tab switches do not start it over.
        """

        if self._closed or self._linger_timer_id:
            return
        if not self._deadline_timer_id:
            self._retire_own_probes()

        def expired() -> bool:
            self._linger_timer_id = 0
            on_expired()
            return False

        self._linger_timer_id = GLib.timeout_add_seconds(LINGER_SECONDS, expired)

    def _stop_linger_timer(self) -> None:
        if self._linger_timer_id:
            GLib.source_remove(self._linger_timer_id)
            self._linger_timer_id = 0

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
        if self._sample is not None:
            # The gather is newer than the last live sample: show its memory
            # and load, and keep the CPU and network rates of the last pair.
            self._sample = LiveSample(
                counters=self._sample.counters,
                cpu_times=self._sample.cpu_times,
                memory=snapshot.memory,
                load_average=snapshot.load_average,
            )
        self._generation += 1
        self._live_failures = 0
        self._login_failed = False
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
        if self.state == self.UNSUPPORTED or self._login_failed:
            self._notify()
            return
        if self.state == self.UNAVAILABLE and self._retry_delay() > 0:
            self._notify()
            self._schedule_retry()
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
        client = getattr(self._window, "client", None)
        if self._controller is not None and self._controller_client is not client:
            # The daemon connection was replaced: the old controller's
            # subscription is dead and its probes will never answer.  Keep
            # the live timer: this may be running inside its tick, and
            # sampling should carry on over the new client.
            self._retire_own_probes(keep_live_timer=True)
        if self._controller is not None:
            return self._controller
        if client is None:
            return None
        try:
            self._controller = self._controller_factory(client)
        except Exception:
            logger.debug("Status bar host-info controller unavailable", exc_info=True)
            return None
        self._controller_client = client
        self._bound_client = client
        return self._controller

    def check_client(self) -> None:
        """Rebind at once when the window's daemon client was replaced.

        The bar calls this every second.  Without it the monitor would only
        notice on its next probe, which a FULL stranded on the old client
        delays until its deadline and then the retry.  A client that is gone
        for a moment counts too: its successor arrives as a change from none.
        """

        client = getattr(self._window, "client", None)
        if self._closed or client is self._bound_client:
            return
        self._bound_client = client
        self._login_failed = False
        self._retire_own_probes()
        if not self._probing_allowed():
            return
        if client is None:
            self._fail("")
            return
        self._stop_retry_timer()
        if self.state in (self.UNAVAILABLE, self.UNSUPPORTED):
            self.state = self.GATHERING
        self._resume()

    def _retire_own_probes(self, *, keep_live_timer: bool = False) -> None:
        """Stop owning probes: ignore their results and cancel them.

        The controller cancels in the daemon on its own worker thread, so
        this never blocks the main loop on an RPC.
        """

        self._epoch += 1
        if not keep_live_timer:
            self._stop_live_timer()
        self._stop_deadline_timer()
        self._live_stalls = 0
        controller, self._controller = self._controller, None
        self._controller_client = None
        if controller is not None:
            try:
                controller.close()
            except Exception:
                logger.debug("Status bar controller close failed", exc_info=True)

    def _guarded(self, epoch: int, callback, value) -> bool:
        if epoch == self._epoch and not self._closed:
            callback(value)
        return False

    def _submit(self, probe: HostInfoProbe, on_result, on_error) -> bool:
        controller = self._ensure_controller()
        if controller is None:
            return False
        try:
            connection_id = connection_id_for(self._connection)
        except Exception:
            logger.debug("Status bar connection identity unavailable", exc_info=True)
            return False
        epoch = self._epoch
        controller.start(
            connection_id,
            probe,
            lambda summary: GLib.idle_add(self._guarded, epoch, on_result, summary),
            lambda error: GLib.idle_add(self._guarded, epoch, on_error, error),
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
            return
        self._stop_deadline_timer()
        self._deadline_timer_id = GLib.timeout_add_seconds(
            FULL_DEADLINE_SECONDS, self._on_full_deadline, self._epoch
        )

    def _on_full_deadline(self, epoch: int) -> bool:
        self._deadline_timer_id = 0
        if epoch == self._epoch and not self._closed:
            logger.debug("Status bar full gather never answered; retrying later")
            self._retire_own_probes()
            self._fail("")
        return False

    def _stop_deadline_timer(self) -> None:
        if self._deadline_timer_id:
            GLib.source_remove(self._deadline_timer_id)
            self._deadline_timer_id = 0

    def _on_full(self, summary) -> bool:
        self._stop_deadline_timer()
        if self._closed:
            return False
        if summary.failure is not None or summary.snapshot is None:
            reason = _failure_reason(summary.failure)
            self._fail(reason, login_failed=_is_login_failure(summary.failure))
            return False
        if self._feeders:
            # A top-up behind a sampling Dashboard: refresh disk and uptime
            # only.  The Dashboard's live samples stay the baseline, so one
            # that was out while this gather ran cannot roll memory back.
            self._snapshot = summary.snapshot
            self._snapshot_time = _clock()
            self._notify()
            return False
        self.accept_snapshot(summary.snapshot, summary.counters)
        if self._probing_allowed():
            self._start_live_timer()
        return False

    def _on_full_error(self, error: BaseException) -> bool:
        self._stop_deadline_timer()
        if self._closed:
            return False
        logger.debug("Status bar full gather failed: %s", error)
        self._fail("", unsupported=_is_unsupported(error))
        return False

    @property
    def login_failed(self) -> bool:
        return self._login_failed

    def allow_login(self) -> None:
        """Something changed (a login, an edit): a failed login may be retried."""

        if self._closed or not self._login_failed:
            return
        self._login_failed = False
        self._failed_time = None
        self.state = self.GATHERING
        self.reason = ""
        self._resume()

    def _fail(
        self, reason: str, *, unsupported: bool = False, login_failed: bool = False
    ) -> None:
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
        self.reason = reason
        if unsupported:
            self.state = self.UNSUPPORTED
            self._notify()
            return
        self.state = self.UNAVAILABLE
        self._login_failed = login_failed
        self._failed_time = _clock()
        self._notify()
        self._schedule_retry()

    def _retry_delay(self) -> int:
        """Seconds left before a failed host may be asked again."""

        if self._failed_time is None:
            return 0
        return max(0, math.ceil(self._failed_time + RETRY_SECONDS - _clock()))

    def _schedule_retry(self) -> None:
        if (
            self._retry_timer_id
            or self._login_failed
            or not self._probing_allowed()
        ):
            return
        self._retry_timer_id = GLib.timeout_add_seconds(
            max(1, self._retry_delay()), self._on_retry
        )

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
            # A sample that never returns would hold the bar on old numbers
            # forever, so give up after a few skipped ticks.
            self._live_stalls += 1
            if self._live_stalls >= MAX_LIVE_STALLS:
                self._live_timer_id = 0
                self._retire_own_probes()
                self._fail("")
                return False
            return True
        except Exception:
            logger.debug("Status bar live sample could not start", exc_info=True)
            self._live_timer_id = 0
            self._fail("")
            return False
        if not started:
            # No daemon client right now: the readings stop being current.
            self._live_timer_id = 0
            self._fail("")
            return False
        return True

    def _on_live(self, summary, generation: int) -> bool:
        if self._closed or generation != self._generation:
            return False
        self._live_stalls = 0
        if summary.failure is not None or summary.live is None:
            if _is_login_failure(summary.failure):
                # The shared connection is gone and a new login failed.
                self._live_failures = 0
                self._fail(_failure_reason(summary.failure), login_failed=True)
                return False
            return self._on_live_error(RuntimeError("live sample failed"))
        if self._feeders:
            # A Dashboard opened while this sample was out; it owns sampling now.
            return False
        self.accept_live(summary.live)
        return False

    def _on_live_error(self, error: BaseException) -> bool:
        if self._closed:
            return False
        if _is_unsupported(error):
            self._fail("", unsupported=True)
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

    def _attach_feeder(self) -> int:
        self._stop_linger_timer()
        self._feeders += 1
        if self._feeders == 1:
            self._stop_retry_timer()
            # Drop any FULL or LIVE still out: the Dashboard owns the host
            # now, and their late results must not overwrite its readings.
            self._retire_own_probes()
            self._last_feed_time = _clock()
            self._topup_time = 0.0
            if not self._feed_timer_id:
                self._feed_timer_id = GLib.timeout_add_seconds(
                    FEED_CHECK_SECONDS, self._check_feed
                )
        return self._feed_epoch

    def _fed(self) -> None:
        self._last_feed_time = _clock()

    def _stop_feed_timer(self) -> None:
        if self._feed_timer_id:
            GLib.source_remove(self._feed_timer_id)
            self._feed_timer_id = 0

    def _check_feed(self) -> bool:
        """Watch a Dashboard that owns sampling.

        A Dashboard whose probe never completes (the daemon went away
        mid-sample) stops delivering without reporting a failure; the bar
        then takes over again.  A Dashboard that only samples leaves disk and
        uptime at its last full gather; the bar tops those up itself.
        """

        if self._closed or not self._feeders:
            self._feed_timer_id = 0
            return False
        now = _clock()
        if now - self._last_feed_time > FEED_STALL_SECONDS:
            logger.debug("Status bar feed went quiet; probing on its own again")
            self._feed_timer_id = 0
            self._feed_epoch += 1
            self._feeders = 1
            self._detach_feeder(failed=True)
            return False
        if (
            self._listeners
            and self._snapshot is not None
            and now - self._snapshot_time > FULL_REFRESH_SECONDS
            and not self._deadline_timer_id
            and now - self._topup_time > RETRY_SECONDS
        ):
            self._topup_time = now
            self._start_full()
        return True

    def _detach_feeder(self, *, failed: bool = False) -> None:
        self._feeders = max(0, self._feeders - 1)
        if self._feeders:
            return
        self._stop_feed_timer()
        if failed:
            # The Dashboard's readings are no longer trustworthy; start over
            # with a fresh gather instead of sampling against them.
            self._snapshot = None
            self._baseline = None
            self._previous = None
            self._sample = None
            self._elapsed = 0.0
            self._generation += 1
            self._live_failures = 0
            if self._login_failed:
                self.state = self.UNAVAILABLE
            else:
                self.state = self.GATHERING
                self.reason = ""
            self._notify()
        if self._listeners:
            self._resume()

    # -- teardown -------------------------------------------------------

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._listeners.clear()
        self._pause()
        self._stop_retry_timer()
        self._stop_feed_timer()
        self._stop_linger_timer()
        self._retire_own_probes()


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


def sampled_by(window, connection) -> Tuple[str, ...]:
    """Who is taking readings of ``connection`` now: a Dashboard, the status
    bar, or nobody. An open Dashboard feeds the bar, which then takes none."""

    from .shared_login_users import DASHBOARD, STATUS_BAR

    monitor = _registry(window).get(monitor_key(connection) or "")
    if monitor is None or monitor.closed:
        return ()
    if monitor._feeders:
        return (DASHBOARD,)
    given_up = monitor.login_failed or monitor.state == HostStatusMonitor.UNSUPPORTED
    return (STATUS_BAR,) if monitor._listeners and not given_up else ()


def allow_login(window, connection) -> None:
    """A failed background login to ``connection`` is worth trying again."""

    monitor = _registry(window).get(monitor_key(connection) or "")
    if monitor is not None:
        monitor.allow_login()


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
    else:
        # A kept monitor may outlive the connection object it was made for.
        monitor._connection = connection
    return monitor


def release_if_idle(window, monitor: Optional[HostStatusMonitor]) -> None:
    """Pause ``monitor`` once nothing uses it, and forget it after a while."""

    if monitor is None or monitor.closed or not monitor.idle:
        return

    def forget() -> None:
        if not monitor.idle:
            return
        if monitor.login_failed:
            # A new monitor would try that login again.
            monitor.linger(forget)
            return
        registry = _registry(window)
        if registry.get(monitor.key) is monitor:
            del registry[monitor.key]
        monitor.close()

    monitor.linger(forget)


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
        self._connection = connection
        self._monitor = acquire_monitor(window, connection)
        self._attached = False
        self._attach_epoch = 0
        self._closed = False
        self._live_failures = 0
        self._attach()

    def _is_attached(self) -> bool:
        """Attached and still counted (the monitor may have dropped us)."""

        return (
            self._attached
            and self._monitor is not None
            and not self._monitor.closed
            and self._monitor._feed_epoch == self._attach_epoch
        )

    def _attach(self) -> None:
        if self._closed:
            return
        if self._monitor is None or self._monitor.closed:
            # The registry closes idle monitors; a detached feed may outlive
            # the one it first held, so take whichever is current now.
            self._attached = False
            self._monitor = acquire_monitor(self._window, self._connection)
        if self._monitor is not None and not self._is_attached():
            self._attached = True
            self._attach_epoch = self._monitor._attach_feeder()

    def snapshot(self, snapshot, counters=()) -> None:
        self._attach()
        if self._monitor is not None:
            self._live_failures = 0
            self._monitor._fed()
            if self._monitor._deadline_timer_id:
                # A top-up of the bar's own is still out; this gather is
                # newer, so the top-up must not land on top of it.
                self._monitor._retire_own_probes()
            self._monitor.accept_snapshot(snapshot, counters)

    def live(self, sample) -> None:
        # A feed dropped after failures takes the bar back on a good sample
        # only once the bar has a full gather of its own to pair it with
        # (disk, uptime); before that, its next snapshot does.  Samples sent
        # before a Refresh never get here: the Dashboards drop them.
        if not self._closed and (self._monitor is None or self._monitor.closed):
            # The bar may have dropped that monitor and started another.
            key = monitor_key(self._connection)
            self._monitor = _registry(self._window).get(key or "")
        if not self._is_attached() and self._monitor is not None:
            # A good sample proves the host can be reached again.
            self._monitor.allow_login()
        if (
            not self._closed
            and not self._is_attached()
            and self._monitor is not None
            and not self._monitor.closed
            and self._monitor.state == HostStatusMonitor.READY
            and self._monitor._snapshot is not None
        ):
            self._attach()
        if self._is_attached():
            self._live_failures = 0
            self._monitor._fed()
            self._monitor.accept_live(sample)

    def live_failed(self) -> None:
        """One of the Dashboard's live samples failed.

        After a few in a row the Dashboard is treated as failed, so the bar
        does not sit on readings that stopped updating.
        """

        if not self._is_attached():
            return
        self._live_failures += 1
        if self._live_failures >= MAX_LIVE_FAILURES:
            self.failed()

    def failed(self) -> None:
        """The Dashboard's gather failed and it is not sampling.

        The monitor goes back to its own (non-prompting) probes and gathers
        afresh, so the bar does not wait on a Dashboard that has nothing to
        give.  The Dashboard's next successful snapshot takes over again.
        """

        self._live_failures = 0
        if self._is_attached():
            self._monitor._detach_feeder(failed=True)
        self._attached = False

    def close(self) -> None:
        self._closed = True
        monitor, self._monitor = self._monitor, None
        if monitor is None:
            return
        if self._attached and not monitor.closed and monitor._feed_epoch == self._attach_epoch:
            monitor._detach_feeder()
        self._attached = False
        release_if_idle(self._window, monitor)


def dashboard_feed(window, connection) -> Optional[DashboardFeed]:
    """Open a feed for a Dashboard; ``None`` when the connection has no id."""

    try:
        feed = DashboardFeed(window, connection)
    except Exception:
        logger.debug("Status bar feed unavailable", exc_info=True)
        return None
    return feed
