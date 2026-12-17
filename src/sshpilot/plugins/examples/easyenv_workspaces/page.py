"""The EasyEnv page: widgets only.

Everything here runs on the GTK main thread and nothing here talks to the
network. The page shows what the plugin hands it (``show_signed_out`` and
``show``) and passes each click back to the plugin, which does the work off
the UI thread and calls ``show`` again.

Two layouts. As a rail view (``rail=True``) the workspaces are a list in
sshPilot's sidebar (``sidebar``), with the account, refresh, settings, search, filter
and New workspace around it, and the content area (``root``) lists every
workspace or, once one is picked, shows its machines. As a page (older
sshPilot) all of it is one tab: a bar on top and the list below.

The list is grouped (Running, Not running, Failed, and Ended when the filter
shows it), one row per workspace: its recipes' logos, the title and "N
machines · by X · 3h ago", the status, the time left and the actions. Colour
is kept for the status; New workspace is the one suggested action.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from . import connections, model  # noqa: E402

logger = logging.getLogger(__name__)

#: Seconds between refreshes while a workspace is starting, and otherwise.
#: Workspaces end on their own when their time is up, so the page keeps
#: asking even when nothing is starting, just not often.
FAST_REFRESH_SECONDS = 8
SLOW_REFRESH_SECONDS = 60

#: EasyEnv's symbolic mark, bundled with sshPilot after 6.6.1.
_BRAND_RESOURCE = "/io/github/mfat/sshpilot/icons/scalable/actions/easyenv-symbolic.svg"

#: EasyEnv's mark in colour, shipped with the plugin (sign-in screen).
COLOR_ICON = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "icons", "easyenv-color.svg")

#: Recipe logos shown on a row before the rest become "+N".
ROW_LOGOS = 3

CSS = """
.ee-row-title { font-weight: 600; }
.ee-group-title { font-weight: 700; opacity: 0.75; }
.ee-status { font-weight: 600; }
.ee-status.ee-running { color: #1a7f37; }
.ee-status.ee-starting { color: #1d5fbf; }
.ee-status.ee-failed { color: #b3261e; }
@media (prefers-color-scheme: dark) {
  .ee-status.ee-running { color: #57d38c; }
  .ee-status.ee-starting { color: #78a9ff; }
  .ee-status.ee-failed { color: #ff8a80; }
}
.ee-time-low { color: #c2410c; font-weight: 600; }
button.ee-ssh, menubutton.ee-ssh > button {
  background-color: alpha(@accent_bg_color, 0.14); color: @accent_color; font-weight: 600; }
button.ee-ssh:hover, menubutton.ee-ssh > button:hover {
  background-color: alpha(@accent_bg_color, 0.22); }
progressbar.ee-timebar > trough { min-height: 5px; border-radius: 99px;
                                   background-color: alpha(currentColor, 0.1); }
progressbar.ee-timebar > trough > progress { min-height: 5px; border-radius: 99px;
                                             background-color: #22c55e; }
progressbar.ee-timebar.ee-low > trough > progress { background-color: #e8743b; }
.ee-mono .subtitle { font-family: monospace; }
.ee-chip { border-radius: 8px; padding: 3px 8px 3px 4px;
           border: 1px solid alpha(currentColor, 0.12); }
flowbox.ee-templates > flowboxchild { padding: 0; border-radius: 10px; background: none; }
flowbox.ee-templates > flowboxchild:focus-visible { outline: 2px solid alpha(@accent_bg_color, 0.6);
                                                    outline-offset: 1px; }
.ee-tile { border-radius: 10px; padding: 10px 12px; min-height: 32px;
           border: 1px solid alpha(currentColor, 0.13); background-color: @card_bg_color; }
.ee-tile:hover { border-color: alpha(currentColor, 0.25); }
flowbox.ee-templates > flowboxchild:selected .ee-tile {
  border-color: @accent_bg_color; box-shadow: inset 0 0 0 1px @accent_bg_color;
  background-color: alpha(@accent_bg_color, 0.06); }
.ee-blank { min-width: 26px; min-height: 26px; border-radius: 7px;
            border: 1.5px dashed alpha(currentColor, 0.35); }
.ee-eyebrow { font-size: 13px; font-weight: 800; letter-spacing: 0.06em; }
.ee-ws-card { border-radius: 14px; background-color: @card_bg_color;
              border: 1px solid alpha(currentColor, 0.12); }
.ee-ws-title { font-size: 27px; font-weight: 800; }
.ee-ws-time { font-size: 17px; }
.ee-created { font-size: 14px; }
.ee-state { border-radius: 8px; padding: 5px 12px; font-size: 15px; font-weight: 700; }
.ee-state.ee-running { background-color: alpha(@success_color, 0.14); color: @success_color; }
.ee-state.ee-starting { background-color: alpha(@warning_color, 0.16); color: @warning_color; }
.ee-state.ee-not-started { background-color: alpha(@accent_color, 0.14); color: @accent_color; }
.ee-state.ee-ended { background-color: alpha(currentColor, 0.08); }
.ee-state.ee-failed { background-color: alpha(@error_color, 0.14); color: @error_color; }
button.ee-outline { background-color: @card_bg_color; border: 1px solid alpha(currentColor, 0.16);
                    border-radius: 8px; padding: 9px 18px; font-weight: 700; font-size: 15px; }
button.ee-outline.ee-compact { padding: 4px 12px; font-size: 14px; }
.ee-stop-square { min-width: 9px; min-height: 9px; border-radius: 2px;
                  border: 2px solid currentColor; }
button.ee-outline:hover { background-color: alpha(currentColor, 0.05); }
button.ee-ssh-big { border-radius: 8px; padding: 9px 12px; }
button.ee-outline.ee-icon { padding: 9px 12px; }
.ee-machines { border-radius: 14px; background-color: alpha(currentColor, 0.055); }
.ee-machine { border-radius: 12px; background-color: @card_bg_color;
              border: 1px solid alpha(currentColor, 0.1); }
.ee-machine-name { font-size: 18px; font-weight: 700; }
.ee-logo-tile { min-width: 44px; min-height: 44px; border-radius: 10px;
                background-color: @card_bg_color; border: 1px solid alpha(currentColor, 0.12); }
.ee-host { font-family: monospace; font-size: 14px; border-radius: 6px; padding: 3px 8px;
           background-color: @card_bg_color; border: 1px solid alpha(currentColor, 0.16); }
.ee-spec { font-size: 14px; border-radius: 6px; padding: 4px 9px;
           background-color: alpha(currentColor, 0.075); }
.ee-command { border-radius: 10px; background-color: alpha(currentColor, 0.05);
              border: 1px solid alpha(currentColor, 0.12); }
.ee-command label { font-family: monospace; font-size: 15px; }
.ee-stacks-label { font-size: 14px; font-weight: 700; }
.ee-stacks-text { font-size: 15px; }
.ee-step { min-width: 24px; min-height: 24px; border-radius: 99px; font-weight: 700;
           font-size: 12px; background-color: alpha(currentColor, 0.1); }
button.ee-wide { min-height: 40px; font-weight: 700; }
.ee-note { border-radius: 10px; padding: 8px 8px 8px 14px;
           background-color: @card_bg_color; border: 1px solid alpha(currentColor, 0.1); }
.ee-badge { border-radius: 6px; padding: 3px 10px; font-size: 12px; font-weight: 600; }
.ee-badge.ee-running { background-color: #E8F5E9; color: #062D1B; }
.ee-badge.ee-starting { background-color: #FFF4E5; color: #482909; }
.ee-badge.ee-not-started { background-color: #E8EAF6; color: #05205E; }
.ee-badge.ee-ended { background-color: #F3E8FF; color: #5B21B6; }
.ee-badge.ee-failed { background-color: #FDECEC; color: #8A1C1C; }
@media (prefers-color-scheme: dark) {
  .ee-badge.ee-running { background-color: #C6F1DA; }
  .ee-badge.ee-starting { background-color: #FCDEC0; }
  .ee-badge.ee-not-started { background-color: #D7E4FF; }
  .ee-badge.ee-ended { background-color: #2A1F47; color: #C4B5FD; }
  .ee-badge.ee-failed { background-color: #5C1D1D; color: #F5C2C2; }
}
.ee-logo { background-color: #e5e7eb; border-radius: 99px; padding: 3px; }
.ee-stack-group { font-weight: 700; opacity: 0.6; }
.ee-logo.ee-stack { border-radius: 6px; background-color: alpha(currentColor, 0.08); }
.ee-more { background-color: alpha(currentColor, 0.1); border-radius: 99px;
           padding: 0 6px; font-size: 11px; font-weight: 600; }
.ee-banner { border-radius: 10px; padding: 10px 14px;
             background-color: alpha(@error_color, 0.12); }
.ee-banner.low { background-color: alpha(@warning_color, 0.14); }
.ee-banner.info { background-color: alpha(#3b82f6, 0.12); }
.ee-pill { border-radius: 99px; padding: 2px 10px; font-weight: 700;
           background-color: alpha(currentColor, 0.12); }
.ee-dot { min-width: 8px; min-height: 8px; border-radius: 99px; }
.ee-dot.ee-running { background-color: rgba(34, 197, 94, 0.95); }
.ee-dot.ee-starting { background-color: rgba(59, 130, 246, 0.95); }
.ee-dot.ee-not-started { background-color: transparent;
                         box-shadow: inset 0 0 0 1.5px alpha(currentColor, 0.5); }
.ee-dot.ee-failed { background-color: rgba(239, 68, 68, 0.95); }
.ee-dot.ee-ended { background-color: rgba(107, 114, 128, 0.6); }
"""

_css_done = False


def _install_css():
    global _css_done
    if _css_done:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = Gtk.CssProvider()
    if hasattr(provider, "load_from_string"):
        provider.load_from_string(CSS)
    else:
        provider.load_from_data(CSS.encode("utf-8"))
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    # The plugin's own symbolic icons (ee-workspace, ee-machine), recoloured
    # with the theme like any other.
    Gtk.IconTheme.get_for_display(display).add_search_path(os.path.dirname(COLOR_ICON))
    _css_done = True


def _margins(widget, px):
    widget.set_margin_top(px)
    widget.set_margin_bottom(px)
    widget.set_margin_start(px)
    widget.set_margin_end(px)


def _clear(box):
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def _label(text, *classes, xalign=0.0, wrap=False):
    lbl = Gtk.Label(label=text)
    lbl.set_xalign(xalign)
    lbl.set_wrap(wrap)
    for c in classes:
        lbl.add_css_class(c)
    return lbl


def _pill(text, style=""):
    lbl = _label(text, "ee-pill", "caption", xalign=0.5)
    if style:
        lbl.add_css_class(style)
    lbl.set_valign(Gtk.Align.CENTER)
    return lbl


def _spacer():
    box = Gtk.Box()
    box.set_hexpand(True)
    return box


def _spinner():
    spinner = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner(spinning=True)
    spinner.set_valign(Gtk.Align.CENTER)
    return spinner


def _icon_button(icon, tooltip, callback, *classes):
    btn = Gtk.Button.new_from_icon_name(icon)
    btn.set_tooltip_text(tooltip)
    btn.set_valign(Gtk.Align.CENTER)
    btn.add_css_class("flat")
    for c in classes:
        btn.add_css_class(c)
    btn.connect("clicked", lambda _b: callback())
    return btn


def _text_button(text, callback, *classes):
    btn = Gtk.Button(label=text)
    btn.set_valign(Gtk.Align.CENTER)
    for c in classes:
        btn.add_css_class(c)
    btn.connect("clicked", lambda _b: callback())
    return btn


def _menu(items):
    """A ⋮ button whose popover holds plain buttons: (label, callback, destructive)."""
    button = Gtk.MenuButton(icon_name="view-more-symbolic")
    button.add_css_class("flat")
    button.set_valign(Gtk.Align.CENTER)
    button.set_tooltip_text("More")
    popover = Gtk.Popover()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    _margins(box, 4)
    for text, callback, destructive in items:
        item = Gtk.Button()
        item.add_css_class("flat")
        lbl = _label(text)
        if destructive:
            lbl.add_css_class("error")
        item.set_child(lbl)

        def clicked(_b, cb=callback):
            popover.popdown()
            cb()

        item.connect("clicked", clicked)
        box.append(item)
    popover.set_child(box)
    button.set_popover(popover)
    return button


def open_uri(parent, url, notify):
    """The system browser. Buying hours ends in a card payment, which belongs
    where the person's password manager and saved cards are."""
    try:
        Gtk.UriLauncher.new(url).launch(parent, None, None, None)
        return
    except Exception:  # noqa: BLE001 - GTK older than 4.10
        pass
    try:
        Gio.AppInfo.launch_default_for_uri(url, None)
    except Exception:  # noqa: BLE001
        logger.warning("could not open %s", url, exc_info=True)
        notify(f"Open {url} in your browser")


def copy_text(widget, text):
    clipboard = widget.get_clipboard()
    try:
        clipboard.set(text)
    except Exception:  # noqa: BLE001 - PyGObject without the override
        clipboard.set_content(Gdk.ContentProvider.new_for_value(text))


def confirm(parent, heading, body, action, callback, destructive=True):
    dialog = Adw.AlertDialog(heading=heading, body=body)
    dialog.add_response("cancel", "Cancel")
    dialog.add_response("go", action)
    dialog.set_response_appearance(
        "go", Adw.ResponseAppearance.DESTRUCTIVE if destructive
        else Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response("cancel")
    dialog.set_close_response("cancel")
    dialog.connect("response", lambda _d, r: callback() if r == "go" else None)
    dialog.present(parent)


class Page:
    def __init__(self, plugin, rail=False):
        self.plugin = plugin
        self.rail = rail
        self.state = None
        self._list_key = None
        self._header_key = None
        self._timers = []          # (Gtk.Label, view) ticking each second
        self._tick_id = None
        self._refresh_id = None
        self._busy = set()         # workspace uuids with an action under way
        self._textures = {}        # (logo url, size) -> Gdk.Texture, or None when it failed
        _install_css()

        self._selected = None      # the workspace picked in the sidebar (rail)
        self._details_key = None
        self._details = None

        self.root = Gtk.Stack()
        self.root.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.root.add_named(self._build_loading(), "loading")
        self.root.add_named(self._build_gate(), "gate")
        if rail:
            self.root.add_named(self._build_rail_content(), "dashboard")
            self.sidebar = self._build_rail_sidebar()
        else:
            self.sidebar = None
            self.root.add_named(self._build_dashboard(), "dashboard")
        self._show_face("loading")
        self.root.connect("map", lambda *_a: self._on_map())
        self.root.connect("unmap", lambda *_a: self._stop_timers())

    # --- logos ----------------------------------------------------------------

    def logo_chip(self, url, title, size=20):
        """A recipe's logo on the dashboard's round grey chip."""
        image = Gtk.Image.new_from_icon_name("application-x-executable-symbolic")
        image.set_pixel_size(size)
        chip = Gtk.Box()
        chip.add_css_class("ee-logo")
        chip.set_valign(Gtk.Align.CENTER)
        chip.append(image)
        if title:
            chip.set_tooltip_text(title)
        self.set_logo(image, url, size)
        return chip

    def set_logo(self, image, url, size):
        if not url:
            image.set_from_icon_name("application-x-executable-symbolic")
            image.set_pixel_size(size)
            return
        key = (url, size)
        if key in self._textures:
            self._apply_texture(image, self._textures[key], size)
            return
        image.url = url

        def loaded(path):
            if key not in self._textures:
                self._textures[key] = self._texture(path, size)
            # A recycled list row may show another recipe by now.
            if getattr(image, "url", None) == url:
                self._apply_texture(image, self._textures[key], size)

        self.plugin.logo(url, loaded)

    @staticmethod
    def _texture(path, size):
        if not path:
            return None
        try:
            # Rendered at twice the size, so it stays sharp on a HiDPI screen.
            pixbuf = GdkPixbuf.Pixbuf.new_from_file_at_scale(path, size * 2, size * 2, True)
            return Gdk.Texture.new_for_pixbuf(pixbuf)
        except Exception:  # noqa: BLE001 - no SVG loader, or not an image
            try:
                return Gdk.Texture.new_from_filename(path)
            except Exception:  # noqa: BLE001
                return None

    @staticmethod
    def _apply_texture(image, texture, size):
        if texture is None:
            image.set_from_icon_name("application-x-executable-symbolic")
        else:
            image.set_from_paintable(texture)
        image.set_pixel_size(size)

    # --- the three faces ------------------------------------------------------

    def _build_loading(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        spinner = _spinner()
        spinner.set_size_request(32, 32)
        box.append(spinner)
        box.append(_label("Loading EasyEnv", "dim-label", xalign=0.5))
        return box

    @staticmethod
    def _step(number):
        """A step's number in a round badge, centred in its row (a row's
        prefix is stretched to the row's height otherwise)."""
        badge = _label(number, "ee-step", xalign=0.5)
        badge.set_valign(Gtk.Align.CENTER)
        badge.set_halign(Gtk.Align.CENTER)
        return badge

    def _build_gate(self):
        """Signing in: the mark, one line on what this is, the two steps
        (copy the token from the dashboard, paste it here) and Sign in."""
        clamp = Adw.Clamp(maximum_size=420)
        clamp.set_valign(Gtk.Align.CENTER)
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        _margins(col, 32)

        logo = Gtk.Image.new_from_file(COLOR_ICON)
        logo.set_pixel_size(56)
        logo.set_halign(Gtk.Align.CENTER)
        col.append(logo)

        title = _label("Connect EasyEnv", "title-1", xalign=0.5)
        title.set_margin_top(6)
        col.append(title)
        col.append(_label(
            "Create labs on easyenv.io and open their machines as ordinary "
            "SSH connections.", "dim-label", xalign=0.5, wrap=True))

        steps = Adw.PreferencesGroup()
        steps.set_margin_top(12)
        step1 = Adw.ActionRow(title="Copy your token",
                              subtitle="From the dashboard's Integration page")
        step1.add_prefix(self._step("1"))
        open_btn = Gtk.Button()
        open_btn.set_child(Adw.ButtonContent(icon_name="external-link-symbolic",
                                             label="Open dashboard"))
        open_btn.set_valign(Gtk.Align.CENTER)
        open_btn.connect("clicked", lambda _b: self._open_token_page())
        step1.add_suffix(open_btn)
        step1.set_activatable_widget(open_btn)
        steps.add(step1)

        self._token_row = Adw.PasswordEntryRow(title="Paste it here")
        self._token_row.add_prefix(self._step("2"))
        self._token_row.connect("entry-activated", lambda _r: self._sign_in())
        self._token_row.connect("changed", lambda _r: self._gate_error.set_visible(False))
        steps.add(self._token_row)
        col.append(steps)

        self._gate_error = _label("", "error", xalign=0.5, wrap=True)
        self._gate_error.set_visible(False)
        col.append(self._gate_error)

        self._signin_btn = Gtk.Button(label="Sign in")
        self._signin_btn.add_css_class("suggested-action")
        self._signin_btn.add_css_class("ee-wide")
        self._signin_btn.set_margin_top(6)
        self._signin_btn.connect("clicked", lambda _b: self._sign_in())
        col.append(self._signin_btn)

        col.append(_label(
            "Saved in ~/.config/easyenv/config.yaml, shared with the easyenv CLI.",
            "dim-label", "caption", xalign=0.5, wrap=True))
        clamp.set_child(col)
        return clamp

    def _show_face(self, name):
        """loading, gate or dashboard, in the content and the sidebar alike."""
        self.root.set_visible_child_name(name)
        if self.sidebar is not None:
            self.sidebar.set_visible_child_name(name)

    def _build_account_button(self):
        # The account button's face is built once and updated in place, so
        # the breakpoints keep hold of the widgets they hide.
        self._account_button = Gtk.MenuButton()
        self._account_button.set_tooltip_text("Account, hours and sign out")
        self._account_button.set_popover(Gtk.Popover())
        face = Gtk.Box(spacing=8)
        # GNOME's avatar: initials and a colour from the name, or the
        # account's picture when it has one.
        self._face_avatar = Adw.Avatar.new(24, "EasyEnv", True)
        self._face_avatar.set_valign(Gtk.Align.CENTER)
        face.append(self._face_avatar)
        self._face_name = _label("", "heading")
        self._face_name.set_ellipsize(Pango.EllipsizeMode.END)
        self._face_name.set_width_chars(6)
        self._face_name.set_max_width_chars(16)
        self._face_name.set_valign(Gtk.Align.CENTER)
        if self.rail:
            # The sidebar is narrow: the hours go under the name, which then
            # has the row's width to itself.
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            text.set_valign(Gtk.Align.CENTER)
            text.set_hexpand(True)
            self._face_name.set_xalign(0)
            text.append(self._face_name)
            self._face_hours = _label("", "caption", "dim-label")
            self._face_hours.set_xalign(0)
            text.append(self._face_hours)
            face.append(text)
        else:
            face.append(self._face_name)
            self._face_hours = _pill("")
            face.append(self._face_hours)
        face.append(Gtk.Image.new_from_icon_name("pan-down-symbolic"))
        self._account_button.set_child(face)
        return self._account_button

    def _settings_button(self):
        return _icon_button("emblem-system-symbolic", "EasyEnv settings", self._open_settings)

    def _build_search(self):
        self._search = Gtk.SearchEntry(placeholder_text="Search labs")
        self._search.set_hexpand(True)
        self._search.set_width_chars(12)
        self._search.connect("search-changed", lambda _e: self._render_list(force=True))
        return self._search

    def _build_filter(self):
        # Which workspaces to list: one button showing the current choice and
        # its count, the three choices behind it. Three linked buttons with
        # counts took a third of the bar.
        self._show = "active"
        self._filter = Gtk.MenuButton()
        self._filter.set_tooltip_text("Which labs to list")
        face = Gtk.Box(spacing=6)
        face.append(Gtk.Image.new_from_icon_name("view-list-symbolic"))
        self._filter_label = _label("Active")
        face.append(self._filter_label)
        face.append(Gtk.Image.new_from_icon_name("pan-down-symbolic"))
        self._filter.set_child(face)
        popover = Gtk.Popover()
        items = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        _margins(items, 4)
        self._filter_items = {}
        for key, label in model.FILTERS:
            item = Gtk.Button()
            item.add_css_class("flat")
            row = Gtk.Box(spacing=10)
            check = Gtk.Image.new_from_icon_name("object-select-symbolic")
            row.append(check)
            name = _label(label)
            name.set_hexpand(True)
            row.append(name)
            count = _label("", "dim-label", "numeric")
            row.append(count)
            item.set_child(row)
            item.connect("clicked", self._filter_chosen, key, popover)
            items.append(item)
            self._filter_items[key] = (check, count, label)
        popover.set_child(items)
        self._filter.set_popover(popover)
        return self._filter

    def _build_body(self):
        """The banners, the grouped list and what is said when it is empty."""
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        _margins(body, 18)
        body.set_margin_bottom(24)
        self._build_banners(body)

        # One boxed list per section; rebuilt whole by _render_list.
        self._groups = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self._groups.set_valign(Gtk.Align.START)
        body.append(self._groups)

        self._empty = Adw.StatusPage()
        self._set_brand_icon(self._empty)
        self._empty.set_child(self._empty_actions(new_lab=False))
        self._empty.set_visible(False)
        body.append(self._empty)

        self._status = self._status_label()
        body.append(self._status)
        return body

    @staticmethod
    def _status_label():
        """A line about the last refresh, centred under the notices."""
        label = _label("", "dim-label", "caption", xalign=0.5, wrap=True)
        label.set_justify(Gtk.Justification.CENTER)
        return label

    def _empty_actions(self, new_lab=True):
        """The empty page's button: New Lab, or Try again when EasyEnv could
        not be reached (``_render_empty`` shows one)."""
        box = Gtk.Box(halign=Gtk.Align.CENTER)
        self._empty_new = Gtk.Button()
        self._empty_new.set_child(Adw.ButtonContent(icon_name="list-add-symbolic", label="New Lab"))
        self._empty_new.add_css_class("suggested-action")
        self._empty_new.add_css_class("pill")
        self._empty_new.connect("clicked", lambda _b: self._open_create_dialog())
        self._empty_new.set_visible(new_lab)
        self._empty_new.wanted = new_lab
        box.append(self._empty_new)
        self._empty_retry = Gtk.Button()
        self._empty_retry.set_child(Adw.ButtonContent(icon_name="view-refresh-symbolic", label="Try Again"))
        self._empty_retry.add_css_class("pill")
        self._empty_retry.connect("clicked", lambda _b: self.plugin.refresh())
        self._empty_retry.set_visible(False)
        box.append(self._empty_retry)
        return box

    def _set_brand_icon(self, status_page):
        """EasyEnv's mark on a status page: sshPilot's symbolic one, which
        follows the theme, where sshPilot bundles it, else the colour logo
        shipped with the plugin."""
        try:
            gfile = Gio.File.new_for_uri("resource://" + _BRAND_RESOURCE)
            Gio.resources_get_info(_BRAND_RESOURCE, Gio.ResourceLookupFlags.NONE)
            theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
            status_page.set_paintable(theme.lookup_by_gicon(
                Gio.FileIcon.new(gfile), 128, 1, Gtk.TextDirection.NONE, 0))
            return
        except Exception:  # noqa: BLE001 - not bundled (sshPilot 6.6.1 and older)
            pass
        try:
            status_page.set_paintable(Gdk.Texture.new_from_filename(COLOR_ICON))
        except Exception:  # noqa: BLE001
            status_page.set_icon_name("network-server-symbolic")

    def _build_banners(self, body):
        """Out of hours, and no usable SSH key: appended to ``body``."""
        # Out of hours, or nearly: said above the workspaces, because that is
        # where someone is looking when Start does not work.
        self._banner, self._banner_label = self._make_banner()
        self._banner.append(_text_button("Buy hours", self._buy_hours,
                                         "suggested-action", "pill"))
        body.append(self._banner)

        # No usable SSH key: said before anyone presses SSH and reads
        # "Permission denied (publickey)" in a terminal.
        self._key_banner, self._key_label = self._make_banner("note")
        self._key_add = _text_button("Add this computer's key", self.plugin.add_this_key)
        self._key_banner.append(self._key_add)
        self._key_keys = _text_button("SSH keys", self._open_keys_page)
        self._key_banner.append(self._key_keys)
        body.append(self._key_banner)

    def _build_dashboard(self):
        """One bar on top: who you are (and every account thing behind it),
        the search, which workspaces to list, and New workspace."""
        view = Adw.ToolbarView()
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        _margins(bar, 12)
        bar.set_margin_bottom(0)
        bar.append(self._build_account_button())
        bar.append(self._build_search())
        bar.append(self._build_filter())

        self._refresh_btn = _icon_button("view-refresh-symbolic", "Refresh",
                                         self.plugin.refresh)
        bar.append(self._refresh_btn)
        bar.append(self._settings_button())
        new_btn = Gtk.Button()
        new_btn.set_child(Adw.ButtonContent(icon_name="list-add-symbolic",
                                            label="New lab"))
        new_btn.add_css_class("suggested-action")
        new_btn.connect("clicked", lambda _b: self._open_create_dialog())
        bar.append(new_btn)
        new_icon = Gtk.Button.new_from_icon_name("list-add-symbolic")
        new_icon.set_tooltip_text("New lab")
        new_icon.add_css_class("suggested-action")
        new_icon.set_visible(False)
        new_icon.connect("clicked", lambda _b: self._open_create_dialog())
        bar.append(new_icon)
        view.add_top_bar(bar)
        self._narrow_setters = [(new_btn, False), (new_icon, True)]
        self._narrower_setters = [(self._face_name, False)]
        self._narrowest_setters = [(self._face_hours, False)]

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        clamp = Adw.Clamp(maximum_size=1400, tightening_threshold=1400)
        clamp.set_child(self._build_body())
        scroller.set_child(clamp)
        view.set_content(scroller)

        # sshPilot opens at 1024px with a 300px sidebar, which leaves the page
        # about 720px: in one row at full size the bar pushed the window wider
        # than the screen. Below these widths the bar sheds labels instead:
        # New workspace's label first, then the account's name, then its hours.
        bin_ = Adw.BreakpointBin()
        bin_.set_size_request(360, 240)
        bin_.set_child(view)
        narrow = self._narrow_setters
        narrower = narrow + self._narrower_setters
        for condition, setters in (("max-width: 900sp", narrow),
                                   ("max-width: 660sp", narrower),
                                   ("max-width: 540sp", narrower + self._narrowest_setters)):
            breakpoint = Adw.Breakpoint.new(Adw.BreakpointCondition.parse(condition))
            for widget, visible in setters:
                value = GObject.Value(bool, visible)
                breakpoint.add_setter(widget, "visible", value)
            bin_.add_breakpoint(breakpoint)
        return bin_

    # --- the rail view's two halves -------------------------------------------

    def _build_rail_sidebar(self):
        """The account, the search and filter, the workspaces, New workspace:
        everything that picks what the content area shows."""
        stack = Gtk.Stack()
        stack.set_vexpand(True)

        loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        loading.set_valign(Gtk.Align.CENTER)
        loading.append(_spinner())
        stack.add_named(loading, "loading")

        gate = _label("Sign in to EasyEnv to see your labs here.",
                      "dim-label", xalign=0.5, wrap=True)
        _margins(gate, 24)
        gate.set_valign(Gtk.Align.CENTER)
        stack.add_named(gate, "gate")

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        top = Gtk.Box(spacing=6)
        _margins(top, 6)
        top.set_margin_bottom(0)
        account = self._build_account_button()
        account.add_css_class("flat")
        account.set_hexpand(True)
        self._face_name.set_hexpand(True)
        self._face_name.set_max_width_chars(-1)
        top.append(account)
        self._refresh_btn = _icon_button("view-refresh-symbolic", "Refresh",
                                         self.plugin.refresh)
        top.append(self._refresh_btn)
        top.append(self._settings_button())
        side.append(top)

        find = Gtk.Box(spacing=6)
        _margins(find, 6)
        find.append(self._build_search())
        self._build_filter()
        # The filter shows its choice and count on the list's first row; the
        # button itself keeps just the icon, so the search keeps its width.
        self._filter.set_child(Gtk.Image.new_from_icon_name("view-list-symbolic"))
        find.append(self._filter)
        side.append(find)
        # Which labs are listed, and how many: the filter's choice.
        self._list_heading = _label("", "caption-heading", "dim-label")
        self._list_heading.set_margin_start(14)
        self._list_heading.set_margin_top(6)
        self._list_heading.set_margin_bottom(2)
        side.append(self._list_heading)

        self._list = Gtk.ListBox()
        self._list.add_css_class("navigation-sidebar")
        self._list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._list.connect("row-selected", self._row_selected)
        self._list_updating = False
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.set_child(self._list)
        side.append(scroller)

        new_btn = Gtk.Button()
        new_btn.set_child(Adw.ButtonContent(icon_name="list-add-symbolic",
                                            label="New Lab"))
        new_btn.add_css_class("suggested-action")
        new_btn.connect("clicked", lambda _b: self._open_create_dialog())
        foot = Gtk.Box()
        _margins(foot, 8)
        new_btn.set_hexpand(True)
        foot.append(new_btn)
        side.append(Gtk.Separator())
        side.append(foot)
        stack.add_named(side, "dashboard")
        return stack

    def _build_rail_content(self):
        """The lab picked in the sidebar, with the account's notices above
        it; what is said when there is none to pick."""
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        notices = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        notices.set_margin_top(18)
        notices.set_margin_start(24)
        notices.set_margin_end(24)
        self._build_banners(notices)
        self._status = self._status_label()
        notices.append(self._status)
        self._notices = notices
        clamp = Adw.Clamp(maximum_size=880, tightening_threshold=880)
        clamp.set_child(notices)
        outer.append(clamp)

        self._content = Gtk.Stack()
        self._content.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._content.set_vexpand(True)
        self._empty = Adw.StatusPage()
        self._set_brand_icon(self._empty)
        self._empty.set_child(self._empty_actions(new_lab=True))
        self._content.add_named(self._empty, "empty")
        self._details_holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._details_holder.set_vexpand(True)
        self._content.add_named(self._details_holder, "details")
        outer.append(self._content)
        self._sync_notices()
        return outer

    def _sync_notices(self):
        """The notices' strip takes room only when it says something."""
        notices = getattr(self, "_notices", None)
        if notices is None:
            return
        shown = (self._banner.get_visible() or self._key_banner.get_visible()
                 or bool(self._status.get_text()))
        notices.set_visible(shown)

    def focus_search(self):
        """Ctrl+F while the view is shown."""
        if self.root.get_visible_child_name() != "dashboard":
            return False
        self._search.grab_focus()
        return True

    def _row_selected(self, _list, row):
        if self._list_updating:
            return
        self._selected = getattr(row, "uuid", None) if row is not None else None
        self._details_key = None
        self._render_selection()

    def select(self, uuid):
        """Show a workspace's machines (a card was clicked)."""
        for row in self._rows():
            if getattr(row, "uuid", None) == uuid:
                self._list.select_row(row)
                return

    def _rows(self):
        row = self._list.get_first_child()
        while row is not None:
            yield row
            row = row.get_next_sibling()

    def _render_rail_list(self, views, counts):
        """The sidebar's rows, one per lab listed; the one shown stays
        picked, else the first."""
        label = dict(model.FILTERS)[self._show]
        self._list_heading.set_text(f"{label} labs  ·  {counts[self._show]}")
        self._list_updating = True
        try:
            self._list.remove_all()
            listed = {v["uuid"] for v in views}
            want = self._selected if self._selected in listed else (
                views[0]["uuid"] if views else None)
            chosen = None
            for v in views:
                row = self._row(v, v["title"], model.row_caption(v, datetime.now(timezone.utc)))
                row.caption.ee_text = model.row_caption
                self._timers.append((row.caption, v))
                self._list.append(row)
                if v["uuid"] == want:
                    chosen = row
            if chosen is not None:
                self._list.select_row(chosen)
            self._selected = getattr(chosen, "uuid", None)
        finally:
            self._list_updating = False
        self._render_selection()

    def _row(self, v, title, caption, icon=None):
        row = Gtk.ListBoxRow()
        row.uuid = v["uuid"] if v is not None else None
        box = Gtk.Box(spacing=10)
        _margins(box, 6)
        if icon:
            box.append(Gtk.Image.new_from_icon_name(icon))
        elif v["state"] == model.STARTING:
            # Working on it: a spinner where the status dot goes.
            spinner = _spinner()
            spinner.set_size_request(12, 12)
            spinner.set_tooltip_text(v["label"])
            box.append(spinner)
        else:
            dot = Gtk.Box()
            dot.add_css_class("ee-dot")
            dot.add_css_class(v["style"])
            dot.set_valign(Gtk.Align.CENTER)
            dot.set_tooltip_text(v["label"])
            box.append(dot)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text.set_hexpand(True)
        name = _label(title)
        name.set_ellipsize(Pango.EllipsizeMode.END)
        text.append(name)
        row.caption = _label(caption, "dim-label", "caption")
        row.caption.set_ellipsize(Pango.EllipsizeMode.END)
        if v is not None:
            text.append(row.caption)
        box.append(text)
        if v is None:
            box.append(row.caption)
        elif v["uuid"] in self._busy:
            box.append(_spinner())
        elif self._running_machines(v):
            # Shown while the pointer is on the row: one machine opens as
            # SSH opens it, several in one split view, a pane each.
            ssh = Gtk.Button.new_from_icon_name("utilities-terminal-symbolic")
            ssh.add_css_class("flat")
            ssh.set_valign(Gtk.Align.CENTER)
            count = len(self._running_machines(v))
            ssh.set_tooltip_text("Open console" if count == 1 else
                                 "Open console for all machines")
            ssh.connect("clicked", lambda _b, v=v: self.plugin.ssh_lab(v))
            ssh.set_opacity(0)
            hover = Gtk.EventControllerMotion()
            hover.connect("enter", lambda *_a, b=ssh: b.set_opacity(1))
            hover.connect("leave", lambda *_a, b=ssh: b.set_opacity(0))
            row.add_controller(hover)
            box.append(ssh)
        row.set_child(box)
        return row

    def _render_selection(self):
        """The content area: the cards, or the picked workspace's machines."""
        views = {v["uuid"]: v for v in (self.state or {}).get("workspaces") or []}
        v = views.get(self._selected)
        if v is None:
            self._details_key = None
            self._details = None
            self._content.set_visible_child_name("empty")
            return
        key = json.dumps([v["uuid"], v["title"], v["state"], v["progress"],
                          [(m["uuid"], m["title"], m["state"]) for m in v["machines"]],
                          v["uuid"] in self._busy])
        if key != self._details_key:
            from .dialogs import DetailsPane

            self._details_key = key
            _clear(self._details_holder)
            self._details = DetailsPane(self, v)
            self._details_holder.append(self._details.widget)
            self._details.load()
        self._content.set_visible_child_name("details")

    @staticmethod
    def _make_banner(kind=""):
        banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        banner.add_css_class("ee-note" if kind == "note" else "ee-banner")
        if kind and kind != "note":
            banner.add_css_class(kind)
        icon = Gtk.Image.new_from_icon_name(
            "dialog-password-symbolic" if kind == "note" else
            "dialog-information-symbolic" if kind == "info" else "dialog-warning-symbolic")
        icon.set_valign(Gtk.Align.CENTER)
        banner.append(icon)
        label = _label("", wrap=True)
        label.set_hexpand(True)
        banner.append(label)
        banner.set_visible(False)
        return banner, label

    # --- what the plugin calls -------------------------------------------------

    def show_signed_out(self, message=""):
        self.state = None
        self._list_key = self._header_key = None
        self._stop_timers()
        self._signin_btn.set_sensitive(True)
        self._signin_btn.set_label("Sign in")
        self._gate_error.set_text(message or "")
        self._gate_error.set_visible(bool(message))
        self._show_face("gate")

    def signing_in_failed(self, message):
        self.show_signed_out(message)

    def show(self, state):
        """state: {account, accounts, workspaces, fetched_at, key_status, local_key}"""
        self.state = state
        self._token_row.set_text("")
        self._show_face("dashboard")
        self._render_header()
        self._render_key_banner()
        self._render_list()
        self._schedule()

    def set_status(self, text):
        self._status.set_text(text or "")
        self._sync_notices()

    def set_busy(self, uuid, on):
        (self._busy.add if on else self._busy.discard)(uuid)
        self._render_list(force=True)

    def set_refreshing(self, on):
        self._refresh_btn.set_sensitive(not on)

    # --- links ------------------------------------------------------------------

    def _open(self, url):
        open_uri(self.root.get_root(), url, self.plugin.notify)

    def _open_token_page(self):
        self._open(self.plugin.token_url())

    def _open_keys_page(self):
        self._open(self.plugin.keys_url())

    def _buy_hours(self):
        self._open(self.plugin.buy_hours_url())

    def open_upgrade(self):
        self._open(self.plugin.upgrade_url())

    def _sign_in(self):
        token = self._token_row.get_text().strip()
        if not token:
            self._gate_error.set_text("Paste the token from the dashboard first.")
            self._gate_error.set_visible(True)
            return
        self._signin_btn.set_sensitive(False)
        self._signin_btn.set_label("Checking the token...")
        self.plugin.sign_in(token)

    # --- header ---------------------------------------------------------------

    def _render_header(self):
        account = self.state.get("account") or {}
        accounts = self.state.get("accounts") or []
        key = json.dumps([account, accounts], sort_keys=True, default=str)
        credit = account.get("credit") or {}
        self._render_banner(credit)
        # Rebuilt only when something in it changed: rebuilding on every
        # refresh destroyed the account picker under the pointer and closed
        # its popover before anyone could choose.
        if key == self._header_key:
            return
        self._header_key = key
        self._face_avatar.set_text(account.get("title") or "EasyEnv")
        self._set_photo(self._face_avatar, account.get("photo"))
        self._face_name.set_text(account.get("title") or "EasyEnv")
        self._account_button.set_tooltip_text(
            f"{account.get('title') or 'EasyEnv'}: account, hours and sign out")
        self._face_hours.set_text(self._hours_text(credit))
        for c in ("error", "warning", "success"):
            self._face_hours.remove_css_class(c)
        style = self._hours_style(credit)
        if style:
            self._face_hours.add_css_class(style)
        if self.rail:
            # Low or out of hours is said in colour, not dimmed.
            (self._face_hours.remove_css_class if style else
             self._face_hours.add_css_class)("dim-label")
            self._face_hours.set_visible(bool(credit.get("text")))
        else:
            # Hidden by default when there is nothing to say; the breakpoints
            # only ever hide it further.
            self._face_hours.set_opacity(1 if credit.get("text") else 0)
        self._account_button.set_popover(self._account_menu(account, accounts, credit))

    @staticmethod
    def _hours_text(credit):
        if credit.get("state") == "unlimited":
            return "Unlimited"
        return credit.get("text") or ""

    @staticmethod
    def _hours_style(credit):
        return {"empty": "error", "low": "warning",
                "unlimited": "success"}.get(credit.get("state"), "")

    def _hours_pill(self, credit):
        pill = _pill(self._hours_text(credit), self._hours_style(credit))
        pill.set_tooltip_text("Lab time left on this account")
        return pill

    def _set_photo(self, avatar, url):
        """The account's picture on ``avatar``, once it is on disk (cached
        as recipe logos are); initials until then, or when there is none."""
        avatar.set_custom_image(None)
        if not url:
            return
        avatar.photo_url = url

        def loaded(path):
            if not path or getattr(avatar, "photo_url", None) != url:
                return
            try:
                avatar.set_custom_image(Gdk.Texture.new_from_filename(path))
            except Exception:  # noqa: BLE001 - not an image GTK reads: keep the initials
                logger.info("easyenv: could not show the account picture", exc_info=True)

        self.plugin.logo(url, loaded)

    def _account_menu(self, account, accounts, credit):
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        _margins(box, 10)
        box.set_size_request(280, -1)

        who = Gtk.Box(spacing=10)
        avatar = Adw.Avatar.new(36, account.get("title") or "EasyEnv", True)
        self._set_photo(avatar, account.get("photo"))
        avatar.set_valign(Gtk.Align.CENTER)
        who.append(avatar)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        name = _label(account.get("title") or "", "heading")
        name.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
        name.set_max_width_chars(28)
        text.append(name)
        if account.get("email") and account["email"] != account.get("title"):
            # Which login this is, when the name above is not the email.
            email = _label(account["email"], "dim-label", "caption")
            email.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            email.set_max_width_chars(32)
            text.append(email)
        facts = Gtk.Box(spacing=6)
        if account.get("plan"):
            facts.append(_pill(account["plan"].upper(), "accent"))
        if credit.get("text"):
            facts.append(self._hours_pill(credit))
        text.append(facts)
        who.append(text)
        box.append(who)

        def item(label, callback, *classes, icon=None):
            button = Gtk.Button()
            button.add_css_class("flat")
            content = Gtk.Box(spacing=10)
            if icon:
                content.append(Gtk.Image.new_from_icon_name(icon))
            lbl = _label(label)
            for c in classes:
                lbl.add_css_class(c)
            content.append(lbl)
            button.set_child(content)

            def clicked(_b):
                popover.popdown()
                callback()

            button.connect("clicked", clicked)
            return button

        if credit.get("state") != "unlimited":
            buy = _text_button("Buy hours", lambda: (popover.popdown(), self._buy_hours()),
                               "suggested-action")
            buy.set_margin_top(4)
            box.append(buy)

        if len(accounts) > 1:
            box.append(Gtk.Separator())
            box.append(_label("Switch account", "caption-heading", "dim-label"))
            scroller = Gtk.ScrolledWindow()
            scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scroller.set_max_content_height(260)
            scroller.set_propagate_natural_height(True)
            rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            for a in accounts:
                current = a["uuid"] == account.get("uuid")
                row = item(a["title"], lambda uuid=a["uuid"]: self.plugin.switch_account(uuid),
                           icon="object-select-symbolic" if current else "avatar-default-symbolic")
                row.set_sensitive(not current)
                rows.append(row)
            scroller.set_child(rows)
            box.append(scroller)

        box.append(Gtk.Separator())
        box.append(item("Manage SSH keys", self._open_keys_page,
                        icon="dialog-password-symbolic"))
        box.append(item("Open the dashboard", lambda: self._open(self.plugin.web_url()),
                        icon="web-browser-symbolic"))
        box.append(item("Sign out", self._confirm_sign_out, "error",
                        icon="system-log-out-symbolic"))
        popover.set_child(box)
        return popover

    def _filter_chosen(self, _button, key, popover):
        popover.popdown()
        if key != self._show:
            self._show = key
            self._render_list(force=True)

    def _render_banner(self, credit):
        state = credit.get("state")
        if state == "empty":
            self._banner.remove_css_class("low")
            self._banner_label.set_text(
                "This account has no lab hours left, so labs cannot start. "
                "Buy more to keep going.")
        elif state == "low":
            self._banner.add_css_class("low")
            self._banner_label.set_text(f"Lab hours are running low: {credit['text']}.")
        self._banner.set_visible(state in ("empty", "low"))
        self._sync_notices()

    def _render_key_banner(self):
        status = self.state.get("key_status")
        local = self.state.get("local_key")
        if status == "upload" and local:
            name = local[0].rsplit("/", 1)[-1]
            self._key_label.set_text("None of this computer's SSH keys is on your EasyEnv profile.")
            self._key_add.set_tooltip_text(f"Adds {name}, the public half only")
        elif status == "none":
            self._key_label.set_text("This computer has no SSH key in ~/.ssh.")
        self._key_add.set_visible(status == "upload")
        self._key_keys.set_visible(status != "upload")
        self._key_banner.set_visible(status in ("upload", "none"))
        self._sync_notices()

    def _confirm_sign_out(self):
        confirm(self.root, "Sign out of EasyEnv?",
                "The token is removed from this computer, which signs the easyenv "
                "CLI out too. Saved connections stay.",
                "Sign out", self.plugin.sign_out)

    # --- workspaces -------------------------------------------------------------

    def _render_list(self, force=False):
        if not self.state:
            return
        everything = self.state.get("workspaces") or []
        search = self._search.get_text()
        views = model.visible(everything, search, show=self._show)
        counts = model.filter_counts(everything, search)
        for key, (check, count, label) in self._filter_items.items():
            check.set_opacity(1 if key == self._show else 0)
            count.set_text(str(counts[key]))
            if key == self._show and not self.rail:
                self._filter_label.set_text(f"{label} {counts[key]}")
        key = json.dumps([[v["uuid"], v["title"], v["state"], v["progress"],
                           [(m["uuid"], m["title"], m["state"]) for m in v["machines"]]]
                          for v in views] + sorted(self._busy) + [self._show])
        if key == self._list_key and not force:
            self._tick()
            return
        self._list_key = key
        self._timers = []
        if self.rail:
            self._render_rail_list(views, counts)
        else:
            _clear(self._groups)
            self._logo_sizes = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
            for title, members in model.groups(views):
                self._groups.append(self._group(title, members))
            self._groups.set_visible(bool(views))
            self._empty.set_visible(not views)
        unreachable = (self.state or {}).get("unreachable")
        self._empty_retry.set_visible(bool(unreachable) and not views)
        self._empty_new.set_visible(self._empty_new.wanted and not unreachable)
        if not views:
            if unreachable:
                # Nothing could be fetched: whether there are labs is not known.
                self._empty.set_title("Could not reach EasyEnv")
                self._empty.set_description(unreachable)
            elif self._search.get_text().strip():
                self._empty.set_title("Nothing matches")
                self._empty.set_description("Try another search.")
            elif self._show == "ended":
                self._empty.set_title("Nothing has ended")
                self._empty.set_description("Labs that stop or run out of time show here.")
            elif everything:
                self._empty.set_title("No active labs")
                self._empty.set_description(
                    "All your labs have ended. Start a new one, or choose Ended "
                    "in the filter to see them.")
            else:
                self._empty.set_title("No labs yet")
                self._empty.set_description("Create a new lab and add machines to it.")
        self._tick()

    def _group(self, title, members):
        """A section: its title and count, then one row per workspace."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        head = Gtk.Box(spacing=6)
        head.set_margin_start(4)
        head.append(_label(title, "ee-group-title", "caption-heading"))
        head.append(_label(str(len(members)), "dim-label", "caption", "numeric"))
        box.append(head)
        rows = Gtk.ListBox()
        rows.add_css_class("boxed-list")
        rows.set_selection_mode(Gtk.SelectionMode.NONE)
        rows.connect("row-activated", lambda _l, row: self._card_clicked(row.view))
        for v in members:
            rows.append(self._list_row(v))
        box.append(rows)
        return box

    def _list_row(self, v):
        """Logos, title and who/when, status, time left, actions."""
        row = Gtk.ListBoxRow()
        row.view = v
        row.set_activatable(True)
        row.set_tooltip_text("Machines, sizes and stacks")
        box = Gtk.Box(spacing=14)
        box.set_margin_top(10)
        box.set_margin_bottom(10)
        box.set_margin_start(14)
        box.set_margin_end(8)

        # As wide as the widest row's logos (one size group for the list),
        # so the titles line up without a gap kept for logos nobody has.
        logos = self._logo_row(v)
        logos.set_halign(Gtk.Align.START)
        sizes = getattr(self, "_logo_sizes", None)
        if sizes is not None:
            sizes.add_widget(logos)
        box.append(logos)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text.set_hexpand(True)
        text.set_valign(Gtk.Align.CENTER)
        title = _label(v["title"], "ee-row-title")
        title.set_ellipsize(Pango.EllipsizeMode.END)
        title.set_tooltip_text(v["title"])
        text.append(title)
        sub = _label(model.subtitle(v, datetime.now(timezone.utc)), "dim-label", "caption")
        sub.set_ellipsize(Pango.EllipsizeMode.END)
        text.append(sub)
        box.append(text)

        status = Gtk.Box(spacing=8)
        status.set_size_request(112, -1)
        status.set_valign(Gtk.Align.CENTER)
        if v["state"] == model.STARTING:
            spinner = _spinner()
            spinner.set_size_request(12, 12)
            status.append(spinner)
        else:
            dot = Gtk.Box()
            dot.add_css_class("ee-dot")
            dot.add_css_class(v["style"])
            dot.set_valign(Gtk.Align.CENTER)
            status.append(dot)
        label = _label(v["label"], "ee-status", "caption")
        label.add_css_class(v["style"])
        status.append(label)
        box.append(status)

        when = _label("", "caption", "numeric")
        when.set_width_chars(10)
        when.set_valign(Gtk.Align.CENTER)
        self._timers.append((when, v))
        box.append(when)

        actions = Gtk.Box(spacing=4)
        actions.set_size_request(150, -1)
        actions.set_halign(Gtk.Align.END)
        actions.set_valign(Gtk.Align.CENTER)
        if v["uuid"] in self._busy:
            actions.append(_spinner())
        else:
            self._add_actions(actions, v)
        actions.append(self._card_menu(v))
        box.append(actions)
        row.set_child(box)
        return row

    def _logo_row(self, v):
        """The recipes' logos, ROW_LOGOS of them and "+N" for the rest; the
        tooltip names the recipes and stacks."""
        row = Gtk.Box(spacing=4)
        row.set_valign(Gtk.Align.CENTER)
        for title, url in v["logos"][:ROW_LOGOS]:
            row.append(self.logo_chip(url, title))
        if len(v["logos"]) > ROW_LOGOS:
            more = _label(f"+{len(v['logos']) - ROW_LOGOS}", "ee-more", xalign=0.5)
            more.set_valign(Gtk.Align.CENTER)
            row.append(more)
        lines = []
        if v["logos"]:
            lines.append("Recipes: " + ", ".join(t for t, _u in v["logos"]))
        if v["stacks"]:
            lines.append("Stacks: " + ", ".join(t for t, _u in v["stacks"]))
        row.set_tooltip_text("\n".join(lines) or None)
        return row

    def _card_menu(self, v, stop=True):
        # No Details: clicking the row opens them, and the details page has
        # this menu too.
        items = []
        running = self._running_machines(v)
        if len(running) == 1:
            items.append(("Copy ssh command", lambda: self.copy_command(running[0]), False))
        items.append(("Open in dashboard", lambda: self._open(self.plugin.workspace_url(v["uuid"])), False))
        if v["state"] in (model.ENDED, model.FAILED, model.NOT_STARTED):
            items.append(("Run again as new" if v["state"] != model.NOT_STARTED else "Clone",
                          lambda: self.plugin.run_again(v), False))
        # Stop is in the menu, not on the row: a row's button is the thing
        # done most (SSH), and Stop cannot be undone.
        if stop and v["state"] == model.RUNNING:
            items.append(("Stop", lambda: self._confirm_stop(v), True))
        items.append(("Delete", lambda: self._confirm_delete(v), True))
        return _menu(items)

    @staticmethod
    def _running_machines(v):
        if v["state"] != model.RUNNING:
            return []
        return [m for m in v["machines"] if m["state"] == model.RUNNING]

    def _add_actions(self, box, v):
        """A list row's buttons: SSH (and copy) while it runs, else the one
        thing that gets it going. Stop is in the ⋮ menu."""
        state = v["state"]
        if state == model.RUNNING:
            running = self._running_machines(v)
            if len(running) == 1:
                ssh = _text_button("SSH", lambda: self.plugin.ssh(v, running[0]), "ee-ssh")
                ssh.set_tooltip_text(f"Open a terminal on {running[0]['title']}")
                box.append(ssh)
                box.append(_icon_button("edit-copy-symbolic", "Copy ssh command",
                                        lambda: self.copy_command(running[0])))
            elif running:
                box.append(self._ssh_chooser(v, running))
        else:
            self._start_action(box, v)

    def _pane_actions(self, box, v):
        """The details pane's buttons: there SSH is on each machine, so a
        running workspace offers Stop."""
        if v["state"] == model.RUNNING:
            box.append(_text_button("Stop", lambda: self._confirm_stop(v)))
        else:
            self._start_action(box, v)

    def _start_action(self, box, v):
        state = v["state"]
        if state == model.STARTING:
            box.append(_text_button("Cancel", lambda: self._confirm_stop(v)))
        elif state == model.NOT_STARTED:
            box.append(_text_button("Start", lambda: self.plugin.start(v)))
        elif state != model.RUNNING:
            box.append(_text_button("Run again", lambda: self.plugin.run_again(v)))

    def _ssh_chooser(self, v, machines):
        """SSH for a workspace with several machines: pick one."""
        button = Gtk.MenuButton()
        button.set_child(Adw.ButtonContent(icon_name="pan-down-symbolic", label="SSH"))
        button.add_css_class("ee-ssh")
        button.set_valign(Gtk.Align.CENTER)
        popover = Gtk.Popover()
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        _margins(rows, 8)
        for m in machines:
            row = Gtk.Box(spacing=8)
            row.append(self.logo_chip(m["logo"], m["recipe"]))
            name = _label(m["title"])
            name.set_hexpand(True)
            name.set_ellipsize(Pango.EllipsizeMode.END)
            name.set_max_width_chars(24)
            row.append(name)
            row.append(_icon_button("edit-copy-symbolic", "Copy ssh command",
                                    lambda m=m: (popover.popdown(), self.copy_command(m))))

            def go(m=m):
                popover.popdown()
                self.plugin.ssh(v, m)

            row.append(_text_button("SSH", go, "suggested-action"))
            rows.append(row)
        popover.set_child(rows)
        button.set_popover(popover)
        return button

    def copy_command(self, m):
        copy_text(self.root, connections.ssh_command_line(m["uuid"], m["user"]))
        self.plugin.notify("ssh command copied")

    def _confirm_stop(self, v):
        confirm(self.root, f"Stop {v['title']}?",
                "Its machines are shut down and removed. A stopped lab "
                "cannot be started again, only run again as a new one.",
                "Stop", lambda: self.plugin.stop(v))

    def _confirm_delete(self, v):
        confirm(self.root, f"Delete {v['title']}?",
                "The lab and its machines are removed from EasyEnv.",
                "Delete", lambda: self.plugin.delete(v))

    # --- timers -----------------------------------------------------------------

    def _on_map(self):
        if self.state is None:
            self.plugin.refresh()
        self._schedule()

    def _schedule(self):
        """One-second tick while a running workspace shows its time, and the
        next refresh, both only while the page is on screen."""
        if not self.root.get_mapped() or not self.state:
            return
        views = self.state.get("workspaces") or []
        if self._tick_id is None and any(v["state"] == model.RUNNING for v in views):
            self._tick_id = GLib.timeout_add_seconds(1, self._tick_cb)
        if self._refresh_id is not None:
            GLib.source_remove(self._refresh_id)
        starting = any(v["state"] == model.STARTING for v in views)
        self._refresh_id = GLib.timeout_add_seconds(
            FAST_REFRESH_SECONDS if starting else SLOW_REFRESH_SECONDS, self._refresh_cb)

    def _stop_timers(self):
        for attr in ("_tick_id", "_refresh_id"):
            source = getattr(self, attr)
            if source is not None:
                GLib.source_remove(source)
                setattr(self, attr, None)

    def _refresh_cb(self):
        self._refresh_id = None
        self.plugin.refresh()
        return GLib.SOURCE_REMOVE

    def _tick_cb(self):
        if not self._tick():
            self._tick_id = None
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _tick(self):
        now = datetime.now(timezone.utc)
        ticking = False
        for label, v in self._timers:
            label.set_text(getattr(label, "ee_text", model.time_text)(v, now))
            fraction = model.time_fraction(v, now)
            if fraction is not None and fraction < 0.25:
                label.add_css_class("ee-time-low")
            else:
                label.remove_css_class("ee-time-low")
            ticking = ticking or v["state"] == model.RUNNING
        return ticking

    # --- dialogs -------------------------------------------------------------------

    def _open_settings(self):
        from .dialogs import SettingsDialog
        SettingsDialog(self).present()

    def _open_create_dialog(self):
        from .dialogs import NewWorkspaceDialog
        NewWorkspaceDialog(self).present()

    def _card_clicked(self, v):
        if self.rail:
            self.select(v["uuid"])
        else:
            self._open_details(v)

    def _open_details(self, v):
        if self.rail:
            self.select(v["uuid"])
            return
        from .dialogs import DetailsDialog
        DetailsDialog(self, v).present()
