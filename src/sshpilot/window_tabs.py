"""Tab / pane lifecycle for MainWindow.

Extracted verbatim from window.py as a mixin (matching WindowActions and the
other Window*Mixin modules) to shrink the window.py god-object. MainWindow
inherits this; methods keep their signatures and `self.` state access, so this
is a pure code move with no behavior change.

Covers tab close/rename/title, the tab context menus and their handlers
(_on_tabmenu_*), file-manager embed teardown (shared with shutdown), tab
attach/detach, drag-to-convert-to-split, and split layout actions.

SplitViewTab is imported locally inside the methods that use it (a module-level
import here would be circular: split_view -> window -> window_tabs), so those
local imports are kept as-is.
"""

import logging
import time
from typing import Optional

from gi.repository import Gtk, Adw, Gio, GLib, Gdk, GObject
from gettext import gettext as _, ngettext

from sshpilot import icon_utils
from .api.connection_identity import connection_id_for
from .connection_model import Connection
from .dialog_focus import mark_default_response_visible
from .platform_utils import is_windows
from .dnd_payload import (
    claim_in_app_drops_ahead_of_children,
    decode_dnd_payload,
    new_internal_drop_target,
)
from .tab_pinning import is_tab_pinned, set_tab_pinned
from .terminal import TerminalWidget
from .terminal_input import typed_command_line
from .plugins.api import Capability
from .plugins.registry import capabilities_for
from .connection_display import get_connection_alias, get_connection_host
from .file_manager_integration import launch_remote_file_manager
from .file_manager_integration import should_hide_external_terminal_options

logger = logging.getLogger(__name__)

# Match window.py's private aliases so the moved methods read unchanged.
_get_connection_host = get_connection_host
_get_connection_alias = get_connection_alias


def classify_tab_bar_hit(tab_bar, x, y):
    """Classify a click on *tab_bar* at (*x*, *y*).

    Adw.TabBar has no public hit-test API, so this walks ``pick()`` ancestors.
    Returns one of:
      ``('tab', page)`` — click on a private AdwTab (css_name ``tab``)
      ``('close',)``    — tab close button
      ``('action',)``   — start/end action chrome
      ``('empty',)``    — empty bar / tabbox / separator space
    """
    try:
        widget = tab_bar.pick(x, y, Gtk.PickFlags.DEFAULT)
    except Exception:
        return ('empty',)
    while widget is not None and widget is not tab_bar:
        try:
            if widget.has_css_class('tab-close-button'):
                return ('close',)
            if widget.has_css_class('start-action') or widget.has_css_class('end-action'):
                return ('action',)
        except Exception:
            pass
        try:
            if widget.get_css_name() == 'tab':
                return ('tab', widget.get_property('page'))
        except Exception:
            pass
        widget = widget.get_parent()
    return ('empty',)


def find_tab_page_at(tab_bar, x, y):
    """Return the Adw.TabPage under (*x*, *y*) on *tab_bar*, or None."""
    kind, *rest = classify_tab_bar_hit(tab_bar, x, y)
    return rest[0] if kind == 'tab' else None


def _cd_command(path: str, *, quiet: bool = False) -> bytes:
    """The ``cd`` typed into a terminal pane. *quiet* leads with a space, so
    shells that ignore space-prefixed lines (HISTCONTROL) keep automatic
    navigation out of the history. Raises ValueError for a *path* that cannot
    be typed."""
    from .file_manager_integration import quote_remote_path

    prefix = " " if quiet else ""
    return typed_command_line(f"{prefix}cd {quote_remote_path(path)}")


def _type_cd(terminal, path: str, *, quiet: bool = False) -> bool:
    """Type the ``cd`` into *terminal*; False when *path* cannot be typed."""
    try:
        command = _cd_command(path, quiet=quiet)
    except ValueError as exc:
        logger.warning("Not changing the terminal's folder: %s", exc)
        return False
    terminal.feed_child_data_when_shell_ready(command)
    return True


class WindowTabsMixin:
    """Tab/pane lifecycle, context menus, teardown, and drag-to-split."""

    def _on_tab_close_confirmed(self, dialog, response_id, tab_view, page):
        """Handle response from tab close confirmation dialog"""
        dialog.destroy()
        if response_id == 'close':
            self._close_tab(tab_view, page)
        # If cancelled, do nothing - the tab remains open
    
    def _close_tab(self, tab_view, page):
        """Close the tab and clean up resources"""
        if hasattr(page, 'get_child'):
            child = page.get_child()
            if hasattr(child, 'disconnect'):
                # Get the connection associated with this terminal using reverse map
                connection = self.terminal_to_connection.get(child)
                # Disconnect the terminal
                child.disconnect()
                # Clean up multi-tab tracking maps
                try:
                    if connection is not None:
                        # Remove from list for this connection
                        if connection in self.connection_to_terminals and child in self.connection_to_terminals[connection]:
                            self.connection_to_terminals[connection].remove(child)
                            if not self.connection_to_terminals[connection]:
                                del self.connection_to_terminals[connection]
                        # Update most-recent mapping
                        if connection in self.active_terminals and self.active_terminals[connection] is child:
                            remaining = self.connection_to_terminals.get(connection)
                            if remaining:
                                self.active_terminals[connection] = remaining[-1]
                            else:
                                del self.active_terminals[connection]
                    if child in self.terminal_to_connection:
                        del self.terminal_to_connection[child]
                except Exception:
                    pass
        
        # Close the tab page
        tab_view.close_page(page)
        
        # Update the UI based on the number of remaining tabs
        GLib.idle_add(self._update_ui_after_tab_close)
    
    def _on_tab_bar_capture_press(self, _gesture, _n_press, _x, _y):
        self._tab_bar_focus_before_press = self.get_focus()
        self._tab_bar_selected_before_press = self.tab_view.get_selected_page()

    def _restore_focus_after_tab_click(self, page) -> None:
        """Undo AdwTabBox focusing the pill of the tab that was already
        selected, so a click on it keeps the terminal typing-ready. Clicks on
        another tab are handled by on_tab_selected."""
        previous = getattr(self, '_tab_bar_focus_before_press', None)
        was_selected = getattr(self, '_tab_bar_selected_before_press', None)
        self._tab_bar_focus_before_press = None
        self._tab_bar_selected_before_press = None
        if page is None or page is not was_selected:
            return
        if self._is_start_tab_page(page):
            return
        child = page.get_child()
        if child is None:
            return
        if previous is not None and previous.is_ancestor(child) and previous.get_mapped():
            previous.grab_focus()
        elif _is_terminal_widget(child):
            self._focus_terminal_widget(child)
        else:
            child.child_focus(Gtk.DirectionType.TAB_FORWARD)

    def _on_tab_bar_pressed(self, gesture, n_press, x, y):
        if n_press == 1:
            kind, *rest = classify_tab_bar_hit(self.tab_bar, x, y)
            if kind == 'tab':
                self._restore_focus_after_tab_click(rest[0])
            return
        if n_press != 2:
            return
        kind, *rest = classify_tab_bar_hit(self.tab_bar, x, y)
        if kind == 'tab':
            page = rest[0]
            if page and not self._is_start_tab_page(page):
                self._show_tab_rename_popover(page, x, y)
            return
        if (kind == 'empty'
                and not getattr(self, '_tab_bar_in_custom_titlebar', False)):
            try:
                self.terminal_manager.show_local_terminal()
            except Exception as exc:
                logger.error("Tab-bar new local terminal failed: %s", exc)

    def _show_tab_rename_popover(self, page, x, y):
        entry = Gtk.Entry()
        entry.set_text(page.get_title())
        entry.set_width_chars(24)

        popover = Gtk.Popover()
        popover.set_child(entry)
        popover.set_parent(self.tab_bar)
        popover.set_has_arrow(False)

        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        popover.set_pointing_to(rect)
        popover._committed = False

        def commit(_entry):
            if not popover._committed:
                popover._committed = True
                self._apply_tab_title(page, entry.get_text().strip())
            popover.popdown()

        def on_closed(p):
            if not p._committed:
                self._apply_tab_title(page, entry.get_text().strip())

        entry.connect('activate', commit)
        popover.connect('closed', on_closed)
        popover.popup()
        GLib.idle_add(lambda: (entry.grab_focus(), entry.select_region(0, -1), False)[-1])

    def _apply_tab_title(self, page, title):
        if title:
            page.set_title(title)
            page.custom_tab_title = title
        else:
            page.custom_tab_title = None
            terminal = page.get_child()
            if hasattr(terminal, '_update_tab_title'):
                terminal._update_tab_title()       # a split view: its pane count
            elif hasattr(terminal, 'connection'):
                page.set_title(
                    getattr(terminal.connection, "display_name", None)
                    or terminal.connection.nickname
                )

    # ── tab context menu (right-click) ─────────────────────────────────────────

    # All tab-menu action names, in display order within their sections.
    _TAB_MENU_ACTIONS = (
        'tabmenu-duplicate', 'tabmenu-rename', 'tabmenu-pin', 'tabmenu-unpin',
        'tabmenu-reconnect', 'tabmenu-manage-files', 'tabmenu-reveal-sidebar',
        'tabmenu-show-files-panel', 'tabmenu-hide-files-panel',
        'tabmenu-show-terminal-panel', 'tabmenu-hide-terminal-panel',
        'tabmenu-open-system-terminal', 'tabmenu-new-local',
        'tabmenu-fm-new-window', 'tabmenu-rdp-detach',
        'tabmenu-hide-left-pane', 'tabmenu-show-left-pane',
        'tabmenu-layout-horizontal', 'tabmenu-layout-vertical',
        'tabmenu-layout-default', 'tabmenu-layout-compact',
        'tabmenu-close', 'tabmenu-close-others', 'tabmenu-close-right',
    )

    def _build_tab_context_menus(self) -> None:
        """Build the single tab context menu model and register its actions.

        AdwTabBox builds the popover once from this model and caches it, so the
        same model serves every tab type. Per-tab differences are produced by
        enabling only the relevant actions in _on_tab_setup_menu; every item
        carries hidden-when="action-disabled" so disabled items vanish rather
        than grey out. Each win.<name> action operates on the right-clicked
        page captured in setup-menu (self._tab_menu_page).
        """
        handlers = {
            'tabmenu-duplicate': self._on_tabmenu_duplicate,
            'tabmenu-rename': self._on_tabmenu_rename,
            'tabmenu-pin': self._on_tabmenu_pin,
            'tabmenu-unpin': self._on_tabmenu_pin,
            'tabmenu-reconnect': self._on_tabmenu_reconnect,
            'tabmenu-manage-files': self._on_tabmenu_manage_files,
            'tabmenu-reveal-sidebar': self._on_tabmenu_reveal_sidebar,
            'tabmenu-show-files-panel': self._on_tabmenu_show_files_panel,
            'tabmenu-hide-files-panel': self._on_tabmenu_hide_files_panel,
            'tabmenu-show-terminal-panel': self._on_tabmenu_show_terminal_panel,
            'tabmenu-hide-terminal-panel': self._on_tabmenu_hide_terminal_panel,
            'tabmenu-open-system-terminal': self._on_tabmenu_open_system_terminal,
            'tabmenu-new-local': self._on_tabmenu_new_local,
            'tabmenu-fm-new-window': self._on_tabmenu_fm_new_window,
            'tabmenu-rdp-detach': self._on_tabmenu_rdp_detach,
            'tabmenu-hide-left-pane': self._on_tabmenu_hide_left_pane,
            'tabmenu-show-left-pane': self._on_tabmenu_show_left_pane,
            'tabmenu-layout-horizontal': self._on_tabmenu_layout_horizontal,
            'tabmenu-layout-vertical': self._on_tabmenu_layout_vertical,
            'tabmenu-layout-default': self._on_tabmenu_layout_default,
            'tabmenu-layout-compact': self._on_tabmenu_layout_compact,
            'tabmenu-close': self._on_tabmenu_close,
            'tabmenu-close-others': self._on_tabmenu_close_others,
            'tabmenu-close-right': self._on_tabmenu_close_right,
        }
        for name, handler in handlers.items():
            action = Gio.SimpleAction.new(name, None)
            action.connect('activate', handler)
            self.add_action(action)

        def _item(label, action_name):
            item = Gio.MenuItem.new(label, 'win.' + action_name)
            # Hide the item entirely when its action is disabled, so each tab
            # type shows only its applicable items.
            item.set_attribute_value(
                'hidden-when', GLib.Variant('s', 'action-disabled')
            )
            return item

        menu = Gio.Menu()

        sec1 = Gio.Menu()
        sec1.append_item(_item(_('Duplicate'), 'tabmenu-duplicate'))
        sec1.append_item(_item(_('Rename Tab…'), 'tabmenu-rename'))
        sec1.append_item(_item(_('Pin Tab'), 'tabmenu-pin'))
        sec1.append_item(_item(_('Unpin Tab'), 'tabmenu-unpin'))
        menu.append_section(None, sec1)

        sec2 = Gio.Menu()
        sec2.append_item(_item(_('Reconnect'), 'tabmenu-reconnect'))
        sec2.append_item(_item(_('Manage Files'), 'tabmenu-manage-files'))
        sec2.append_item(_item(_('Reveal in Sidebar'), 'tabmenu-reveal-sidebar'))
        sec2.append_item(_item(_('Show File Pane'), 'tabmenu-show-files-panel'))
        sec2.append_item(_item(_('Hide File Pane'), 'tabmenu-hide-files-panel'))
        sec2.append_item(_item(_('Show Terminal Pane'), 'tabmenu-show-terminal-panel'))
        sec2.append_item(_item(_('Hide Terminal Pane'), 'tabmenu-hide-terminal-panel'))
        sec2.append_item(_item(_('Open in System Terminal'), 'tabmenu-open-system-terminal'))
        sec2.append_item(_item(_('New Local Tab'), 'tabmenu-new-local'))
        # F3 toggles the left pane (file manager and main window shortcuts);
        # the accel attribute only labels it in the menu.
        for label, name in ((_('Hide Left Pane'), 'tabmenu-hide-left-pane'),
                            (_('Show Left Pane'), 'tabmenu-show-left-pane')):
            pane_item = _item(label, name)
            pane_item.set_attribute_value('accel', GLib.Variant('s', 'F3'))
            sec2.append_item(pane_item)
        sec2.append_item(_item(_('Open in New Window'), 'tabmenu-fm-new-window'))
        sec2.append_item(_item(_('Move to New Window'), 'tabmenu-rdp-detach'))
        menu.append_section(None, sec2)

        sec3 = Gio.Menu()
        sec3.append_item(_item(_('Split Side by Side'), 'tabmenu-layout-horizontal'))
        sec3.append_item(_item(_('Split Top and Bottom'), 'tabmenu-layout-vertical'))
        sec3.append_item(_item(_('Default layout'), 'tabmenu-layout-default'))
        sec3.append_item(_item(_('Compact layout'), 'tabmenu-layout-compact'))
        menu.append_section(None, sec3)

        sec4 = Gio.Menu()
        sec4.append_item(_item(_('Close'), 'tabmenu-close'))
        sec4.append_item(_item(_('Close Other Tabs'), 'tabmenu-close-others'))
        sec4.append_item(_item(_('Close Tabs to the Right'), 'tabmenu-close-right'))
        menu.append_section(None, sec4)

        self._tab_menu_model = menu

    def _on_tab_bar_secondary_press(self, gesture, n_press, x, y):
        """Expose or hide the tab menu model before AdwTabBox builds the menu.

        Runs in the capture phase, ahead of AdwTabBox's own right-click handler.
        The Start tab gets a NULL model (no menu); every other tab gets
        the full model. Pinned AdwTab widgets carry the "pinned" CSS class.
        """
        # Remember where the menu was opened so "Rename Tab…" can anchor its
        # popover at the right-clicked tab (tab_bar coordinate space).
        self._tab_menu_xy = (x, y)
        try:
            widget = self.tab_bar.pick(x, y, Gtk.PickFlags.DEFAULT)
            on_pinned = False
            while widget is not None and widget is not self.tab_bar:
                if widget.has_css_class('pinned'):
                    on_pinned = True
                    break
                widget = widget.get_parent()
            self.tab_view.set_menu_model(
                None if on_pinned else self._tab_menu_model
            )
        except Exception:
            logger.debug("Tab menu guard failed", exc_info=True)
            self.tab_view.set_menu_model(self._tab_menu_model)

    def _on_tab_setup_menu(self, tab_view, page):
        """Enable the actions applicable to the right-clicked tab type.

        page is None when the menu closes; keep _tab_menu_page so the
        just-activated action still targets the right tab.
        """
        if page is None:
            return
        self._tab_menu_page = page

        if self._is_start_tab_page(page):
            enabled = set()  # belt-and-braces; the capture guard already hid it
        else:
            enabled = self._enabled_tab_actions(page.get_child())
            enabled.add('tabmenu-unpin' if is_tab_pinned(page) else 'tabmenu-pin')

        for name in self._TAB_MENU_ACTIONS:
            action = self.lookup_action(name)
            if action is not None:
                action.set_enabled(name in enabled)

    def _file_manager_embed_for_child(self, child):
        """Return the first FileManagerTabEmbed in a tab's child subtree, or None.

        File-manager tabs wrap the embed inside a placeholder GtkBox, so a
        direct isinstance() check on the page child is insufficient.
        """
        embeds = self._file_manager_embeds_for_child(child)
        return embeds[0] if embeds else None

    def _file_manager_embeds_for_child(self, child):
        """Return ALL FileManagerTabEmbeds in a tab's child subtree.

        A split-view tab can hold several terminals, each with its own files
        panel, so teardown paths must not stop at the first embed found.
        """
        from .file_manager_integration import FileManagerTabEmbed
        found = []
        if child is None:
            return found
        if isinstance(child, FileManagerTabEmbed):
            found.append(child)
        w = child.get_first_child() if hasattr(child, 'get_first_child') else None
        while w is not None:
            found.extend(self._file_manager_embeds_for_child(w))
            w = w.get_next_sibling()
        return found

    def _teardown_file_manager_embed(self, embed) -> None:
        """Destroy an embedded file manager synchronously, outside GC.

        The embed carries Python 'destroy' signal handlers (its own _on_destroy
        plus the tracking lambda from _track_internal_file_manager_window) that
        form reference cycles. If the embed is finalized by the garbage
        collector, PyGObject invokes those Python handlers mid-collection, which
        segfaults. Disconnecting the handlers and disposing the controller here
        (at tab close / shutdown, outside GC) avoids that.
        """
        if embed is None:
            return
        # Idempotency: once torn down (_controller is None) there is nothing to
        # disconnect or dispose, so a second call (e.g. both on_tab_detached and
        # _teardown_all_file_manager_tabs firing) is a safe no-op.
        if getattr(embed, '_controller', None) is None:
            return
        try:
            destroy_id = GObject.signal_lookup('destroy', Gtk.Widget.__gtype__)
            GObject.signal_handlers_disconnect_matched(
                embed, GObject.SignalMatchType.ID, destroy_id, 0, None, None, None)
        except Exception:
            logger.debug('Could not disconnect FM embed destroy handlers', exc_info=True)
        self._teardown_embed_controller(embed, self._internal_file_manager_windows)

    @staticmethod
    def _teardown_embed_controller(embed, registry) -> bool:
        """Dispose an embed's file-manager controller. Pure/duck-typed: no GTK.

        Order matters and is asserted by tests: remove the controller from
        ``registry`` first, then run ``_cleanup_manager()``, then ``destroy()``,
        then null ``embed._controller`` so the embed reads as torn down.
        Idempotent — returns False (a no-op) when there is no live controller.
        """
        if embed is None or getattr(embed, '_controller', None) is None:
            return False
        controller = embed._controller
        try:
            if controller in registry:
                registry.remove(controller)
        except Exception:
            pass
        try:
            if hasattr(controller, '_cleanup_manager'):
                controller._cleanup_manager()
        except Exception:
            logger.debug('FM controller cleanup failed', exc_info=True)
        try:
            controller.destroy()
        except Exception:
            logger.debug('FM controller destroy failed', exc_info=True)
        try:
            embed._controller = None
        except Exception:
            pass
        return True

    def _teardown_all_file_manager_tabs(self) -> None:
        """Tear down every open file-manager tab synchronously (app shutdown)."""
        try:
            pages = [self.tab_view.get_nth_page(i)
                     for i in range(self.tab_view.get_n_pages())]
        except Exception:
            return
        # File managers moved into a window of their own live in that
        # window's tab view, not in this one.
        for window in list(self.__dict__.get('_file_manager_windows', [])):
            try:
                tab_view = window.tab_view
                pages.extend(
                    tab_view.get_nth_page(i) for i in range(tab_view.get_n_pages())
                )
            except Exception:
                logger.debug('Could not list a detached file manager window', exc_info=True)
        for page in pages:
            try:
                embeds = self._file_manager_embeds_for_child(page.get_child())
            except Exception:
                embeds = []
            for embed in embeds:
                clear_panel = getattr(embed, 'clear_terminal_panel', None)
                if callable(clear_panel):
                    clear_panel()
                self._teardown_file_manager_embed(embed)
        # Lifecycle assertion: a tab whose embed still holds a live controller
        # after this pass is a leak that would later be finalized during GC and
        # segfault. Surface it in the log instead of failing silently.
        try:
            for page in pages:
                for embed in self._file_manager_embeds_for_child(page.get_child()):
                    if getattr(embed, '_controller', None) is None:
                        continue
                    logger.warning(
                        'File-manager embed survived shutdown teardown with a live '
                        'controller (%r) — potential GC-finalization crash source', embed)
        except Exception:
            logger.debug('FM teardown lifecycle check failed', exc_info=True)

    def _enabled_tab_actions(self, child) -> set:
        """Return the set of tab-menu action names to enable for child.

        Applies the same capability/preference gating as the sidebar menu for
        Manage Files, Open in System Terminal and (file manager) New Window.
        """
        from .split_view import SplitViewTab

        common = {'tabmenu-rename', 'tabmenu-close',
                  'tabmenu-close-others', 'tabmenu-close-right'}

        if isinstance(child, SplitViewTab):
            return common | {
                'tabmenu-layout-horizontal', 'tabmenu-layout-vertical',
                'tabmenu-layout-default', 'tabmenu-layout-compact',
            }

        # Terminal check must precede the embed search: a terminal with a
        # files panel (set_file_panel) contains a FileManagerTabEmbed in its
        # subtree but is still a terminal tab.
        if isinstance(child, TerminalWidget):
            try:
                is_local = child._is_local_terminal()
            except Exception:
                is_local = False
            enabled = common | {
                'tabmenu-duplicate',
                'tabmenu-layout-horizontal',
                'tabmenu-layout-vertical',
            }
            if is_local:
                enabled.add('tabmenu-new-local')
                return enabled
            enabled.add('tabmenu-reconnect')
            conn = self.terminal_to_connection.get(child)
            if conn is not None:
                enabled.add('tabmenu-reveal-sidebar')
            caps = capabilities_for(conn) if conn else frozenset()
            if Capability.FILE_TRANSFER in caps:
                enabled.add('tabmenu-manage-files')
                if conn is not None:
                    enabled.add(
                        'tabmenu-hide-files-panel' if child.has_file_panel()
                        else 'tabmenu-show-files-panel'
                    )
            if getattr(conn, 'protocol', 'ssh') == 'ssh' and not should_hide_external_terminal_options():
                enabled.add('tabmenu-open-system-terminal')
            return enabled

        from .rdp_tab import RdpTab
        if isinstance(child, RdpTab):
            return common | {'tabmenu-rdp-detach', 'tabmenu-reveal-sidebar'}

        embed = self._file_manager_embed_for_child(child)
        if embed is not None:
            enabled = set(common)
            enabled.add('tabmenu-fm-new-window')
            controller = getattr(embed, '_controller', None)
            is_single_pane = getattr(controller, 'is_single_pane', None)
            if callable(is_single_pane):
                enabled.add(
                    'tabmenu-show-left-pane' if is_single_pane()
                    else 'tabmenu-hide-left-pane'
                )
            conn = getattr(controller, '_connection', None) if controller else None
            if conn is not None and hasattr(embed, 'has_terminal_panel'):
                enabled.add(
                    'tabmenu-hide-terminal-panel' if embed.has_terminal_panel()
                    else 'tabmenu-show-terminal-panel'
                )
            return enabled

        # Plugin pages (Docker Console, …), WebTab, and other non-terminal
        # content: still allow rename / close / close-others / close-right.
        # Returning empty used to hide the entire menu (items use
        # hidden-when=action-disabled).
        return common

    def file_pane_actions_for(self, terminal) -> set:
        """The file pane items for *terminal*'s own right-click menu. None for
        a terminal that is itself below a file manager."""
        from .file_manager_integration import FileManagerTabEmbed

        if terminal.get_ancestor(FileManagerTabEmbed) is not None:
            return set()
        actions = self._enabled_tab_actions(terminal) & {
            'tabmenu-show-files-panel', 'tabmenu-hide-files-panel'}
        if 'tabmenu-hide-files-panel' in actions:
            actions.add('tabmenu-go-to-folder')
        return actions

    @staticmethod
    def _terminal_folder_or_notice(terminal) -> Optional[str]:
        """The folder *terminal* is in; None, after telling the user, when its
        shell does not say."""
        folder = terminal.get_current_remote_directory()
        if not folder:
            logger.info("File pane: the terminal's current folder is unknown "
                        "(not reported by its shell, or another host is in front)")
            terminal._show_toast(_("Could not find the terminal's current folder"))
        return folder

    # ── tab context menu action handlers ───────────────────────────────────────

    def _tab_menu_target(self):
        """Return (page, child) for the current tab menu target, or (None, None)."""
        override = getattr(self, '_tab_menu_child_override', None)
        if override is not None:
            # A split pane's header menu: the terminal has no outer tab page.
            return None, override
        page = getattr(self, '_tab_menu_page', None)
        if page is None:
            return None, None
        try:
            child = page.get_child()
        except Exception:
            child = None
        return page, child

    def run_tab_menu_action_for(self, child, name: str) -> None:
        """Run the tab menu's *name* action on *child* instead of a tab.

        Split panes reuse the tab menu's handlers for their header menu, so a
        pane offers exactly what a terminal tab does (and gates it the same
        way through _enabled_tab_actions).
        """
        handler = getattr(self, '_on_' + name.replace('-', '_'), None)
        if handler is None:
            return
        self._tab_menu_child_override = child
        try:
            handler(None)
        finally:
            self._tab_menu_child_override = None

    def _on_tabmenu_duplicate(self, action, param=None):
        try:
            page, child = self._tab_menu_target()
            if not isinstance(child, TerminalWidget):
                return
            if child._is_local_terminal():
                self.terminal_manager.show_local_terminal()
                return
            conn = self.terminal_to_connection.get(child)
            if conn is not None:
                self.terminal_manager.connect_to_host(conn, force_new=True)
        except Exception as exc:
            logger.error("Tab duplicate failed: %s", exc)

    def _on_tabmenu_rename(self, action, param=None):
        try:
            page, _child = self._tab_menu_target()
            if page is not None:
                self._rename_tab_page(page)
        except Exception as exc:
            logger.error("Tab rename failed: %s", exc)

    def _rename_tab_page(self, page) -> None:
        """Select the page and open the inline rename popover anchored to the tab bar."""
        try:
            self.tab_view.set_selected_page(page)
        except Exception:
            pass
        # Anchor at the right-clicked position (captured when the menu opened);
        # fall back near the start of the tab bar for keyboard-triggered menus.
        xy = getattr(self, '_tab_menu_xy', None)
        if xy is not None:
            x, y = xy
        else:
            x = max(0, min(40, self.tab_bar.get_width() // 2))
            y = self.tab_bar.get_height()
        self._show_tab_rename_popover(page, x, y)

    def _on_tabmenu_reconnect(self, action, param=None):
        try:
            page, child = self._tab_menu_target()
            if isinstance(child, TerminalWidget) and hasattr(child, '_on_reconnect_clicked'):
                child._on_reconnect_clicked()
        except Exception as exc:
            logger.error("Tab reconnect failed: %s", exc)

    def _on_tabmenu_reveal_sidebar(self, action, param=None):
        _page, child = self._tab_menu_target()
        connection = self.terminal_to_connection.get(child)
        if connection is None:
            from .rdp_tab import RdpTab
            if isinstance(child, RdpTab):
                connection = child.connection
        if connection is None:
            return
        from .sidebar_views import CONNECTIONS, show_view

        popup = getattr(self, "_search_popup", None)
        if popup is not None and popup.visible:
            popup.hide(animate=False)
        self._tag_filter = None
        filter_action = self.lookup_action("filter-tag")
        if filter_action is not None:
            filter_action.set_state(GLib.Variant("s", ""))
        self.search_entry.set_text("")
        show_view(self, CONNECTIONS)
        self._reveal_sidebar()
        self.rebuild_connection_list()
        saved = self.connection_manager.get_connection_by_id(getattr(connection, "id", None))
        if saved is not None:
            self._select_opened_connection(saved, focus=True)

    def _on_tabmenu_manage_files(self, action, param=None):
        try:
            page, child = self._tab_menu_target()
            if not isinstance(child, TerminalWidget):
                return
            conn = self.terminal_to_connection.get(child)
            if conn is not None:
                self._open_manage_files_for_connection(conn)
        except Exception as exc:
            logger.error("Tab manage files failed: %s", exc)

    def _on_tabmenu_show_files_panel(self, action, param=None):
        """Embed the SFTP file manager below the tab's terminal (same session)."""
        try:
            page, child = self._tab_menu_target()
            if not isinstance(child, TerminalWidget) or child.has_file_panel():
                return
            conn = self.terminal_to_connection.get(child)
            if conn is None:
                return

            def _embed():
                from .file_manager_integration import create_internal_file_manager_tab
                host_value = _get_connection_host(conn) or _get_connection_alias(conn)
                port_value = getattr(conn, 'port', 22)
                folder = self._terminal_folder_or_notice(child) or '~'
                widget, controller = create_internal_file_manager_tab(
                    user=str(getattr(conn, 'username', '') or ''),
                    host=str(host_value or ''),
                    port=port_value if port_value and port_value != 22 else None,
                    nickname=str(getattr(conn, 'nickname', '') or host_value or ''),
                    parent_window=self,
                    connection=conn,
                    connection_manager=self.connection_manager,
                    terminal_folder=folder,
                )
                self._track_internal_file_manager_window(controller, widget=widget)
                child.set_file_panel(
                    widget,
                    teardown=lambda: self._teardown_file_manager_embed(widget),
                )

            # A locked session-backed vault has no stored credential for the
            # daemon to hand off, so unlock it first the same way opening the
            # file manager tab does (TerminalManager._maybe_unlock_secrets_then)
            # - otherwise the daemon falls back to a raw host-password prompt.
            terminal_manager = getattr(self, "terminal_manager", None)
            if terminal_manager is not None and terminal_manager._maybe_unlock_secrets_then(_embed):
                return
            _embed()
        except Exception as exc:
            logger.error("Show files below terminal failed: %s", exc)

    def _on_tabmenu_go_to_folder(self, action, param=None):
        """Show the terminal's current folder in the file pane below it."""
        try:
            _page, child = self._tab_menu_target()
            if not isinstance(child, TerminalWidget) or not child.has_file_panel():
                return
            controller = getattr(child.get_file_panel(), '_controller', None)
            folder = self._terminal_folder_or_notice(child)
            if controller is not None and folder:
                controller.show_terminal_folder(
                    folder, self.terminal_to_connection.get(child))
        except Exception as exc:
            logger.error("Go to the terminal's folder failed: %s", exc)

    def _on_tabmenu_hide_files_panel(self, action, param=None):
        try:
            page, child = self._tab_menu_target()
            if isinstance(child, TerminalWidget):
                child.clear_file_panel()
        except Exception as exc:
            logger.error("Hide files below terminal failed: %s", exc)

    def _on_tabmenu_show_terminal_panel(self, action, param=None):
        """Embed terminals below the tab's file manager: the ones Settings →
        File Management opens with a new tab, else the remote one."""
        try:
            page, child = self._tab_menu_target()
            embed = self._file_manager_embed_for_child(child)
            if embed is None or embed.has_terminal_panel():
                return
            self.open_configured_file_manager_terminals(embed, fallback=('remote',))
        except Exception as exc:
            logger.error("Show terminal below file manager failed: %s", exc)

    def open_configured_file_manager_terminals(self, embed, fallback=()) -> None:
        """Open the terminals Settings → File Management shows below a file
        manager tab (*fallback* when that is None). Following navigation,
        each starts in its pane's folder."""
        config = self._file_manager_config()
        sides = {
            'remote': ('remote',), 'local': ('local',), 'both': ('local', 'remote'),
        }.get(config.get('terminal_panes'), tuple(fallback))
        follow = config.get('terminal_follows_navigation')
        controller = getattr(embed, '_controller', None)
        for side in sides:
            path = None
            if follow and controller is not None:
                file_pane = getattr(
                    controller, '_left_pane' if side == 'local' else '_right_pane', None
                )
                path = getattr(file_pane, '_current_path', None)
                # The left pane may browse a server: its folder is not one
                # on this computer.
                is_local_pane = getattr(controller, '_is_local_pane', None)
                if side == 'local' and callable(is_local_pane) and not is_local_pane(file_pane):
                    path = None
            terminal, created = self._show_file_manager_terminal_panel(
                embed, side, local_cwd=path,
            )
            # Following navigation, the remote shell starts in the folder too.
            if created and side == 'remote' and path:
                _type_cd(terminal, path, quiet=True)

    def _file_manager_config(self) -> dict:
        config = getattr(self, 'config', None)
        try:
            return config.get_file_manager_config() or {}
        except Exception:
            return {}

    def _show_file_manager_terminal_panel(self, embed, side='remote', local_cwd=None):
        """The terminal on *side* below *embed*'s file manager, opening it if
        needed. Returns ``(terminal, created)``; terminal is None when the
        tab has no connection to open one for."""
        terminal = embed.get_terminal_panel(side)
        if terminal is not None:
            return terminal, False
        if side == 'local':
            terminal = self.terminal_manager.create_local_terminal_for_pane(cwd=local_cwd)
        else:
            controller = getattr(embed, '_controller', None)
            conn = getattr(controller, '_connection', None) if controller else None
            if conn is None:
                return None, False
            terminal = self.terminal_manager.create_terminal_for_pane(conn)
        embed.set_terminal_panel(
            terminal,
            teardown=lambda: self.cleanup_embedded_terminal(terminal),
            side=side,
        )
        return terminal, True

    @staticmethod
    def _file_manager_embed_and_host(content):
        """The FileManagerTabEmbed holding *content*, and the TerminalWidget it
        is a files panel of (None for a file-manager tab)."""
        from .file_manager_integration import FileManagerTabEmbed

        embed = None
        widget = content
        while widget is not None:
            if embed is None and isinstance(widget, FileManagerTabEmbed):
                embed = widget
            elif embed is not None and isinstance(widget, TerminalWidget):
                return embed, widget
            widget = widget.get_parent()
        return embed, None

    def open_file_manager_terminal_at(self, content, path: str, side: str = 'remote') -> bool:
        """Open in Terminal: cd the *side* terminal of the file manager showing
        *content* into *path*.

        A files panel below a terminal reuses that terminal for the remote
        side; otherwise the terminal pane on *side* is used, opened first when
        hidden. A new local shell simply starts in *path*.
        """
        embed, host_terminal = self._file_manager_embed_and_host(content)
        if embed is None:
            return False
        if side == 'remote' and host_terminal is not None:
            terminal, created = host_terminal, False
        else:
            terminal, created = self._show_file_manager_terminal_panel(
                embed, side, local_cwd=path,
            )
        if terminal is None:
            return False
        if not (created and side == 'local'):
            return _type_cd(terminal, path)
        return True

    def toggle_file_manager_terminal(self, content, side: str, active: bool, path: str) -> bool:
        """The terminal button under a file pane: show the *side* terminal
        in the pane's folder *path*, or close it. Unlike Open in Terminal this
        always uses the pane below, even for a files panel under a terminal."""
        embed, _host = self._file_manager_embed_and_host(content)
        if embed is None:
            return False
        if not active:
            embed.clear_terminal_panel(side)
            return True
        terminal, created = self._show_file_manager_terminal_panel(
            embed, side, local_cwd=path,
        )
        if terminal is None:
            return False
        if created and side == 'remote' and path:
            _type_cd(terminal, path, quiet=True)
        return True

    def sync_file_manager_terminal(self, content, path: str, side: str) -> None:
        """Follow Folder Navigation: cd the *side* terminal of the file
        manager showing *content* into the folder it just opened."""
        if not self._file_manager_config().get('terminal_follows_navigation'):
            return
        embed, host_terminal = self._file_manager_embed_and_host(content)
        if embed is None:
            return
        if side == 'remote' and host_terminal is not None:
            terminal = host_terminal
        else:
            terminal = embed.get_terminal_panel(side)
        if terminal is None:
            return
        if side == 'local' and not getattr(terminal, '_local_shell_spawned', True):
            # Not spawned yet: start the shell there instead of typing a cd.
            terminal._local_shell_cwd = path
            return
        if terminal.is_command_running():
            return  # the line would go to that program, not to the shell
        _type_cd(terminal, path, quiet=True)

    def _on_tabmenu_hide_terminal_panel(self, action, param=None):
        try:
            page, child = self._tab_menu_target()
            embed = self._file_manager_embed_for_child(child)
            if embed is not None:
                embed.clear_terminal_panel()
        except Exception as exc:
            logger.error("Hide terminal below file manager failed: %s", exc)

    def cleanup_embedded_terminal(self, terminal) -> None:
        """Disconnect a terminal hosted outside a main tab page and drop it
        from the tracking dicts.

        Shared by split-view pane cleanup and the file-manager terminal panel —
        both host terminals whose lifecycle bypasses the main tab_view detach
        path.
        """
        try:
            if hasattr(terminal, 'clear_file_panel'):
                terminal.clear_file_panel()
        except Exception:
            logger.debug("Failed to clear files panel during terminal cleanup",
                         exc_info=True)
        try:
            terminal.disconnect()
        except Exception:
            pass
        try:
            connection = self.terminal_to_connection.get(terminal)
            if connection:
                terms = self.connection_to_terminals.get(connection, [])
                if terminal in terms:
                    terms.remove(terminal)
                    if not terms:
                        del self.connection_to_terminals[connection]
                if self.active_terminals.get(connection) is terminal:
                    remaining = self.connection_to_terminals.get(connection)
                    if remaining:
                        self.active_terminals[connection] = remaining[-1]
                    else:
                        self.active_terminals.pop(connection, None)
            self.terminal_to_connection.pop(terminal, None)
        except Exception as exc:
            logger.debug("Error cleaning up embedded terminal dicts: %s", exc)

    def _on_tabmenu_open_system_terminal(self, action, param=None):
        try:
            page, child = self._tab_menu_target()
            if not isinstance(child, TerminalWidget):
                return
            conn = self.terminal_to_connection.get(child)
            if conn is not None:
                self.open_in_system_terminal(conn)
        except Exception as exc:
            logger.error("Tab open in system terminal failed: %s", exc)

    def _on_tabmenu_new_local(self, action, param=None):
        try:
            self.terminal_manager.show_local_terminal()
        except Exception as exc:
            logger.error("Tab new local terminal failed: %s", exc)

    def _on_tabmenu_pin(self, action, param=None):
        page, _child = self._tab_menu_target()
        if page is not None and not self._is_start_tab_page(page):
            set_tab_pinned(self.tab_view, page, action.get_name() == 'tabmenu-pin')

    def _on_tabmenu_close(self, action, param=None):
        try:
            page, _child = self._tab_menu_target()
            if page is not None:
                self.tab_view.close_page(page)
        except Exception as exc:
            logger.error("Tab close failed: %s", exc)

    def _on_tabmenu_close_others(self, action, param=None):
        try:
            page, _child = self._tab_menu_target()
            if page is not None:
                self._confirm_then_bulk_close(
                    page,
                    lambda: self.tab_view.close_other_pages(page),
                    after_only=False,
                )
        except Exception as exc:
            logger.error("Tab close others failed: %s", exc)

    def _on_tabmenu_close_right(self, action, param=None):
        try:
            page, _child = self._tab_menu_target()
            if page is not None:
                self._confirm_then_bulk_close(
                    page,
                    lambda: self.tab_view.close_pages_after(page),
                    after_only=True,
                )
        except Exception as exc:
            logger.error("Tab close to the right failed: %s", exc)

    def _apply_split_layout_to_target(self, mode):
        page, child = self._tab_menu_target()
        from .split_view import SplitViewTab
        if isinstance(child, SplitViewTab):
            child.set_layout_mode(mode)
        elif isinstance(child, TerminalWidget):
            self._convert_terminal_tab_to_split(page, child, mode)

    def _on_tabmenu_layout_horizontal(self, action, param=None):
        try:
            self._apply_split_layout_to_target('horizontal')
        except Exception as exc:
            logger.error("Tab layout horizontal failed: %s", exc)

    def _on_tabmenu_layout_vertical(self, action, param=None):
        try:
            self._apply_split_layout_to_target('vertical')
        except Exception as exc:
            logger.error("Tab layout vertical failed: %s", exc)

    def _on_tabmenu_layout_default(self, action, param=None):
        try:
            page, child = self._tab_menu_target()
            from .split_view import SplitViewTab
            if isinstance(child, SplitViewTab):
                child.fill_panes_to_viewport()
        except Exception as exc:
            logger.error("Tab layout default failed: %s", exc)

    def _on_tabmenu_layout_compact(self, action, param=None):
        try:
            page, child = self._tab_menu_target()
            from .split_view import SplitViewTab
            if isinstance(child, SplitViewTab):
                child.reset_all_row_heights(0.3)
        except Exception as exc:
            logger.error("Tab layout compact failed: %s", exc)

    def install_file_manager_pane_shortcut(self, window, tab_view) -> None:
        """F3 on *window* toggles the left pane of its selected file manager
        tab, wherever the focus is (the tab bar, the sidebar), not only inside
        the file manager.

        BUBBLE phase on the window runs after the focused widget: a terminal
        with focus consumes F3 for its program and it never gets here, so
        mc, htop and the rest keep it. Only a file manager tab answers; F3
        goes on unhandled anywhere else.
        """
        controller = Gtk.ShortcutController()
        controller.set_propagation_phase(Gtk.PropagationPhase.BUBBLE)
        action = Gtk.CallbackAction.new(
            lambda *_args: self._toggle_selected_file_manager_pane(tab_view)
        )
        controller.add_shortcut(Gtk.Shortcut.new(
            Gtk.KeyvalTrigger.new(Gdk.KEY_F3, Gdk.ModifierType(0)), action))
        window.add_controller(controller)

    def _toggle_selected_file_manager_pane(self, tab_view) -> bool:
        from .split_view import SplitViewTab

        page = tab_view.get_selected_page() if tab_view is not None else None
        child = page.get_child() if page is not None else None
        # A terminal's files panel is not a file manager tab, and neither is
        # anything off screen.
        if child is None or isinstance(child, (TerminalWidget, SplitViewTab)):
            return False
        if not child.get_mapped():
            return False
        embed = self._file_manager_embed_for_child(child)
        controller = getattr(embed, '_controller', None) if embed else None
        is_single = getattr(controller, 'is_single_pane', None)
        set_single = getattr(controller, 'set_single_pane', None)
        if not (callable(is_single) and callable(set_single)):
            return False
        set_single(not is_single())
        return True

    def _file_manager_running_transfers(self, child) -> int:
        # Terminal and split-view tabs count too: their files panels are
        # torn down with the tab, which cancels what they transfer.
        if child is None:
            return 0
        total = 0
        for embed in self._file_manager_embeds_for_child(child):
            controller = getattr(embed, '_controller', None)
            count = getattr(controller, 'running_transfer_count', None)
            if callable(count):
                try:
                    total += count()
                except Exception:
                    pass
        return total

    def _confirm_file_manager_tab_close(self, tab_view, page) -> bool:
        """Ask before a file manager tab with running transfers closes.

        Returns True when the question is up (the close waits for it).
        """
        from . import file_manager_window as fmw

        if fmw._quit_confirmed:
            return False
        child = page.get_child() if hasattr(page, 'get_child') else None
        count = self._file_manager_running_transfers(child)
        if not count:
            return False
        fmw.confirm_cancel_transfers(
            self, count,
            on_confirm=lambda: self._close_tab_after_transfers_confirmed(tab_view, page),
            on_keep=lambda: tab_view.close_page_finish(page, False),
        )
        return True

    def _close_tab_after_transfers_confirmed(self, tab_view, page) -> None:
        """Close a tab whose transfers question was answered with "close".

        That answer stands for the close as a whole, so nothing more is
        asked, but the tab ends as the ordinary close ends it: a terminal
        is disconnected and a split view's panes are cleaned up before the
        page goes (on_tab_detached does the bookkeeping and the start tab).
        """
        child = page.get_child() if hasattr(page, 'get_child') else None
        try:
            from .split_view import SplitViewTab
            if isinstance(child, SplitViewTab):
                child.cleanup_all()
            elif (
                child is not None
                and child in getattr(self, 'terminal_to_connection', {})
                and hasattr(child, 'disconnect')
            ):
                child.disconnect()
        except Exception:
            logger.debug('Ending the tab before its close failed', exc_info=True)
        tab_view.close_page_finish(page, True)

    def _confirm_file_manager_window_close(self, window) -> bool:
        """The detached file manager window's close: same question."""
        from . import file_manager_window as fmw

        if fmw._quit_confirmed or getattr(window, '_close_confirmed', False):
            return False
        page = window.tab_view.get_selected_page()
        child = page.get_child() if page is not None else None
        count = self._file_manager_running_transfers(child)
        if not count:
            return False

        def _confirmed() -> None:
            window._close_confirmed = True
            window.close()

        fmw.confirm_cancel_transfers(window, count, on_confirm=_confirmed)
        return True

    def _set_tab_file_manager_single_pane(self, single: bool) -> None:
        """Hide or show the left pane of the right-clicked file manager tab."""
        try:
            _page, child = self._tab_menu_target()
            embed = self._file_manager_embed_for_child(child)
            controller = getattr(embed, '_controller', None) if embed else None
            set_single_pane = getattr(controller, 'set_single_pane', None)
            if callable(set_single_pane):
                set_single_pane(single)
        except Exception:
            logger.debug("Could not change the file manager's panes", exc_info=True)

    def _on_tabmenu_hide_left_pane(self, action, param=None):
        self._set_tab_file_manager_single_pane(True)

    def _on_tabmenu_show_left_pane(self, action, param=None):
        self._set_tab_file_manager_single_pane(False)

    def _on_tabmenu_fm_new_window(self, action, param=None):
        """Move the right-clicked file manager tab into a window of its own
        (see move_file_manager_tab_to_window)."""
        try:
            page, child = self._tab_menu_target()
            embed = self._file_manager_embed_for_child(child)
            if embed is None or page is None:
                return
            self.move_file_manager_tab_to_window(page, embed)
        except Exception as exc:
            logger.error("Opening the file manager in a new window failed: %s", exc)

    def move_file_manager_tab_to_window(self, page, embed) -> bool:
        """Move a file manager tab into a window of its own.

        The page moves between tab views, as a detached RDP tab does, so the
        file manager carries on as it is: both panes, their connections,
        running transfers and the terminals below it. "Move Back to Tab"
        returns it.
        """
        from .detached_tab_window import DetachedTabWindow

        if page is None or embed is None:
            return False
        window = DetachedTabWindow(
            self, page.get_title() or _("Files"),
            on_move_back=self._attach_file_manager_window,
            on_close=self._close_file_manager_window,
            confirm_close=self._confirm_file_manager_window_close,
        )
        width, height = embed.get_width(), embed.get_height()
        window.set_default_size(max(width, 640), max(height + 47, 480))
        # The page leaves this tab view alive: on_tab_detached must not tear
        # the file manager down.
        self._transferring_tab_out = True
        try:
            self.tab_view.transfer_page(page, window.tab_view, 0)
        finally:
            self._transferring_tab_out = False
        self.install_file_manager_pane_shortcut(window, window.tab_view)
        windows = self.__dict__.setdefault('_file_manager_windows', [])
        windows.append(window)
        if not getattr(self, '_file_manager_windows_close_hooked', False):
            # Closing the main window takes its detached file managers with
            # it: their terminals and "Move Back to Tab" need it.
            self._file_manager_windows_close_hooked = True
            self.connect('destroy', lambda *_a: self._close_all_file_manager_windows())
        window.present()
        return True

    def _attach_file_manager_window(self, window) -> None:
        page = window.tab_view.get_selected_page()
        self._forget_file_manager_window(window)
        if page is None:
            return
        if hasattr(self, 'show_tab_view'):
            self.show_tab_view()
        window.tab_view.transfer_page(page, self.tab_view, self.tab_view.get_n_pages())
        self.tab_view.set_selected_page(page)
        self.present()

    def _close_file_manager_window(self, window) -> None:
        """The detached window was closed: end the file manager like a tab
        close does (its terminals first, then its connections)."""
        self._forget_file_manager_window(window)
        page = window.tab_view.get_selected_page()
        child = page.get_child() if page is not None else None
        for embed in self._file_manager_embeds_for_child(child):
            clear_panel = getattr(embed, 'clear_terminal_panel', None)
            if callable(clear_panel):
                clear_panel()
            self._teardown_file_manager_embed(embed)

    def _forget_file_manager_window(self, window) -> None:
        windows = self.__dict__.get('_file_manager_windows', [])
        if window in windows:
            windows.remove(window)

    def _close_all_file_manager_windows(self) -> None:
        for window in list(self.__dict__.get('_file_manager_windows', [])):
            window.close()

    def _on_tabmenu_rdp_detach(self, action, param=None):
        try:
            _page, child = self._tab_menu_target()
            from .rdp_tab import RdpTab
            if isinstance(child, RdpTab):
                self.detach_rdp_tab(child)
        except Exception as exc:
            logger.error("Moving the RDP tab to a new window failed: %s", exc)

    def _launch_external_file_manager(self, connection) -> None:
        """Open a standalone (external) file manager window for connection.

        Open a standalone window backed by the daemon-owned SFTP service.
        """
        nickname = (
            getattr(connection, 'nickname', None)
            or getattr(connection, 'hostname', None)
            or getattr(connection, 'host', None)
            or getattr(connection, 'username', _('Remote Host'))
        )
        host_value = _get_connection_host(connection) or _get_connection_alias(connection)
        username = getattr(connection, 'username', '') or ''
        port_value = getattr(connection, 'port', 22)
        effective_port = port_value if port_value and port_value != 22 else None

        def error_callback(error_msg):
            message = error_msg or _("Failed to open file manager")
            logger.error(f"Failed to open file manager for {nickname}: {message}")
            self._show_manage_files_error(str(nickname), message)

        success, error_msg, window = launch_remote_file_manager(
            user=str(username or ''),
            host=str(host_value or ''),
            port=effective_port,
            nickname=str(nickname),
            parent_window=self,
            error_callback=error_callback,
            connection=connection,
            connection_manager=self.connection_manager,
        )

        if success:
            logger.info(f"Started external file manager for {nickname}")
            if window is not None:
                self._track_internal_file_manager_window(window)
        else:
            message = error_msg or _("Failed to start file manager process")
            logger.error(f"Failed to start file manager process for {nickname}: {message}")
            self._show_manage_files_error(str(nickname), message)

    def _bulk_close_target_pages(self, target_page, after_only: bool):
        """Pages that close_other_pages / close_pages_after would remove.

        get_pages() yields pages in tab order, so "after target" is every page
        seen once the target has been passed. The target itself and the
        Start tab are excluded. User pins close like all other tabs.
        """
        pages, seen_target = [], False
        for p in list(self.tab_view.get_pages()):
            if p is target_page:
                seen_target = True
                continue
            if self._is_start_tab_page(p):
                continue
            if after_only and not seen_target:
                continue
            pages.append(p)
        return pages

    def _count_sessions_in_pages(self, pages) -> int:
        """Number of live terminal sessions across the given pages."""
        from .split_view import SplitViewTab
        total = 0
        for p in pages:
            child = p.get_child() if hasattr(p, 'get_child') else None
            if isinstance(child, SplitViewTab):
                total += sum(pane.get_terminal_count() for pane in child._panes)
            elif child in self.terminal_to_connection:
                total += 1
            elif getattr(child, 'connected', False) and self._is_rdp_tab(child):
                # A live remote desktop in an embedded RDP tab.
                total += 1
        return total

    @staticmethod
    def _page_terminals(page) -> list:
        """The terminals of a tab: its own, or a split view's."""
        child = page.get_child() if hasattr(page, 'get_child') else None
        get_all = getattr(child, 'get_all_terminals', None)
        if callable(get_all):
            return list(get_all())
        return [child] if hasattr(child, 'is_command_running') else []

    @staticmethod
    def _with_running_commands_note(body: str, terminals) -> str:
        """*body*, led by a warning when *terminals* have commands running."""
        count = 0
        for terminal in terminals:
            running = getattr(terminal, 'is_command_running', None)
            if callable(running) and running():
                count += 1
        if not count:
            return body
        note = ngettext(
            "A command is still running.",
            "{count} commands are still running.",
            count,
        ).format(count=count)
        return f"{note}\n\n{body}"

    #: Shorter commands end before anyone has moved on to something else.
    _COMMAND_NOTICE_SECONDS = 10

    def notify_command_finished(self, terminal, finished) -> None:
        """Tell the user that a command ended in a terminal they do not see."""
        if finished.seconds < self._COMMAND_NOTICE_SECONDS:
            return
        if not self.config.get_setting('terminal.notify_command_finished', True):
            return
        self._announce(
            terminal,
            toast=_("Command failed in {name}") if finished.failed
            else _("Command finished in {name}"),
            title=_("Command failed") if finished.failed else _("Command finished"),
            body="{name}",
        )

    #: A program that keeps asking is heard once per this many seconds.
    _PROGRAM_NOTICE_SECONDS = 5

    def notify_from_program(self, terminal, text: str) -> None:
        """Show a notification a program in an unseen terminal asked for. The
        text is the program's, so the tab's name leads it."""
        if not self.config.get_setting('terminal.notify_from_programs', True):
            return
        now = time.monotonic()
        last = getattr(terminal, '_program_notice_at', None)
        if last is not None and now - last < self._PROGRAM_NOTICE_SECONDS:
            return
        if self._announce(terminal, toast="{name}: {text}", title="{name}",
                          body="{text}", text=text):
            terminal._program_notice_at = now

    def mark_terminal_bell(self, terminal) -> None:
        """The bell rang: mark the tab, unless it is the one in front."""
        page = self._page_of_terminal(terminal)
        if page is not None and page is not self._shown_tab_page():
            page.set_needs_attention(True)

    def _announce(self, terminal, *, toast: str, title: str, body: str, text: str = "") -> bool:
        """Mark the tab of a terminal the user does not see, and show a toast,
        or a desktop notification when the window is not in use. The strings
        may name ``{name}`` (the tab) and ``{text}``. False when it is in view."""
        page = self._page_of_terminal(terminal)
        if page is None:
            return False
        active = self.is_active()
        if active and terminal.get_mapped() and page is self._shown_tab_page():
            return False
        if page is not self._shown_tab_page():
            page.set_needs_attention(True)
        connection = getattr(terminal, 'connection', None)
        name = str(
            (page.get_title() if page.get_child() is terminal else None)
            or getattr(connection, 'display_name', None)
            or getattr(connection, 'nickname', None)
            or page.get_title()
        )
        if active:
            shown = Adw.Toast.new("")
            shown.set_use_markup(False)
            shown.set_title(toast.format(name=name, text=text))
            shown.set_button_label(_("Show"))
            shown.connect(
                'button-clicked',
                lambda _toast: self.show_terminal_by_id(terminal.session_id))
            self.toast_overlay.add_toast(shown)
            return True
        app = self.get_application()
        if app is None or is_windows():
            return True  # GLib shows no notifications on Windows
        notification = Gio.Notification.new(title.format(name=name))
        notification.set_body(body.format(name=name, text=text))
        notification.set_default_action_and_target(
            'app.show-terminal', GLib.Variant('s', terminal.session_id))
        app.send_notification(f'terminal-{terminal.session_id}', notification)
        return True

    def _page_of_terminal(self, terminal):
        """The main tab that holds *terminal*, directly or in a split pane."""
        pages = self.tab_view.get_pages()
        for i in range(pages.get_n_items()):
            page = pages.get_item(i)
            child = page.get_child()
            if child is terminal or terminal.is_ancestor(child):
                return page
        return None

    def show_terminal_by_id(self, session_id: str) -> None:
        """Bring the terminal of a command notice to the front, if still open."""
        self.present()
        pages = self.tab_view.get_pages()
        for i in range(pages.get_n_items()):
            page = pages.get_item(i)
            for terminal in self._page_terminals(page):
                if terminal.session_id != session_id:
                    continue
                self.show_tab_view()
                self.tab_view.set_selected_page(page)
                pane_view = terminal.get_ancestor(Adw.TabView)
                if pane_view is not None and pane_view is not self.tab_view:
                    pane_view.set_selected_page(pane_view.get_page(terminal))
                self._focus_terminal_widget(terminal)
                return

    @staticmethod
    def _is_rdp_tab(child) -> bool:
        from .rdp_tab import RdpTab
        return isinstance(child, RdpTab)

    def teardown_page_terminals(self, page) -> None:
        """Disconnect every terminal a page hosts, as an ordinary close would.

        Mirrors what ``on_tab_close`` does per tab, for the paths that close
        pages with confirmation suppressed and therefore skip it.
        """
        child = page.get_child() if hasattr(page, 'get_child') else None
        if child is None:
            return
        from .split_view import SplitViewTab
        if not isinstance(child, SplitViewTab) and not hasattr(child, 'disconnect'):
            return

        try:
            if isinstance(child, SplitViewTab):
                child.cleanup_all()
            else:
                child.disconnect()
        except Exception:
            logger.debug('Failed to tear down terminals on bulk close', exc_info=True)

    def _run_suppressed_close(self, close_fn, pages=None):
        """Run a bulk close with the per-tab disconnect confirmation suppressed.

        The bulk close emits close-page once per page; suppressing keeps
        on_tab_close from spawning a modal dialog for each (issue #1014) — but
        it also skips the disconnect that handler performs, and relying on
        TerminalWidget._on_destroy instead is not good enough: destruction waits
        on the last Python reference, so a daemon session could outlive its tab
        indefinitely and keep the sidebar indicator green (GH #1176). Tear the
        pages down explicitly first. The closes run synchronously, so the flag
        is safely reset afterwards.
        """
        for page in list(pages or []):
            self.teardown_page_terminals(page)
        self._suppress_close_confirmation = True
        try:
            close_fn()
        finally:
            self._suppress_close_confirmation = False

    def _add_disconnect_opt_out(self, dialog):
        """Add the shared opt-out control to a disconnect confirmation."""
        checkbox = Gtk.CheckButton(label=_("Don't ask me again"))
        checkbox.set_halign(Gtk.Align.START)
        checkbox.set_margin_top(6)
        dialog.set_extra_child(checkbox)
        return checkbox

    def _persist_disconnect_opt_out(self, checkbox):
        """Disable future disconnect confirmations when explicitly requested."""
        if checkbox.get_active():
            self.config.set_setting('confirm-disconnect', False)

    def _on_bulk_close_response(self, dialog, response_id, close_fn, checkbox, pages):
        """Handle the single confirmation dialog for a bulk tab close."""
        if response_id == 'close':
            self._persist_disconnect_opt_out(checkbox)
            self._run_suppressed_close(close_fn, pages)
        dialog.close()

    def _confirm_then_bulk_close(self, target_page, close_fn, after_only: bool):
        """Close other / to-the-right tabs, honoring confirm-disconnect.

        When the preference is on and live sessions would be disconnected, ask
        once for the whole batch rather than once per tab. On confirm the batch
        closes with per-tab confirmation suppressed; on cancel nothing happens.
        """
        pages = self._bulk_close_target_pages(target_page, after_only)
        if not pages:
            return

        confirm = bool(
            getattr(self, 'config', None)
            and self.config.get_setting('confirm-disconnect', True)
        )
        n_sessions = self._count_sessions_in_pages(pages)

        if confirm and n_sessions > 0:
            tab_count = len(pages)
            tabs = ngettext(
                "{count} tab", "{count} tabs", tab_count
            ).format(count=tab_count)
            sessions = ngettext(
                "{count} session", "{count} sessions", n_sessions
            ).format(count=n_sessions)
            dialog = Adw.AlertDialog(
                heading=_("Close tabs?"),
                body=self._with_running_commands_note(_(
                    "This will close {tabs} and disconnect {sessions}. Continue?"
                ).format(tabs=tabs, sessions=sessions), [
                    terminal for page in pages for terminal in self._page_terminals(page)
                ]),
            )
            dialog.add_response('cancel', _("Cancel"))
            dialog.add_response('close', _("Close"))
            dialog.set_response_appearance('close', Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response('close')
            dialog.set_close_response('cancel')
            checkbox = self._add_disconnect_opt_out(dialog)
            dialog.connect(
                'response',
                self._on_bulk_close_response,
                close_fn,
                checkbox,
                pages,
            )
            dialog.present(self)
            mark_default_response_visible(self)
        else:
            # Toggle off, or nothing with a live session to disconnect: close
            # directly. With the toggle off, on_tab_close disconnects each tab
            # without a dialog.
            close_fn()

    def existing_rdp_tab(self, connection):
        """The open RDP tab of ``connection``, if any (in a tab or detached)."""
        tab = self.__dict__.get('_rdp_tabs', {}).get(connection)
        if tab is not None and tab.get_parent() is not None:
            return tab
        return None

    def rekey_rdp_tab(self, connection):
        """The open RDP tab of ``connection``, found by its id and filed
        under ``connection``: an edit changes the sidebar's record, and with
        it the key the tab was opened under."""
        tabs = self.__dict__.get('_rdp_tabs', {})
        for key, tab in list(tabs.items()):
            if connection_id_for(key) == connection_id_for(connection) \
                    and tab.get_parent() is not None:
                del tabs[key]
                tabs[connection] = tab
                return tab
        return None

    def close_rdp_tab(self, tab) -> None:
        """Close an RDP tab without asking, in this window or detached."""
        self._end_rdp_tab(tab)
        window = getattr(tab, 'detached_window', None)
        if window is not None:
            window._close_confirmed = True
            window.close()
            return
        page = self.tab_view.get_page(tab)
        if page is not None:
            self.tab_view.close_page(page)

    def focus_rdp_tab(self, tab) -> None:
        """Bring ``tab`` forward: its detached window, or its page here."""
        window = getattr(tab, 'detached_window', None)
        if window is not None:
            window.present()
            return
        page = self.tab_view.get_page(tab)
        if page is not None:
            self.tab_view.set_selected_page(page)

    def detach_rdp_tab(self, tab) -> None:
        """Move a live RDP tab into a window of its own. The page moves
        between tab views, so the session carries on without reconnecting."""
        from .rdp_window import RdpWindow

        page = self.tab_view.get_page(tab)
        if page is None:
            return
        window = RdpWindow(self, page.get_title(),
                           on_move_back=self._attach_rdp_window,
                           on_close=self._close_rdp_window,
                           confirm_close=self._confirm_rdp_window_close)
        # Keep the remote desktop its current size: the header bar is extra.
        width, height = tab.get_width(), tab.get_height()
        window.set_default_size(max(width, 640), max(height + 47, 480))
        self.tab_view.transfer_page(page, window.tab_view, 0)
        tab.detached_window = window
        windows = self.__dict__.setdefault('_rdp_windows', [])
        windows.append(window)
        if not getattr(self, '_rdp_windows_close_hooked', False):
            # Closing the main window takes its detached RDP windows with it:
            # "Move Back to Tab" would have nowhere to go.
            self._rdp_windows_close_hooked = True
            self.connect('destroy', lambda *_a: self._close_all_rdp_windows())
        window.present()

    def _attach_rdp_window(self, window) -> None:
        tab = window.tab
        page = window.tab_view.get_page(tab) if tab is not None else None
        if page is None:
            return
        tab.detached_window = None
        self._forget_rdp_window(window)
        if hasattr(self, 'show_tab_view'):
            self.show_tab_view()
        # The detached window's view hands the page over, not this one.
        window.tab_view.transfer_page(page, self.tab_view, self.tab_view.get_n_pages())
        self.tab_view.set_selected_page(page)
        self.present()

    def _close_rdp_window(self, window) -> None:
        """The detached window was closed: end its session like a tab close."""
        tab = window.tab
        self._forget_rdp_window(window)
        if tab is None:
            return
        tab.detached_window = None
        self._end_rdp_tab(tab)

    def _forget_rdp_window(self, window) -> None:
        windows = self.__dict__.get('_rdp_windows', [])
        if window in windows:
            windows.remove(window)

    def _close_all_rdp_windows(self) -> None:
        for window in list(self.__dict__.get('_rdp_windows', [])):
            window.close()

    def open_rdp_tab(self, connection, data, *, force_new: bool = False):
        """Show an RDP connection in an embedded tab (gtk4-frdp), reusing the
        connection's open tab unless ``force_new``. The caller has already
        decided the tab is the right view (``rdp_view_policy``)."""
        from .rdp_tab import RdpTab

        tabs = self.__dict__.setdefault('_rdp_tabs', {})
        existing = tabs.get(connection)
        if existing is not None and not force_new and existing.get_parent() is not None:
            self.focus_rdp_tab(existing)
            if not existing.connected:
                existing.connect_session()
            return existing

        tab = RdpTab(self, connection, data, open_in_window=self._open_rdp_in_window)
        if hasattr(self, 'show_tab_view'):
            self.show_tab_view()
        page = self.tab_view.append(tab)
        page.set_title(get_connection_alias(connection) or get_connection_host(connection) or "RDP")
        try:
            page.set_icon(icon_utils.new_gicon_from_icon_name("sshpilot-connection-symbolic"))
        except Exception:
            pass
        self.tab_view.set_selected_page(page)
        tabs[connection] = tab
        tab.connect_session()
        return tab

    def _should_confirm_rdp_close(self, tab) -> bool:
        """Whether closing this RDP tab asks first: a live remote desktop,
        confirm-disconnect on, and no close or quit already confirmed."""
        if not getattr(tab, 'connected', False):
            return False
        if getattr(self, '_suppress_close_confirmation', False) or getattr(self, '_is_quitting', False):
            return False
        try:
            from . import file_manager_window as fmw
            if fmw._quit_confirmed:
                return False
        except Exception:
            pass
        config = getattr(self, 'config', None)
        return bool(config is None or config.get_setting('confirm-disconnect', True))

    def _ask_close_rdp_session(self, parent, tab, *, on_close, on_cancel=None) -> None:
        """The terminal tab's close question, for a remote desktop."""
        connection = getattr(tab, 'connection', None)
        name = (
            getattr(connection, 'display_name', None)
            or getattr(connection, 'nickname', None)
            or _get_connection_host(connection)
            or "RDP"
        )
        dialog = Adw.AlertDialog(
            heading=_("Close connection to {name}").format(name=name),
            body=_("Are you sure you want to close this connection?"),
        )
        dialog.add_response('cancel', _("Cancel"))
        dialog.add_response('close', _("Close"))
        dialog.set_response_appearance('close', Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('close')
        dialog.set_close_response('cancel')
        checkbox = self._add_disconnect_opt_out(dialog)

        def _on_response(_dialog, response_id) -> None:
            if response_id == 'close':
                self._persist_disconnect_opt_out(checkbox)
                on_close()
            elif on_cancel is not None:
                on_cancel()

        dialog.connect('response', _on_response)
        dialog.present(parent)
        mark_default_response_visible(parent)

    def _end_rdp_tab(self, tab) -> None:
        """End an RDP tab's session and forget the tab."""
        tab.close_session()
        tabs = self.__dict__.get('_rdp_tabs', {})
        for connection, open_tab in list(tabs.items()):
            if open_tab is tab:
                del tabs[connection]

    def _confirm_rdp_window_close(self, window) -> bool:
        """The detached RDP window's close: the tab's question."""
        tab = window.tab
        if getattr(window, '_close_confirmed', False) or not self._should_confirm_rdp_close(tab):
            return False

        def _confirmed() -> None:
            window._close_confirmed = True
            window.close()

        self._ask_close_rdp_session(window, tab, on_close=_confirmed)
        return True

    def _open_rdp_in_window(self, connection):
        """The tab's "Open in FreeRDP Window" button: the usual external
        route, bypassing the tab choice."""
        self.terminal_manager.connect_to_host(connection, force_new=True, rdp_view='window')

    def on_tab_close(self, tab_view, page):
        """Handle tab close - THE KEY FIX: Never call close_page ourselves"""
        if self._is_start_tab_page(page):
            # Only _remove_start_tab may close it; the user cannot.
            return not getattr(self, '_closing_start_tab', False)

        # Embedded RDP: end the session; the widget frees itself once its
        # session thread has stopped. A live remote desktop is asked about
        # first, like a terminal's connection.
        child = page.get_child() if hasattr(page, 'get_child') else None
        from .rdp_tab import RdpTab
        if isinstance(child, RdpTab):
            if self._should_confirm_rdp_close(child):
                def _close() -> None:
                    self._end_rdp_tab(child)
                    tab_view.close_page_finish(page, True)
                    self._update_tab_button_visibility()
                    if not self.has_user_tabs():
                        self.show_start_tab()

                self._ask_close_rdp_session(
                    self, child, on_close=_close,
                    on_cancel=lambda: tab_view.close_page_finish(page, False),
                )
                return True
            self._end_rdp_tab(child)
            return False

        # If we are closing pages programmatically (e.g., after deleting a
        # connection), suppress the confirmation dialog and allow the default
        # close behavior to proceed.
        if getattr(self, '_suppress_close_confirmation', False):
            return False

        # A file manager with transfers running asks first; closing cancels
        # them cleanly (the teardown waits for the daemon before it closes
        # the connection, so no partial file is left on the server).
        if self._confirm_file_manager_tab_close(tab_view, page):
            return True

        # SplitViewTab: clean up all embedded terminals, then allow immediate close.
        # When confirm-disconnect is enabled and there are active terminals, ask first.
        if hasattr(page, 'get_child'):
            child = page.get_child()
            from .split_view import SplitViewTab
            if isinstance(child, SplitViewTab):
                n_terminals = sum(p.get_terminal_count() for p in child._panes)
                confirm_disconnect = getattr(self, 'config', None) and self.config.get_setting('confirm-disconnect', True)
                if confirm_disconnect and n_terminals > 0:
                    self._pending_close_split_tab_view = tab_view
                    self._pending_close_split_page = page
                    self._pending_close_split_child = child
                    dialog = Adw.AlertDialog(
                        heading=_("Close split view?"),
                        body=self._with_running_commands_note(ngettext(
                            "This will disconnect {n} terminal session. Continue?",
                            "This will disconnect {n} terminal sessions. Continue?",
                            n_terminals,
                        ).format(n=n_terminals), self._page_terminals(page)),
                    )
                    dialog.add_response('cancel', _("Cancel"))
                    dialog.add_response('close', _("Close"))
                    dialog.set_response_appearance('close', Adw.ResponseAppearance.DESTRUCTIVE)
                    dialog.set_default_response('close')
                    dialog.set_close_response('cancel')
                    checkbox = self._add_disconnect_opt_out(dialog)
                    dialog.connect(
                        'response',
                        self._on_split_tab_close_response,
                        checkbox,
                    )
                    dialog.present(self)
                    mark_default_response_visible(self)
                    return True  # Prevent immediate close; dialog handles it
                child.cleanup_all()
                return False

        # Get the connection for this tab
        connection = None
        terminal = None
        if hasattr(page, 'get_child'):
            child = page.get_child()
            if hasattr(child, 'disconnect'):
                terminal = child
                connection = self.terminal_to_connection.get(child)
        
        if not connection:
            # Non-terminal tabs (plugins, file manager, …) close immediately.
            return False
        
        # Check if confirmation is required
        confirm_disconnect = self.config.get_setting('confirm-disconnect', True)
        
        if confirm_disconnect:
            # Store tab view and page as instance variables
            self._pending_close_tab_view = tab_view
            self._pending_close_page = page
            self._pending_close_connection = connection
            self._pending_close_terminal = terminal
            
            # Show confirmation dialog
            host_value = _get_connection_host(connection) or _get_connection_alias(connection)
            dialog = Adw.AlertDialog(
                heading=_("Close connection to {name}").format(
                    name=getattr(connection, "display_name", None)
                    or connection.nickname
                    or host_value
                ),
                body=self._with_running_commands_note(
                    _("Are you sure you want to close this connection?"), [terminal]),
            )
            dialog.add_response('cancel', _("Cancel"))
            dialog.add_response('close', _("Close"))
            dialog.set_response_appearance('close', Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response('close')
            dialog.set_close_response('cancel')
            checkbox = self._add_disconnect_opt_out(dialog)
            
            # Connect to response signal before showing the dialog
            dialog.connect('response', self._on_tab_close_response, checkbox)
            dialog.present(self)
            mark_default_response_visible(self)
            
            # Prevent the default close behavior while we show confirmation
            return True
        else:
            # Explicitly disconnect so the SSH process (including any port
            # forwarding) is killed immediately rather than relying on the
            # widget destroy signal, which can be deferred indefinitely.
            if terminal and hasattr(terminal, 'disconnect'):
                terminal.disconnect()
            return False

    def _on_tab_close_response(self, dialog, response_id, checkbox):
        """Handle the response from the close confirmation dialog."""
        # Retrieve the pending tab info
        tab_view = self._pending_close_tab_view
        page = self._pending_close_page
        terminal = self._pending_close_terminal

        if response_id == 'close':
            self._persist_disconnect_opt_out(checkbox)
            # User confirmed, disconnect the terminal. The tab will be removed
            # by the AdwTabView once we finish the close operation.
            if terminal and hasattr(terminal, 'disconnect'):
                terminal.disconnect()
            # Now, tell the tab view to finish closing the page.
            tab_view.close_page_finish(page, True)
            
            # Update tab button visibility after closing
            self._update_tab_button_visibility()
            
            # Check if this was the last user tab
            if not self.has_user_tabs():
                self.show_start_tab()
        else:
            # User cancelled, so we reject the close request.
            # This is the critical step that makes the close button work again.
            tab_view.close_page_finish(page, False)

        dialog.close()
        # Clear pending state to avoid memory leaks
        self._pending_close_tab_view = None
        self._pending_close_page = None
        self._pending_close_connection = None
        self._pending_close_terminal = None

    def _on_split_tab_close_response(self, dialog, response_id, checkbox):
        """Handle the confirmation dialog for closing an entire SplitViewTab."""
        tab_view = getattr(self, '_pending_close_split_tab_view', None)
        page = getattr(self, '_pending_close_split_page', None)
        child = getattr(self, '_pending_close_split_child', None)
        if response_id == 'close':
            self._persist_disconnect_opt_out(checkbox)
            if child is not None:
                child.cleanup_all()
            if tab_view is not None and page is not None:
                tab_view.close_page_finish(page, True)
            self._update_tab_button_visibility()
            if tab_view is not None and not self.has_user_tabs():
                self.show_start_tab()
        else:
            if tab_view is not None and page is not None:
                tab_view.close_page_finish(page, False)
        dialog.close()
        self._pending_close_split_tab_view = None
        self._pending_close_split_page = None
        self._pending_close_split_child = None

    def on_tab_attached(self, tab_view, page, position):
        """Handle tab attached"""
        # The Start page attaches at startup too. Detect it by child type: at
        # attach time `_start_tab_page` isn't assigned yet (prepend() emits
        # page-attached synchronously before the return value is stored), so an
        # identity check via _is_start_tab_page() would miss it.
        try:
            from .welcome_page import WelcomePage
            start_child = page.get_child() if page else None
            is_start = self._is_start_tab_page(page) or isinstance(start_child, WelcomePage)
        except Exception:
            is_start = self._is_start_tab_page(page)
        if not is_start:
            # The Start tab is shown only while no other tab is open. Drop it
            # before the tab bar is revealed: closed while the bar is still
            # hidden it leaves at once, instead of playing its close animation
            # beside the new tab.
            self._remove_start_tab()
            self._end_opening_tabs()
            self._open_held_pins_after(page)
        self._update_tab_button_visibility()
        self._update_command_snippets_button_visibility()
        # Register a drop target on TerminalWidget pages so dragging a
        # connection onto a terminal converts that tab into a split-view tab.
        try:
            from .terminal import TerminalWidget
            child = page.get_child() if page else None
            if isinstance(child, TerminalWidget):
                self._register_convert_to_split_drop(child, page)
        except Exception as exc:
            logger.debug("Could not register convert-to-split drop: %s", exc)
        self._update_layout_toggle_state()

        # Sidebar behavior: a tab of any kind (terminal, files, remote desktop,
        # web page...) just opened. Hide after a short delay so it settles,
        # then the sidebar slides away. The Start page must not trigger it.
        try:
            action = self._sidebar_on_terminal_open() if not is_start else 'none'
            if action == 'hide':
                self._cancel_pending_sidebar_hide()
                self._sidebar_hide_timer_id = GLib.timeout_add(
                    350, self._hide_sidebar_after_terminal
                )
        except Exception:
            logger.debug("sidebar-on-terminal-open failed", exc_info=True)

    def _register_convert_to_split_drop(self, terminal, page) -> None:
        """Attach a drop target to terminal so dragging a connection converts the tab to split view."""
        dt = new_internal_drop_target()

        def _on_drop(_target, value, _x, _y):
            try:
                value = decode_dnd_payload(value)
                if not isinstance(value, dict):
                    return False

                drag_type = value.get("type")

                if drag_type == "command_block":
                    cmd_dict = {
                        'id': value.get('command_id'),
                        'name': value.get('name', ''),
                        'command': value.get('command', ''),
                        'has_placeholders': value.get('has_placeholders', False),
                    }
                    panel = self._ensure_command_blocks_panel()
                    if panel is not None:
                        panel._send_command_to_terminal(cmd_dict, terminal=terminal)
                    else:
                        data = (cmd_dict['command'] + '\n').encode('utf-8')
                        try:
                            terminal.feed_child_data(data)
                        except Exception:
                            pass
                    return True

                if drag_type not in ("connection", "group", "local_terminal"):
                    return False

                # Only convert if the terminal is still in the main tab_view
                source_page = self._page_for_child(terminal)
                if source_page is None:
                    return False

                tab_title = _("Split View")

                if drag_type == "local_terminal":
                    connections = None  # sentinel: one local shell in pane 1
                elif drag_type == "connection":
                    nicknames = value.get("connection_nicknames") or []
                    if not nicknames and value.get("connection_nickname"):
                        nicknames = [value["connection_nickname"]]
                    if not nicknames:
                        return False
                    connections = []
                    for nick in nicknames:
                        conn = self.connection_manager.find_connection_by_nickname(nick)
                        if conn is not None:
                            connections.append(conn)
                else:  # group
                    group_id = value.get("group_id")
                    group_info = self.group_manager.groups.get(group_id) if group_id else None
                    if not group_info:
                        return False
                    group_name = group_info.get("name", "")
                    if group_name:
                        tab_title = _("Split View — {name}").format(name=group_name)
                    connections = []
                    for nick in group_info.get("connections", []):
                        conn = self.connection_manager.find_connection_by_nickname(nick)
                        if conn is not None:
                            connections.append(conn)

                if connections is not None and not connections:
                    return False

                from .split_view import SplitViewTab

                svt = SplitViewTab(self)

                pin_position = (self.tab_view.get_page_position(source_page)
                                if is_tab_pinned(source_page) else None)
                # Move the existing terminal out of the main tab_view into pane 0
                title = source_page.get_title() or _("Terminal")
                self._suppress_close_confirmation = True
                self._moving_tab_to_pane = True
                try:
                    self.tab_view.close_page(source_page)
                finally:
                    self._suppress_close_confirmation = False
                    self._moving_tab_to_pane = False
                # Defer reparent so tab_view fully completes its close sequence.
                # Pane 1 is filled synchronously below, so the proportional
                # paned settles before pane 0 gets its (deferred) terminal — that
                # leaves the divider at the empty placeholder's natural size, not
                # 50/50. Re-equalize once the terminal is embedded so the panes
                # match every other split scenario.
                def _embed_terminal_in_pane0():
                    svt._panes[0].add_terminal(terminal, title)
                    # _on_default_clicked resets horizontal splits to 50/50 and
                    # applies the default sizing for the pane count (fill for ≤2,
                    # 50% rows for more) — same as a freshly-opened split.
                    # Then focus the dropped pane: focus is still on the drag
                    # source (e.g. the sidebar), and an SSH pane's spawn does
                    # not grab it, so no pane would be focused otherwise.
                    def _settle():
                        svt._on_default_clicked()
                        if len(svt._panes) > 1:
                            svt._focus_pane(svt._panes[1])
                        return False
                    GLib.idle_add(_settle)
                    return False
                GLib.idle_add(_embed_terminal_in_pane0)

                if connections is None:
                    svt._panes[1].add_local_terminal()
                else:
                    # Add each dropped connection to pane 1 (and extra panes beyond)
                    for i, conn in enumerate(connections):
                        if i == 0:
                            svt._panes[1].add_connection(conn)
                        else:
                            svt.add_pane().add_connection(conn)

                # Append the split-view tab to the main tab_view
                new_page = self.tab_view.append(svt)
                new_page.set_title(tab_title)
                try:
                    new_page.set_icon(
                        icon_utils.new_gicon_from_icon_name('view-dual-symbolic')
                    )
                except Exception:
                    pass
                if pin_position is not None:
                    set_tab_pinned(self.tab_view, new_page, True, position=pin_position)
                svt._tab_page = new_page
                self.show_tab_view()
                self.tab_view.set_selected_page(new_page)
                return True
            except Exception as exc:
                logger.error("Convert-to-split drop failed: %s", exc)
                return False

        dt.connect("drop", _on_drop)
        dt.connect("enter", lambda _t, _x, _y: Gdk.DragAction.MOVE)
        claim_in_app_drops_ahead_of_children(dt)
        terminal.add_controller(dt)
        # Remember it so SplitPane.add_terminal can detach it when this terminal
        # is embedded into a pane (otherwise it keeps intercepting connection
        # drops over the terminal area, so only the tab bar would accept them).
        terminal._convert_to_split_dt = dt

    # ── layout toggle state / apply ───────────────────────────────────────────

    def _update_layout_toggle_state(self) -> None:
        """Compatibility hook retained for split-view callers.

        Layout controls now live in each terminal tab's context menu, so there
        is no selected-tab widget state to synchronize.
        """

    def _apply_tab_layout_mode(self, mode: str) -> None:
        """Apply H or V layout to the current tab (converts regular tab if needed)."""
        try:
            page = self.tab_view.get_selected_page()
            if page is None:
                return
            child = page.get_child()
            from .split_view import SplitViewTab
            if isinstance(child, SplitViewTab):
                child.set_layout_mode(mode)
            elif isinstance(child, TerminalWidget):
                self._convert_terminal_tab_to_split(page, child, mode)
        except Exception as exc:
            logger.error("Failed to apply tab layout mode: %s", exc)

    def _convert_terminal_tab_to_split(self, source_page, terminal, mode: str) -> None:
        """Convert a regular terminal tab into a split-view tab."""
        from .split_view import SplitViewTab

        svt = SplitViewTab(self)
        svt.set_layout_mode(mode)
        pin_position = (self.tab_view.get_page_position(source_page)
                        if is_tab_pinned(source_page) else None)

        title = source_page.get_title() or _("Terminal")
        self._suppress_close_confirmation = True
        self._moving_tab_to_pane = True
        try:
            self.tab_view.close_page(source_page)
        finally:
            self._suppress_close_confirmation = False
            self._moving_tab_to_pane = False

        # Defer reparent so tab_view fully completes its close sequence first
        GLib.idle_add(svt._panes[0].add_terminal, terminal, title)

        new_page = self.tab_view.append(svt)
        new_page.set_title(_("Split View"))
        try:
            new_page.set_icon(
                icon_utils.new_gicon_from_icon_name('view-dual-symbolic')
            )
        except Exception:
            pass
        if pin_position is not None:
            set_tab_pinned(self.tab_view, new_page, True, position=pin_position)
        svt._tab_page = new_page
        self.show_tab_view()
        self.tab_view.set_selected_page(new_page)

    # ── tab button visibility ─────────────────────────────────────────────────

    def _shown_tab_page(self):
        """The selected tab while the tabs are on screen; None while another
        view (Configuration, a plugin's) is shown in their place. The header
        bar's context buttons follow this, not the selected tab alone."""
        try:
            from .sidebar_views import CONNECTIONS, current_view
            if current_view(self) != CONNECTIONS:
                return None
        except Exception:
            pass
        try:
            return self.tab_view.get_selected_page()
        except Exception:
            return None

    def _update_tab_button_visibility(self):
        """Hide tab bar and overview button when only the Start tab is open,
        or while another view (Configuration, a plugin's) is shown in their place."""
        try:
            from .sidebar_views import CONNECTIONS, current_view
            show_tabs = self.has_user_tabs() and current_view(self) == CONNECTIONS
            if hasattr(self, 'tab_button'):
                try:
                    show_button = bool(
                        self.config.get_setting('ui.headerbar_show_tab_button', True)
                    )
                except Exception:
                    show_button = True
                self.tab_button.set_visible(show_tabs and show_button)
            if hasattr(self, 'tab_bar'):
                self.tab_bar.set_visible(show_tabs)
            # The tab bar occupies the custom title bar's centre stack. When
            # it disappears, restore the empty draggable centre instead of
            # leaving an invisible child selected.
            mover = getattr(self, '_move_title_to_content_header', None)
            if callable(mover):
                mover()
        except Exception as e:
            logger.error(f"Failed to update tab button visibility: {e}")

    def _update_command_snippets_button_visibility(self) -> None:
        """Show snippets only while the selected tab visibly contains a terminal."""
        update_theme_button = getattr(
            self, "_update_terminal_theme_button_visibility", None
        )
        if callable(update_theme_button):
            update_theme_button()
        update_transfers_button = getattr(
            self, "update_transfers_header_button", None
        )
        if callable(update_transfers_button):
            update_transfers_button()
        update_broadcast_button = getattr(
            self, "_update_broadcast_button_visibility", None
        )
        if callable(update_broadcast_button):
            update_broadcast_button()
        button = getattr(self, "_cmd_blocks_toggle_btn", None)
        if button is None:
            return

        try:
            allowed = bool(
                self.config.get_setting('ui.headerbar_show_commands', False)
            )
        except Exception:
            allowed = False

        visible = False
        try:
            page = self._shown_tab_page()
            child = page.get_child() if page is not None else None
            if not allowed or page is None or self._is_start_tab_page(page):
                visible = False
            elif _is_terminal_widget(child):
                visible = bool(child.get_visible())
            else:
                # Split-view tabs contain terminals without being TerminalWidget
                # themselves; the focused terminal is the visible target there.
                from .split_view import SplitViewTab
                if isinstance(child, SplitViewTab):
                    terminal = self._get_active_terminal_widget()
                    visible = bool(terminal is not None and terminal.get_visible())
        except Exception:
            logger.debug("Failed to determine snippets button visibility", exc_info=True)

        button.set_visible(visible)
        if not visible and getattr(self, "_command_popup", None) is not None:
            if self._command_popup.visible:
                self._toggle_command_blocks_panel(False)

    def _update_broadcast_button_visibility(self) -> None:
        """Broadcast reaches every tab, so its button shows on any tab while
        one of them holds an SSH terminal."""
        button = getattr(self, "_broadcast_toggle_btn", None)
        if button is None:
            return
        visible = False
        try:
            visible = bool(
                self.config.get_setting('ui.headerbar_show_broadcast', True)
                and self._shown_tab_page() is not None
                and any(True for _t in self.terminal_manager.iter_ssh_terminals())
            )
        except Exception:
            logger.debug("Failed to determine broadcast button visibility", exc_info=True)
        button.set_visible(visible)

    # -- the Transfers header button -------------------------------------

    def _file_managers_in_tabs(self):
        """``(page, file manager)`` for every file manager shown in a tab."""
        tab_view = getattr(self, "tab_view", None)
        if tab_view is None:
            return []
        found = []
        try:
            pages = tab_view.get_pages()
            for index in range(pages.get_n_items()):
                page = pages.get_item(index)
                child = page.get_child() if page is not None else None
                for embed in self._file_manager_embeds_for_child(child):
                    controller = getattr(embed, "_controller", None)
                    if controller is not None:
                        found.append((page, controller))
        except Exception:
            logger.debug("Listing the tabs' file managers failed", exc_info=True)
        return found

    @staticmethod
    def _file_manager_transfer_state(controller) -> str:
        """"running", "failed" or "idle" for a file manager's transfers."""
        indicator = getattr(controller, "__dict__", {}).get("_transfer_indicator")
        rows_of = getattr(indicator, "shown_rows", None)
        if not callable(rows_of):
            return "idle"
        try:
            rows = rows_of()
        except Exception:
            return "idle"
        if any(getattr(row, "last_state", None) == "running" for row in rows):
            return "running"
        if any(getattr(row, "last_state", None) == "failed" for row in rows):
            return "failed"
        return "idle"

    @staticmethod
    def _aggregate_transfer_state(states) -> str:
        if "running" in states:
            return "running"
        if "failed" in states:
            return "failed"
        return "idle"

    def _active_file_manager(self, candidates):
        """The file manager the user is in among *candidates* (the ones in
        the tab in front: a split tab can hold one per terminal). The one
        holding the keyboard focus, else the one beside the focused
        terminal, else the last one found that way, else the first."""
        candidates = list(candidates)
        if len(candidates) <= 1:
            return candidates[0] if candidates else None

        def _content(controller):
            return getattr(controller, "_toolbar_view", None)

        chosen = None
        try:
            focus = self.get_focus()
        except Exception:
            focus = None
        if focus is not None:
            for controller in candidates:
                content = _content(controller)
                if content is not None and (focus is content or focus.is_ancestor(content)):
                    chosen = controller
                    break
        if chosen is None:
            try:
                terminal = self._get_active_terminal_widget()
            except Exception:
                terminal = None
            ancestor = terminal.get_parent() if terminal is not None else None
            while chosen is None and ancestor is not None:
                inside = [
                    controller for controller in candidates
                    if _content(controller) is not None
                    and _content(controller).is_ancestor(ancestor)
                ]
                if len(inside) == 1:
                    chosen = inside[0]
                elif inside:
                    break
                ancestor = ancestor.get_parent()
        if chosen is None:
            remembered = getattr(self, "_last_active_file_manager", None)
            chosen = remembered if remembered in candidates else candidates[0]
        self._last_active_file_manager = chosen
        return chosen

    def update_transfers_header_button(self) -> None:
        """Put a transfer pie in the header bar: on a Files tab, its own
        (the one with a running, else failed, transfer, else the one the
        user is in); on any other tab, one whose transfer runs or has
        failed. The View menu can turn it off. Also sets the one/two pane
        switch. One scan of the tabs for both."""
        managers = self._file_managers_in_tabs()
        selected = self._shown_tab_page()
        in_front = [fm for page, fm in managers if selected is not None and page is selected]
        self.update_layout_header_switch(in_front=in_front)
        slot = getattr(self, "_headerbar_transfers_slot", None)
        if slot is None:
            return
        try:
            allowed = bool(self.config.get_setting("ui.headerbar_show_transfers", True))
        except Exception:
            allowed = True
        chosen = None
        if allowed:
            priority = {"running": 0, "failed": 1}
            if in_front:
                active = self._active_file_manager(in_front)
                chosen = min(
                    in_front,
                    key=lambda fm: (
                        priority.get(self._file_manager_transfer_state(fm), 2),
                        0 if fm is active else 1,
                    ),
                )
            else:
                busy = [
                    fm for _page, fm in managers
                    if self._file_manager_transfer_state(fm) in priority
                ]
                if busy:
                    chosen = min(
                        busy, key=lambda fm: priority[self._file_manager_transfer_state(fm)]
                    )
        pie = None
        if chosen is not None:
            widget_of = getattr(chosen, "transfer_indicator_widget", None)
            try:
                pie = widget_of() if callable(widget_of) else None
            except Exception:
                logger.debug("Getting a transfer pie failed", exc_info=True)
        current = slot.get_first_child()
        if current is not pie:
            if current is not None:
                slot.remove(current)
            if pie is not None:
                parent = pie.get_parent()
                if parent is not None:
                    # Another window's header bar holds it (the tab moved).
                    try:
                        parent.remove(pie)
                    except Exception:
                        pie.unparent()
                slot.append(pie)
        slot.set_visible(pie is not None)

    def _selected_file_manager(self):
        """The file manager the user is in, in the tab in front, or None
        (also while another view covers the tabs)."""
        selected = self._shown_tab_page()
        if selected is None:
            return None
        return self._active_file_manager(
            fm for page, fm in self._file_managers_in_tabs() if page is selected
        )

    def update_layout_header_switch(self, in_front=None) -> None:
        """Show the one/two pane switch on a Files tab, set as the file
        manager the user is in is. *in_front*: the file managers of the tab
        in front, when the caller has them already."""
        box = getattr(self, "_headerbar_layout_box", None)
        if box is None:
            return
        if in_front is None:
            controller = self._selected_file_manager()
        else:
            controller = self._active_file_manager(in_front)
        is_single = getattr(controller, "is_single_pane", None)
        box.set_visible(callable(is_single))
        if not callable(is_single):
            return
        try:
            single = bool(is_single())
        except Exception:
            single = False
        self._syncing_headerbar_layout = True
        try:
            button = (
                self._headerbar_one_pane_button if single
                else self._headerbar_two_panes_button
            )
            button.set_active(True)
        finally:
            self._syncing_headerbar_layout = False

    def _on_headerbar_layout_toggled(self, button, single: bool) -> None:
        if getattr(self, "_syncing_headerbar_layout", False) or not button.get_active():
            return
        controller = self._selected_file_manager()
        setter = getattr(controller, "set_single_pane", None)
        if callable(setter):
            setter(single)

    def _update_terminal_theme_button_visibility(self) -> None:
        """Show the terminal color chooser only for terminal-bearing tabs."""
        button = getattr(self, "_terminal_theme_menu_button", None)
        if button is None:
            return

        try:
            allowed = bool(
                self.config.get_setting('ui.headerbar_show_terminal_theme', False)
            )
        except Exception:
            allowed = False

        visible = False
        try:
            page = self._shown_tab_page()
            child = page.get_child() if page is not None else None
            if allowed and page is not None and not self._is_start_tab_page(page):
                if _is_terminal_widget(child):
                    visible = bool(child.get_visible())
                else:
                    from .split_view import SplitViewTab
                    if isinstance(child, SplitViewTab):
                        terminal = self._get_active_terminal_widget()
                        visible = bool(
                            terminal is not None and terminal.get_visible()
                        )
        except Exception:
            logger.debug(
                "Failed to determine terminal theme button visibility",
                exc_info=True,
            )

        button.set_visible(visible)

    def on_tab_detached(self, tab_view, page, position):
        """Handle tab detached"""
        if self._is_start_tab_page(page):
            # Removed because a user tab opened; nothing to tear down. When
            # on_tab_attached removes it, that handler reveals the tab bar
            # itself afterwards: revealing it here, mid-detach, let the bar
            # animate the Start tab out beside the new one.
            if not getattr(self, '_closing_start_tab', False):
                self._update_tab_button_visibility()
            return
        self._update_command_snippets_button_visibility()
        # Skip dict cleanup when a terminal is being moved into a split pane,
        # or a tab into a window of its own (it stays live; its tracking
        # entries remain valid).
        if getattr(self, '_moving_tab_to_pane', False) or getattr(
                self, '_transferring_tab_out', False):
            self._update_tab_button_visibility()
            if not self.has_user_tabs():
                self.show_start_tab()
            return

        # Tear down an embedded file manager synchronously (outside GC) so its
        # Python 'destroy' handlers never run during a garbage collection,
        # which segfaults. Covers ×, Close, Close Other Tabs, Close to Right.
        try:
            embeds = (
                self._file_manager_embeds_for_child(page.get_child())
                if page is not None and hasattr(page, 'get_child')
                else []
            )
            for embed in embeds:
                # A live terminal panel below the manager must be disconnected
                # too (its lifecycle bypasses the terminal-tab close paths).
                clear_panel = getattr(embed, 'clear_terminal_panel', None)
                if callable(clear_panel):
                    clear_panel()
                self._teardown_file_manager_embed(embed)
        except Exception:
            logger.debug('File manager tab teardown on detach failed', exc_info=True)

        # Stop host-info probes as soon as the tab leaves the view so a closed
        # tab cannot keep LIVE sampling the remote host.
        try:
            child = page.get_child() if page is not None and hasattr(page, 'get_child') else None
            from .host_info_tab import HostInfoTab
            if isinstance(child, HostInfoTab):
                child.cleanup()
            else:
                info = getattr(child, '_sshpilot_machine_info', None)
                if info is not None:
                    info.cleanup()
        except Exception:
            logger.debug('Host info tab teardown on detach failed', exc_info=True)

        # Cleanup terminal-to-connection maps when a page is detached
        detached_connection = None
        try:
            if hasattr(page, 'get_child'):
                child = page.get_child()
                if child in self.terminal_to_connection:
                    connection = self.terminal_to_connection.get(child)
                    detached_connection = connection
                    # Remove reverse map
                    del self.terminal_to_connection[child]
                    # Remove from per-connection list
                    if connection in self.connection_to_terminals and child in self.connection_to_terminals[connection]:
                        self.connection_to_terminals[connection].remove(child)
                        if not self.connection_to_terminals[connection]:
                            del self.connection_to_terminals[connection]
                    # Update most recent mapping if needed
                    if connection in self.active_terminals and self.active_terminals[connection] is child:
                        remaining = self.connection_to_terminals.get(connection)
                        if remaining:
                            self.active_terminals[connection] = remaining[-1]
                        else:
                            del self.active_terminals[connection]
        except Exception:
            pass

        # Update tab button visibility
        self._update_tab_button_visibility()
        self._update_layout_toggle_state()

        # Select Start when the last user tab closes
        if not self.has_user_tabs():
            self.show_start_tab()

        # Recompute the affected connection's state now that the terminal has
        # been removed from the maps. With no terminals left this resolves to
        # UNKNOWN, hiding the sidebar status icon instead of leaving a stale red
        # "Disconnected" indicator after an intentional close.
        if detached_connection is not None:
            try:
                self._recompute_connection_state(detached_connection)
            except Exception:
                pass

    def on_open_split_view_clicked(self, button):
        """Open a new empty split-view tab."""
        try:
            from .split_view import SplitViewTab
            svt = SplitViewTab(self)
            page = self.tab_view.append(svt)
            page.set_title(_("Split View"))
            page.set_icon(icon_utils.new_gicon_from_icon_name('view-dual-symbolic'))
            svt._tab_page = page
            self.show_tab_view()
            self.tab_view.set_selected_page(page)
        except Exception as exc:
            logger.error("Failed to open split view: %s", exc)

    def on_local_terminal_button_clicked(self, button):
        """Handle local terminal button click"""
        try:
            logger.info("Local terminal button clicked")
            self.terminal_manager.show_local_terminal()
        except Exception as e:
            logger.error(f"Failed to open local terminal: {e}")

    def on_tab_button_clicked(self, button):
        """Toggle the tab overview."""
        try:
            is_open = self.tab_overview.get_open()
            self.tab_overview.set_open(not is_open)
        except Exception as e:
            logger.error(f"Failed to toggle tab overview: {e}")

    def _page_for_child(self, child):
        """Return the Adw.TabPage for ``child`` in the main tab_view, or None.

        Unlike ``tab_view.get_page(child)``, this never emits the
        ``child_belongs_to_this_view`` CRITICAL assertion when ``child`` isn't in
        the main view — e.g. a terminal that has been embedded in a split-view
        pane (which lives in that pane's own inner tab view, not tab_view).
        """
        try:
            pages = self.tab_view.get_pages()
            for i in range(pages.get_n_items()):
                page = pages.get_item(i)
                if page is not None and page.get_child() is child:
                    return page
        except Exception:
            pass
        return None

    def _on_tab_nav_shortcut(self, step: int) -> bool:
        """Callback for the hardcoded Alt+Left/Right tab-navigation helper.

        Not part of the shortcut registry, so it must honor Terminal Shortcut
        Pass-through itself: return False (unconsumed) while accelerators are
        globally suspended so the key falls through to the focused terminal
        (Alt+Left/Right are common readline/vim word-navigation combos).
        """
        app = self.get_application()
        if app is not None and not getattr(app, 'accelerators_enabled', True):
            return False
        try:
            self._select_tab_relative(step)
        except Exception:
            pass
        return True

    def _select_tab_relative(self, delta: int):
        """Select tab relative to current index, wrapping around."""
        self._return_to_tab_view_if_welcome()
        try:
            n = self.tab_view.get_n_pages()
            if n <= 0:
                return
            current = self.tab_view.get_selected_page()
            # If no current selection, pick first
            if not current:
                page = self.tab_view.get_nth_page(0)
                if page:
                    self.tab_view.set_selected_page(page)
                return
            # Find current index
            idx = 0
            for i in range(n):
                if self.tab_view.get_nth_page(i) == current:
                    idx = i
                    break
            new_index = (idx + delta) % n
            page = self.tab_view.get_nth_page(new_index)
            if page:
                self.tab_view.set_selected_page(page)
        except Exception:
            pass

    def _move_tab_relative(self, delta: int):
        """Reorder the selected tab one position left (-1) or right (+1)."""
        try:
            page = self.tab_view.get_selected_page()
            if page is None:
                return
            if delta < 0:
                self.tab_view.reorder_backward(page)
            elif delta > 0:
                self.tab_view.reorder_forward(page)
        except Exception:
            pass

    def _close_active_tab_or_pane(self):
        """Close the current tab — but in a split-view tab, close the focused
        pane instead (Ctrl+Shift+W is context-dependent)."""
        try:
            page = self.tab_view.get_selected_page()
            if page is None or self._is_start_tab_page(page):
                return
            child = page.get_child()
            from .split_view import SplitViewTab
            if isinstance(child, SplitViewTab) and hasattr(child, 'close_focused_pane'):
                child.close_focused_pane()
                return
            self.tab_view.close_page(page)
        except Exception:
            pass

    def _focus_most_recent_tab(self, connection: Connection) -> None:
        """Focus the most recent tab for a connection if one exists.

        Does nothing if the connection has no open tabs.
        """
        try:
            terms_for_conn = []
            try:
                n = self.tab_view.get_n_pages()
            except Exception:
                n = 0
            for i in range(n):
                page = self.tab_view.get_nth_page(i)
                child = page.get_child() if hasattr(page, 'get_child') else None
                if child is not None and self.terminal_to_connection.get(child) == connection:
                    terms_for_conn.append(child)

            if not terms_for_conn:
                return

            target_term = self.active_terminals.get(connection)
            if target_term not in terms_for_conn:
                target_term = terms_for_conn[0]

            page = self._page_for_child(target_term)
            if page is None:
                return

            if self.tab_view.get_selected_page() != page:
                self.tab_view.set_selected_page(page)

            self.active_terminals[connection] = target_term
            self._focus_terminal_widget(target_term)
        except Exception as e:
            logger.error(f"Failed to focus most recent tab for {getattr(connection, 'nickname', '')}: {e}")


    def _focus_most_recent_tab_or_open_new(self, connection: Connection):
        """If there are open tabs for this server, focus the most recent one.
        Otherwise open a new tab for the server.
        """
        self._return_to_tab_view_if_welcome()
        # Executing a result dismisses search (and re-attaches a sidebar that
        # search had detached). No-op when not searching.
        self._close_search_if_open()
        self._select_opened_connection(connection)
        self._dismiss_sidebar_overlay()
        try:
            # Check if there are open tabs for this connection
            terms_for_conn = []
            try:
                n = self.tab_view.get_n_pages()
            except Exception:
                n = 0
            for i in range(n):
                page = self.tab_view.get_nth_page(i)
                child = page.get_child() if hasattr(page, 'get_child') else None
                if child is not None and self.terminal_to_connection.get(child) == connection:
                    terms_for_conn.append(child)

            if terms_for_conn:
                # Focus the most recent tab for this connection
                most_recent_term = self.active_terminals.get(connection)
                if most_recent_term and most_recent_term in terms_for_conn:
                    # Use the most recent terminal
                    target_term = most_recent_term
                else:
                    # Fallback to the first tab for this connection
                    target_term = terms_for_conn[0]
                
                page = self._page_for_child(target_term)
                if page is not None:
                    self.tab_view.set_selected_page(page)
                    # Update most-recent mapping
                    self.active_terminals[connection] = target_term
                    # Give focus to the VTE terminal so user can start typing immediately
                    self._focus_terminal_widget(target_term)
                    return

            # No existing tabs for this connection -> open a new one
            self.terminal_manager.connect_to_host(connection, force_new=False)
        except Exception as e:
            logger.error(f"Failed to focus most recent tab or open new for {getattr(connection, 'nickname', '')}: {e}")

    def _cycle_connection_tabs_or_open(self, connection: Connection):
        """If there are open tabs for this server, cycle to the next one (wrap).
        Otherwise open a new tab for the server.
        """
        self._return_to_tab_view_if_welcome()
        # Executing a result dismisses search (and re-attaches a sidebar that
        # search had detached). No-op when not searching.
        self._close_search_if_open()
        self._select_opened_connection(connection)
        self._dismiss_sidebar_overlay()
        try:
            # Collect current pages in visual/tab order
            terms_for_conn = []
            try:
                n = self.tab_view.get_n_pages()
            except Exception:
                n = 0
            for i in range(n):
                page = self.tab_view.get_nth_page(i)
                child = page.get_child() if hasattr(page, 'get_child') else None
                if child is not None and self.terminal_to_connection.get(child) == connection:
                    terms_for_conn.append(child)

            if terms_for_conn:
                # Determine current index among this connection's tabs
                selected = self.tab_view.get_selected_page()
                current_idx = -1
                if selected is not None:
                    current_child = selected.get_child()
                    for i, t in enumerate(terms_for_conn):
                        if t == current_child:
                            current_idx = i
                            break
                # Compute next index (wrap)
                next_idx = (current_idx + 1) % len(terms_for_conn) if current_idx >= 0 else 0
                next_term = terms_for_conn[next_idx]
                page = self._page_for_child(next_term)
                if page is not None:
                    self.tab_view.set_selected_page(page)
                    # Update most-recent mapping
                    self.active_terminals[connection] = next_term
                    self._focus_terminal_widget(next_term)
                    return

            # No existing tabs for this connection -> open a new one
            self.terminal_manager.connect_to_host(connection, force_new=False)
            try:
                self._focus_most_recent_tab(connection)
            except Exception:
                pass
        except Exception as e:
            logger.error(f"Failed to cycle or open for {getattr(connection, 'nickname', '')}: {e}")

    def _cycle_local_terminal_tabs_or_open(self):
        """Cycle main-tab local shells (wrap), or open one when none exist.

        Local shells each get a fresh ``LocalConnection`` object, so identity
        cannot use ``terminal_to_connection`` equality the way SSH rows do —
        collect by ``TerminalWidget._is_local_terminal()`` instead.
        """
        self._return_to_tab_view_if_welcome()
        self._close_search_if_open()
        self._dismiss_sidebar_overlay()
        try:
            terms = []
            try:
                n = self.tab_view.get_n_pages()
            except Exception:
                n = 0
            for i in range(n):
                page = self.tab_view.get_nth_page(i)
                child = page.get_child() if hasattr(page, "get_child") else None
                if child is None:
                    continue
                try:
                    if child._is_local_terminal():
                        terms.append(child)
                except Exception:
                    continue

            if terms:
                selected = self.tab_view.get_selected_page()
                current_idx = -1
                if selected is not None:
                    current_child = selected.get_child()
                    for i, term in enumerate(terms):
                        if term == current_child:
                            current_idx = i
                            break
                next_idx = (current_idx + 1) % len(terms) if current_idx >= 0 else 0
                next_term = terms[next_idx]
                page = self._page_for_child(next_term)
                if page is not None:
                    self.tab_view.set_selected_page(page)
                    self._focus_terminal_widget(next_term)
                    return

            self.terminal_manager.show_local_terminal()
        except Exception as exc:
            logger.error("Failed to cycle or open local terminal: %s", exc)

    def _focus_terminal_widget(self, terminal: TerminalWidget) -> None:
        """Request focus for a terminal widget, retrying on idle if needed."""

        if terminal is None:
            return

        def _omni_is_visible() -> bool:
            omni = getattr(self, '_omni_search', None)
            return bool(omni is not None and omni.popup.visible)

        def _focus_attempt(_source=None) -> bool:
            if _omni_is_visible():
                return GLib.SOURCE_REMOVE
            try:
                terminal.grab_terminal_focus()
            except Exception as focus_error:
                logger.debug(f"Deferred terminal focus failed: {focus_error}")
            return GLib.SOURCE_REMOVE

        # Try immediate focus
        try:
            if _omni_is_visible():
                return
            terminal.grab_terminal_focus()
        except Exception:
            pass

        # Schedule retries for delayed focus (useful when widget is still being created)
        GLib.idle_add(_focus_attempt, priority=GLib.PRIORITY_DEFAULT_IDLE)
        GLib.timeout_add(150, _focus_attempt)
        GLib.timeout_add(350, _focus_attempt)

    def _get_active_terminal_widget(self) -> Optional[TerminalWidget]:
        """Return the TerminalWidget for the currently selected tab, if any."""
        terminal_manager = getattr(self, 'terminal_manager', None)
        if terminal_manager is not None:
            return terminal_manager.get_focused_terminal()
        return None

    def on_tab_selected(self, tab_view: Adw.TabView, _pspec=None) -> None:
        """Update active terminal mapping when the user switches tabs."""
        # A tab selected or opened is what the user is after: the Config
        # Sections view, shown in the tabs' place, gives way.
        try:
            from .sidebar_views import leave_sections
            leave_sections(self)
        except Exception:
            logger.debug("Could not leave the Configuration view", exc_info=True)
        self._update_content_theme_for_selected_tab()
        self._update_layout_toggle_state()
        self._update_command_snippets_button_visibility()
        status_bar = getattr(self, 'host_status_bar', None)
        if status_bar is not None:
            status_bar.sync()
        try:
            page = tab_view.get_selected_page()
            if page is None:
                return
            if hasattr(page, 'set_needs_attention'):
                page.set_needs_attention(False)  # libadwaita leaves it set
            child = page.get_child() if hasattr(page, 'get_child') else None
            if child is None:
                return

            if self._is_start_tab_page(page):
                self._schedule_start_tab_focus()
                omni = getattr(self, '_omni_search', None)
                if omni is not None and hasattr(omni, 'request_attention'):
                    omni.request_attention()
                try:
                    if not self.has_user_tabs():
                        if self.config.get_setting('ui.sidebar_show_when_no_tabs', False):
                            self._apply_sidebar_visible(True)
                except Exception:
                    pass
                return
            
            # Focus the terminal when tab is selected
            if _is_terminal_widget(child):
                # Use a small delay to ensure the widget is fully visible
                def _focus_on_tab_switch():
                    try:
                        selected = tab_view.get_selected_page()
                        if selected is None or selected.get_child() is not child:
                            return  # another tab came to the front meanwhile
                        self._focus_terminal_widget(child)
                    except Exception as e:
                        logger.debug(f"Failed to focus terminal on tab switch: {e}")
                GLib.timeout_add(50, _focus_on_tab_switch)

            from .rdp_tab import RdpTab
            from .split_view import SplitViewTab

            connection = self.terminal_to_connection.get(child)
            if isinstance(child, SplitViewTab):
                connection = None
            elif isinstance(child, RdpTab):
                connection = child.connection
            elif connection is not None and not getattr(connection, "is_local_shell", False):
                self.active_terminals[connection] = child

            # Tabs can outlive the sidebar snapshot that supplied their connection.
            connection_id = getattr(connection, "id", None)
            saved = self.connection_manager.get_connection_by_id(connection_id) if connection_id else None
            if saved is None or not self._select_opened_connection(saved):
                self.connection_list.unselect_all()
        except Exception as e:
            logger.error(f"Failed to sync tab selection: {e}")

    def _update_tab_titles(self):
        """Update tab titles"""
        from .forwarding_only_ui import forwarding_only_tab_title

        for page in self.tab_view.get_pages():
            if self._is_start_tab_page(page):
                continue
            if getattr(page, "custom_tab_title", None):
                continue
            child = page.get_child()
            if hasattr(child, 'connection'):
                name = (
                    getattr(child.connection, "display_name", None)
                    or child.connection.nickname
                )
                if getattr(child, "is_forwarding_only_session", None) and (
                    child.is_forwarding_only_session()
                ):
                    page.set_title(forwarding_only_tab_title(str(name)))
                else:
                    page.set_title(name)


def _is_terminal_widget(widget) -> bool:
    from .terminal import TerminalWidget
    return isinstance(widget, TerminalWidget)
