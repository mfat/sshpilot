"""Docker Console: live CPU / memory numbers for the Containers rows.

There is no separate Stats tab any more: ``docker stats --no-stream`` runs
alongside the container list and its numbers are drawn as inline meters on
each running container's row (see ``ContainersTabMixin._set_row_meters``).
A streaming ``docker stats`` is still one click away in the page menu.
"""

from __future__ import annotations

from typing import List, Optional

from . import widgets as w

from gettext import gettext as _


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
        hit = stats.get(short)
        if hit is not None:
            return hit
        hit = stats.get(f"name:{name}")
        if hit is None:
            return None
        # A recreated container keeps its name but not its id: never show the
        # old container's numbers on the new one.
        sid = w.field(hit, "ID", "Container")[:12]
        if sid and short and not (sid.startswith(short) or short.startswith(sid)):
            return None
        return hit

    def _on_stats(self, rows: Optional[List[dict]], err: Optional[Exception],
                  gen: int = 0) -> None:
        if gen != self._load_gen:
            return  # stale result for a previous host — drop it
        self._stats_busy = False
        self._stats_loaded = True
        by_key: dict = {}
        if err is not None:
            # Don't leave old numbers looking current: the meters go back to
            # a dash until a sample arrives again.
            self._stats_by_key = {}
            refresh = getattr(self, "_refresh_row_meters", None)
            if callable(refresh):
                refresh()
            panel = getattr(self, "_update_panel_stats", None)
            if callable(panel):
                panel()
            return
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
        record = getattr(self, "_record_stats_history", None)
        if callable(record):
            record()
