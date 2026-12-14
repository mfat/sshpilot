"""Docker Console: live CPU / memory numbers for the Containers rows.

There is no separate Stats tab any more: ``docker stats --no-stream`` runs
alongside the container list and its numbers are drawn as inline meters on
each running container's row (see ``ContainersTabMixin._set_row_meters``).
A streaming ``docker stats`` is still one click away in the page menu.
"""

from __future__ import annotations

from typing import List, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk  # noqa: E402

from . import widgets as w  # noqa: E402

from gettext import gettext as _  # noqa: E402


class StatsTabMixin:
    def _build_stats_section(self) -> None:
        """Kept for the shared load code; nothing is shown on its own."""
        self._stats_by_key = getattr(self, "_stats_by_key", {})

    def _refresh_stats(self) -> None:
        client = self._client()
        if client is None or self._stats_busy:
            return
        self._stats_busy = True
        gen = self._load_gen
        self._run_async(client.stats, lambda r, e, g=gen: self._on_stats(r, e, g))

    def _open_live_stats(self) -> None:
        client = self._client()
        nick = self._current_nickname()
        if client is None or not nick:
            return
        ok = self._open_command_terminal(
            nick,
            client.stats_stream_command(),
            title=_("Stats: {name}").format(name=nick),
        )
        if not ok:
            self._toast(_("Could not open live stats"))

    def _stats_for(self, cid: str, name: str) -> Optional[dict]:
        """The stats row of a container, by id (either may be the short form)
        or, failing that, by name."""
        stats = getattr(self, "_stats_by_key", None) or {}
        if not stats:
            return None
        short = (cid or "")[:12]
        return stats.get(short) or stats.get(f"name:{name}")

    def _on_stats(self, rows: Optional[List[dict]], err: Optional[Exception],
                  gen: int = 0) -> None:
        if gen != self._load_gen:
            return  # stale result for a previous host — drop it
        self._stats_busy = False
        self._stats_loaded = True
        if err is not None:
            # Meters just stay as they were; the container list reports
            # real connection problems.
            return
        by_key: dict = {}
        for s in rows or []:
            sid = w.field(s, "ID", "Container")
            if sid:
                by_key[sid[:12]] = s
            name = w.field(s, "Name", "Names")
            if name:
                by_key[f"name:{name}"] = s
        self._stats_by_key = by_key
        refresh = getattr(self, "_refresh_row_meters", None)
        if callable(refresh):
            refresh()
