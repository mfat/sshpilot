"""The Broadcast Command banner's list of terminals, grouped by tab.

A split view shows as one row with its panes under it. Leaving terminals out
lasts while the banner is open; the next time, everything is included again,
so an old choice never silently narrows a broadcast.
"""

from __future__ import annotations

from dataclasses import dataclass
from gettext import gettext as _
from typing import Any, Callable, List, Optional

from gi.repository import Gtk, Pango

from .api.connection_identity import connection_id_for
from .split_broadcast_bar import broadcast_targets


@dataclass(frozen=True)
class BroadcastTab:
    """One tab with SSH terminals: ``terminals`` is (terminal, title) pairs."""

    title: str
    is_split: bool
    terminals: tuple


class BroadcastTargetList(Gtk.Popover):
    """Checkboxes for the terminals a broadcast reaches."""

    __gtype_name__ = "SshPilotBroadcastTargetList"

    def __init__(
        self,
        get_tabs: Callable[[], List[BroadcastTab]],
        on_changed: Callable[[], None],
    ) -> None:
        super().__init__()
        self._get_tabs = get_tabs
        self._on_changed = on_changed
        self._excluded: set = set()
        self._shown: Optional[tuple] = None  # what the rows were built from
        self._updating = False
        #: terminal -> its checkbox; only those that can take a command.
        self.checks: dict = {}
        #: (checkbox, count label or None, its terminals), "All" row included.
        self.group_checks: List[tuple] = []

        self._rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for side in ("top", "bottom", "start", "end"):
            getattr(self._rows, f"set_margin_{side}")(6)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_propagate_natural_height(True)
        scrolled.set_propagate_natural_width(True)
        scrolled.set_min_content_width(260)
        scrolled.set_max_content_height(400)
        scrolled.set_child(self._rows)
        self.set_child(scrolled)
        self.connect("map", lambda _p: self.refresh())

    # -- the choice -------------------------------------------------------

    def included(self, terminals) -> list:
        """``terminals`` without the ones left out."""
        return [t for t in terminals if t not in self._excluded]

    def reset(self) -> None:
        """Include everything again."""
        self._excluded.clear()
        self._sync_checks()

    # -- rows -------------------------------------------------------------

    def refresh(self) -> None:
        """Follow the open tabs; rows are rebuilt only when they changed."""
        tabs = self._get_tabs()
        terminals = [t for tab in tabs for t, _title in tab.terminals]
        self._excluded.intersection_update(terminals)
        ready = set(broadcast_targets(terminals))
        shown = tuple(
            (tab.title, tab.is_split,
             tuple((t, title, t in ready) for t, title in tab.terminals))
            for tab in tabs
        )
        if not self.get_mapped() and self._shown is not None:
            self._shown = None  # rebuilt when it opens
            return
        if shown != self._shown:
            self._shown = shown
            self._build(tabs, ready)
        self._sync_checks()

    def _build(self, tabs, ready) -> None:
        while (child := self._rows.get_first_child()) is not None:
            self._rows.remove(child)
        self.checks = {}
        self.group_checks = []
        everything = [t for tab in tabs for t, _title in tab.terminals if t in ready]
        if len(everything) > 1:
            self._add_group(_("All Terminals"), everything)
            self._rows.append(Gtk.Separator())
        seen: set = set()
        for tab in tabs:
            if tab.is_split:
                self._add_group(
                    tab.title, [t for t, _title in tab.terminals if t in ready]
                )
            for terminal, title in tab.terminals:
                note = ""
                if terminal not in ready:
                    note = _("Not connected")
                else:
                    server = self._server(terminal)
                    if server is not None and server in seen:
                        note = _("Also open above")
                    seen.add(server)
                self._add_terminal(
                    terminal, title, note, terminal in ready, indent=tab.is_split
                )

    @staticmethod
    def _server(terminal) -> Any:
        try:
            return connection_id_for(terminal.connection)
        except Exception:
            return None

    def _add_group(self, title: str, terminals: list) -> None:
        count = Gtk.Label()
        count.add_css_class("dim-label")
        check = self._row(title, count, heading=True)
        check.set_sensitive(bool(terminals))
        check.connect("toggled", self._on_group_toggled, terminals)
        self.group_checks.append((check, count, terminals))

    def _add_terminal(self, terminal, title, note, ready, *, indent) -> None:
        label = Gtk.Label(label=note) if note else None
        if label is not None:
            label.add_css_class("dim-label")
            label.add_css_class("caption")
        check = self._row(title, label)
        check.set_margin_start(24 if indent else 0)
        check.set_sensitive(ready)
        if ready:
            self.checks[terminal] = check
            check.connect("toggled", self._on_terminal_toggled, terminal)

    def _row(self, title, trailing, *, heading=False) -> Gtk.CheckButton:
        label = Gtk.Label(label=title, xalign=0)
        label.set_hexpand(True)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_width_chars(min(len(title), 30))
        label.set_max_width_chars(40)
        if heading:
            label.add_css_class("heading")
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        box.set_margin_top(3)
        box.set_margin_bottom(3)
        box.append(label)
        if trailing is not None:
            box.append(trailing)
        check = Gtk.CheckButton()
        check.set_child(box)
        self._rows.append(check)
        return check

    def _sync_checks(self) -> None:
        """Show the choice in the boxes without taking it for a click."""
        self._updating = True
        try:
            for terminal, check in self.checks.items():
                check.set_active(terminal not in self._excluded)
            for check, count, terminals in self.group_checks:
                chosen = len(self.included(terminals))
                check.set_active(bool(terminals) and chosen == len(terminals))
                check.set_inconsistent(0 < chosen < len(terminals))
                count.set_text(
                    _("{done} of {total}").format(done=chosen, total=len(terminals))
                )
        finally:
            self._updating = False

    def _on_terminal_toggled(self, check, terminal) -> None:
        if self._updating:
            return
        if check.get_active():
            self._excluded.discard(terminal)
        else:
            self._excluded.add(terminal)
        self._sync_checks()
        self._on_changed()

    def _on_group_toggled(self, _check, terminals) -> None:
        if self._updating:
            return
        # A partly ticked group fills up first; a full one empties.
        if len(self.included(terminals)) == len(terminals):
            self._excluded.update(terminals)
        else:
            self._excluded.difference_update(terminals)
        self._sync_checks()
        self._on_changed()
