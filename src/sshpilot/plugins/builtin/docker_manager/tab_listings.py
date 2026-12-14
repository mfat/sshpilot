"""Docker Console tab: Listings."""

from __future__ import annotations

import json as _json
from typing import Callable, List, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from .dialogs import TextViewDialog, VolumeBrowserDialog  # noqa: E402
from . import widgets as w  # noqa: E402

from ....i18n import N_  # noqa: E402

from gettext import gettext as _, ngettext  # noqa: E402


class ListingsTabMixin:
    def _build_listing_section(self, list_attr: str, ph_attr: str,
                               loading: str, search_attr: str, filter_hint: str,
                               refilter: Callable[[], None],
                               columns=None, pills=None) -> Gtk.Widget:
        """A toolbar (optional filter pills, search) over a table card with
        *columns* (see ``widgets.table_header``)."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        if pills is not None:
            toolbar.append(pills)
        search = w.filter_entry(filter_hint, refilter)
        setattr(self, search_attr, search)
        toolbar.append(search)
        box.append(toolbar)
        listbox = Gtk.ListBox()
        ph = self._make_loading_placeholder(loading)
        setattr(self, list_attr, listbox)
        setattr(self, ph_attr, ph)
        header, groups = w.table_header(columns or [(_("Name"), None, 0)])
        box.append(w.table_card(header, listbox, ph))
        return box, groups

    def _populate_listing(self, listbox: Gtk.ListBox, ph: Gtk.Widget,
                          rows: Optional[List[dict]], err: Optional[Exception],
                          empty: str, build_row: Callable[[dict], Gtk.Widget],
                          refilter: Callable[[], None],
                          from_host: bool = True) -> None:
        w.clear_listbox(listbox)
        note = getattr(self, "_note_host_reply", None)
        if from_host and callable(note):
            note(err)
        if err is not None:
            self._set_placeholder_idle(ph, w.error_text(err), error=True)
            return
        if not rows:
            self._set_placeholder_idle(ph, empty)
            return
        self._hide_placeholder(ph)
        for r in rows:
            listbox.append(build_row(r))
        refilter()

    def _filter_listing(self, listbox: Gtk.ListBox, ph: Gtk.Widget,
                        search: Gtk.SearchEntry, no_match: str,
                        keep=None) -> None:
        # An empty list already shows its "No …" or error placeholder.
        if listbox.get_first_child() is None:
            return
        if w.filter_listbox(listbox, search.get_text(), keep):
            self._hide_placeholder(ph)
        else:
            self._set_placeholder_idle(ph, no_match)

    def _inspect_dialog(self, fetch: Callable[[], dict], title: str) -> None:
        def done(data: Optional[dict], err: Optional[Exception]) -> None:
            if err is not None:
                self._toast(
                    _("{action} failed: {detail}").format(
                        action=title,
                        detail=err,
                    )
                )
                return
            text = _json.dumps(data or {}, indent=2, sort_keys=True)
            TextViewDialog(self._window(), title, text).present()

        self._run_async(fetch, done)

    # -- container usage (Used by columns) --------------------------------
    def _refresh_usage(self) -> None:
        """What each container uses, for the Images / Volumes / Networks
        "used by" columns; the visible list repaints when it arrives."""
        client = self._client()
        if client is None or not hasattr(client, "container_usage"):
            return
        self._run_for_current_host(client.container_usage, self._on_usage)

    def _on_usage(self, rows: Optional[List[dict]], err: Optional[Exception]) -> None:
        # Unknown usage shows a dash rather than a wrong "Unused".
        self._usage_rows = None if err is not None else (rows or [])
        cached = (
            ("_cached_images", lambda r: self._on_images(r, None, from_host=False)),
            ("_cached_volumes", lambda r: self._on_volumes(r, None, from_host=False)),
            ("_cached_networks", lambda r: self._on_networks(r, None, from_host=False)),
        )
        for attr, repaint in cached:
            rows_ = getattr(self, attr, None)
            if rows_:
                repaint(rows_)

    def _users_of(self, field: str, name: str) -> "Optional[tuple[int, int]]":
        """``(running, stopped)`` containers naming *name* in their
        ``Mounts`` / ``Networks``; ``None`` when that is unknown."""
        usage = getattr(self, "_usage_rows", None)
        if usage is None or (usage and not any(field in c for c in usage)):
            return None
        live = stopped = 0
        for c in usage:
            if name in w.names_of(c.get(field)):
                if w.field(c, "State").lower() in ("running", "restarting", "paused"):
                    live += 1
                else:
                    stopped += 1
        return live, stopped

    @staticmethod
    def _usage_text(counts: "Optional[tuple[int, int]]") -> "tuple[Optional[str], str]":
        if counts is None:
            return None, "—"
        live, stopped = counts
        if live:
            return "inuse", ngettext("{count} container", "{count} containers",
                                     live + stopped).format(count=live + stopped)
        if stopped:
            return "stopped", ngettext("{count} stopped", "{count} stopped",
                                       stopped).format(count=stopped)
        return "unused", _("Unused")

    # -- Volumes --------------------------------------------------------
    _VOL_DRIVER = 110
    _VOL_USED = 120
    _VOL_ACTIONS = 3 * 34
    _VOLUME_FILTERS = (("all", N_("All")), ("inuse", N_("In use")),
                       ("unused", N_("Unused")))

    def _build_volumes_section(self) -> Gtk.Widget:
        self._volume_filter = "all"
        pills, self._volume_filter_buttons = w.filter_pills(
            [(k, _(label)) for k, label in self._VOLUME_FILTERS], "all",
            self._on_volume_filter)
        box, self._volume_cols = self._build_listing_section(
            "_volumes_list", "_volumes_placeholder", _("Loading volumes…"),
            "_volumes_search", _("Filter by name / driver…"),
            self._filter_volumes,
            columns=[(_("Name"), None, 0), (_("Driver"), "driver", self._VOL_DRIVER),
                     (_("Used by"), "used", self._VOL_USED),
                     ("", "actions", self._VOL_ACTIONS)],
            pills=pills)
        return box

    def _on_volume_filter(self, key: str) -> None:
        self._volume_filter = key
        self._filter_volumes()

    def _volume_row_kept(self, row: Gtk.ListBoxRow) -> bool:
        key = getattr(self, "_volume_filter", "all")
        usage = getattr(row, "_docker_usage", None)
        if key == "inuse":
            return usage in ("inuse", "stopped")
        if key == "unused":
            return usage == "unused"
        return True

    def _filter_volumes(self) -> None:
        self._filter_listing(self._volumes_list, self._volumes_placeholder,
                             self._volumes_search, _("No matching volumes"),
                             keep=self._volume_row_kept)

    def _update_volume_filter_counts(self) -> None:
        buttons = getattr(self, "_volume_filter_buttons", None)
        if not buttons:
            return
        rows = list(w.listbox_rows(self._volumes_list))
        known = rows and any(r._docker_usage is not None for r in rows)
        w.set_pill_count(buttons["all"], len(rows) if rows else None)
        w.set_pill_count(buttons["inuse"], sum(
            1 for r in rows if r._docker_usage in ("inuse", "stopped")) if known else None)
        w.set_pill_count(buttons["unused"], sum(
            1 for r in rows if r._docker_usage == "unused") if known else None)

    def _refresh_volumes(self) -> None:
        client = self._client()
        if client is None:
            return
        self._set_placeholder_loading(self._volumes_placeholder, _("Loading volumes…"))
        self._run_for_current_host(client.volumes, self._on_volumes)
        self._refresh_usage()

    def _on_volumes(self, rows: Optional[List[dict]], err: Optional[Exception],
                    from_host: bool = True) -> None:
        self._cached_volumes = rows if err is None else []
        self._populate_listing(self._volumes_list, self._volumes_placeholder,
                               rows, err, _("No volumes"), self._volume_row,
                               self._filter_volumes, from_host=from_host)
        self._update_volume_filter_counts()

    def _volume_row(self, v: dict) -> Gtk.Widget:
        name = w.field(v, "Name")
        driver = w.field(v, "Driver")
        cols = self._volume_cols
        row = w.table_row()
        mountpoint = w.field(v, "Mountpoint")
        row.append(w.title_cell(name, mountpoint, mono_sub=True))
        row.append(w.table_cell(cols, "driver", self._VOL_DRIVER, w.quiet_text(driver)))
        kind, text = self._usage_text(self._users_of("Mounts", name))
        row.append(w.table_cell(cols, "used", self._VOL_USED,
                                w.usage_label(text, kind or "unused")))
        actions = Gtk.Box(spacing=2, halign=Gtk.Align.END)
        w.add_row_action(actions, "folder-open-symbolic", _("Browse files"),
                         lambda n=name: self._browse_volume(n), refreshes=False)
        w.add_row_action(actions, "info-outline-symbolic", _("Inspect"),
                         lambda n=name: self._inspect_dialog(
                             lambda: self._client().volume_inspect(n),
                             _("Volume: {name}").format(name=n)),
                         refreshes=False)
        w.add_row_action(actions, "user-trash-symbolic", _("Remove"),
                         lambda n=name: self._remove_volume(n))
        row.append(w.table_cell(cols, "actions", self._VOL_ACTIONS, actions))
        lrow = w.listbox_wrap(row, name, driver)
        lrow._docker_usage = kind
        return lrow

    def _browse_volume(self, name: str) -> None:
        client = self._client()
        nick = self._current_nickname()
        if client is None or not nick:
            return

        def list_dir(path: str, done) -> None:
            self._run_async(lambda: client.volume_list(name, path), done)

        def read_file(path: str, done) -> None:
            self._run_async(lambda: client.volume_read(name, path), done)

        def open_shell() -> None:
            if not self._open_command_terminal(
                    nick, client.volume_shell_command(name),
                    title=_("sh: {name}").format(name=name)):
                self._toast(_("Could not open shell"))

        VolumeBrowserDialog(self._window(), name, list_dir=list_dir,
                            read_file=read_file, open_shell=open_shell).present()

    def _remove_volume(self, name: str) -> None:
        client = self._client()
        if client is None:
            return

        def do(force: bool) -> None:
            self._run_async(
                lambda: client.remove_volume(name, force=force),
                lambda res, err: self._on_action(
                    _("Remove {name}").format(name=name),
                    res,
                    err,
                    self._refresh_volumes,
                ))

        self._confirm(heading=_("Remove volume?"), body=_("This will remove “{name}”.").format(name=name),
                      destructive_label=_("Remove"), on_confirm=do,
                      force_label=_("Force (-f)"))

    # -- Networks -------------------------------------------------------
    _NET_DRIVER = 100
    _NET_SCOPE = 70
    _NET_USED = 120
    _NET_ACTIONS = 2 * 34

    def _build_networks_section(self) -> Gtk.Widget:
        box, self._network_cols = self._build_listing_section(
            "_networks_list", "_networks_placeholder", _("Loading networks…"),
            "_networks_search", _("Filter by name / driver / id…"),
            self._filter_networks,
            columns=[(_("Name"), None, 0), (_("Driver"), "driver", self._NET_DRIVER),
                     (_("Scope"), "scope", self._NET_SCOPE),
                     (_("Used by"), "used", self._NET_USED),
                     ("", "actions", self._NET_ACTIONS)])
        return box

    def _filter_networks(self) -> None:
        self._filter_listing(self._networks_list, self._networks_placeholder,
                             self._networks_search, _("No matching networks"))

    def _refresh_networks(self) -> None:
        client = self._client()
        if client is None:
            return
        self._set_placeholder_loading(self._networks_placeholder, _("Loading networks…"))
        self._run_for_current_host(client.networks, self._on_networks)
        self._refresh_usage()

    def _on_networks(self, rows: Optional[List[dict]], err: Optional[Exception],
                     from_host: bool = True) -> None:
        self._cached_networks = rows if err is None else []
        self._populate_listing(self._networks_list, self._networks_placeholder,
                               rows, err, _("No networks"), self._network_row,
                               self._filter_networks, from_host=from_host)

    # Built-in networks docker won't let you remove — don't offer a dead button.
    _UNREMOVABLE_NETWORKS = {"bridge", "host", "none"}

    def _network_row(self, n: dict) -> Gtk.Widget:
        name = w.field(n, "Name")
        nid = w.field(n, "ID", "Id")
        driver = w.field(n, "Driver")
        scope = w.field(n, "Scope")
        cols = self._network_cols
        row = w.table_row()
        sub = nid.replace("sha256:", "")[:12]
        badge = None
        if name in self._UNREMOVABLE_NETWORKS:
            badge = Gtk.Label(label=_("Built-in"), valign=Gtk.Align.CENTER)
            badge.add_css_class("caption")
            badge.add_css_class("dim-label")
        row.append(w.title_cell(name, sub, mono_sub=True, extra=badge))
        row.append(w.table_cell(cols, "driver", self._NET_DRIVER, w.quiet_text(driver)))
        row.append(w.table_cell(cols, "scope", self._NET_SCOPE, w.quiet_text(scope)))
        kind, text = self._usage_text(self._users_of("Networks", name))
        row.append(w.table_cell(cols, "used", self._NET_USED,
                                w.usage_label(text, kind or "unused")))
        actions = Gtk.Box(spacing=2, halign=Gtk.Align.END)
        w.add_row_action(actions, "info-outline-symbolic", _("Inspect"),
                         lambda nm=name: self._inspect_dialog(
                             lambda: self._client().network_inspect(nm),
                             _("Network: {name}").format(name=nm)),
                         refreshes=False)
        if name not in self._UNREMOVABLE_NETWORKS:
            w.add_row_action(actions, "user-trash-symbolic", _("Remove"),
                             lambda nm=name: self._remove_network(nm))
        row.append(w.table_cell(cols, "actions", self._NET_ACTIONS, actions))
        sub_text = " · ".join(p for p in (driver, scope) if p)
        return w.listbox_wrap(row, name, sub_text, nid)

    def _remove_network(self, name: str) -> None:
        client = self._client()
        if client is None:
            return

        def do(_force: bool) -> None:
            self._run_async(
                lambda: client.remove_network(name),
                lambda res, err: self._on_action(
                    _("Remove {name}").format(name=name),
                    res,
                    err,
                    self._refresh_networks,
                ))

        self._confirm(heading=_("Remove network?"), body=_("This will remove “{name}”.").format(name=name),
                      destructive_label=_("Remove"), on_confirm=do)
