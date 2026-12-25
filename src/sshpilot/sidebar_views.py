"""The window's views: Connections, the sections of the SSH configuration, and
the views plugins add.

A rail at the window's leading edge switches the whole window between them.
It is outside the sidebar, so it stays when the sidebar is hidden: choosing
choosing either view shows the sidebar again. It never hides it: that is
F9's, and the header button's.

Settings ▸ Sidebar ▸ View Rail (``ui.view_rail``) can hide it with the
sidebar or for good. Whenever the rail is not on screen, Advanced
Configuration opens in its own window, not as the Configuration view: the
view needs the rail to lead back to the connections. So the rail stays while
the Configuration view is shown, and leaving the rail for good leaves that
view.

* **Connections**: the connection list, and the tabs and terminals beside it.
* **Configuration**: the sidebar lists every block of the configuration in
  file order (the options above all blocks, each ``Host`` and ``Match``
  block), each said to be a connection, a host pattern, a Match rule or
  options for all hosts; the content area shows the blocks and what OpenSSH
  resolves, in place of the tabs. It is Advanced Configuration
  (``AdvancedConfigView``): the same editor as the window, which is still
  what opens over a dialog (the connection editor) that the main window
  cannot be used behind.

* **Plugin views**: plugins add views after these two
  (``ctx.ui.register_view``, ``plugins.api.RailView``). Each has the same
  three parts: a sidebar part in place of the connection list, a content
  part in the tabs' place and, if it likes, controls for the title row.
  Without the rail on screen one opens as a tab instead, its sidebar part
  beside its content, where Configuration opens its own window.

The tabs are hidden while a view other than Connections is shown, not
closed: terminals keep running. Selecting or opening a tab brings the Connections view back. The
draft stays when the view is left: the rail marks unsaved changes, and
quitting asks about them (``confirm_quit``).
"""

from __future__ import annotations

import logging
from gettext import gettext as _

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, Gtk

logger = logging.getLogger(__name__)

CONNECTIONS = "connections"
SECTIONS = "sections"

# ui.view_rail: when the rail is on screen.
RAIL_ALWAYS = "always"
RAIL_WITH_SIDEBAR = "with_sidebar"
RAIL_NEVER = "never"
RAIL_MODES = (RAIL_ALWAYS, RAIL_WITH_SIDEBAR, RAIL_NEVER)
RAIL_SETTING = "ui.view_rail"
RAIL_DEFAULT = RAIL_WITH_SIDEBAR


def rail_mode(window) -> str:
    config = getattr(window, "config", None)
    try:
        mode = config.get_setting(RAIL_SETTING, RAIL_DEFAULT) if config else RAIL_DEFAULT
    except Exception:
        mode = RAIL_DEFAULT
    return mode if mode in RAIL_MODES else RAIL_DEFAULT


def rail_wanted(window) -> bool:
    """Whether the rail belongs on screen now (terminal fullscreen aside)."""
    mode = rail_mode(window)
    if mode == RAIL_NEVER:
        return False
    if mode == RAIL_ALWAYS or current_view(window) != CONNECTIONS:
        return True
    hidden = getattr(window, "_sidebar_hidden_by_toggle", None)
    if callable(hidden):
        try:
            return not hidden()
        except Exception:
            return True
    return bool(getattr(window, "_sidebar_visible", True))


def sync_rail_visibility(window) -> None:
    """Show or hide the rail as ``ui.view_rail`` and the sidebar say."""
    rail = getattr(window, "view_rail", None)
    if rail is None:
        return
    fullscreen = getattr(window, "fullscreen_controller", None)
    if fullscreen is not None and getattr(fullscreen, "terminal_presentation_active", False):
        return                          # it hides the rail, and restores it
    wanted = rail_wanted(window)
    if rail.get_visible() != wanted:
        rail.set_visible(wanted)


def rail_docking_cost(window) -> int:
    """Width the rail takes from the split view when the sidebar docks: its
    own while it is hidden along with the sidebar, else 0 (it is on screen
    already, or stays away)."""
    rail = getattr(window, "view_rail", None)
    if rail is None or rail_mode(window) != RAIL_WITH_SIDEBAR:
        return 0
    if rail.get_visible():
        # GTK measures a hidden widget as 0, so its width is kept from here.
        window._view_rail_width = rail.measure(Gtk.Orientation.HORIZONTAL, -1)[1]
        return 0
    return int(getattr(window, "_view_rail_width", 0))


def on_rail_setting_changed(window) -> None:
    """``ui.view_rail`` changed: never leaves no way back from a view
    other than Connections, so that view is left (a configuration draft is
    kept, and quitting still asks about it)."""
    if rail_mode(window) == RAIL_NEVER:
        leave_sections(window)
    sync_rail_visibility(window)


def opens_in_window(window) -> bool:
    """Whether Advanced Configuration opens in its own window: when the
    rail, the way back to the connections, is not on screen."""
    rail = getattr(window, "view_rail", None)
    if rail_mode(window) == RAIL_NEVER:
        return True
    return rail is not None and not rail.get_visible()


class _View:
    """One view of the window: a button on the rail, a part in the sidebar
    in place of the connection list, and a part in the tabs' place.

    *build* makes the view object on first use, or returns None when the
    view cannot be shown here. The object has ``sidebar`` and ``content``
    widgets and, if it likes, a ``header`` widget for the window's title
    row, and ``shown()``, ``hidden()`` and ``focus_search()`` (Ctrl+F; True
    when it took the search). Connections has no *build*: it is the window
    itself. Plugins add views with ``ctx.ui.register_view`` (``RailView``).
    """

    def __init__(self, name, title, tooltip, icon, build=None, *, plugin_id=None):
        self.name = name
        self.title = title
        self.tooltip = tooltip
        self.icon = icon
        self.build = build
        self.plugin_id = plugin_id
        self.view = None            # the built view object
        self.tab_page = None        # while shown as a tab (no rail on screen)
        self.button = None          # its rail button
        self.button_widget = None   # what the rail holds (the button, or an overlay)


class _ConfigurationView:
    """Advanced Configuration (``AdvancedConfigView``) as a view of the window."""

    def __init__(self, view):
        self.config = view
        self.sidebar = view.sidebar_column
        self.content = view
        self.header = getattr(view, "header_widget", None)

    def shown(self):
        self.config.reload()        # does nothing over unsaved changes

    def hidden(self):
        pass

    def focus_search(self) -> bool:
        entry = self.config.target_entry
        entry.grab_focus()
        text = entry.get_text()
        if text:
            entry.select_region(0, len(text))
        return True


def _views(window) -> dict:
    """The window's views by name, in rail order: Connections and
    Configuration first, then those plugins added."""
    views = getattr(window, "_rail_views", None)
    if views is None:
        views = {
            CONNECTIONS: _View(
                CONNECTIONS, _("Connections"), _("Connections and groups"),
                "connections-rail-symbolic",
            ),
            SECTIONS: _View(
                SECTIONS, _("Configuration"), _("Advanced SSH configuration"),
                "document-config-rail-symbolic",
                build=lambda: _build_configuration(window),
            ),
        }
        window._rail_views = views
    return views


def current_view(window) -> str:
    stack = getattr(window, "_sidebar_view_stack", None)
    return (stack.get_visible_child_name() or CONNECTIONS) if stack else CONNECTIONS


def header_name(name: str) -> str:
    """The name a view's controls have in the window's title row."""
    return f"view-{name}"


def shown_header_name(window):
    """The title-row child of the view shown, or None for Connections (the
    tabs) and for a view with no controls of its own."""
    name = current_view(window)
    if name == CONNECTIONS:
        return None
    entry = _views(window).get(name)
    view = entry.view if entry is not None else None
    if view is None or getattr(view, "header", None) is None:
        return None
    return header_name(name)


def _supported(window) -> bool:
    from .api.capabilities import Capability

    client = getattr(window, "client", None)
    try:
        return bool(
            client is not None
            and client.get_capabilities().supports(Capability.CONNECTIONS_CONFIG_READ)
            and callable(getattr(client, "evaluate_ssh_config_draft", None))
        )
    except Exception:
        return False


def _content_slot(window):
    """Where the tabs are shown: the box the views are put in beside them,
    or None when the window is laid out without one."""
    overview = getattr(window, "tab_overview", None)
    parent = overview.get_parent() if overview is not None else None
    return parent if isinstance(parent, Gtk.Box) else None


def _build_configuration(window):
    """The Advanced Configuration of *window*, or None without the service."""
    if not _supported(window):
        return None
    from .advanced_config_window import AdvancedConfigView

    def saved():
        schedule = getattr(window, "_schedule_config_syntax_check", None)
        if callable(schedule):
            schedule()

    view = AdvancedConfigView(window, window.client, on_saved=saved)
    view.host_present = lambda: show_view(window, SECTIONS)
    view.host_close = lambda: show_view(window, CONNECTIONS)
    view.host_dirty = lambda dirty: _mark_unsaved(window, dirty)
    window._config_sections_view = view
    return _ConfigurationView(view)


def _detach(widget) -> None:
    """Take *widget* out of whatever holds it."""
    parent = widget.get_parent()
    if parent is None:
        return
    if isinstance(parent, Gtk.Paned):
        if parent.get_start_child() is widget:
            parent.set_start_child(None)
        elif parent.get_end_child() is widget:
            parent.set_end_child(None)
        return
    remove = getattr(parent, "remove", None)
    if callable(remove):
        remove(widget)
    else:
        widget.unparent()


def _holder(window, name):
    """The box the view's sidebar part goes in, a page of the sidebar stack."""
    if name == SECTIONS:
        return getattr(window, "_sidebar_sections_holder", None)
    holders = getattr(window, "_rail_view_holders", None)
    if holders is None:
        holders = window._rail_view_holders = {}
    holder = holders.get(name)
    if holder is None:
        stack = getattr(window, "_sidebar_view_stack", None)
        if stack is None:
            return None
        holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        stack.add_named(holder, name)
        holders[name] = holder
    return holder


def _built(window, entry):
    """The view object of *entry*, made on first use; None when it cannot be."""
    if entry.view is not None:
        return entry.view
    if entry.build is None:
        return None
    try:
        view = entry.build()
    except Exception:
        logger.exception("Could not build the view %r", entry.name)
        return None
    if view is None:
        return None
    if not (isinstance(getattr(view, "sidebar", None), Gtk.Widget)
            and isinstance(getattr(view, "content", None), Gtk.Widget)):
        logger.error("The view %r has no sidebar or content widget", entry.name)
        return None
    header = getattr(view, "header", None)
    if header is not None and not isinstance(header, Gtk.Widget):
        logger.warning("The view %r has a header that is not a widget", entry.name)
        try:
            view.header = None
        except Exception:
            return None
    entry.view = view
    return view


def _call(view, method, default=None):
    """A view's own method, if it has it: a failure in it is logged."""
    func = getattr(view, method, None)
    if not callable(func):
        return default
    try:
        return func()
    except Exception:
        logger.exception("The view's %s() failed", method)
        return default


def _place_in_window(window, entry) -> bool:
    """Put the view's parts in the sidebar, the tabs' place and the title
    row, from a tab if it was shown as one. False when the window has no
    room for them."""
    view = entry.view
    slot = _content_slot(window)
    holder = _holder(window, entry.name)
    if view is None or slot is None or holder is None:
        return False
    if entry.tab_page is not None:
        _close_tab(window, entry)
    if view.sidebar.get_parent() is not holder:
        _detach(view.sidebar)
        view.sidebar.set_vexpand(True)
        holder.append(view.sidebar)
    if view.content.get_parent() is not slot:
        _detach(view.content)
        view.content.set_vexpand(True)
        view.content.set_hexpand(True)
        view.content.set_visible(False)
        slot.append(view.content)
    # Its controls go in the window's own title row while it is shown: one
    # bar, not two stacked.
    header = getattr(view, "header", None)
    title = getattr(window, "_content_title_stack", None)
    if header is not None and title is not None and header.get_parent() is not title:
        _detach(header)
        title.add_named(header, header_name(entry.name))
    return True


def _in_window(window, entry) -> bool:
    view = entry.view
    return view is not None and view.content.get_parent() is _content_slot(window)


def _mark_unsaved(window, unsaved: bool) -> None:
    """Say on the rail that the configuration has unsaved changes."""
    window._config_unsaved = bool(unsaved)
    _sync_rail(window)


def open_sections(window, *, host="", line=0, option="", file="", pin=False,
                  new_block=None):
    """Show the Configuration view at a place of the configuration, as
    ``MainWindow.open_advanced_config`` takes it. Returns the view, or None
    when it cannot be shown here (the caller then opens the window)."""
    show_view(window, SECTIONS)
    view = getattr(window, "_config_sections_view", None)
    if view is None or current_view(window) != SECTIONS:
        return None
    if host or line or file:
        view.go_to(host=host, line=line, option=option, file=file, pin=pin)
    if new_block:
        view.start_block(new_block[0], new_block[1])
    return view


def confirm_quit(window, proceed) -> bool:
    """Ask about unsaved configuration changes before the window closes.

    True when the question is up: closing waits, and *proceed* runs if the
    changes are discarded. False when there is nothing to ask.
    """
    view = getattr(window, "_config_sections_view", None)
    # Discarding closes again: that one request is not asked a second time.
    # Only that one: the close may still be called off (the question about
    # running sessions), and the draft is then as unsaved as before. The
    # view goes on working meanwhile, so nothing of it is switched off here.
    answered = bool(getattr(window, "_config_discard_answered", False))
    window._config_discard_answered = False
    if view is None or not view.dirty or answered:
        return False
    show_view(window, SECTIONS)

    def discard():
        window._config_discard_answered = True
        proceed()

    def stay():
        # Shown only to ask: without the rail there is no way back.
        if rail_mode(window) == RAIL_NEVER:
            show_view(window, CONNECTIONS)

    view._confirm_discard(discard, stay)
    return True


def show_view(window, name: str) -> None:
    """Show one of the window's views: Connections, Configuration, or a
    view a plugin added."""
    stack = getattr(window, "_sidebar_view_stack", None)
    views = _views(window)
    if stack is None or name not in views:
        return
    entry = views[name]
    other = name != CONNECTIONS
    view = None
    if other:
        window._rail_switching = True
        try:
            view = _built(window, entry)
            if view is not None and not _place_in_window(window, entry):
                view = None
        finally:
            window._rail_switching = False
    if other and view is None:
        # Nothing to show, or nowhere to show it: say so and stay on the
        # connections.
        toast = getattr(window, "show_toast", None)
        if callable(toast):
            if name == SECTIONS:
                toast(_(
                    "SSH config editing requires the background service. "
                    "Start it and try again."
                ))
            else:
                toast(_("Failed to open {title}").format(title=entry.title))
        other, name = False, CONNECTIONS
    was = current_view(window)
    stack.set_visible_child_name(name)
    _sync_rail(window)
    sync_rail_visibility(window)
    # The search, the New menu, the view options (sort, tag filter,
    # hostnames) and the buttons under the list are the connections': a view
    # brings its own.
    for attr in (
        "_sidebar_toolbar_clip", "search_button",
        "_sidebar_add_button", "_sidebar_view_button",
    ):
        widget = getattr(window, attr, None)
        if widget is not None:
            widget.set_visible(not other)
    # The search field goes too, and comes back as it was: a query left in
    # it still filters the connections, and must not do so out of sight.
    container = getattr(window, "search_container", None)
    if container is not None:
        if other and was == CONNECTIONS:
            window._search_shown_before_sections = container.get_visible()
            container.set_visible(False)
        elif not other and was != CONNECTIONS:
            container.set_visible(
                bool(getattr(window, "_search_shown_before_sections", False))
            )
    # The tabs stay as they are, out of sight: terminals keep running.
    for each in views.values():
        if each.view is not None and _in_window(window, each):
            each.view.content.set_visible(each.name == name)
    overview = getattr(window, "tab_overview", None)
    if overview is not None:
        overview.set_visible(not other)
    # The tab bar in the header bar goes with them.
    update_tabs = getattr(window, "_update_tab_button_visibility", None)
    if callable(update_tabs):
        update_tabs()
    # So do the buttons that belong to the tab in front (snippets, terminal
    # colours, transfers, one/two panes).
    update_context = getattr(window, "_update_command_snippets_button_visibility", None)
    if callable(update_context):
        update_context()
    if was != name:
        old = views.get(was)
        if old is not None and old.view is not None:
            _call(old.view, "hidden")
        if view is not None:
            _call(view, "shown")


def open_view(window, name: str) -> bool:
    """Open a view from elsewhere than the rail (a menu, a plugin): shown in
    the window when the rail, the way back, is on screen, else as a tab.
    False when it could not be opened."""
    entry = _views(window).get(name)
    if entry is None:
        return False
    if name == CONNECTIONS or not opens_in_window(window):
        choose_view(window, name)
        return current_view(window) == name
    if name == SECTIONS:
        opener = getattr(window, "open_advanced_config", None)
        return bool(callable(opener) and opener())
    return _open_as_tab(window, entry)


def _open_as_tab(window, entry) -> bool:
    """Show a view as a tab: its sidebar part beside its content."""
    tab_view = getattr(window, "tab_view", None)
    if tab_view is None:
        return False
    page = entry.tab_page
    if page is not None and page in list(tab_view.get_pages()):
        tab_view.set_selected_page(page)
        show = getattr(window, "show_tab_view", None)
        if callable(show):
            show()
        return True
    entry.tab_page = None
    view = _built(window, entry)
    if view is None:
        toast = getattr(window, "show_toast", None)
        if callable(toast):
            toast(_("Failed to open {title}").format(title=entry.title))
        return False
    if current_view(window) == entry.name:
        show_view(window, CONNECTIONS)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    header = getattr(view, "header", None)
    if header is not None:
        _detach(header)
        bar = Gtk.Box()
        bar.add_css_class("toolbar")
        header.set_hexpand(True)
        bar.append(header)
        box.append(bar)
    paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
    paned.set_vexpand(True)
    paned.set_shrink_start_child(False)
    paned.set_resize_start_child(False)
    _detach(view.sidebar)
    _detach(view.content)
    view.content.set_visible(True)
    paned.set_start_child(view.sidebar)
    paned.set_end_child(view.content)
    paned.set_position(280)
    box.append(paned)
    show = getattr(window, "show_tab_view", None)
    if callable(show):
        show()
    page = tab_view.append(box)
    page.set_title(entry.title)
    try:
        from . import icon_utils
        page.set_icon(icon_utils.new_gicon_from_icon_name(entry.icon))
    except Exception:
        pass
    entry.tab_page = page
    tab_view.set_selected_page(page)
    return True


def _close_tab(window, entry) -> None:
    """Close the tab a view is shown in, taking its parts out first: they
    live on, in the window or a later tab."""
    page, entry.tab_page = entry.tab_page, None
    view = entry.view
    if view is not None:
        for part in (view.sidebar, view.content, getattr(view, "header", None)):
            if part is not None:
                _detach(part)
    tab_view = getattr(window, "tab_view", None)
    if page is None or tab_view is None:
        return
    try:
        if page in list(tab_view.get_pages()) and not getattr(window, "_is_quitting", False):
            tab_view.close_page(page)
    except Exception:
        logger.debug("Could not close the tab of the view %r", entry.name, exc_info=True)


def focus_sections_search(window) -> bool:
    """Ctrl+F while a view other than Connections is shown: its own search,
    not the connections'. False when Connections is the one shown, or the
    view has no search."""
    name = current_view(window)
    if name == CONNECTIONS:
        return False
    entry = _views(window).get(name)
    if entry is None or entry.view is None:
        return False
    return bool(_call(entry.view, "focus_search", False))


def refresh_sections(window) -> None:
    """Read the configuration again if its sections are what is shown."""
    view = getattr(window, "_config_sections_view", None)
    if view is not None and current_view(window) == SECTIONS:
        view.reload()


def leave_sections(window) -> None:
    """Back to the connections: a tab was selected or opened. Not while a
    view is moved out of a tab on its way onto the screen."""
    if getattr(window, "_rail_switching", False):
        return
    if current_view(window) != CONNECTIONS:
        show_view(window, CONNECTIONS)


def add_view(window, name, title, icon, build, *, plugin_id=None) -> bool:
    """Add a view to the window's rail, after the ones already there. False
    when the name is taken."""
    views = _views(window)
    if name in views:
        logger.warning("A view named %r is already on the rail", name)
        return False
    entry = _View(name, title, title, icon, build, plugin_id=plugin_id)
    views[name] = entry
    box = getattr(window, "_view_rail_views_box", None)
    if box is not None:
        _add_button(window, box, entry)
        _sync_rail(window)
    return True


def remove_view(window, name) -> None:
    """Take a plugin's view off the rail and out of the window: the
    connections are shown if it was the one on screen."""
    views = _views(window)
    entry = views.get(name)
    if entry is None or name in (CONNECTIONS, SECTIONS):
        return
    if current_view(window) == name:
        show_view(window, CONNECTIONS)
    if entry.tab_page is not None:
        _close_tab(window, entry)
    view = entry.view
    if view is not None:
        for part in (view.sidebar, view.content, getattr(view, "header", None)):
            if part is not None:
                _detach(part)
    holder = getattr(window, "_rail_view_holders", {}).pop(name, None)
    if holder is not None:
        _detach(holder)
    box = getattr(window, "_view_rail_views_box", None)
    if box is not None and entry.button_widget is not None:
        box.remove(entry.button_widget)
    buttons = getattr(window, "_view_rail_buttons", None)
    if buttons is not None:
        buttons.pop(name, None)
    views.pop(name, None)
    entry.view = None


_RAIL_CSS = """
.view-rail {
  background-color: @sidebar_bg_color;
  border-right: 1px solid @sidebar_border_color;
  padding: 6px;
}
.view-rail:backdrop { background-color: @sidebar_backdrop_color; }
.view-rail:dir(rtl) {
  border-right: none;
  border-left: 1px solid @sidebar_border_color;
}
.window-corner { background-color: @window_bg_color; }
.window-corner.beside-sidebar { background-color: @secondary_sidebar_bg_color; }
.window-corner.beside-sidebar:backdrop { background-color: @secondary_sidebar_backdrop_color; }
.view-rail button { min-width: 44px; min-height: 44px; padding: 0; border-radius: 10px; }
/* 20px icons, drawn with thinner lines (the *-rail-symbolic ones) so they
   look as light as the 16px icons elsewhere. */
.view-rail button image { -gtk-icon-size: 20px; }
.view-rail button.current {
  background-color: alpha(@accent_bg_color, 0.18);
  color: @accent_color;
}
.view-rail .unsaved-dot {
  min-width: 8px;
  min-height: 8px;
  margin: 4px;
  border-radius: 999px;
  background-color: @accent_bg_color;
}
"""


def _install_rail_css() -> None:
    from gi.repository import Gdk

    display = Gdk.Display.get_default()
    if display is None or getattr(display, "_view_rail_css", False):
        return
    provider = Gtk.CssProvider()
    try:
        provider.load_from_string(_RAIL_CSS)
    except (AttributeError, TypeError):         # GTK before 4.12
        provider.load_from_data(_RAIL_CSS.encode("utf-8"))
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    display._view_rail_css = True


def _sync_rail(window) -> None:
    """Mark the view shown, and the configuration's unsaved changes."""
    buttons = getattr(window, "_view_rail_buttons", None)
    if not buttons:
        return
    shown = current_view(window)
    unsaved = bool(getattr(window, "_config_unsaved", False))
    for name, entry in _views(window).items():
        button = buttons.get(name)
        if button is None:
            continue
        if name == shown:
            button.add_css_class("current")
        else:
            button.remove_css_class("current")
        if name == SECTIONS:
            # The dot Advanced Configuration's own title carries.
            dot = getattr(window, "_view_rail_unsaved_dot", None)
            if dot is not None:
                dot.set_visible(unsaved)
            button.set_tooltip_text(
                _("{view} (unsaved changes)").format(view=entry.tooltip)
                if unsaved else entry.tooltip
            )


def choose_view(window, name: str) -> None:
    """A click on the rail: *name* is shown, with the sidebar. The view
    already shown brings a hidden sidebar back and otherwise does nothing:
    a click on the button of the view one is in must not take its list
    away."""
    if current_view(window) == name:
        reveal = getattr(window, "_reveal_sidebar", None)
        if callable(reveal):
            reveal()                    # docked, or floated when too narrow
        elif not getattr(window, "_sidebar_visible", True):
            show = getattr(window, "_apply_sidebar_visible", None)
            if callable(show):
                show(True)
        return
    show_view(window, name)
    if current_view(window) == name and not getattr(window, "_sidebar_visible", True):
        show = getattr(window, "_apply_sidebar_visible", None)
        if callable(show):
            show(True)


def _add_button(window, box, entry) -> None:
    """The rail button of *entry*, at the end of the views."""
    from . import icon_utils

    button = Gtk.Button()
    button.add_css_class("flat")
    button.set_can_focus(False)
    icon_utils.set_button_icon(button, entry.icon)
    button.set_tooltip_text(entry.tooltip)
    button.update_property([Gtk.AccessibleProperty.LABEL], [entry.title])
    button.connect("clicked", lambda _b, n=entry.name: choose_view(window, n))
    entry.button = button
    window._view_rail_buttons[entry.name] = button
    if entry.name != SECTIONS:
        entry.button_widget = button
        box.append(button)
        return
    overlay = Gtk.Overlay()
    overlay.set_child(button)
    dot = Gtk.Box()
    dot.add_css_class("unsaved-dot")
    dot.set_halign(Gtk.Align.END)
    dot.set_valign(Gtk.Align.START)
    dot.set_can_target(False)
    dot.set_visible(False)
    overlay.add_overlay(dot)
    window._view_rail_unsaved_dot = dot
    entry.button_widget = overlay
    box.append(overlay)


def build_view_rail(window) -> Gtk.Widget:
    """The rail that picks the view, at the window's leading edge. Its
    empty part moves the window, as a header bar's does."""
    from . import icon_utils

    _install_rail_css()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    views_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    # Free band below leading window buttons (window_corner.py). The box's
    # spacing follows it, and the rail's padding precedes it.
    window._view_rail_corner_space = Gtk.Box()
    window._view_rail_corner_space.set_size_request(-1, 40)
    window._view_rail_corner_space.set_visible(False)
    box.append(window._view_rail_corner_space)
    box.append(views_box)
    window._view_rail_buttons = {}
    window._view_rail_views_box = views_box
    for entry in _views(window).values():
        _add_button(window, views_box, entry)
    # Settings at the foot of the rail: it opens the Settings window, it is
    # not a view, so it sits apart from the views and never shows as current.
    # The gap above it is still empty rail, so it still moves the window.
    spacer = Gtk.Box()
    spacer.set_vexpand(True)
    box.append(spacer)
    settings = Gtk.Button()
    settings.add_css_class("flat")
    settings.set_can_focus(False)
    icon_utils.set_button_icon(settings, "settings-rail-symbolic")
    settings.set_tooltip_text(_("Settings"))
    settings.update_property([Gtk.AccessibleProperty.LABEL], [_("Settings")])
    settings.set_action_name("app.preferences")
    box.append(settings)
    window._view_rail_settings_button = settings
    rail = Gtk.WindowHandle()
    rail.add_css_class("view-rail")
    rail.set_child(box)
    window.view_rail = rail
    _sync_rail(window)
    sync_rail_visibility(window)
    return rail


def build_sidebar_view_stack(window, sidebar_box) -> None:
    """Put the connection list and the sidebar parts of the other views
    where the list was."""
    stack = Gtk.Stack()
    stack.set_vexpand(True)
    stack.set_hexpand(True)
    stack.add_named(window.connection_scrolled, CONNECTIONS)
    # Filled with Advanced Configuration's list of blocks on first use.
    holder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    window._sidebar_sections_holder = holder
    stack.add_named(holder, SECTIONS)
    window._sidebar_view_stack = stack
    window._config_sections_view = None
    _views(window)
    sidebar_box.append(stack)
    _sync_rail(window)
    if window.lookup_action("new-host-rule") is None:
        action = Gio.SimpleAction.new("new-host-rule", None)
        action.connect("activate", lambda *_a: new_host_rule(window))
        window.add_action(action)


def new_host_rule(window) -> None:
    """Begin a new, unsaved Host block in Advanced Configuration."""
    opener = getattr(window, "open_advanced_config", None)
    if callable(opener):
        opener(new_block=("", ()))
