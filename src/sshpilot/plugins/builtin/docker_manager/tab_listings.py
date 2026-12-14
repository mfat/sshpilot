"""Docker Console tab: Listings."""

from __future__ import annotations

import json as _json
from typing import Callable, List, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from .dialogs import TextViewDialog, VolumeBrowserDialog  # noqa: E402
from . import widgets as w  # noqa: E402

from gettext import gettext as _  # noqa: E402


class ListingsTabMixin:
    def _build_listing_section(self, list_attr: str, ph_attr: str,
                               loading: str, search_attr: str, filter_hint: str,
                               refilter: Callable[[], None]) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        search = w.filter_entry(filter_hint, refilter)
        setattr(self, search_attr, search)
        box.append(search)
        scroller = Gtk.ScrolledWindow()
        scroller.set_vexpand(True)
        listbox = Gtk.ListBox()
        listbox.add_css_class("boxed-list")
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        scroller.set_child(listbox)
        ph = self._make_loading_placeholder(loading)
        setattr(self, list_attr, listbox)
        setattr(self, ph_attr, ph)
        box.append(w.wrap_with_overlay(scroller, ph))
        return box

    def _populate_listing(self, listbox: Gtk.ListBox, ph: Gtk.Widget,
                          rows: Optional[List[dict]], err: Optional[Exception],
                          empty: str, build_row: Callable[[dict], Gtk.Widget],
                          refilter: Callable[[], None]) -> None:
        w.clear_listbox(listbox)
        note = getattr(self, "_note_host_reply", None)
        if callable(note):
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
                        search: Gtk.SearchEntry, no_match: str) -> None:
        # An empty list already shows its "No …" or error placeholder.
        if listbox.get_first_child() is None:
            return
        if w.filter_listbox(listbox, search.get_text()):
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

    # -- Volumes --------------------------------------------------------
    def _build_volumes_section(self) -> Gtk.Widget:
        return self._build_listing_section(
            "_volumes_list", "_volumes_placeholder", _("Loading volumes…"),
            "_volumes_search", _("Filter by name / driver…"),
            self._filter_volumes)

    def _filter_volumes(self) -> None:
        self._filter_listing(self._volumes_list, self._volumes_placeholder,
                             self._volumes_search, _("No matching volumes"))

    def _refresh_volumes(self) -> None:
        client = self._client()
        if client is None:
            return
        self._set_placeholder_loading(self._volumes_placeholder, _("Loading volumes…"))
        self._run_for_current_host(client.volumes, self._on_volumes)

    def _on_volumes(self, rows: Optional[List[dict]], err: Optional[Exception]) -> None:
        self._populate_listing(self._volumes_list, self._volumes_placeholder,
                               rows, err, _("No volumes"), self._volume_row,
                               self._filter_volumes)

    def _volume_row(self, v: dict) -> Gtk.Widget:
        name = w.field(v, "Name")
        driver = w.field(v, "Driver")
        row = w.named_row(name, driver)
        w.add_row_action(row, "folder-open-symbolic", _("Browse files"),
                         lambda n=name: self._browse_volume(n), refreshes=False)
        w.add_row_action(row, "info-outline-symbolic", _("Inspect"),
                         lambda n=name: self._inspect_dialog(
                             lambda: self._client().volume_inspect(n),
                             _("Volume: {name}").format(name=n)),
                         refreshes=False)
        w.add_row_action(row, "user-trash-symbolic", _("Remove"),
                         lambda n=name: self._remove_volume(n))
        return w.listbox_wrap(row, name, driver)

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
    def _build_networks_section(self) -> Gtk.Widget:
        return self._build_listing_section(
            "_networks_list", "_networks_placeholder", _("Loading networks…"),
            "_networks_search", _("Filter by name / driver / id…"),
            self._filter_networks)

    def _filter_networks(self) -> None:
        self._filter_listing(self._networks_list, self._networks_placeholder,
                             self._networks_search, _("No matching networks"))

    def _refresh_networks(self) -> None:
        client = self._client()
        if client is None:
            return
        self._set_placeholder_loading(self._networks_placeholder, _("Loading networks…"))
        self._run_for_current_host(client.networks, self._on_networks)

    def _on_networks(self, rows: Optional[List[dict]], err: Optional[Exception]) -> None:
        self._populate_listing(self._networks_list, self._networks_placeholder,
                               rows, err, _("No networks"), self._network_row,
                               self._filter_networks)

    # Built-in networks docker won't let you remove — don't offer a dead button.
    _UNREMOVABLE_NETWORKS = {"bridge", "host", "none"}

    def _network_row(self, n: dict) -> Gtk.Widget:
        name = w.field(n, "Name")
        sub = " · ".join(p for p in (w.field(n, "Driver"), w.field(n, "Scope")) if p)
        row = w.named_row(name, sub)
        w.add_row_action(row, "info-outline-symbolic", _("Inspect"),
                         lambda nm=name: self._inspect_dialog(
                             lambda: self._client().network_inspect(nm),
                             _("Network: {name}").format(name=nm)),
                         refreshes=False)
        if name not in self._UNREMOVABLE_NETWORKS:
            w.add_row_action(row, "user-trash-symbolic", _("Remove"),
                             lambda nm=name: self._remove_network(nm))
        return w.listbox_wrap(row, name, sub, w.field(n, "ID", "Id"))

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
