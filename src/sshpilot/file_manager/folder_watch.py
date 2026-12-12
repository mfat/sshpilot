"""Tells the local pane when the folder it shows changes on disk."""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from gi.repository import Gio, GLib

logger = logging.getLogger(__name__)

# A change is shown this soon; more changes meanwhile join the same refresh.
MIN_DELAY_MS = 300
# A refresh may take at most about a tenth of the time, so a huge folder that
# keeps changing cannot hold up the window.
_COST_FACTOR = 10
_MAX_DELAY_MS = 10_000


class FolderWatch:
    """Watches one folder at a time and calls *refresh(path)* after changes.

    *refresh* returns False when it cannot run right now (a drag or an open
    menu would lose its row); it is then tried again a little later.
    """

    def __init__(self, refresh: Callable[[str], bool]) -> None:
        self._refresh = refresh
        self._path: Optional[str] = None
        self._monitor: Optional[Gio.FileMonitor] = None
        self._handler = 0
        self._timer = 0
        self._delay_ms = MIN_DELAY_MS

    @property
    def path(self) -> Optional[str]:
        return self._path

    def watch(self, path: str) -> None:
        """Watch *path* instead of the previous folder."""
        if path == self._path and self._monitor is not None:
            return
        self.stop()
        self._path = path
        try:
            monitor = Gio.File.new_for_path(path).monitor_directory(
                Gio.FileMonitorFlags.WATCH_MOVES, None
            )
        except GLib.Error as exc:
            # For example out of inotify watches: the pane still works, and
            # Refresh still shows what changed.
            logger.debug("Cannot watch %s for changes: %s", path, exc)
            return
        self._handler = monitor.connect("changed", self._on_changed)
        self._monitor = monitor

    def stop(self) -> None:
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0
        if self._monitor is not None:
            self._monitor.disconnect(self._handler)
            self._monitor.cancel()
            self._monitor = None
        self._path = None
        self._delay_ms = MIN_DELAY_MS

    def _on_changed(self, *_args) -> None:
        if not self._timer:
            self._timer = GLib.timeout_add(self._delay_ms, self._on_timer)

    def _on_timer(self) -> bool:
        self._timer = 0
        path = self._path
        if path is None:
            return GLib.SOURCE_REMOVE
        started = time.monotonic()
        done = self._refresh(path)
        cost_ms = int((time.monotonic() - started) * 1000)
        if self._path != path:
            return GLib.SOURCE_REMOVE  # the refresh stopped or moved the watch
        self._delay_ms = min(max(MIN_DELAY_MS, cost_ms * _COST_FACTOR), _MAX_DELAY_MS)
        if not done:
            self._on_changed()
        return GLib.SOURCE_REMOVE
