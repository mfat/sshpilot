"""Preferences UI (the Settings window) and font selection utilities."""

import io
import os
import functools
import logging
import shutil
import json
import hashlib
import zipfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional
from gettext import gettext as _, ngettext

from .platform_utils import is_macos, is_windows
from .core.settings.defaults import (
    DEFAULT_WHEEL_SCROLL_LINES,
    GROUP_COLOR_DISPLAY_MODES,
    TERMINAL_PANE_CHOICES,
)
from .i18n import N_, available_languages
from .gtk.secret_status_messages import format_secret_error, format_secret_message
from .shortcut_editor import ShortcutsPreferencesPage
from .shortcut_utils import install_esc_to_close
from .monospace_font_dialog import MonospaceFontDialog
from .core.settings import INTEGER_RANGES as _SSH_OVERRIDE_RANGES
from .terminal_theme_selector import TERMINAL_SCHEME_KEYS, TerminalThemeChooser
from .terminal_encodings import LEGACY_ENCODINGS
from .terminal_osc52 import (
    OSC52_MAX_MAX_KIB,
    OSC52_MIN_MAX_KIB,
    OSC52_POLICIES,
    normalize_osc52_max_kib,
    normalize_osc52_policy,
)
from .terminal_scrollback import (
    DEFAULT_SCROLLBACK_LINES,
    MAX_SCROLLBACK_LINES,
    clamp_scrollback_lines,
)
from .terminal_cursor import (
    CURSOR_BLINK_MODES,
    CURSOR_SHAPES,
    normalize_cursor_blink,
    normalize_cursor_shape,
)
from .terminal_highlight import PROFILES, normalize_profile


import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Gdk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gtk, Gdk, Adw, Pango, GLib, GObject, Gio

logger = logging.getLogger(__name__)

# A plugin is code and a few assets; bounds checked before anything unpacks.
_PLUGIN_ZIP_MAX_BYTES = 50 * 1024 * 1024
_PLUGIN_UNPACKED_MAX_BYTES = 200 * 1024 * 1024
_PLUGIN_ZIP_MAX_MEMBERS = 10_000


class _PluginArchiveTooLarge(Exception):
    """A plugin archive larger than any plugin needs."""


# StrictHostKeyChecking choices after the leading "Not set" dropdown entry.
# Unset (empty string in storage) sends no option; OpenSSH then resolves it
# from the SSH config.
_STRICT_HOST_KEY_CHOICES = ("accept-new", "yes", "no", "ask")

# Presentation-only values used while daemon-owned SSH overrides are
# unavailable. They must never be written back to Config.
_UNAVAILABLE_SSH_OVERRIDE_VALUES = {
    "connect_timeout": 0,
    "strict_host_key_checking": "",
    "compression": "",
    "verbosity": 0,
    "debug_enabled": False,
    "extra_options": (),
    "address_family": "",
    "legacy_algorithms": False,
}


# These capability helpers moved to file_manager_integration so callers that
# only need a boolean don't pull this heavy Preferences module onto the startup
# path. Re-exported here for backward compatibility and this module's own uses.
from .file_manager_integration import (  # noqa: E402,F401
    macos_third_party_terminal_available,
    should_hide_external_terminal_options,
)


# Terminal color schemes offered in Preferences, in display order.
# Display names AND colors both come from Config.terminal_themes (the single
# source of truth). This tuple only fixes the picker order and which built-in
# themes are user-selectable — Config also defines 'dark'/'light', which are
# deliberately omitted from the picker. Keep this in sync with the keys in
# Config.load_builtin_themes(); tests/test_preferences_scheme_keys.py enforces it.
SCHEME_KEYS = TERMINAL_SCHEME_KEYS


@functools.lru_cache(maxsize=1)
def _detect_pyxterm_backend():
    """Detect the embedded PyXterm.js backend. Result is stable for the process,
    so memoize it — importing WebKit 6 loads the WebKitGTK shared library on the
    main thread, which we never want to pay more than once.

    It runs xterm.js in-process (no Flask/pyxtermjs server), so it needs only
    WebKit 6 (GTK4) plus the xterm.js assets (system libjs-xterm or bundled).
    Returns ``(available: bool, error: Optional[str])``.
    """
    try:
        import gi
        gi.require_version('WebKit', '6.0')
        from gi.repository import WebKit  # noqa: F401
    except Exception as exc:
        return False, f'WebKit 6.0 not available: {exc}'
    try:
        from .xterm_shell import assets_available
        if not assets_available():
            return False, 'xterm.js assets not found'
    except Exception as exc:
        return False, f'xterm.js assets error: {exc}'
    return True, None


class _PreviewGroupManager:
    """Just enough of GroupManager for real sidebar rows to draw sample data."""

    def __init__(self, config, groups):
        self.config = config
        self.groups = groups

    def resolve_display_group_id(self, connection_reference, context_group_id=None):
        if context_group_id is not None:
            return context_group_id
        return next(
            (gid for gid, info in self.groups.items()
             if connection_reference in info.get('connections', [])),
            None,
        )

    def set_group_expanded(self, group_id, expanded):
        pass


@Gtk.Template(resource_path="/io/github/mfat/sshpilot/ui/preferences_window.ui")
class PreferencesWindow(Adw.Window):
    """The Settings window: non-modal, transient for its main window.

    An ``Adw.NavigationSplitView`` hosts the category list and preference pages
    (collapses to list↔detail on narrow widths). Closing it only hides it, so
    the built pages are reused on the next open.

    ``self.parent_window`` is the main window whose terminals, sidebar and
    daemon services the settings act on. Present dialogs on
    :meth:`_dialog_parent`, never on ``get_root()`` directly: once Settings is
    closed its own window is hidden and a dialog shown there would be invisible.
    """

    __gtype_name__ = "SshPilotPreferencesWindow"

    toast_overlay = Gtk.Template.Child()
    split_view = Gtk.Template.Child()
    sidebar_page = Gtk.Template.Child()
    content_page = Gtk.Template.Child()
    sidebar_header_bar = Gtk.Template.Child()
    sidebar = Gtk.Template.Child()
    search_button = Gtk.Template.Child()
    search_bar = Gtk.Template.Child()
    search_entry = Gtk.Template.Child()
    sidebar_stack = Gtk.Template.Child()
    search_results = Gtk.Template.Child()
    header_bar = Gtk.Template.Child()
    content_stack = Gtk.Template.Child()

    def __init__(self, parent_window, config, ssh_overrides_controller=None):
        super().__init__()
        self.parent_window = parent_window
        self.config = config
        self.ssh_overrides_controller = ssh_overrides_controller
        self._ssh_overrides_unavailable = False
        self._suppress_advanced_ssh_autosave = False
        self._advanced_ssh_last_good_snapshot = None
        self._shortcuts_row = None
        self._shortcuts_button = None
        self._group_display_sync = False
        self._tab_color_sync = False
        self._terminal_color_sync = False
        self._encoding_selection_sync = False
        self._encoding_options = []
        self._encoding_codes = []
        self._suppress_encoding_config_handler = False
        self._user_initiated_encoding_change = False
        self.open_file_manager_externally_row = None
        self.max_concurrent_transfers_row = None

        self._config_signal_id = None
        self._bw_ui_refresh_id = None
        self._bw_probe_in_flight = False
        self._rbw_probe_in_flight = False
        self._secret_backend_selection_sync = False
        self._secrets_page_probes_done = False
        self._secrets_page_id = self._page_id("Security & Credentials")
        self._confirmed_operation_mode = None
        self._operation_mode_request_in_flight = False
        self._suppress_operation_mode_toggle = False

        self.pages = {}
        self._page_icons = {}
        self._page_builders = {}
        self._page_placeholders = {}
        self._idle_building_scheduled = False

        if hasattr(self.config, 'connect'):
            try:
                self._config_signal_id = self.config.connect(
                    'setting-changed', self._on_config_setting_changed
                )
            except Exception:
                self._config_signal_id = None

        self.connect('destroy', self._on_destroy)

        self._base_header_title = _("Settings")
        self.set_title(self._base_header_title)
        self.set_hide_on_close(True)
        install_esc_to_close(self)

        self.setup_navigation_layout()
        self.setup_settings_search()
        self.setup_preferences()
        self.apply_color_overrides()

        self.connect('map', self._on_preferences_map)

    def setup_navigation_layout(self):
        """Configure the split-view layout (skeleton lives in the template)."""
        try:
            if hasattr(Adw, 'LengthUnit'):
                self.split_view.set_sidebar_width_unit(Adw.LengthUnit.SP)
        except Exception as e:
            logger.debug(f"Failed to set NavigationSplitView sidebar width unit: {e}")

        try:
            self.split_view.connect('notify::collapsed', self._sync_split_show_content)
        except Exception as e:
            logger.debug(f"Failed to connect NavigationSplitView collapsed notify: {e}")
        self._sync_split_show_content()

        self.sidebar.connect('row-selected', self.on_sidebar_row_selected)

        self.pages = {}
        self._update_header_title()

    def _dialog_parent(self):
        """Where a dialog from Settings belongs: here while shown, else the main window.

        Async work (a plugin download, a daemon call) can finish after the user
        closed Settings. Presenting on the hidden Settings window would leave
        the dialog invisible, so it goes to the main window instead.
        """
        try:
            visible = self.get_visible()
        except Exception:
            visible = True
        if visible or self.parent_window is None:
            return self
        return self.parent_window

    def _sync_split_show_content(self, *_args):
        """Show the category list side by side, and the picked page when collapsed."""
        try:
            collapsed = self.split_view.get_collapsed()
            if not collapsed:
                self.split_view.set_show_content(False)
            elif getattr(self, '_selected_page_name', None):
                self.split_view.set_show_content(True)
        except Exception as e:
            logger.debug(f"Failed to sync NavigationSplitView show_content: {e}")

    def _ensure_page_built(self, page_id: Optional[str]):
        """Build the page for `page_id` if it was registered with a builder function."""
        if not page_id:
            return None
        builder = getattr(self, '_page_builders', {}).pop(page_id, None)
        if callable(builder):
            try:
                page = builder()
            except Exception as e:
                logger.error(f"Failed to build preference page '{page_id}': {e}")
                page = Adw.PreferencesPage()

            placeholder = getattr(self, '_page_placeholders', {}).pop(page_id, None)
            if placeholder is not None:
                try:
                    self.content_stack.remove(placeholder)
                except Exception:
                    pass

            self.content_stack.add_named(page, page_id)
            self.pages[page_id] = page
            return page

        return self.pages.get(page_id)

    # Pages with expensive setup (e.g. CLI subprocess probes, plugin indexing)
    # that should remain strictly on-demand and not pre-built during idle.
    _EXPENSIVE_PAGE_IDS = {"security-&-credentials", "plugins"}

    def _schedule_idle_page_building(self):
        """Schedule deferred main-thread building of remaining lightweight preference pages."""
        if not getattr(self, '_idle_building_scheduled', False):
            self._idle_building_scheduled = True
            GLib.idle_add(self._build_next_idle_page, priority=GLib.PRIORITY_LOW)

    def _build_next_idle_page(self):
        builders = getattr(self, '_page_builders', {})
        next_id = next(
            (pid for pid in builders.keys() if pid not in self._EXPENSIVE_PAGE_IDS),
            None,
        )
        if next_id is None:
            self._idle_building_scheduled = False
            return GLib.SOURCE_REMOVE

        self._ensure_page_built(next_id)

        remaining_lightweight = any(
            pid for pid in getattr(self, '_page_builders', {}).keys()
            if pid not in self._EXPENSIVE_PAGE_IDS
        )
        if not remaining_lightweight:
            self._idle_building_scheduled = False
            return GLib.SOURCE_REMOVE

        return GLib.SOURCE_CONTINUE

    def on_sidebar_row_selected(self, listbox, row):
        """Handle sidebar row selection"""
        if row is not None:
            page_name = row.get_name()
            changed = page_name != getattr(self, '_selected_page_name', None)
            self._selected_page_name = page_name
            self._ensure_page_built(page_name)
            self.content_stack.set_visible_child_name(page_name)
            # Collapsed: show the detail page. Only on a real change — selecting
            # the already-selected row (e.g. when returning to the list) must not
            # immediately bounce back to content.
            if changed and self.split_view.get_collapsed():
                self.split_view.set_show_content(True)
            if page_name == getattr(self, '_secrets_page_id', None):
                self._ensure_secrets_page_probes()
            if isinstance(row, Adw.ActionRow):
                title = row.get_title() or ""
                self._update_header_title(title)

    def _update_header_title(self, page_title: Optional[str] = None):
        """Set the content NavigationPage title (HeaderBar picks it up)."""
        title = page_title or self._base_header_title
        try:
            self.content_page.set_title(title)
        except Exception:
            pass

    def select_page(self, page_id: Optional[str]) -> bool:
        """Select a preferences page by stack id (e.g. ``plugins``).

        Returns True if a matching sidebar row was found and selected.
        """
        if not page_id:
            return False
        self._ensure_page_built(page_id)
        row = self.sidebar.get_first_child()
        while row is not None:
            if row.get_name() == page_id:
                self.sidebar.select_row(row)
                if self.split_view.get_collapsed():
                    self.split_view.set_show_content(True)
                return True
            row = row.get_next_sibling()
        return False

    # --- search -------------------------------------------------------------

    def setup_settings_search(self):
        """Search individual settings from the sidebar (Ctrl+F, or just type)."""
        self.search_bar.connect_entry(self.search_entry)
        self.search_bar.set_key_capture_widget(self)
        self.search_bar.connect('notify::search-mode-enabled', self._on_search_mode_changed)
        self.search_entry.connect('search-changed', self._on_settings_search_changed)
        self.search_entry.connect('activate', self._on_settings_search_activate)
        self.search_entry.connect('stop-search', self._on_settings_search_stop)
        self.search_results.connect('row-activated', self._on_search_result_activated)
        # Down from the entry moves into the results, as in a list search.
        keys = Gtk.EventControllerKey()
        keys.connect('key-pressed', self._on_search_entry_key)
        self.search_entry.add_controller(keys)
        self._search_highlight_id = None

    def start_search(self):
        """Open the search bar and focus it (Ctrl+F while Settings is active)."""
        self.search_bar.set_search_mode(True)
        self.search_entry.grab_focus()

    def _on_search_mode_changed(self, *_args):
        if not self.search_bar.get_search_mode():
            if self.search_entry.get_text():
                self.search_entry.set_text('')
            self.sidebar_stack.set_visible_child_name('pages')

    def _on_settings_search_stop(self, entry):
        # Esc: leave search first; a second Esc (bubbling to the window) closes.
        self.search_bar.set_search_mode(False)
        selected = self.sidebar.get_selected_row()
        if selected is not None:
            selected.grab_focus()

    def _on_search_entry_key(self, _controller, keyval, _keycode, _state):
        if keyval in (Gdk.KEY_Down, Gdk.KEY_KP_Down):
            first = self.search_results.get_row_at_index(0)
            if first is not None and self.sidebar_stack.get_visible_child_name() == 'results':
                first.grab_focus()
                return True
        return False

    def _on_settings_search_activate(self, _entry):
        # Enter opens the best match and ends the search (as GNOME Settings
        # does); clicking a result keeps the results up for the next one.
        first = self.search_results.get_row_at_index(0)
        if first is not None and self.sidebar_stack.get_visible_child_name() == 'results':
            self._on_search_result_activated(self.search_results, first)
            self.search_bar.set_search_mode(False)

    # Building Plugins starts a plugin registry download; search must not.
    # Until it is opened, search finds that page by name only.
    _SEARCH_SKIPS_UNBUILT = {"plugins"}

    def _build_all_pages(self):
        for page_id in list(getattr(self, '_page_builders', {})):
            if page_id not in self._SEARCH_SKIPS_UNBUILT:
                self._ensure_page_built(page_id)

    @staticmethod
    def _has_preference_rows(widget):
        stack = [widget.get_first_child()]
        while stack:
            child = stack.pop()
            while child is not None:
                if isinstance(child, Adw.PreferencesRow):
                    return True
                stack.append(child.get_first_child())
                child = child.get_next_sibling()
        return False

    def _iter_setting_rows(self):
        """Yield (page_id, group title, row) for every shown row on every page.

        A titled group without rows (radio buttons, the palette) is yielded
        itself, with an empty group title.
        """
        from .settings_index import NOT_INDEXED

        not_indexed = {(page, _(title)) for page, title in NOT_INDEXED}
        for page_id, page in self.pages.items():
            stack = [(page, '', None)]
            while stack:
                widget, group, expander = stack.pop()
                if not widget.get_visible():
                    continue
                if isinstance(widget, Adw.PreferencesGroup):
                    group = widget.get_title() or ''
                    if (group and (page_id, group) not in not_indexed
                            and not self._has_preference_rows(widget)):
                        yield page_id, '', widget
                        continue
                if isinstance(widget, Adw.PreferencesRow):
                    title = widget.get_title() or ''
                    # An ExpanderRow draws its header with an inner ActionRow.
                    header = expander is not None and title == expander.get_title()
                    if title and not header and (page_id, title) not in not_indexed:
                        yield page_id, group, widget
                    if isinstance(widget, Adw.ExpanderRow):
                        expander = widget
                children = []
                child = widget.get_first_child()
                while child is not None:
                    children.append((child, group, expander))
                    child = child.get_next_sibling()
                stack.extend(reversed(children))

    @staticmethod
    def _fold(text):
        import unicodedata

        decomposed = unicodedata.normalize('NFKD', text or '')
        return ''.join(c for c in decomposed if not unicodedata.combining(c)).casefold()

    def search_settings(self, query):
        """Rows matching *query*, best first: [(page_id, group, row)]."""
        from .settings_index import entry_for

        tokens = self._fold(query).split()
        if not tokens:
            return []
        self._build_all_pages()
        page_order = list(self.pages)
        matches = []
        for index, page_id in enumerate(page_order):
            # Whole pages first when their name matches ("terminal", "plugins").
            folded_page = self._fold(self._page_title(page_id))
            if folded_page and all(t in folded_page for t in tokens):
                matches.append((-1, index, 0, page_id, '', None))
        for index, (page_id, group, row) in enumerate(self._iter_setting_rows()):
            title = row.get_title() or ''
            if isinstance(row, Adw.PreferencesGroup):
                subtitle = row.get_description()
            else:
                subtitle = row.get_subtitle() if hasattr(row, 'get_subtitle') else ''
            entry = entry_for(page_id, title)
            keywords = ' '.join(entry.keyword_list()) if entry else ''
            page_title = self._page_title(page_id)
            fields = [self._fold(f) for f in (title, keywords, subtitle or '', f'{group} {page_title}')]
            if not all(any(t in f for f in fields) for t in tokens):
                continue
            folded_title = fields[0]
            if folded_title.startswith(' '.join(tokens)):
                rank = 0
            elif all(t in folded_title for t in tokens):
                rank = 1
            elif all(t in fields[0] or t in fields[1] for t in tokens):
                rank = 2
            else:
                rank = 3
            matches.append((rank, page_order.index(page_id), index, page_id, group, row))
        matches.sort(key=lambda m: m[:3])
        return [(page_id, group, row) for *_rest, page_id, group, row in matches]

    def _page_title(self, page_id):
        row = self._sidebar_row(page_id)
        return (row.get_title() if row is not None else '') or ''

    def _sidebar_row(self, page_id):
        row = self.sidebar.get_first_child()
        while row is not None:
            if row.get_name() == page_id:
                return row
            row = row.get_next_sibling()
        return None

    def _on_settings_search_changed(self, entry):
        query = entry.get_text()
        while (child := self.search_results.get_first_child()) is not None:
            self.search_results.remove(child)
        if not query.strip():
            self.sidebar_stack.set_visible_child_name('pages')
            return
        from sshpilot import icon_utils

        results = self.search_settings(query)
        for page_id, group, target in results:
            row = Adw.ActionRow()
            row.set_use_markup(False)
            row.set_activatable(True)
            page_title = self._page_title(page_id)
            row.set_title(target.get_title() if target is not None else page_title)
            if target is None:
                row.set_subtitle(_("Page"))
            elif group and group != page_title:
                # Translators: where a search result lives, e.g. "Terminal › Mouse".
                row.set_subtitle(_("{page} › {group}").format(page=page_title, group=group))
            else:
                row.set_subtitle(page_title)
            icon_name = self._page_icons.get(page_id)
            if icon_name:
                row.add_prefix(icon_utils.new_image_from_icon_name(icon_name))
            row._search_target = (page_id, target)
            self.search_results.append(row)
        self.sidebar_stack.set_visible_child_name('results' if results else 'empty')

    def _on_search_result_activated(self, _listbox, row):
        target = getattr(row, '_search_target', None)
        if target is not None:
            self.reveal_setting_row(*target)

    def reveal_extra_ssh_option(self, keyword):
        """Show the SSH Options page's Additional Options row that sets
        *keyword* (the group, when none does)."""
        page_id = self._page_id("SSH Options")
        self._ensure_page_built(page_id)
        option_list = getattr(self, 'extra_options_list', None)
        target = None
        if option_list is not None:
            wanted = (keyword or '').strip().lower()
            target = next(
                (row for row in option_list.rows()
                 if row.keyword_entry.get_text().strip().lower() == wanted),
                None,
            )
            if target is None:
                target = option_list.get_ancestor(Adw.PreferencesGroup)
        self.reveal_setting_row(page_id, target)

    def reveal_setting_row(self, page_id, target):
        """Show *target* on its page: select the page, scroll to it, flash it."""
        self.select_page(page_id)
        if target is None or page_id != getattr(self, '_selected_page_name', None):
            return
        parent = target.get_parent()
        while parent is not None:
            if isinstance(parent, Adw.ExpanderRow) and not parent.get_expanded():
                parent.set_expanded(True)
            parent = parent.get_parent()

        def _focus():
            # Focusing scrolls the page's viewport to the row (or to a group's
            # first control).
            if isinstance(target, Adw.PreferencesGroup):
                target.child_focus(Gtk.DirectionType.TAB_FORWARD)
            else:
                target.grab_focus()
            self._flash_setting_row(target)
            return GLib.SOURCE_REMOVE

        # After the stack switch, so the page is mapped and allocated.
        GLib.timeout_add(150, _focus)

    def reveal_setting(self, page_id, title):
        """Select *page_id* and reveal the shown row titled *title* (translated)."""
        self._ensure_page_built(page_id)
        for row_page, _group, row in self._iter_setting_rows():
            if row_page == page_id and row.get_title() == title:
                self.reveal_setting_row(page_id, row)
                return True
        self.select_page(page_id)
        return False

    def _flash_setting_row(self, row):
        row.add_css_class('settings-search-highlight')
        if self._search_highlight_id:
            GLib.source_remove(self._search_highlight_id)
            previous = getattr(self, '_search_highlight_row', None)
            if previous is not None and previous is not row:
                previous.remove_css_class('settings-search-highlight')

        def _clear():
            self._search_highlight_id = None
            row.remove_css_class('settings-search-highlight')
            return GLib.SOURCE_REMOVE

        self._search_highlight_row = row
        self._search_highlight_id = GLib.timeout_add(1500, _clear)

    @staticmethod
    def _page_id(title):
        """Sidebar/stack id derived from a page title. Single source of truth so callers
        that need to reference a page by id (e.g. the deferred secrets-page probes) can't
        drift from what ``add_page_to_layout`` registers."""
        return title.lower().replace(' ', '-')

    def add_page_to_layout(self, title, icon_name, page):
        """Add a page to the custom layout. `page` can be an already-constructed
        widget or a callable builder function that returns the page widget lazily.
        """
        # Create sidebar row
        row = Adw.ActionRow()
        # Sidebar titles are plain text; disable Pango markup before setting the title
        # so characters like '&' (e.g. "Security & Credentials") render literally
        # instead of failing markup parsing and showing an empty label.
        try:
            row.set_use_markup(False)
        except Exception:
            pass
        row.set_title(_(title))
        page_id = self._page_id(title)
        row.set_name(page_id)
        self._page_icons[page_id] = icon_name

        # Add icon using bundled icon helper
        from sshpilot import icon_utils
        icon = icon_utils.new_image_from_icon_name(icon_name)
        row.add_prefix(icon)

        # Add to sidebar
        self.sidebar.append(row)

        if callable(page):
            self._page_builders[page_id] = page
            placeholder = Adw.PreferencesPage()
            self._page_placeholders[page_id] = placeholder
            self.content_stack.add_named(placeholder, page_id)
            self.pages[page_id] = placeholder
        else:
            # Add page to stack
            self.content_stack.add_named(page, page_id)

            # Store reference
            self.pages[page_id] = page

        # Select first page
        if len(self.pages) == 1:
            self.sidebar.select_row(row)
            if isinstance(row, Adw.ActionRow):
                title = row.get_title() or ""
                self._update_header_title(title)

    def _add_terminal_appearance_groups(self, terminal_page):
        """Add Terminal appearance and color-scheme palette groups."""
        # Terminal appearance group
        appearance_group = Adw.PreferencesGroup(title=_("Appearance"))

        # Font selection row
        self.font_row = Adw.ActionRow()
        self.font_row.set_title(_("Font"))
        current_font = self.config.get_setting('terminal.font', 'Monospace 12')
        self.font_row.set_subtitle(current_font)

        font_button = Gtk.Button()
        font_button.set_label(_("Choose"))
        font_button.set_valign(Gtk.Align.CENTER)
        font_button.connect('clicked', self.on_font_button_clicked)
        self.font_row.add_suffix(font_button)

        appearance_group.add(self.font_row)

        # History length. It was only in config.json, and terminals ignored it.
        self.scrollback_lines_row = Adw.SpinRow(
            adjustment=Gtk.Adjustment(
                value=float(clamp_scrollback_lines(self.config.get_setting(
                    'terminal.scrollback_lines', DEFAULT_SCROLLBACK_LINES))),
                lower=0,
                upper=MAX_SCROLLBACK_LINES,
                step_increment=1000,
                page_increment=10000,
            ),
            digits=0,
        )
        self.scrollback_lines_row.set_title(_("Scrollback Lines"))
        self.scrollback_lines_row.set_subtitle(
            _("Lines of output each terminal keeps to scroll back through"))
        self.scrollback_lines_row.connect(
            'notify::value', self.on_scrollback_lines_changed)
        appearance_group.add(self.scrollback_lines_row)

        # Terminal color scheme palette. Names and colors come straight from
        # Config.terminal_themes, while TerminalThemeChooser owns the visual
        # palette card layout shared with the terminal headerbar.
        themes = getattr(self.config, 'terminal_themes', {}) or {}
        current_scheme_key = self.config.get_setting('terminal.theme', 'default')
        if not self._is_selectable_scheme(current_scheme_key):
            current_scheme_key = SCHEME_KEYS[0]
            self.config.set_setting('terminal.theme', current_scheme_key)

        self.terminal_theme_chooser = TerminalThemeChooser(
            themes,
            current_scheme_key,
            self._on_terminal_theme_selected,
            custom_keys=self.config.custom_theme_keys(),
            on_new=self._on_new_terminal_theme,
            on_edit=self._on_edit_terminal_theme,
            on_delete=self._on_delete_terminal_theme,
            collapsed_count=3,
        )
        palette_group = Adw.PreferencesGroup(title=_("Color Scheme"))
        palette_container = Adw.Bin()
        palette_container.set_child(self.terminal_theme_chooser.widget)
        palette_group.add(palette_container)

        self._initialize_encoding_selector(appearance_group)
        terminal_page.add(appearance_group)
        terminal_page.add(palette_group)

    def _add_terminal_cursor_group(self, terminal_page):
        """Add the Terminal cursor shape/blink group."""
        cursor_group = Adw.PreferencesGroup(title=_("Cursor"))

        self.cursor_shape_row = Adw.ComboRow()
        self.cursor_shape_row.set_title(_("Cursor Shape"))
        self.cursor_shape_row.set_subtitle(
            _("Programs that set their own cursor still override this")
        )
        shape_model = Gtk.StringList()
        for label in (_("Block"), _("I-Beam"), _("Underline")):
            shape_model.append(label)
        self.cursor_shape_row.set_model(shape_model)
        current_shape = normalize_cursor_shape(
            self.config.get_setting('terminal.cursor_shape', None)
        )
        self.cursor_shape_row.set_selected(CURSOR_SHAPES.index(current_shape))
        self.cursor_shape_row.connect('notify::selected', self.on_cursor_shape_changed)
        cursor_group.add(self.cursor_shape_row)

        self.cursor_blink_row = Adw.ComboRow()
        self.cursor_blink_row.set_title(_("Cursor Blinking"))
        blink_model = Gtk.StringList()
        for label in (_("Follow System"), _("Enabled"), _("Disabled")):
            blink_model.append(label)
        self.cursor_blink_row.set_model(blink_model)
        current_blink = normalize_cursor_blink(
            self.config.get_setting('terminal.cursor_blink', None)
        )
        self.cursor_blink_row.set_selected(CURSOR_BLINK_MODES.index(current_blink))
        self.cursor_blink_row.connect('notify::selected', self.on_cursor_blink_changed)
        cursor_group.add(self.cursor_blink_row)

        terminal_page.add(cursor_group)

    def _add_terminal_highlight_group(self, terminal_page):
        """Add the network-output highlighting group."""
        group = Adw.PreferencesGroup(title=_("Highlighting"))

        self.highlight_switch = Adw.SwitchRow()
        self.highlight_switch.set_title(_("Highlight Network Output"))
        self.highlight_switch.set_subtitle(
            _("Colour IP and MAC addresses, VLANs, interfaces and link status")
        )
        self.highlight_switch.set_active(
            bool(self.config.get_setting('terminal.highlight_enabled', False))
        )
        self.highlight_switch.connect('notify::active', self.on_highlight_enabled_changed)
        group.add(self.highlight_switch)

        self.highlight_profile_row = Adw.ComboRow()
        self.highlight_profile_row.set_title(_("Highlight Profile"))
        profile_model = Gtk.StringList()
        for label in (_("Generic"), _("Cisco IOS"), _("Junos"), _("Huawei VRP")):
            profile_model.append(label)
        self.highlight_profile_row.set_model(profile_model)
        current = normalize_profile(self.config.get_setting('terminal.highlight_profile', None))
        self.highlight_profile_row.set_selected(PROFILES.index(current))
        self.highlight_profile_row.connect('notify::selected', self.on_highlight_profile_changed)
        group.add(self.highlight_profile_row)

        terminal_page.add(group)

    def on_highlight_enabled_changed(self, switch_row, _param):
        self.config.set_setting('terminal.highlight_enabled', switch_row.get_active())

    def on_highlight_profile_changed(self, combo_row, _param):
        index = combo_row.get_selected()
        if 0 <= index < len(PROFILES):
            self.config.set_setting('terminal.highlight_profile', PROFILES[index])

    def on_cursor_shape_changed(self, combo_row, _param):
        index = combo_row.get_selected()
        if not 0 <= index < len(CURSOR_SHAPES):
            return
        self.config.set_setting('terminal.cursor_shape', CURSOR_SHAPES[index])
        self.apply_cursor_options_to_terminals()

    def on_cursor_blink_changed(self, combo_row, _param):
        index = combo_row.get_selected()
        if not 0 <= index < len(CURSOR_BLINK_MODES):
            return
        self.config.set_setting('terminal.cursor_blink', CURSOR_BLINK_MODES[index])
        self.apply_cursor_options_to_terminals()

    def apply_cursor_options_to_terminals(self):
        """Push the cursor preference to every open terminal.

        This is the only place outside terminal setup that may re-apply it:
        xterm.js stores a program's DECSCUSR choice in the same option, so a
        broader "reapply everything" sweep would undo it mid-session.
        """
        shape = self.config.get_setting('terminal.cursor_shape', None)
        blink = self.config.get_setting('terminal.cursor_blink', None)
        try:
            parent_window = self.parent_window
            if parent_window and hasattr(parent_window, 'connection_to_terminals'):
                count = 0
                for terms in parent_window.connection_to_terminals.values():
                    for terminal in terms:
                        backend = getattr(terminal, 'backend', None)
                        if backend is not None and hasattr(backend, 'set_cursor_options'):
                            backend.set_cursor_options(shape, blink)
                            count += 1
                logger.info("Applied cursor options to %d terminals", count)
        except Exception as e:
            logger.error(f"Failed to apply cursor options to terminals: {e}")

    def _add_terminal_backend_group(self, terminal_page):
        """Add the Terminal backend selection group."""
        # Terminal backend selection group
        backend_group = Adw.PreferencesGroup(title=_("Backend"))

        # Build backend choices
        self._backend_choice_data = self._build_backend_choices()

        # Create combo row for backend selection
        self.backend_row = Adw.ComboRow()
        self.backend_row.set_title(_("Terminal Backend"))
        self.backend_row.set_subtitle(_("Choose the terminal rendering backend"))

        # Create model from choices
        backend_model = Gtk.StringList()
        for choice in self._backend_choice_data:
            backend_model.append(choice['label'])
        self.backend_row.set_model(backend_model)

        # Set current backend
        current_backend = self.config.get_setting('terminal.backend', 'vte')
        if not any(choice['id'] == current_backend for choice in self._backend_choice_data):
            # e.g. the "vte" default on a system without VTE (Windows).
            current_backend = self._backend_choice_data[0]['id']
        # Reset to VTE if pyxterm is configured on macOS (not supported)
        if is_macos() and current_backend and current_backend.lower() == 'pyxterm':
            current_backend = 'vte'
            self.config.set_setting('terminal.backend', 'vte')
        current_index = self._backend_choice_index(current_backend)
        self.backend_row.set_selected(current_index)
        self._backend_last_valid_index = current_index
        self._update_backend_row_subtitle(current_index)

        # Connect change handler
        self.backend_row.connect('notify::selected', self._on_backend_row_changed)

        backend_group.add(self.backend_row)
        if is_windows():
            self._add_windows_shell_row(backend_group)
        terminal_page.add(backend_group)

    def _windows_shell_choices(self):
        """``[(id, label)]`` for the local shell picker: Automatic, then installed shells."""
        from .platform.windows.shells import AUTO, SHELL_LABELS, available_shells

        return [(AUTO, _(SHELL_LABELS[AUTO]))] + [
            (name, _(SHELL_LABELS[name])) for name in available_shells()
        ]

    def _add_windows_shell_row(self, group):
        """Which shell a Windows local terminal tab runs (terminal.windows_shell)."""
        self._windows_shell_choices_data = self._windows_shell_choices()
        row = Adw.ComboRow()
        row.set_title(_("Local Shell"))
        row.set_subtitle(_("The shell new local terminal tabs run"))
        model = Gtk.StringList()
        for _id, label in self._windows_shell_choices_data:
            model.append(label)
        row.set_model(model)
        current = (self.config.get_setting('terminal.windows_shell', 'auto') or 'auto').lower()
        ids = [choice_id for choice_id, _label in self._windows_shell_choices_data]
        row.set_selected(ids.index(current) if current in ids else 0)
        row.connect('notify::selected', self._on_windows_shell_changed)
        self.windows_shell_row = row
        group.add(row)

    def _on_windows_shell_changed(self, row, _param):
        index = row.get_selected()
        choices = getattr(self, '_windows_shell_choices_data', [])
        if 0 <= index < len(choices):
            self.config.set_setting('terminal.windows_shell', choices[index][0])

    def _add_terminal_input_groups(self, terminal_page):
        """Add Terminal keyboard and mouse behavior groups."""
        keyboard_group = Adw.PreferencesGroup(title=_("Keyboard"))

        self.pass_through_switch = Adw.SwitchRow()
        self.pass_through_switch.set_title(_("Terminal Shortcut Pass-through"))
        self.pass_through_switch.set_subtitle(
            _("Disable all keyboard shortcuts, pass all key events directly to terminal")
        )
        pass_through_active = bool(self.config.get_setting('terminal.pass_through_mode', False))
        self._pass_through_enabled = pass_through_active
        self.pass_through_switch.set_active(pass_through_active)
        self.pass_through_switch.connect('notify::active', self.on_pass_through_mode_toggled)
        keyboard_group.add(self.pass_through_switch)

        self.autocomplete_switch = Adw.SwitchRow()
        self.autocomplete_switch.set_title(_("Command autocomplete"))
        self.autocomplete_switch.set_subtitle(
            _("Suggest commands from history and snippets as you type")
        )
        self.autocomplete_switch.set_active(
            bool(self.config.get_setting('terminal.autocomplete', True))
        )
        self.autocomplete_switch.connect('notify::active', self.on_autocomplete_toggled)
        keyboard_group.add(self.autocomplete_switch)

        self.autocomplete_remote_switch = Adw.SwitchRow()
        self.autocomplete_remote_switch.set_title(_("Suggest from remote history"))
        self.autocomplete_remote_switch.set_subtitle(
            _("Also fetch the remote host's shell history over SSH (applies to new tabs)")
        )
        self.autocomplete_remote_switch.set_active(
            bool(self.config.get_setting('terminal.autocomplete_remote', False))
        )
        self.autocomplete_remote_switch.connect(
            'notify::active', self.on_autocomplete_remote_toggled)
        keyboard_group.add(self.autocomplete_remote_switch)

        # Autocomplete is only available with PyXterm backend
        self._update_autocomplete_visibility()

        # macOS Option key passthrough (only on macOS)
        if is_macos():
            self.macos_option_key_switch = Adw.SwitchRow()
            self.macos_option_key_switch.set_title(_("Option key character input"))
            self.macos_option_key_switch.set_subtitle(
                _("Send Option-generated characters directly without ESC prefix "
                  "(fixes international keyboard layouts)")
            )
            self.macos_option_key_switch.set_active(
                bool(self.config.get_setting('terminal.macos_option_key_passthrough', False))
            )
            self.macos_option_key_switch.connect(
                'notify::active', self.on_macos_option_key_toggled
            )
            keyboard_group.add(self.macos_option_key_switch)

        terminal_page.add(keyboard_group)

        # The question's own "Don't ask again" switches this off too.
        paste_group = Adw.PreferencesGroup(title=_("Paste"))
        self.warn_multiline_paste_switch = Adw.SwitchRow()
        self.warn_multiline_paste_switch.set_title(_("Ask before pasting multiple lines"))
        self.warn_multiline_paste_switch.set_subtitle(
            _("Only where each line would run as soon as it is pasted")
        )
        self.warn_multiline_paste_switch.set_active(
            bool(self.config.get_setting('terminal.warn_multiline_paste', True))
        )
        self.warn_multiline_paste_switch.connect(
            'notify::active',
            lambda row, _p: self.config.set_setting(
                'terminal.warn_multiline_paste', bool(row.get_active())
            ),
        )
        paste_group.add(self.warn_multiline_paste_switch)
        self.warn_multiline_paste_always_switch = Adw.SwitchRow()
        self.warn_multiline_paste_always_switch.set_title(_("Always ask"))
        self.warn_multiline_paste_always_switch.set_subtitle(
            _("Also where the lines would wait for Enter")
        )
        self.warn_multiline_paste_always_switch.set_active(
            bool(self.config.get_setting('terminal.warn_multiline_paste_always', False))
        )
        self.warn_multiline_paste_always_switch.connect(
            'notify::active',
            lambda row, _p: self.config.set_setting(
                'terminal.warn_multiline_paste_always', bool(row.get_active())
            ),
        )
        self.warn_multiline_paste_switch.bind_property(
            'active', self.warn_multiline_paste_always_switch, 'sensitive',
            GObject.BindingFlags.SYNC_CREATE,
        )
        paste_group.add(self.warn_multiline_paste_always_switch)
        terminal_page.add(paste_group)

        # Mouse behavior group
        mouse_group = Adw.PreferencesGroup(title=_("Mouse"))

        self.copy_on_select_switch = Adw.SwitchRow()
        self.copy_on_select_switch.set_title(_("Copy on selection"))
        self.copy_on_select_switch.set_subtitle(
            _("Automatically copy selected text to the clipboard")
        )
        copy_on_select_active = bool(self.config.get_setting('terminal.copy_on_select', False))
        self.copy_on_select_switch.set_active(copy_on_select_active)
        self.copy_on_select_switch.connect('notify::active', self.on_copy_on_select_toggled)
        mouse_group.add(self.copy_on_select_switch)

        self.paste_on_right_click_switch = Adw.SwitchRow()
        self.paste_on_right_click_switch.set_title(_("Paste on right-click"))
        self.paste_on_right_click_switch.set_subtitle(
            _("Right-click pastes; Shift+right-click opens the menu. "
              "Disabled automatically while a remote app (htop, vim, tmux) "
              "is using the mouse.")
        )
        paste_on_right_click_active = bool(self.config.get_setting('terminal.paste_on_right_click', False))
        self.paste_on_right_click_switch.set_active(paste_on_right_click_active)
        self.paste_on_right_click_switch.connect(
            'notify::active', self.on_paste_on_right_click_toggled
        )
        mouse_group.add(self.paste_on_right_click_switch)

        # VTE-only: PyXterm scrolls inside the page and ignores this.
        wheel_lines = int(
            self.config.get_setting(
                'terminal.wheel_scroll_lines', DEFAULT_WHEEL_SCROLL_LINES
            )
            or DEFAULT_WHEEL_SCROLL_LINES
        )
        wheel_lines = max(1, min(wheel_lines, 10))
        self.wheel_scroll_lines_row = Adw.SpinRow(
            adjustment=Gtk.Adjustment(
                value=float(wheel_lines),
                lower=1,
                upper=10,
                step_increment=1,
                page_increment=1,
            ),
            digits=0,
        )
        self.wheel_scroll_lines_row.set_title(_("Mouse wheel scroll lines"))
        self.wheel_scroll_lines_row.set_subtitle(
            _("Lines moved per discrete mouse-wheel notch. "
              "Touchpads still scroll pixel-for-pixel.")
        )
        self.wheel_scroll_lines_row.connect(
            'notify::value', self.on_wheel_scroll_lines_changed
        )
        mouse_group.add(self.wheel_scroll_lines_row)
        self._update_wheel_scroll_visibility()

        terminal_page.add(mouse_group)

        self._add_remote_clipboard_group(terminal_page)

    def _add_remote_clipboard_group(self, terminal_page):
        """OSC 52: let programs on the remote host write the local clipboard."""
        clipboard_group = Adw.PreferencesGroup(title=_("Remote Clipboard"))
        clipboard_group.set_description(
            _("Programs on the remote host (tmux, Neovim, osc52 tools) can ask "
              "to copy text to this computer's clipboard using OSC 52. They "
              "can never read the clipboard.")
        )

        self.osc52_policy_row = Adw.ComboRow()
        self.osc52_policy_row.set_title(_("Allow remote programs to copy"))
        self.osc52_policy_row.set_subtitle(
            _("Only the focused terminal can copy")
        )
        policy_model = Gtk.StringList()
        # Same order as OSC52_POLICIES: never, ask, always.
        for label in (_("Never"), _("Ask Each Time"), _("Always")):
            policy_model.append(label)
        self.osc52_policy_row.set_model(policy_model)
        current_policy = normalize_osc52_policy(
            self.config.get_setting('terminal.osc52_policy', None)
        )
        self.osc52_policy_row.set_selected(OSC52_POLICIES.index(current_policy))
        self.osc52_policy_row.connect('notify::selected', self.on_osc52_policy_changed)
        clipboard_group.add(self.osc52_policy_row)

        max_kib = normalize_osc52_max_kib(
            self.config.get_setting('terminal.osc52_max_kib', None)
        )
        self.osc52_max_kib_row = Adw.SpinRow(
            adjustment=Gtk.Adjustment(
                value=float(max_kib),
                lower=OSC52_MIN_MAX_KIB,
                upper=OSC52_MAX_MAX_KIB,
                step_increment=64,
                page_increment=1024,
            ),
            digits=0,
        )
        self.osc52_max_kib_row.set_title(_("Maximum copy size (KiB)"))
        self.osc52_max_kib_row.set_subtitle(
            _("Larger copy requests are ignored")
        )
        self.osc52_max_kib_row.connect('notify::value', self.on_osc52_max_kib_changed)
        clipboard_group.add(self.osc52_max_kib_row)
        self._update_osc52_size_sensitivity()

        terminal_page.add(clipboard_group)

    def _update_osc52_size_sensitivity(self):
        row = getattr(self, 'osc52_max_kib_row', None)
        policy_row = getattr(self, 'osc52_policy_row', None)
        if row is None or policy_row is None:
            return
        index = policy_row.get_selected()
        never = 0 <= index < len(OSC52_POLICIES) and OSC52_POLICIES[index] == 'never'
        row.set_sensitive(not never)

    def on_osc52_policy_changed(self, combo_row, _param):
        """Persist the OSC 52 remote clipboard policy."""
        index = combo_row.get_selected()
        if not 0 <= index < len(OSC52_POLICIES):
            return
        try:
            self.config.set_setting('terminal.osc52_policy', OSC52_POLICIES[index])
        except Exception as exc:
            logger.error("Failed to update OSC 52 policy: %s", exc)
        self._update_osc52_size_sensitivity()

    def on_osc52_max_kib_changed(self, row, _pspec):
        """Persist the OSC 52 size limit."""
        try:
            self.config.set_setting(
                'terminal.osc52_max_kib', normalize_osc52_max_kib(row.get_value())
            )
        except Exception as exc:
            logger.error("Failed to update OSC 52 size limit: %s", exc)

    def _add_terminal_preferred_group(self, terminal_page):
        """Add the Preferred Terminal group when external terminals are available."""
        # Preferred Terminal group (shown when external terminals are available)
        if not should_hide_external_terminal_options():
            terminal_choice_group = Adw.PreferencesGroup(title=_("Preferred Terminal"))

            # Radio buttons for terminal choice
            self.builtin_terminal_radio = Gtk.CheckButton(label=_("Use built-in terminal"))
            self.builtin_terminal_radio.set_can_focus(True)
            self.external_terminal_radio = Gtk.CheckButton(label=_("Use other terminal"))
            self.external_terminal_radio.set_can_focus(True)

            # Make them behave like radio buttons
            self.external_terminal_radio.set_group(self.builtin_terminal_radio)

            # Set current preference
            use_external = self.config.get_setting('use-external-terminal', False)
            if use_external:
                self.external_terminal_radio.set_active(True)
            else:
                self.builtin_terminal_radio.set_active(True)

            # Connect radio button changes
            self.builtin_terminal_radio.connect('toggled', self.on_terminal_choice_changed)
            self.external_terminal_radio.connect('toggled', self.on_terminal_choice_changed)

            # Add radio buttons to group
            terminal_choice_group.add(self.builtin_terminal_radio)
            terminal_choice_group.add(self.external_terminal_radio)

            # External terminal dropdown and custom path
            self.external_terminal_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            self.external_terminal_box.set_margin_start(24)
            self.external_terminal_box.set_margin_top(6)
            self.external_terminal_box.set_margin_bottom(6)

            # Terminal dropdown
            self.terminal_dropdown = Gtk.DropDown()
            self.terminal_dropdown.set_can_focus(True)

            # Populate dropdown with available terminals
            self._populate_terminal_dropdown()

            # Set current selection
            current_terminal = self.config.get_setting('external-terminal', 'gnome-terminal')

            # Connect dropdown changes
            self.terminal_dropdown.connect('notify::selected', self.on_terminal_dropdown_changed)

            # Custom path entry (initially hidden)
            self.custom_terminal_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.custom_terminal_entry = Gtk.Entry()
            self.custom_terminal_entry.set_placeholder_text(
                r"C:\Windows\System32\cmd.exe" if is_windows() else "/usr/bin/gnome-terminal"
            )
            self.custom_terminal_entry.set_can_focus(True)

            # Set current custom path if any
            custom_path = self.config.get_setting('custom-terminal-path', '')
            if custom_path:
                self.custom_terminal_entry.set_text(custom_path)

            # Connect custom path changes
            self.custom_terminal_entry.connect('changed', self.on_custom_terminal_path_changed)

            self.custom_terminal_box.append(self.custom_terminal_entry)

            # Add dropdown and custom path to box
            self.external_terminal_box.append(self.terminal_dropdown)
            self.external_terminal_box.append(self.custom_terminal_box)

            # Now set the dropdown selection and show/hide custom path entry
            self._set_terminal_dropdown_selection(current_terminal)

            # Initial sensitivity will be set by radio button state

            # Add to group
            terminal_choice_group.add(self.external_terminal_box)

            # Set initial sensitivity based on radio button state
            self.external_terminal_box.set_sensitive(self.external_terminal_radio.get_active())

            terminal_page.add(terminal_choice_group)

    def _add_general_closing_group(self, general_page):
        """Add the Closing Tabs and Quitting group to the General page.

        It lives here, not under Terminal, because it covers every tab with a
        live connection (terminals, split views) and quitting the whole app.
        Closing a tab always ends its session; the only choice is whether to
        confirm first, and the dialogs' "Don't ask me again" flips these rows.
        """
        from .daemon_terminal_policy import TerminalClosePolicy, resolve_app_close_policy

        closing_group = Adw.PreferencesGroup(title=_("Closing Tabs and Quitting"))

        self.confirm_disconnect_switch = Adw.SwitchRow()
        self.confirm_disconnect_switch.set_title(_("Ask before closing a tab"))
        self.confirm_disconnect_switch.set_active(
            self.config.get_setting('confirm-disconnect', True)
        )
        self.confirm_disconnect_switch.connect('notify::active', self.on_confirm_disconnect_changed)
        closing_group.add(self.confirm_disconnect_switch)

        # Quit always ends everything; the switch only decides whether to
        # confirm first ('ask') or not ('terminate').
        self.confirm_quit_switch = Adw.SwitchRow()
        self.confirm_quit_switch.set_title(_("Ask before quitting"))
        self.confirm_quit_switch.set_active(
            resolve_app_close_policy(self.config) is TerminalClosePolicy.ASK
        )
        self.confirm_quit_switch.connect('notify::active', self.on_confirm_quit_changed)
        closing_group.add(self.confirm_quit_switch)
        general_page.add(closing_group)

    def _add_advanced_service_group(self, advanced_page):
        """Add the Background Service group to the Advanced page.

        The service runs SSH, SFTP and every other connection, not just
        terminals, so it is not a Terminal setting.
        """
        from .daemon_terminal_policy import effective_idle_shutdown_seconds

        daemon_group = Adw.PreferencesGroup(title=_("Background Service"))

        # Idle shutdown (seconds); 0 disables. Shows the value the service
        # really uses, which differs per platform when unset.
        self.daemon_idle_timeout_row = Adw.SpinRow(
            adjustment=Gtk.Adjustment(
                value=float(effective_idle_shutdown_seconds(self.config)),
                lower=0,
                upper=86400,
                step_increment=30,
                page_increment=60,
            ),
            digits=0,
        )
        self.daemon_idle_timeout_row.set_title(_("Idle shutdown (seconds)"))
        self.daemon_idle_timeout_row.set_subtitle(
            _("Stop the background service after it has been unused this long. "
              "0 keeps it running.")
        )
        self.daemon_idle_timeout_row.connect(
            'notify::value', self.on_daemon_idle_timeout_changed
        )
        daemon_group.add(self.daemon_idle_timeout_row)

        self.daemon_status_row = Adw.ActionRow()
        self.daemon_status_row.set_title(_("Service status"))
        self.daemon_status_row.set_subtitle(_("Not queried yet"))
        refresh_btn = Gtk.Button(label=_("Refresh"))
        refresh_btn.set_valign(Gtk.Align.CENTER)
        refresh_btn.connect('clicked', self.on_daemon_status_refresh_clicked)
        self.daemon_status_row.add_suffix(refresh_btn)
        daemon_group.add(self.daemon_status_row)

        restart_row = Adw.ActionRow()
        restart_row.set_title(_("Restart background service"))
        restart_row.set_subtitle(
            _("Stops the background service and reconnects automatically. "
              "Open connections are closed.")
        )
        restart_btn = Gtk.Button(label=_("Restart"))
        restart_btn.set_valign(Gtk.Align.CENTER)
        restart_btn.add_css_class('destructive-action')
        restart_btn.connect('clicked', self.on_daemon_restart_clicked)
        restart_row.add_suffix(restart_btn)
        daemon_group.add(restart_row)

        advanced_page.add(daemon_group)
        # Best-effort status fill without blocking dialog open.
        GLib.idle_add(self._refresh_daemon_status_row)

    def _build_terminal_preferences_page(self):
        """Build the Terminal preferences page."""
        terminal_page = Adw.PreferencesPage()
        terminal_page.set_title(_("Terminal"))
        terminal_page.set_icon_name("utilities-terminal-symbolic")

        self._add_terminal_appearance_groups(terminal_page)
        self._add_terminal_cursor_group(terminal_page)
        self._add_terminal_highlight_group(terminal_page)
        self._add_terminal_backend_group(terminal_page)
        self._add_terminal_input_groups(terminal_page)
        self._add_terminal_preferred_group(terminal_page)
        return terminal_page


    def _add_group_appearance_group(self, appearance_page):
        """Add the Group Appearance preferences group."""
        group_appearance_group = Adw.PreferencesGroup(title=_("Group Appearance"))

        # Sidebar group color display mode
        self._group_color_display_values = list(GROUP_COLOR_DISPLAY_MODES)
        self.group_color_display_row = Adw.ComboRow()
        self.group_color_display_row.set_title(_("Sidebar Group Colors"))
        self.group_color_display_row.set_subtitle(
            _("Choose how group colors are shown in the sidebar")
        )

        color_display_options = Gtk.StringList()
        color_display_options.append(_("Colored Rows"))
        color_display_options.append(_("Color Badges"))
        color_display_options.append(_("Accent Bars"))
        color_display_options.append(_("Color Dots"))
        color_display_options.append(_("Colored Text"))
        color_display_options.append(_("Colored Grips"))
        self.group_color_display_row.set_model(color_display_options)

        current_mode = 'fill'
        try:
            current_mode = str(
                self.config.get_setting('ui.group_color_display', 'dot')
            ).lower()
        except Exception:
            current_mode = 'fill'
        if current_mode not in self._group_color_display_values:
            current_mode = 'fill'

        self._group_display_sync = True
        try:
            self.group_color_display_row.set_selected(
                self._group_color_display_values.index(current_mode)
            )
        finally:
            self._group_display_sync = False

        self.group_color_display_row.connect(
            'notify::selected', self.on_group_color_display_changed
        )

        group_appearance_group.add(self.group_color_display_row)

        # Toggle for extending group colors to member connection rows
        self.child_rows_color_row = Adw.SwitchRow()
        self.child_rows_color_row.set_title(_("Use Group Color for Child Rows"))
        self.child_rows_color_row.set_subtitle(
            _("Apply the group's color to its connections and subgroups as well")
        )
        try:
            child_rows_pref = bool(
                self.config.get_setting('ui.group_color_child_rows', True)
            )
        except Exception:
            child_rows_pref = True
        self.child_rows_color_row.set_active(child_rows_pref)
        self.child_rows_color_row.connect(
            'notify::active', self.on_group_color_child_rows_toggled
        )
        group_appearance_group.add(self.child_rows_color_row)

        # Toggle for coloring tabs using group colors
        self.tab_group_color_row = Adw.SwitchRow()
        self.tab_group_color_row.set_title(_("Show Group Color in Tabs"))
        self.tab_group_color_row.set_subtitle(
            _("Show the selected group's color badge in the terminal tabs")
        )
        try:
            tab_pref = bool(
                self.config.get_setting('ui.use_group_color_in_tab', False)
            )
        except Exception:
            tab_pref = False
        self.tab_group_color_row.set_active(tab_pref)
        self.tab_group_color_row.connect(
            'notify::active', self.on_use_group_color_in_tab_toggled
        )
        group_appearance_group.add(self.tab_group_color_row)

        # Toggle for applying group colors inside terminals
        self.terminal_group_color_row = Adw.SwitchRow()
        self.terminal_group_color_row.set_title(_("Use Group Color in Terminals"))
        self.terminal_group_color_row.set_subtitle(
            _("Use parent group's color as terminal background")
        )
        try:
            terminal_pref = bool(
                self.config.get_setting('ui.use_group_color_in_terminal', False)
            )
        except Exception:
            terminal_pref = False
        self.terminal_group_color_row.set_active(terminal_pref)
        self.terminal_group_color_row.connect(
            'notify::active', self.on_use_group_color_in_terminal_toggled
        )
        group_appearance_group.add(self.terminal_group_color_row)


        appearance_page.add(group_appearance_group)

    def _add_group_preview_group(self, appearance_page):
        """Add a live preview of the sidebar built from its real row widgets."""
        preview_group = Adw.PreferencesGroup(title=_("Preview"))

        self.group_preview_list = Gtk.ListBox()
        self.group_preview_list.add_css_class("navigation-sidebar")
        self.group_preview_list.set_selection_mode(Gtk.SelectionMode.NONE)
        # Inert: the rows carry the sidebar's hover, drag and click handlers.
        self.group_preview_list.set_can_target(False)
        self.group_preview_list.set_can_focus(False)

        frame = Gtk.Frame()
        frame.set_child(self.group_preview_list)
        frame.set_halign(Gtk.Align.CENTER)
        frame.set_size_request(320, -1)
        preview_group.add(frame)

        self._group_preview_refresh_id = 0
        self._rebuild_group_preview()
        appearance_page.add(preview_group)

    def _schedule_group_preview_refresh(self):
        if getattr(self, 'group_preview_list', None) is None:
            return
        if not getattr(self, '_group_preview_refresh_id', 0):
            self._group_preview_refresh_id = GLib.idle_add(self._rebuild_group_preview)

    def _rebuild_group_preview(self):
        """Replace the preview rows with fresh ones built from current settings."""
        self._group_preview_refresh_id = 0
        listbox = getattr(self, 'group_preview_list', None)
        if listbox is None:
            return False
        try:
            from .connection_model import Connection, ConnectionState
            from .sidebar import (
                ConnectionRow, GroupRow, LocalTerminalRow,
                _apply_sidebar_list_compact_class,
                _apply_sidebar_list_corner_class,
            )

            listbox.remove_all()
            _apply_sidebar_list_compact_class(listbox, self.config)
            _apply_sidebar_list_corner_class(listbox, self.config)

            groups = {
                'production': {
                    'id': 'production', 'name': _("Production Servers"),
                    'color': '#3584e4', 'parent_id': None, 'expanded': True,
                    'connections': ['web-01', 'db-01'],
                },
                'backups': {
                    'id': 'backups', 'name': _("Backups"),
                    'color': '#e66100', 'parent_id': 'production', 'expanded': True,
                    'connections': ['backup-01'],
                },
            }
            manager = _PreviewGroupManager(self.config, groups)
            connections = {
                'web-01': Connection({'nickname': 'web-01', 'hostname': 'web-01.example.com',
                                      'username': 'ops'}),
                'db-01': Connection({'nickname': 'db-01', 'hostname': 'db-01.example.com',
                                     'username': 'postgres'}),
                'backup-01': Connection({'nickname': 'backup-01',
                                         'hostname': 'backup-01.example.com',
                                         'username': 'backup'}),
            }
            connections['web-01'].set_status(ConnectionState.CONNECTED)
            connections['db-01'].forwarding_rules = [{
                'type': 'local', 'listen_port': 5432,
                'remote_host': 'localhost', 'remote_port': 5432,
            }]

            if self.config.get_setting('ui.sidebar_show_local_terminal', False):
                listbox.append(LocalTerminalRow(self.config))

            def add_group(group_id, level):
                info = groups[group_id]
                group_row = GroupRow(info, manager, connections)
                group_row.set_indentation(level)
                listbox.append(group_row)
                for nickname in info['connections']:
                    row = ConnectionRow(
                        connections[nickname], manager, self.config,
                        display_group_id=group_id,
                    )
                    row.set_indentation(level + 1)
                    listbox.append(row)

            add_group('production', 0)
            add_group('backups', 1)
        except Exception:
            logger.debug("Failed to build the group preview", exc_info=True)
        return False

    def _add_interface_language_group(self, interface_page):
        """Add the Language preferences group."""
        # Language — first group on the page. Always shown: "System Default"
        # plus every catalogue that can actually be loaded (English included,
        # it being the source language and the way back from a translation).
        language_group = Adw.PreferencesGroup(title=_("Language"))

        self.language_row = Adw.ComboRow()
        self.language_row.set_title(_("Interface Language"))
        self.language_row.set_subtitle(_("Takes effect after restarting SSH Pilot"))

        language_names = Gtk.StringList()
        language_names.append(_("System Default"))
        self._language_codes = ['']
        for code, display_name in available_languages():
            language_names.append(display_name)
            self._language_codes.append(code)
        self.language_row.set_model(language_names)

        saved_language = self.config.get_setting('ui.language', '')
        if saved_language and saved_language not in self._language_codes:
            # The catalogue went away (uninstalled, or the setting came from
            # another machine). Showing "System Default" while the config
            # still names the missing language would keep applying it at
            # every start, so clear it to match what the row now says.
            logger.info("Interface language %r is no longer installed; "
                        "falling back to the system default", saved_language)
            self.config.set_setting('ui.language', '')
            saved_language = ''
        self.language_row.set_selected(
            self._language_codes.index(saved_language)
            if saved_language in self._language_codes else 0)

        self.language_row.connect('notify::selected', self.on_language_changed)
        language_group.add(self.language_row)
        interface_page.add(language_group)

    def _add_interface_startup_group(self, interface_page):
        """Add the App Startup preferences group."""
        startup_group = Adw.PreferencesGroup(title=_("App Startup"))

        # Radio buttons for startup behavior
        self.terminal_startup_radio = Gtk.CheckButton(label=_("Show Terminal and pinned tabs"))
        self.terminal_startup_radio.set_can_focus(True)
        self.welcome_startup_radio = Gtk.CheckButton(label=_("Show Start Page"))
        self.welcome_startup_radio.set_can_focus(True)
        self.previous_session_startup_radio = Gtk.CheckButton(label=_("Restore previous session"))
        self.previous_session_startup_radio.set_can_focus(True)
        self.saved_session_startup_radio = Gtk.CheckButton(label=_("Open a saved session"))
        self.saved_session_startup_radio.set_can_focus(True)

        # Make them behave like radio buttons
        self.welcome_startup_radio.set_group(self.terminal_startup_radio)
        self.previous_session_startup_radio.set_group(self.terminal_startup_radio)
        self.saved_session_startup_radio.set_group(self.terminal_startup_radio)

        # Set current preference (default to welcome/start page)
        startup_behavior = self.config.get_setting('app-startup-behavior', 'welcome')
        if startup_behavior == 'terminal':
            self.terminal_startup_radio.set_active(True)
        elif startup_behavior == 'previous-session':
            self.previous_session_startup_radio.set_active(True)
        elif startup_behavior == 'saved-session':
            self.saved_session_startup_radio.set_active(True)
        else:
            self.welcome_startup_radio.set_active(True)

        # Selector for which saved session to open on startup. This is built
        # as a plain (non-row) widget so it stacks directly below the
        # "Open a saved session" radio rather than being hoisted into the
        # group's internal list box above the bare check buttons.
        self._startup_session_names = []
        self.welcome_startup_note = Gtk.Label(label=_("While you have pinned tabs, they open instead."))
        self.welcome_startup_note.set_xalign(0)
        self.welcome_startup_note.set_wrap(True)
        self.welcome_startup_note.set_margin_start(30)
        self.welcome_startup_note.add_css_class('dim-label')
        self.welcome_startup_note.add_css_class('caption')
        self.startup_session_row = Gtk.DropDown()
        self.startup_session_row.set_valign(Gtk.Align.CENTER)

        self.startup_session_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.startup_session_box.set_margin_start(24)
        self.startup_session_box.set_margin_top(2)
        session_label = Gtk.Label(label=_("Saved session"))
        session_label.set_xalign(0)
        session_label.set_hexpand(True)
        self.startup_session_box.append(session_label)
        self.startup_session_box.append(self.startup_session_row)

        self._refresh_startup_sessions()

        # Connect radio button changes
        self.terminal_startup_radio.connect('toggled', self.on_startup_behavior_changed)
        self.welcome_startup_radio.connect('toggled', self.on_startup_behavior_changed)
        self.previous_session_startup_radio.connect('toggled', self.on_startup_behavior_changed)
        self.saved_session_startup_radio.connect('toggled', self.on_startup_behavior_changed)
        self.startup_session_row.connect('notify::selected', self.on_startup_session_changed)

        # Add radio buttons to group, with the saved-session selector placed
        # immediately below its corresponding radio option.
        startup_group.add(self.terminal_startup_radio)
        startup_group.add(self.welcome_startup_radio)
        startup_group.add(self.welcome_startup_note)
        startup_group.add(self.previous_session_startup_radio)
        startup_group.add(self.saved_session_startup_radio)
        startup_group.add(self.startup_session_box)

        interface_page.add(startup_group)
        self._refresh_start_page_choice()

        # Sessions saved while Settings exists (it is built once and kept)
        # must show up without a restart, so re-read the store on activation.
        self.connect('notify::is-active', self._on_active_refresh_startup_sessions)

    def _on_active_refresh_startup_sessions(self, *_args):
        if self.is_active():
            self._refresh_startup_sessions()
            self._refresh_start_page_choice()

    def _refresh_start_page_choice(self):
        """The Start page cannot be chosen while pinned tabs open in its place."""
        has_pinned_tabs = getattr(self.parent_window, 'has_pinned_tabs', None)
        pinned = bool(has_pinned_tabs()) if callable(has_pinned_tabs) else False
        self.welcome_startup_radio.set_sensitive(not pinned)
        self.welcome_startup_note.set_visible(pinned)
        chooser = getattr(self, 'layout_preset_chooser', None)
        if chooser is not None:
            chooser.set_preset_sensitive('startpage', not pinned)

    def _refresh_startup_sessions(self):
        """Fill the startup-session dropdown from the current session store."""
        row = getattr(self, 'startup_session_row', None)
        if row is None:
            return
        names = []
        try:
            session_manager = getattr(self.parent_window, 'session_manager', None)
            if session_manager is not None:
                names = list(session_manager.list_session_names())
        except Exception:
            names = []

        selected_session = self.config.get_setting('app-startup-session-name', '')
        if names != getattr(self, '_startup_session_names', None) or row.get_model() is None:
            session_model = Gtk.StringList()
            for name in names or [_("(no saved sessions)")]:
                session_model.append(name)
            # Cleared first so swapping the model cannot persist a stale index.
            self._startup_session_names = []
            row.set_model(session_model)
            self._startup_session_names = names
        if selected_session in names:
            row.set_selected(names.index(selected_session))
        self.startup_session_box.set_sensitive(
            bool(names) and self.saved_session_startup_radio.get_active()
        )
        if self.saved_session_startup_radio.get_active():
            self._persist_shown_startup_session()

    def _persist_shown_startup_session(self):
        """Store the session the dropdown shows.

        A Gtk.DropDown shows its first item without emitting a change, so
        without this the startup option names no session at all.
        """
        row = getattr(self, 'startup_session_row', None)
        names = getattr(self, '_startup_session_names', [])
        if row is None or not names:
            return
        index = row.get_selected()
        if 0 <= index < len(names):
            name = names[index]
            if self.config.get_setting('app-startup-session-name', '') != name:
                self.config.set_setting('app-startup-session-name', name)

    def _add_interface_layout_group(self, interface_page):
        """Add the Layout group: presets over the startup settings."""
        from .layout_preset_chooser import LayoutPresetChooser

        layout_group = Adw.PreferencesGroup(title=_("Layout"))
        layout_group.set_description(_("Choose what the main window shows when it opens"))
        self.layout_preset_chooser = LayoutPresetChooser(self.config)
        layout_group.add(self.layout_preset_chooser)
        interface_page.add(layout_group)

    def _sync_startup_layout_controls(self):
        """Mirror a startup-setting change into every control showing it."""
        self._startup_layout_sync_pending = False
        chooser = getattr(self, 'layout_preset_chooser', None)
        if chooser is not None:
            chooser.sync()
        switch = getattr(self, 'hide_on_startup_switch', None)
        hide = bool(self.config.get_setting('ui.sidebar_hide_on_startup', False))
        if switch is not None and switch.get_active() != hide:
            switch.set_active(hide)
        radios = {
            'terminal': getattr(self, 'terminal_startup_radio', None),
            'welcome': getattr(self, 'welcome_startup_radio', None),
            'previous-session': getattr(self, 'previous_session_startup_radio', None),
            'saved-session': getattr(self, 'saved_session_startup_radio', None),
        }
        radio = radios.get(self.config.get_setting('app-startup-behavior', 'welcome'))
        if radio is not None and not radio.get_active():
            radio.set_active(True)
        return GLib.SOURCE_REMOVE

    def _add_appearance_groups(self, appearance_page):
        """Add the theme and color-override groups."""
        # Untitled: the page is already called Appearance.
        interface_appearance_group = Adw.PreferencesGroup()

        # Theme selection
        self.theme_row = Adw.ComboRow()
        self.theme_row.set_title(_("Application Theme"))
        self.theme_row.set_subtitle(_("Choose light, dark, or follow system theme"))

        themes = Gtk.StringList()
        themes.append(_("Follow System"))
        themes.append(_("Light"))
        themes.append(_("Dark"))
        self.theme_row.set_model(themes)

        # Load saved theme preference
        saved_theme = self.config.get_setting('app-theme', 'default')
        theme_mapping = {'default': 0, 'light': 1, 'dark': 2}
        self.theme_row.set_selected(theme_mapping.get(saved_theme, 0))

        self.theme_row.connect('notify::selected', self.on_theme_changed)

        interface_appearance_group.add(self.theme_row)

        # Bundled icon themes only; "Adwaita", "Lucide" and "Material Symbols"
        # are names, not translated. Material is offered only when it can be
        # drawn. Adwaita's value stays "default". Lucide, a fresh install's
        # theme, comes first.
        from . import material_icon_theme

        self.icon_theme_row = Adw.ComboRow()
        self.icon_theme_row.set_title(_("Icon Theme"))
        self._icon_theme_values = ['lucide', 'default']
        icon_themes = Gtk.StringList()
        icon_themes.append("Lucide")
        icon_themes.append("Adwaita")
        if material_icon_theme.available():
            self._icon_theme_values.append('material')
            icon_themes.append("Material Symbols")
        self.icon_theme_row.set_model(icon_themes)
        saved_icons = self.config.get_setting('icon-theme', 'default')
        self.icon_theme_row.set_selected(
            self._icon_theme_values.index(saved_icons)
            if saved_icons in self._icon_theme_values
            else self._icon_theme_values.index('default'))
        self.icon_theme_row.connect('notify::selected', self.on_icon_theme_changed)
        interface_appearance_group.add(self.icon_theme_row)
        interface_appearance_group.add(self._build_icon_stroke_row())
        for row in self._build_material_rows():
            interface_appearance_group.add(row)
        self._update_icon_option_rows()
        interface_appearance_group.add(self._build_ui_icon_size_row())

        monospace_font_switch = Adw.SwitchRow()
        monospace_font_switch.set_title(_("Monospace Font"))
        monospace_font_switch.set_subtitle(
            _("Use a monospace typeface for the whole interface "
              "(matches your terminal font when one is set)")
        )
        monospace_font_switch.set_active(
            bool(self.config.get_setting('ui.monospace_font', False))
        )
        monospace_font_switch.connect(
            'notify::active', self.on_interface_monospace_font_changed
        )
        interface_appearance_group.add(monospace_font_switch)


        # Color overrides section
        color_override_group = Adw.PreferencesGroup(title=_("Color Overrides"))
        color_override_group.set_description(_("Override the accent color"))

        # Accent color override
        self.accent_color_row = Adw.ActionRow()
        self.accent_color_row.set_title(_("Accent Color"))
        self.accent_color_row.set_subtitle(_("Override the accent color for highlights"))

        self.accent_color_button = Gtk.ColorButton()
        self.accent_color_button.set_use_alpha(False)
        self.accent_color_button.set_tooltip_text(_("Choose accent color"))
        self.accent_color_button.set_valign(Gtk.Align.CENTER)
        self.accent_color_button.set_size_request(60, 32)
        self.accent_color_button.connect('color-set', self.on_accent_color_changed)
        self.accent_color_row.add_suffix(self.accent_color_button)
        color_override_group.add(self.accent_color_row)

        # Reset colors button
        reset_colors_row = Adw.ActionRow()
        reset_colors_row.set_title(_("Reset to Default"))
        reset_colors_row.set_subtitle(_("Remove the accent override and use the system accent"))

        reset_button = Gtk.Button()
        reset_button.set_label(_("Reset"))
        reset_button.add_css_class("destructive-action")
        reset_button.set_valign(Gtk.Align.CENTER)
        reset_button.connect('clicked', self.on_reset_colors_clicked)
        reset_colors_row.add_suffix(reset_button)
        color_override_group.add(reset_colors_row)

        appearance_page.add(interface_appearance_group)
        appearance_page.add(color_override_group)

        # Initialize color button states from saved accent override
        self.refresh_color_buttons()

    def _add_interface_window_group(self, interface_page):
        """Add the Window preferences group."""
        # Window group
        window_group = Adw.PreferencesGroup(title=_("Window"))

        # Remember window size switch
        remember_size_switch = Adw.SwitchRow()
        remember_size_switch.set_title(_("Remember Window Size"))
        remember_size_switch.set_subtitle(_("Restore window size on startup"))
        remember_size_switch.set_active(
            bool(self.config.get_setting('ui.remember_window_size', True))
        )
        remember_size_switch.connect(
            'notify::active',
            lambda r, _p: self.config.set_setting('ui.remember_window_size', bool(r.get_active())),
        )

        window_group.add(remember_size_switch)
        interface_page.add(window_group)

    def _add_interface_status_bar_group(self, interface_page):
        """The host status bar under the tabs (status_bar.py)."""

        from .status_bar import DEFAULT_MONITORS

        group = Adw.PreferencesGroup(title=_("Status Bar"))
        monitors = Adw.PreferencesGroup(title=_("Status Bar Monitors"))

        def add_switch(title, key, default, subtitle="", group=group):
            row = Adw.SwitchRow(title=title, subtitle=subtitle)
            row.set_active(bool(self.config.get_setting(key, default)))
            row.connect(
                'notify::active',
                lambda r, _p: self.config.set_setting(key, bool(r.get_active())),
            )
            group.add(row)
            return row

        shown = add_switch(
            _("Show Host Status Bar"), 'ui.show_status_bar', True,
            _("Show CPU, memory and disk usage of the current tab's host below the tabs"),
        )
        for row in (
            add_switch(_("Hostname"), 'ui.status_bar_show_hostname', False),
            add_switch(
                _("Connection Status"), 'ui.status_bar_show_connection_status', False
            ),
            add_switch(
                _("File Manager Button"), 'ui.status_bar_show_file_manager_button', True
            ),
            add_switch(_("Monospace Font"), 'ui.status_bar_monospace', True),
            add_switch(_("Icons Instead of Text"), 'ui.status_bar_use_icons', True),
            add_switch(
                _("Numbers"), 'ui.status_bar_show_numbers', True,
                _("When off, point at a reading to see its value"),
            ),
            add_switch(
                _("Dimmed Text"), 'ui.status_bar_dimmed', True,
                _("Show text and numbers in a lighter shade"),
            ),
            add_switch(
                _("OSD Style"), 'ui.status_bar_osd', False,
                _("Show the status bar as a dark, rounded panel"),
            ),
            monitors,
        ):
            shown.bind_property(
                'active', row, 'sensitive', GObject.BindingFlags.SYNC_CREATE
            )
        for title, name in (
            (_("CPU"), 'cpu'),
            (_("Memory"), 'memory'),
            (_("Disk"), 'disk'),
            (_("System Load"), 'load'),
            (_("Network"), 'network'),
            (_("Uptime"), 'uptime'),
        ):
            add_switch(
                title, f'ui.status_bar_show_{name}', name in DEFAULT_MONITORS,
                group=monitors,
            )
        interface_page.add(group)
        interface_page.add(monitors)

    def _add_sidebar_groups(self, sidebar_page):
        """Add the Layout, Row Details, Row Buttons and Behavior groups."""
        sidebar_group = Adw.PreferencesGroup(title=_("Layout"))
        row_details_group = Adw.PreferencesGroup(title=_("Row Details"))
        row_buttons_group = Adw.PreferencesGroup(title=_("Row Buttons"))

        # Presentation mode: Full (individual chrome toggles) vs Compact
        # (title-only flat list). Compact greys out the toggles below.
        self._sidebar_mode_values = ['full', 'compact']
        self.sidebar_mode_row = Adw.ComboRow()
        self.sidebar_mode_row.set_title(_("Sidebar Mode"))
        self.sidebar_mode_row.set_subtitle(
            _("Full shows icons and status; Compact is a title-only flat list")
        )
        mode_options = Gtk.StringList()
        mode_options.append(_("Full"))
        mode_options.append(_("Compact"))
        self.sidebar_mode_row.set_model(mode_options)
        current_mode = str(
            self.config.get_setting('ui.sidebar_mode', 'full') or 'full'
        ).lower()
        if current_mode not in self._sidebar_mode_values:
            current_mode = 'full'
        self.sidebar_mode_row.set_selected(
            self._sidebar_mode_values.index(current_mode)
        )
        self.sidebar_mode_row.connect(
            'notify::selected', self.on_sidebar_mode_changed
        )
        sidebar_group.add(self.sidebar_mode_row)

        # Rows greyed out while Compact is selected (chrome is forced off /
        # flat). Local Terminal Row stays interactive — it only controls
        # whether that pinned entry appears, not row chrome.
        self._sidebar_mode_dependent_rows = []

        # Row style: cards (default) or flat list rows. Stored as the
        # ui.sidebar_flat_rows boolean.
        self.sidebar_row_style_row = Adw.ComboRow()
        self.sidebar_row_style_row.set_title(_("Row Style"))
        self.sidebar_row_style_row.set_subtitle(
            _("Choose how connection rows are drawn in the sidebar")
        )
        row_style_options = Gtk.StringList()
        row_style_options.append(_("Cards"))
        row_style_options.append(_("Flat"))
        self.sidebar_row_style_row.set_model(row_style_options)
        self.sidebar_row_style_row.set_selected(
            1 if self.config.get_setting('ui.sidebar_flat_rows', False) else 0
        )
        self.sidebar_row_style_row.connect(
            'notify::selected', self.on_sidebar_row_style_changed
        )
        sidebar_group.add(self.sidebar_row_style_row)
        self._sidebar_mode_dependent_rows.append(self.sidebar_row_style_row)

        # Rounded Corners: off squares every sidebar row, cards and the
        # selection alike. Stored inverted as ui.sidebar_square_rows. Applies
        # in Compact too (its selection is rounded), so it is not greyed out
        # there; Accent Bars always square the rows, so it is greyed out then
        # (_sync_rounded_corners_row).
        self.sidebar_rounded_corners_row = Adw.SwitchRow()
        self.sidebar_rounded_corners_row.set_title(_("Rounded Corners"))
        self.sidebar_rounded_corners_row.set_subtitle(
            _("Round the corners of connection rows")
        )
        self.sidebar_rounded_corners_row.set_active(
            not self.config.get_setting('ui.sidebar_square_rows', False)
        )
        self.sidebar_rounded_corners_row.connect(
            'notify::active', self.on_sidebar_rounded_corners_changed
        )
        sidebar_group.add(self.sidebar_rounded_corners_row)
        self._sync_rounded_corners_row()

        show_local_terminal_switch = Adw.SwitchRow()
        show_local_terminal_switch.set_title(_("Local Terminal Row"))
        show_local_terminal_switch.set_subtitle(
            _("Show the Local Terminal entry at the top of the connection list")
        )
        show_local_terminal_switch.set_active(
            bool(self.config.get_setting('ui.sidebar_show_local_terminal', False))
        )
        show_local_terminal_switch.connect(
            'notify::active', self.on_sidebar_show_local_terminal_changed
        )
        sidebar_group.add(show_local_terminal_switch)

        # Display user@hostname toggle
        show_user_hostname_switch = Adw.SwitchRow()
        show_user_hostname_switch.set_title(_("Display user@hostname"))
        show_user_hostname_switch.set_subtitle(_("Show username@hostname in connection rows"))
        show_user_hostname_switch.set_active(
            self.config.get_setting('ui.sidebar_show_user_hostname', False)
        )
        show_user_hostname_switch.connect('notify::active', self.on_sidebar_show_user_hostname_changed)
        row_details_group.add(show_user_hostname_switch)
        self._sidebar_mode_dependent_rows.append(show_user_hostname_switch)

        # Display connection count in groups toggle
        show_group_count_switch = Adw.SwitchRow()
        show_group_count_switch.set_title(_("Display Connection Count in Groups"))
        show_group_count_switch.set_subtitle(_("Show the number of connections in each group"))
        show_group_count_switch.set_active(
            self.config.get_setting('ui.sidebar_show_group_count', False)
        )
        show_group_count_switch.connect('notify::active', self.on_sidebar_show_group_count_changed)
        row_details_group.add(show_group_count_switch)
        self._sidebar_mode_dependent_rows.append(show_group_count_switch)

        # Display connection status toggle
        show_status_switch = Adw.SwitchRow()
        show_status_switch.set_title(_("Display Connection Status"))
        show_status_switch.set_subtitle(_("Show connection status indicator in connection rows"))
        show_status_switch.set_active(
            self.config.get_setting('ui.sidebar_show_connection_status', True)
        )
        show_status_switch.connect('notify::active', self.on_sidebar_show_connection_status_changed)
        row_details_group.add(show_status_switch)
        self._sidebar_mode_dependent_rows.append(show_status_switch)

        # Display port forwarding icon toggle
        show_port_forwarding_switch = Adw.SwitchRow()
        show_port_forwarding_switch.set_title(_("Display Port Forwarding Icon"))
        show_port_forwarding_switch.set_subtitle(_("Show the port forwarding icon in connection rows"))
        show_port_forwarding_switch.set_active(
            self.config.get_setting('ui.sidebar_show_port_forwarding', True)
        )
        show_port_forwarding_switch.connect('notify::active', self.on_sidebar_show_port_forwarding_changed)
        row_details_group.add(show_port_forwarding_switch)
        self._sidebar_mode_dependent_rows.append(show_port_forwarding_switch)

        # Display connection icon toggle
        show_connection_icon_switch = Adw.SwitchRow()
        show_connection_icon_switch.set_title(_("Display Connection Icon"))
        show_connection_icon_switch.set_subtitle(_("Show the computer icon in connection rows"))
        show_connection_icon_switch.set_active(
            self.config.get_setting('ui.sidebar_show_connection_icon', True)
        )
        show_connection_icon_switch.connect('notify::active', self.on_sidebar_show_connection_icon_changed)
        row_details_group.add(show_connection_icon_switch)
        self._sidebar_mode_dependent_rows.append(show_connection_icon_switch)

        # Display group icon toggle
        show_group_icon_switch = Adw.SwitchRow()
        show_group_icon_switch.set_title(_("Display Group Icon"))
        show_group_icon_switch.set_subtitle(_("Show the folder icon in group rows"))
        show_group_icon_switch.set_active(
            self.config.get_setting('ui.sidebar_show_group_icon', True)
        )
        show_group_icon_switch.connect('notify::active', self.on_sidebar_show_group_icon_changed)
        row_details_group.add(show_group_icon_switch)

        # Drag handles toggle
        show_drag_handles_switch = Adw.SwitchRow()
        show_drag_handles_switch.set_title(_("Display Drag Handles"))
        show_drag_handles_switch.set_subtitle(
            _("Show grips for reordering at the start of rows; rows can be dragged either way")
        )
        show_drag_handles_switch.set_active(
            bool(self.config.get_setting('ui.sidebar_show_drag_handles', True))
        )
        show_drag_handles_switch.connect('notify::active', self.on_sidebar_show_drag_handles_changed)
        row_details_group.add(show_drag_handles_switch)
        self.show_drag_handles_switch = show_drag_handles_switch
        self._sidebar_mode_dependent_rows.append(show_drag_handles_switch)
        self._sidebar_mode_dependent_rows.append(show_group_icon_switch)

        # File manager hover button on connection rows
        show_file_manager_button_switch = Adw.SwitchRow()
        show_file_manager_button_switch.set_title(_("File Manager Button"))
        show_file_manager_button_switch.set_subtitle(
            _("Show the file manager button in connection rows")
        )
        show_file_manager_button_switch.set_active(
            bool(self.config.get_setting('ui.sidebar_show_file_manager_button', True))
        )
        show_file_manager_button_switch.connect(
            'notify::active', self.on_sidebar_show_file_manager_button_changed
        )
        row_buttons_group.add(show_file_manager_button_switch)
        self._sidebar_mode_dependent_rows.append(show_file_manager_button_switch)

        # Dashboard hover button on connection rows (on for new installs)
        show_dashboard_button_switch = Adw.SwitchRow()
        show_dashboard_button_switch.set_title(_("Dashboard Button"))
        show_dashboard_button_switch.set_subtitle(
            _("Show the dashboard button in connection rows")
        )
        show_dashboard_button_switch.set_active(
            bool(self.config.get_setting('ui.sidebar_show_dashboard_button', False))
        )
        show_dashboard_button_switch.connect(
            'notify::active', self.on_sidebar_show_dashboard_button_changed
        )
        row_buttons_group.add(show_dashboard_button_switch)
        self._sidebar_mode_dependent_rows.append(show_dashboard_button_switch)

        # Split-view hover button on group rows (off by default)
        show_split_view_button_switch = Adw.SwitchRow()
        show_split_view_button_switch.set_title(_("Split View Button"))
        show_split_view_button_switch.set_subtitle(
            _("Show the split view button in group rows")
        )
        show_split_view_button_switch.set_active(
            bool(self.config.get_setting('ui.sidebar_show_split_view_button', False))
        )
        show_split_view_button_switch.connect(
            'notify::active', self.on_sidebar_show_split_view_button_changed
        )
        row_buttons_group.add(show_split_view_button_switch)
        self._sidebar_mode_dependent_rows.append(show_split_view_button_switch)

        self._update_sidebar_mode_dependent_sensitivity()
        sidebar_page.add(sidebar_group)
        sidebar_page.add(row_details_group)
        sidebar_page.add(row_buttons_group)

        sidebar_behavior_group = Adw.PreferencesGroup(title=_("Behavior"))

        # The Connections / Configuration buttons beside the sidebar
        # (sidebar_views.py).
        from .sidebar_views import RAIL_MODES, RAIL_SETTING, rail_mode

        self.view_rail_row = Adw.ComboRow()
        self.view_rail_row.set_title(_("View Rail"))
        self.view_rail_row.set_subtitle(_(
            "The Connections and Configuration buttons at the window's edge. "
            "Without them, Advanced Configuration opens in its own window"
        ))
        rail_model = Gtk.StringList()
        for label in (_("Always Shown"), _("Hidden With the Sidebar"), _("Never Shown")):
            rail_model.append(label)
        self.view_rail_row.set_model(rail_model)
        self.view_rail_row.set_selected(RAIL_MODES.index(rail_mode(self)))
        self.view_rail_row.connect(
            'notify::selected',
            lambda r, _p: self.config.set_setting(
                RAIL_SETTING, RAIL_MODES[min(r.get_selected(), len(RAIL_MODES) - 1)]
            ),
        )
        sidebar_behavior_group.add(self.view_rail_row)

        hide_on_startup_switch = self.hide_on_startup_switch = Adw.SwitchRow()
        hide_on_startup_switch.set_title(_("Hide Sidebar on Startup"))
        hide_on_startup_switch.set_subtitle(_("Start with the sidebar collapsed"))
        hide_on_startup_switch.set_active(
            bool(self.config.get_setting('ui.sidebar_hide_on_startup', False))
        )
        hide_on_startup_switch.connect(
            'notify::active',
            lambda r, _p: self.config.set_setting('ui.sidebar_hide_on_startup', bool(r.get_active())),
        )
        sidebar_behavior_group.add(hide_on_startup_switch)

        hide_on_terminal_open_switch = Adw.SwitchRow()
        hide_on_terminal_open_switch.set_title(
            _("Hide Sidebar When a Tab Opens")
        )
        hide_on_terminal_open_switch.set_subtitle(
            _("Terminals, file managers and every other tab")
        )
        current_on_open = 'none'
        win = self.parent_window
        if win is not None and hasattr(win, '_sidebar_on_terminal_open'):
            current_on_open = win._sidebar_on_terminal_open()
        hide_on_terminal_open_switch.set_active(current_on_open == 'hide')
        hide_on_terminal_open_switch.connect(
            'notify::active', self.on_sidebar_on_terminal_open_changed)
        sidebar_behavior_group.add(hide_on_terminal_open_switch)

        show_when_no_tabs_switch = Adw.SwitchRow()
        show_when_no_tabs_switch.set_title(_("Show When No Tab Is Open"))
        show_when_no_tabs_switch.set_subtitle(_("Reveal the sidebar when returning to the welcome screen"))
        show_when_no_tabs_switch.set_active(
            bool(self.config.get_setting('ui.sidebar_show_when_no_tabs', False))
        )
        show_when_no_tabs_switch.connect(
            'notify::active',
            lambda r, _p: self.config.set_setting('ui.sidebar_show_when_no_tabs', bool(r.get_active())),
        )
        sidebar_behavior_group.add(show_when_no_tabs_switch)

        # Shown while a setting above hides the sidebar: how to get it back
        # without un-hiding it (sidebar_hover_reveal.py).
        from .sidebar_peek_preview import SidebarPeekPreview

        self.sidebar_peek_row = Adw.ActionRow()
        self.sidebar_peek_row.set_title(_("Peek at the Hidden Sidebar"))
        self.sidebar_peek_row.add_suffix(SidebarPeekPreview())
        sidebar_behavior_group.add(self.sidebar_peek_row)
        self._sidebar_hide_switches = (hide_on_startup_switch, hide_on_terminal_open_switch)
        for switch in self._sidebar_hide_switches:
            switch.connect('notify::active', lambda *_a: self._sync_sidebar_peek_row())
        self._sync_sidebar_peek_row()

        sidebar_page.add(sidebar_behavior_group)

    def _sync_sidebar_peek_row(self):
        """Show the hover-reveal hint while the sidebar is set to hide."""
        row = getattr(self, 'sidebar_peek_row', None)
        if row is None:
            return
        row.set_visible(any(s.get_active() for s in self._sidebar_hide_switches))
        row.set_subtitle(_(
            "While the sidebar is hidden, rest the pointer on the sidebar "
            "button in the header bar to float it over the terminal"
        ))

    def on_sidebar_on_terminal_open_changed(self, switch_row, _param):
        """Persist whether the sidebar hides when a tab (of any kind) opens."""
        try:
            hide = bool(switch_row.get_active())
            action = 'hide' if hide else 'none'
            self.config.set_setting('ui.sidebar_on_terminal_open', action)
            # Keep the legacy booleans consistent for any older readers.
            self.config.set_setting('ui.sidebar_hide_on_terminal_open', hide)
            self.config.set_setting('ui.sidebar_minimize_on_connect', False)
        except Exception:
            logger.debug("sidebar on-terminal-open change failed", exc_info=True)

    def _add_interface_headerbar_group(self, interface_page):
        """Add the Header Bar Buttons preferences group."""
        # Header bar button visibility
        headerbar_group = Adw.PreferencesGroup(title=_("Header Bar Buttons"))

        def _add_headerbar_switch(title, subtitle, key, default=True):
            row = Adw.SwitchRow()
            row.set_title(title)
            row.set_subtitle(subtitle)
            row.set_active(bool(self.config.get_setting(key, default)))

            def _on_toggled(r, _p, _k=key):
                self.config.set_setting(_k, bool(r.get_active()))
                if self.parent_window and hasattr(self.parent_window, 'update_headerbar_buttons'):
                    self.parent_window.update_headerbar_buttons()

            row.connect('notify::active', _on_toggled)
            headerbar_group.add(row)

        _add_headerbar_switch(
            _("Split View Button"),
            _("Show the split-view button (the grid icon that starts a split view)"),
            'ui.headerbar_show_split_view',
            default=False,
        )
        _add_headerbar_switch(
            _("Tab Overview Button"),
            _("Show the tab overview button on the tab bar"),
            'ui.headerbar_show_tab_button',
        )
        _add_headerbar_switch(
            _("Command Snippets Button"),
            _("Show the command snippets toggle button"),
            'ui.headerbar_show_commands',
            default=False,
        )
        _add_headerbar_switch(
            _("Broadcast Command Button"),
            _("Shown while an SSH terminal is open"),
            'ui.headerbar_show_broadcast',
        )
        _add_headerbar_switch(
            _("Terminal Theme Button"),
            _("Show the color-scheme button on terminal tabs"),
            'ui.headerbar_show_terminal_theme',
            default=False,
        )
        _add_headerbar_switch(
            _("Theme Menu"),
            _("Show the application theme menu beside the commands button"),
            'ui.headerbar_show_theme_toggle',
        )
        _add_headerbar_switch(
            _("Local Terminal Button"),
            _("Show the button that opens a local terminal"),
            'ui.headerbar_show_local_terminal',
        )
        _add_headerbar_switch(
            _("Transfers Button"),
            _("Show file transfers on Files tabs, and on other tabs while one runs"),
            'ui.headerbar_show_transfers',
        )

        interface_page.add(headerbar_group)

    def _build_general_preferences_page(self):
        """Build the General preferences page."""
        general_page = Adw.PreferencesPage()
        general_page.set_title(_("General"))
        general_page.set_icon_name("settings-symbolic")

        self._add_interface_language_group(general_page)
        self._add_interface_layout_group(general_page)
        self._add_interface_startup_group(general_page)
        self._add_interface_headerbar_group(general_page)
        self._add_interface_window_group(general_page)
        self._add_interface_status_bar_group(general_page)
        self._add_general_closing_group(general_page)
        return general_page

    def _build_appearance_preferences_page(self):
        """Build the Appearance preferences page."""
        appearance_page = Adw.PreferencesPage()
        appearance_page.set_title(_("Appearance"))
        appearance_page.set_icon_name("brush-monitor-symbolic")
        self._add_appearance_groups(appearance_page)
        self._add_group_appearance_group(appearance_page)
        self._add_group_preview_group(appearance_page)
        return appearance_page

    def _build_sidebar_preferences_page(self):
        """Build the Sidebar preferences page."""
        sidebar_page = Adw.PreferencesPage()
        sidebar_page.set_title(_("Sidebar"))
        sidebar_page.set_icon_name("sidebar-show-symbolic")
        self._add_sidebar_groups(sidebar_page)
        return sidebar_page


    def _build_shortcuts_preferences_page(self):
        """Build the Shortcuts preferences page."""
        # Shortcuts page with inline editor
        shortcuts_page = Adw.PreferencesPage()
        shortcuts_page.set_title(_("Shortcuts"))
        shortcuts_page.set_icon_name("preferences-desktop-keyboard-shortcuts-symbolic")

        shortcuts_intro_group = Adw.PreferencesGroup(title=_("Keyboard Shortcuts"))

        shortcuts_button_row = Adw.ActionRow()
        shortcuts_button_row.set_title(_("Shortcut Overview"))
        shortcuts_button_row.set_subtitle(_("Open the shortcuts window for a full reference"))

        shortcuts_button = Gtk.Button(label=_("Open"))
        try:
            shortcuts_button.add_css_class("flat")
        except Exception:
            pass
        shortcuts_button.set_valign(Gtk.Align.CENTER)
        shortcuts_button.connect('clicked', self.on_view_shortcuts_clicked)
        shortcuts_button_row.add_suffix(shortcuts_button)
        shortcuts_button_row.set_activatable_widget(shortcuts_button)

        self._shortcuts_row = shortcuts_button_row
        self._shortcuts_button = shortcuts_button

        shortcuts_intro_group.add(shortcuts_button_row)
        shortcuts_page.add(shortcuts_intro_group)

        try:
            self.shortcuts_editor_page = ShortcutsPreferencesPage(
                # Capture and conflict dialogs stack on the Settings window.
                parent_widget=self,
                app=self.parent_window.get_application() if self.parent_window else None,
                config=self.config,
                owner_window=self.parent_window,
            )

            groups_added = len(list(self.shortcuts_editor_page.iter_groups()))
            self.shortcuts_editor_page.create_editor_widget()

            notice_widget = getattr(
                self.shortcuts_editor_page, 'get_pass_through_notice_widget', None
            )
            if callable(notice_widget):
                notice_widget = notice_widget()
            if notice_widget is not None:
                parent = notice_widget.get_parent()
                if parent is not None:
                    remove_method = getattr(parent, 'remove', None)
                    if callable(remove_method):
                        remove_method(notice_widget)
                    else:
                        remove_child = getattr(parent, 'remove_child', None)
                        if callable(remove_child):
                            remove_child(notice_widget)

                # Create a preferences group for the notice widget
                # Adw.PreferencesGroup accepts Adw.ActionRow, so we need to wrap it
                notice_group = Adw.PreferencesGroup()

                # Try to add the widget directly first (works for some widget types)
                try:
                    notice_group.add(notice_widget)
                except (TypeError, AttributeError):
                    # If direct add fails, wrap in an ActionRow
                    # For Banner/Label widgets, we'll create a simple row
                    notice_row = Adw.ActionRow()
                    notice_row.set_activatable(False)
                    notice_row.set_selectable(False)
                    # Set the notice widget as the child of the row
                    notice_row.set_child(notice_widget)
                    notice_group.add(notice_row)

                # An empty group still takes a gap: show it with its notice.
                shown = 'revealed' if hasattr(notice_widget.props, 'revealed') else 'visible'
                notice_widget.bind_property(
                    shown, notice_group, 'visible', GObject.BindingFlags.SYNC_CREATE
                )
                shortcuts_page.add(notice_group)

            for group in self.shortcuts_editor_page.iter_groups():
                parent = group.get_parent()
                if parent is not None:
                    remove_method = getattr(parent, 'remove', None)
                    if callable(remove_method):
                        remove_method(group)
                    else:
                        remove_child = getattr(parent, 'remove_child', None)
                        if callable(remove_child):
                            remove_child(group)
                shortcuts_page.add(group)
            logger.debug(
                "Added shortcut editor widget with %d groups", groups_added
            )

            try:
                self.shortcuts_editor_page.set_pass_through_enabled(
                    getattr(self, '_pass_through_enabled', False)
                )
            except Exception:
                pass

            logger.info(f"Shortcut editor successfully added to preferences with {groups_added} groups")
        except Exception as e:
            logger.error(f"Failed to create shortcut editor: {e}", exc_info=True)
            # Add a fallback message to the shortcuts page
            fallback_group = Adw.PreferencesGroup(title=_("Shortcut Editor"))
            fallback_row = Adw.ActionRow()
            fallback_row.set_title(_("Shortcut Editor Unavailable"))
            fallback_row.set_subtitle(_("The shortcut editor could not be loaded. Please check the logs for details."))
            fallback_group.add(fallback_row)
            shortcuts_page.add(fallback_group)

        return shortcuts_page

    def _add_advanced_operation_mode_group(self, advanced_page):
        """Add the Operation Mode group to the Advanced page."""
        # Operation mode selection
        operation_group = Adw.PreferencesGroup(title=_("Operation Mode"))

        # Default mode row
        self.default_mode_row = Adw.ExpanderRow()
        self.default_mode_row.set_title(_("Default Mode"))
        self.default_mode_row.set_subtitle(
            _("SSH Pilot loads and modifies ~/.ssh/config")
        )
        self.default_mode_radio = Gtk.CheckButton()
        self._default_mode_detail_rows = []

        # Isolated mode row
        self.isolated_mode_row = Adw.ExpanderRow()
        self.isolated_mode_row.set_title(_("Isolated Mode"))
        self.isolated_mode_row.set_subtitle(
            _(
                "SSH Pilot uses its own SSH configuration, connections, "
                "folders and host keys. Saved passwords are shared."
            )
        )
        self.isolated_mode_radio = Gtk.CheckButton()
        self._isolated_mode_detail_rows = []

        # Group the radios for exclusive selection
        self.isolated_mode_radio.set_group(self.default_mode_radio)

        self.default_mode_row.add_prefix(self.default_mode_radio)
        operation_group.add(self.default_mode_row)

        self.isolated_mode_row.add_prefix(self.isolated_mode_radio)
        operation_group.add(self.isolated_mode_row)

        # The daemon reports the active mode asynchronously; start disabled
        # until that semantic state is confirmed by the client.
        self._set_operation_mode_controls_sensitive(False)
        self._set_operation_mode_radios(False)

        self.default_mode_radio.connect('toggled', self.on_operation_mode_toggled)
        self.isolated_mode_radio.connect('toggled', self.on_operation_mode_toggled)

        self._update_operation_mode_styles()
        self._request_confirmed_operation_mode()

        advanced_page.add(operation_group)

    def _populate_operation_mode_files(self, result) -> None:
        """Show the real, daemon-resolved files behind each mode. Rows stay
        collapsed by default; the detail is there when the user asks for it."""
        if not hasattr(self, "default_mode_row") or not hasattr(self, "isolated_mode_row"):
            return
        default_files = getattr(result, "default_files", None)
        isolated_files = getattr(result, "isolated_files", None)
        if default_files is not None:
            self._rebuild_operation_mode_detail_rows(
                self.default_mode_row, "_default_mode_detail_rows", default_files, is_default=True
            )
        if isolated_files is not None:
            self._rebuild_operation_mode_detail_rows(
                self.isolated_mode_row, "_isolated_mode_detail_rows", isolated_files, is_default=False
            )

    def _rebuild_operation_mode_detail_rows(
        self, expander, tracked_attr: str, files, *, is_default: bool
    ) -> None:
        for old_row in getattr(self, tracked_attr):
            expander.remove(old_row)
        rows = [
            self._operation_mode_detail_row(
                _("Configuration file"), files.root_config_path, files.root_config_exists,
            ),
            self._operation_mode_detail_row(
                _("Known hosts"),
                files.known_hosts_path,
                files.known_hosts_exists,
                extra_note=_("not managed by SSH Pilot") if is_default else None,
            ),
            self._operation_mode_detail_row(
                _("Imported hosts"), files.imported_fragment_path, files.imported_fragment_exists,
            ),
        ]
        for detail_row in rows:
            expander.add_row(detail_row)
        setattr(self, tracked_attr, rows)

    def _operation_mode_detail_row(self, title, path, exists, *, extra_note=None):
        detail_row = Adw.ActionRow()
        detail_row.set_title(title)
        detail_row.set_subtitle(self._operation_mode_file_subtitle(path, exists, extra_note=extra_note))
        return detail_row

    @staticmethod
    def _operation_mode_file_subtitle(path, exists, *, extra_note=None) -> str:
        notes = []
        if not exists:
            notes.append(_("Not created yet"))
        if extra_note:
            notes.append(extra_note)
        if not notes:
            return path
        return f"{path} — {', '.join(notes)}"

    def _request_confirmed_operation_mode(self) -> None:
        """Set the radio state only from a daemon-confirmed mode result."""
        # Preferences pages are built lazily. Reconnect can rebind an already
        # preloaded window before the Advanced page (and its radios) exists.
        # Defer the request until the page builder creates the controls.
        if not hasattr(self, "default_mode_radio") or not hasattr(
            self, "isolated_mode_radio"
        ):
            return
        owner = getattr(self, "parent_window", None)
        client = getattr(owner, "client", None)
        bridge = getattr(owner, "client_bridge", None)
        generation = getattr(owner, "_daemon_client_generation", 0)
        if client is None or bridge is None:
            self.default_mode_radio.set_sensitive(False)
            self.isolated_mode_radio.set_sensitive(False)
            return
        try:
            from .api.capabilities import Capability
            if not client.get_capabilities().supports(Capability.OPERATION_MODE):
                raise RuntimeError("operation.mode capability is unavailable")

            def _apply(result):
                if (
                    getattr(owner, "client", None) is not client
                    or getattr(owner, "_daemon_client_generation", 0) != generation
                ):
                    logger.debug("Ignoring stale Preferences operation-mode result")
                    return
                if not getattr(result, "accepted", True):
                    message = getattr(
                        result,
                        "message",
                        "The daemon could not confirm operation mode",
                    )
                    if getattr(result, "recovery_required", False):
                        if owner is not None and hasattr(owner, "_show_operation_mode_recovery"):
                            owner._show_operation_mode_recovery(message)
                    elif owner is not None and hasattr(owner, "_show_operation_mode_rejection"):
                        owner._show_operation_mode_rejection(message)
                    else:
                        self._operation_mode_unavailable(message)
                    return
                self._confirmed_operation_mode = result.active_mode
                isolated = result.active_mode.value == "isolated"
                self._set_operation_mode_radios(isolated)
                self._set_operation_mode_controls_sensitive(True)
                self._populate_operation_mode_files(result)

            bridge.submit(client.get_operation_mode, on_success=_apply,
                          on_error=lambda error: self._operation_mode_unavailable(error))
        except Exception as error:
            self._operation_mode_unavailable(error)

    def reset_operation_mode_confirmation(self) -> None:
        """Invalidate mode state after the parent swaps daemon transports."""
        self._confirmed_operation_mode = None
        self._operation_mode_request_in_flight = False
        self._set_operation_mode_controls_sensitive(False)
        self._set_operation_mode_radios(False)
        self._request_confirmed_operation_mode()

    def _operation_mode_unavailable(self, error) -> None:
        logger.warning("Operation mode state unavailable: %s", error)
        self._set_operation_mode_controls_sensitive(False)

    def _set_operation_mode_radios(self, isolated: bool) -> None:
        """Apply confirmed state without treating GTK signal feedback as input."""
        if not hasattr(self, "default_mode_radio") or not hasattr(
            self, "isolated_mode_radio"
        ):
            return
        self._suppress_operation_mode_toggle = True
        try:
            self.isolated_mode_radio.set_active(bool(isolated))
            self.default_mode_radio.set_active(not isolated)
        finally:
            self._suppress_operation_mode_toggle = False

    def _set_operation_mode_controls_sensitive(self, sensitive: bool) -> None:
        for radio in (
            getattr(self, "default_mode_radio", None),
            getattr(self, "isolated_mode_radio", None),
        ):
            setter = getattr(radio, "set_sensitive", None)
            if callable(setter):
                setter(bool(sensitive))

    def _add_advanced_graphics_group(self, advanced_page):
        """Add the Graphics group (GSK renderer) to the Advanced page."""
        from . import renderer_preference

        graphics_group = Adw.PreferencesGroup(title=_("Graphics"))
        graphics_group.set_description(
            _("Try another renderer if windows are drawn incorrectly or stay blank."))

        labels = {
            renderer_preference.AUTO: _("Automatic"),
            renderer_preference.GL: "OpenGL",
            renderer_preference.VULKAN: "Vulkan",
            renderer_preference.CAIRO: _("Software"),
        }
        self._renderer_ids = renderer_preference.choices()
        model = Gtk.StringList()
        for renderer_id in self._renderer_ids:
            model.append(labels[renderer_id])

        self.renderer_row = Adw.ComboRow()
        self.renderer_row.set_title(_("Renderer"))
        self.renderer_row.set_model(model)
        override = renderer_preference.environment_override()
        if override:
            self.renderer_row.set_subtitle(
                _("The GSK_RENDERER environment variable ({value}) overrides this setting")
                .format(value=override))
        else:
            self.renderer_row.set_subtitle(_("Takes effect after restarting SSH Pilot"))
        saved = renderer_preference.normalize(
            self.config.get_setting(renderer_preference.CONFIG_KEY, renderer_preference.AUTO))
        self.renderer_row.set_selected(
            self._renderer_ids.index(saved) if saved in self._renderer_ids else 0)
        self.renderer_row.connect('notify::selected', self.on_renderer_changed)
        graphics_group.add(self.renderer_row)

        from . import window_corners

        if window_corners.supported():
            self.rounded_corners_row = Adw.SwitchRow()
            self.rounded_corners_row.set_title(_("Rounded Window Corners"))
            self.rounded_corners_row.set_subtitle(
                _("Avoids drawing glitches in maximized and full screen windows"))
            self.rounded_corners_row.set_active(window_corners.enabled_in(self.config))
            self.rounded_corners_row.connect(
                'notify::active', self.on_rounded_corners_toggled)
            graphics_group.add(self.rounded_corners_row)

        if renderer_preference.full_redraw_supported():
            self.full_redraw_row = Adw.SwitchRow()
            self.full_redraw_row.set_title(_("Full Redraw"))
            debug_override = renderer_preference.debug_environment_override()
            if debug_override:
                self.full_redraw_row.set_subtitle(
                    _("The GSK_DEBUG environment variable ({value}) overrides this setting")
                    .format(value=debug_override))
            else:
                self.full_redraw_row.set_subtitle(
                    _("Redraws the whole window every frame. Fixes drawing glitches "
                      "but uses more power. Takes effect after restarting SSH Pilot."))
            self.full_redraw_row.set_active(bool(self.config.get_setting(
                renderer_preference.FULL_REDRAW_CONFIG_KEY, False)))
            self.full_redraw_row.connect('notify::active', self.on_full_redraw_toggled)
            graphics_group.add(self.full_redraw_row)

        advanced_page.add(graphics_group)

    def on_rounded_corners_toggled(self, row, _param):
        """Persist the rounded-corner fix and apply it to every window now."""
        from . import window_corners

        active = row.get_active()
        self.config.set_setting(window_corners.CONFIG_KEY, active)
        window_corners.set_enabled(active)

    def on_full_redraw_toggled(self, row, _param):
        """Persist Full Redraw and offer a restart (GTK reads it at startup)."""
        from . import renderer_preference

        active = row.get_active()
        if active == bool(self.config.get_setting(
                renderer_preference.FULL_REDRAW_CONFIG_KEY, False)):
            return
        self.config.set_setting(renderer_preference.FULL_REDRAW_CONFIG_KEY, active)
        logger.info("Full redraw preference set to %s", active)
        if renderer_preference.debug_environment_override():
            return
        self._prompt_restart_required(
            _("Full redraw changes the next time SSH Pilot starts."))

    def on_renderer_changed(self, combo_row, _param):
        """Persist the renderer and offer a restart (GTK picks it at startup)."""
        from . import renderer_preference

        selected = combo_row.get_selected()
        if selected >= len(self._renderer_ids):
            return
        choice = self._renderer_ids[selected]
        saved = renderer_preference.normalize(
            self.config.get_setting(renderer_preference.CONFIG_KEY, renderer_preference.AUTO))
        if choice == saved:
            return
        self.config.set_setting(renderer_preference.CONFIG_KEY, choice)
        logger.info("Renderer preference set to %r", choice)
        if renderer_preference.environment_override():
            return
        self._prompt_restart_required(
            _("The renderer changes the next time SSH Pilot starts."))

    def _add_advanced_logging_group(self, advanced_page):
        """Add the Logging group to the Advanced page."""
        # Logging group ------------------------------------------------
        logging_group = Adw.PreferencesGroup(title=_("Logging"))
        logging_group.set_description(
            _("Controls how verbose SSH Pilot is in the console and the rotated log file. "
            "The command-line flags --verbose / --quiet always override this.")
        )

        self.logging_level_row = Adw.ComboRow()
        self.logging_level_row.set_title(_("Log Level"))
        self.logging_level_row.set_subtitle(
            _("Default is concise; switch to Debug if you're filing a bug or chasing an issue")
        )
        log_levels_model = Gtk.StringList()
        log_levels_model.append("Info — concise (recommended)")
        log_levels_model.append("Debug — verbose")
        self.logging_level_row.set_model(log_levels_model)
        saved_level = str(
            self.config.get_setting('logging.level', 'info') or 'info'
        ).lower()
        self.logging_level_row.set_selected(1 if saved_level == 'debug' else 0)
        self.logging_level_row.connect(
            'notify::selected', self.on_logging_level_changed
        )
        logging_group.add(self.logging_level_row)
        advanced_page.add(logging_group)

    def _add_security_secrets_group(self, security_page):
        """Add the Secret Storage group to the Security page."""
        # Secret storage backend selection
        secrets_group = Adw.PreferencesGroup(
            title=_("Secret Storage"),
            description=_(
                "Where SSH Pilot stores passwords and key passphrases. "
                "Switching does not migrate existing secrets.\n"
                "Note: Bitwarden/Vaultwarden keep the unlocked session token in the "
                "environment while SSH Pilot runs, so other programs running as your "
                "user can read the vault until you quit."
            ),
        )
        self.secret_backend_row = Adw.ComboRow()
        self.secret_backend_row.set_title(_("Secret storage backend"))
        # The daemon owns the backend registry: only names reach the UI. Never
        # fetch it synchronously here — the first registry probe spawns keyring
        # backends and `bw login --check` (seconds), which would freeze the page
        # build. Use the controller's staged snapshot when one exists; the
        # availability probe that runs when the page is shown refines the list.
        registered = []
        self._secret_registry = None
        controller = self._resolve_secrets_controller()
        if controller is not None:
            try:
                self._secret_registry = controller.registry()
                if self._secret_registry is not None:
                    registered = [b.name for b in self._secret_registry.backends]
            except Exception:
                logger.debug("Staged secret backend registry read failed", exc_info=True)
                registered = []
        current_backend = self._secrets_current_backend(controller) or 'auto'
        if current_backend.strip().lower() == 'vaultwarden':
            current_backend = 'bitwarden'   # merged into one bw backend
        self._secret_backend_labels = {
            'libsecret': _("System keyring (libsecret)"),
            'keyring': _("System keyring"),
            'pass': _("pass (password store)"),
            'bitwarden': _("Bitwarden / Vaultwarden (bw CLI)"),
            'rbw': _("Bitwarden via rbw (agent)"),
            'keepassxc': _("KeePass database (.kdbx)"),
            'agent': _("SSH Agent Only"),
        }
        # Offer EVERY registered backend (not just the available ones). Unavailable
        # ones are labelled so the choice is honest.
        preferred_order = ['libsecret', 'keyring', 'pass', 'bitwarden', 'rbw', 'keepassxc', 'agent']
        if not registered:
            # No staged registry yet: the daemon's registered set is static, so
            # show every known backend now and let the async probe refine.
            registered = list(preferred_order)
        ordered_names = [n for n in preferred_order if n in registered]
        ordered_names += [n for n in registered if n not in preferred_order]
        self._secret_backend_ids = ['auto'] + ordered_names
        self._secret_backend_ordered = ordered_names
        # Keep an unknown saved backend visible so the UI matches the config.
        if current_backend not in self._secret_backend_ids:
            self._secret_backend_ids.append(current_backend)
            self._secret_backend_ordered = ordered_names + [current_backend]
        # Probing availability (keyring/keepassxc is_available) costs ~400ms on
        # the main thread, so show every backend without the "(unavailable)"
        # suffix now and refine off-thread once the window is up.
        available = self._registry_available_names()
        self._set_secret_backend_model(
            available if available is not None else set(self._secret_backend_ids)
        )
        try:
            current_index = self._secret_backend_ids.index(current_backend)
        except ValueError:
            current_index = 0
        self.secret_backend_row.set_selected(current_index)
        self.secret_backend_row.connect('notify::selected', self.on_secret_backend_changed)
        secrets_group.add(self.secret_backend_row)

        self.bw_status_row = Adw.ActionRow()
        self.bw_status_row.set_title(_("Bitwarden status"))
        self.bw_status_row.set_subtitle(_("Checking…"))
        self._bw_status_btn = Gtk.Button(label=_("Set up…"))
        self._bw_status_btn.set_valign(Gtk.Align.CENTER)
        self._bw_status_btn.connect('clicked', self.on_bw_setup_clicked)
        self.bw_status_row.add_suffix(self._bw_status_btn)
        self._bw_logout_btn = Gtk.Button(label=_("Log out"))
        self._bw_logout_btn.set_valign(Gtk.Align.CENTER)
        self._bw_logout_btn.add_css_class('destructive-action')
        self._bw_logout_btn.connect('clicked', self.on_bw_logout_clicked)
        self.bw_status_row.add_suffix(self._bw_logout_btn)
        secrets_group.add(self.bw_status_row)

        # rbw (github.com/doy/rbw) status + setup — only shown for the rbw backend.
        self.rbw_status_row = Adw.ActionRow()
        self.rbw_status_row.set_title(_("rbw status"))
        self.rbw_status_row.set_subtitle(_("Checking…"))
        self._rbw_status_btn = Gtk.Button(label=_("Set up…"))
        self._rbw_status_btn.set_valign(Gtk.Align.CENTER)
        self._rbw_status_btn.connect('clicked', self.on_rbw_setup_clicked)
        self.rbw_status_row.add_suffix(self._rbw_status_btn)
        self._rbw_lock_btn = Gtk.Button(label=_("Lock"))
        self._rbw_lock_btn.set_valign(Gtk.Align.CENTER)
        self._rbw_lock_btn.connect('clicked', self.on_rbw_lock_clicked)
        self.rbw_status_row.add_suffix(self._rbw_lock_btn)
        secrets_group.add(self.rbw_status_row)

        # Bitwarden CLI account/profile (BITWARDENCLI_APPDATA_DIR) — a data dir for a
        # specific account (incl. a self-hosted Vaultwarden). Empty = default account.
        # Only shown when the Bitwarden backend is selected.
        self.bw_profile_row = Adw.EntryRow(title=_("bw data directory (account/profile)"))
        self.bw_profile_row.set_text(self._secrets_config_value('bitwarden_profile', ''))
        try:
            from .platform_utils import is_flatpak
            flatpak_note = _(
                " Under Flatpak, use the host path (e.g. /home/you/.config/Bitwarden CLI) "
                "or leave empty for the host default — the app runs `bw` on the host."
            ) if is_flatpak() else ""
            self.bw_profile_row.set_tooltip_text(_(
                "Optional. Path to a `bw` data directory (BITWARDENCLI_APPDATA_DIR) for "
                "a specific account. Empty = the default account. Leave empty for a "
                "single Bitwarden account.{flatpak_note}"
            ).format(flatpak_note=flatpak_note))
        except Exception:
            pass
        browse_btn = Gtk.Button(icon_name='folder-open-symbolic')
        browse_btn.set_valign(Gtk.Align.CENTER)
        browse_btn.add_css_class('flat')
        browse_btn.set_tooltip_text(_("Choose data directory"))
        browse_btn.connect('clicked', self.on_bw_profile_browse)
        self.bw_profile_row.add_suffix(browse_btn)
        self.bw_profile_row.connect('changed', self.on_bw_profile_changed)
        secrets_group.add(self.bw_profile_row)

        # KeePass (.kdbx) database + optional key file — only shown for the KeePassXC
        # backend. The master password is typed per launch (not stored here).
        self.kdbx_db_row = Adw.EntryRow(title=_("KeePass database (.kdbx)"))
        self.kdbx_db_row.set_text(self._secrets_config_value('keepassxc_database', ''))
        kdbx_new_btn = Gtk.Button(icon_name='document-new-symbolic')
        kdbx_new_btn.set_valign(Gtk.Align.CENTER)
        kdbx_new_btn.add_css_class('flat')
        kdbx_new_btn.set_tooltip_text(_("Create new database"))
        kdbx_new_btn.connect('clicked', self.on_kdbx_create_database)
        self.kdbx_db_row.add_suffix(kdbx_new_btn)
        kdbx_db_btn = Gtk.Button(icon_name='document-open-symbolic')
        kdbx_db_btn.set_valign(Gtk.Align.CENTER)
        kdbx_db_btn.add_css_class('flat')
        kdbx_db_btn.set_tooltip_text(_("Choose database file"))
        kdbx_db_btn.connect('clicked', self.on_kdbx_database_browse)
        self.kdbx_db_row.add_suffix(kdbx_db_btn)
        self._kdbx_db_changed_id = self.kdbx_db_row.connect(
            'changed', self.on_kdbx_database_changed)
        secrets_group.add(self.kdbx_db_row)

        self.kdbx_keyfile_row = Adw.EntryRow(title=_("Key file (optional)"))
        self.kdbx_keyfile_row.set_text(self._secrets_config_value('keepassxc_keyfile', ''))
        kdbx_kf_btn = Gtk.Button(icon_name='document-open-symbolic')
        kdbx_kf_btn.set_valign(Gtk.Align.CENTER)
        kdbx_kf_btn.add_css_class('flat')
        kdbx_kf_btn.set_tooltip_text(_("Choose key file"))
        kdbx_kf_btn.connect('clicked', self.on_kdbx_keyfile_browse)
        self.kdbx_keyfile_row.add_suffix(kdbx_kf_btn)
        self.kdbx_keyfile_row.connect('changed', self.on_kdbx_keyfile_changed)
        secrets_group.add(self.kdbx_keyfile_row)

        # Idle minutes before a session-backed vault (Bitwarden/Vaultwarden)
        # re-asks for the master password. 0 = keep unlocked until app exit.
        self.secret_session_timeout_row = Adw.SpinRow.new_with_range(0, 1440, 5)
        self.secret_session_timeout_row.set_title(_("Vault lock timeout (minutes)"))
        self.secret_session_timeout_row.set_subtitle(
            _("Re-ask for the master password after this idle time. 0 = until app exits.")
        )
        self.secret_session_timeout_row.set_value(
            int(self._secrets_config_value('session_timeout', 0) or 0)
        )
        self.secret_session_timeout_row.connect(
            'notify::value', self.on_secret_session_timeout_changed
        )
        secrets_group.add(self.secret_session_timeout_row)

        # Forget a remembered master password (saved in the OS keyring via the unlock
        # dialog's "Remember" option). This is the only way to clear it once saved,
        # since auto-unlock then skips the dialog. Shown for session-backed backends.
        self.forget_master_row = Adw.ActionRow(title=_("Saved master password"))
        forget_btn = Gtk.Button(label=_("Forget"))
        forget_btn.set_valign(Gtk.Align.CENTER)
        forget_btn.add_css_class('destructive-action')
        forget_btn.connect('clicked', self.on_forget_master_password)
        self.forget_master_row.add_suffix(forget_btn)
        self._forget_master_btn = forget_btn
        secrets_group.add(self.forget_master_row)

        self.agent_no_store_row = Adw.ActionRow()
        self.agent_no_store_row.set_title(_("No secret storage"))
        self.agent_no_store_row.set_subtitle(_(
            "Passwords and passphrases are not saved by SSH Pilot. Use ssh-agent "
            "and SSH's own prompts instead."
        ))
        secrets_group.add(self.agent_no_store_row)

        # Show the bw/timeout/forget rows only when they apply to the
        # currently-selected backend. Backend probes (``bw status``, rbw, …)
        # run only when the user opens this page — not on every Settings open.
        self._update_secret_rows_visibility(current_backend, defer_status_probe=True)

        security_page.add(secrets_group)

    def _add_security_identity_group(self, security_page):
        """Add the Identity Provider group to the Security page."""

        # --- SSH identity provider (parallel to Secret Storage) ---
        identity_group = Adw.PreferencesGroup(
            title=_("SSH Identity"),
            description=_(
                "Default identity provider."
            ),
        )
        self.identity_provider_row = Adw.ComboRow()
        self.identity_provider_row.set_title(_("Default SSH agent"))
        try:
            from .identity import get_identity_manager
            _imgr = get_identity_manager()
            id_registered = _imgr.registered_providers()
            id_available = {p.name for p in _imgr.available_providers()}
        except Exception:
            id_registered = ['system-agent']
            id_available = set()
        id_labels = {'onepassword': _("1Password")}
        current_provider = str(
            self.config.get_setting('identity.provider', 'auto')
        ).strip().lower()
        # 'auto' already means the system ssh-agent, so it is not listed twice;
        # 'file-key' is per-key, not a global default. 'custom' is a free-form socket.
        id_order = [n for n in id_registered
                    if n not in ('system-agent', 'file-key')]
        self._identity_provider_ids = ['auto'] + id_order + ['custom']
        id_model = Gtk.StringList()
        id_model.append(_("Automatic (system ssh-agent)"))
        for name in id_order:
            label = id_labels.get(name, name)
            if name not in id_available:
                label = _("{provider} (unavailable)").format(provider=label)
            id_model.append(label)
        id_model.append(_("Custom socket…"))
        if current_provider not in self._identity_provider_ids:
            self._identity_provider_ids.append(current_provider)
            id_model.append(_("{provider} (unavailable)").format(
                provider=id_labels.get(current_provider, current_provider)))
        self.identity_provider_row.set_model(id_model)
        try:
            id_index = self._identity_provider_ids.index(current_provider)
        except ValueError:
            id_index = 0
        self.identity_provider_row.set_selected(id_index)
        self.identity_provider_row.connect(
            'notify::selected', self.on_identity_provider_changed)
        identity_group.add(self.identity_provider_row)

        # Custom agent socket — only shown when "Custom socket…" is selected. Written
        # as a global `Host *` IdentityAgent directive to ~/.ssh/config.
        self.identity_agent_socket_row = Adw.EntryRow(
            title=_("Custom agent socket (IdentityAgent)"))
        self.identity_agent_socket_row.set_text(
            str(self.config.get_setting('identity.agent_socket', '') or ''))
        self.identity_agent_socket_row.connect(
            'changed', self.on_identity_agent_socket_changed)
        identity_group.add(self.identity_agent_socket_row)
        self._update_identity_rows_visibility(current_provider)

        security_page.add(identity_group)

    def _build_advanced_preferences_page(self):
        """Build the Advanced preferences page."""
        advanced_page = Adw.PreferencesPage()
        advanced_page.set_title(_("Advanced"))
        advanced_page.set_icon_name("applications-system-symbolic")

        self._add_advanced_operation_mode_group(advanced_page)
        self._add_advanced_service_group(advanced_page)
        self._add_advanced_graphics_group(advanced_page)
        self._add_advanced_logging_group(advanced_page)
        return advanced_page

    def _build_security_preferences_page(self):
        """Build the Security & Credentials preferences page."""
        security_page = Adw.PreferencesPage()
        security_page.set_title(_("Security & Credentials"))
        security_page.set_icon_name("dialog-password-symbolic")

        self._add_security_secrets_group(security_page)
        self._add_security_identity_group(security_page)
        self._secrets_page_id = self._page_id("Security & Credentials")
        return security_page


    def _ssh_override_page_values(self):
        """Return the SSH override field values for the page.

        The daemon-backed controller is authoritative when injected; the page
        then reflects daemon state instead of the local config cache. Without a
        controller, or when the daemon is unavailable, disabled presentation
        placeholders are used. The local Config cache is never authoritative
        for these fields.
        """
        if self.ssh_overrides_controller is not None:
            try:
                snapshot = self.ssh_overrides_controller.load()
                return {
                    "connect_timeout": snapshot.connect_timeout,
                    "strict_host_key_checking": snapshot.strict_host_key_checking,
                    "compression": snapshot.compression,
                    "verbosity": snapshot.verbosity,
                    "debug_enabled": snapshot.debug_enabled,
                    "extra_options": tuple(snapshot.extra_options),
                    "address_family": snapshot.address_family,
                    "legacy_algorithms": snapshot.legacy_algorithms,
                }
            except Exception as error:
                logger.debug(
                    "Global SSH overrides unavailable (%s)",
                    type(error).__name__,
                )
                self._ssh_overrides_unavailable = True
                self._set_ssh_override_controls_sensitive(False)

        return dict(_UNAVAILABLE_SSH_OVERRIDE_VALUES)

    def _ssh_override_rows(self):
        """Return already-built daemon-owned SSH override rows."""
        names = (
            "connect_timeout_row",
            "strict_host_row",
            "compression_row",
            "verbosity_row",
            "debug_enabled_row",
            "extra_options_list",
            "address_family_row",
            "legacy_algorithms_row",
        )
        return tuple(
            row for name in names if (row := getattr(self, name, None)) is not None
        )

    def _set_ssh_override_controls_sensitive(self, sensitive: bool) -> None:
        for row in self._ssh_override_rows():
            setter = getattr(row, "set_sensitive", None)
            if callable(setter):
                setter(bool(sensitive))

    def mark_daemon_unavailable(self) -> None:
        """Detach stale daemon state and disable SSH override editing."""
        self.ssh_overrides_controller = None
        self._ssh_overrides_unavailable = True
        self._set_ssh_override_controls_sensitive(False)

    def set_ssh_overrides_controller(self, controller):
        """Attach the daemon SSH-overrides controller after Preferences exists.

        Preferences may be preloaded before the daemon client finishes its
        capability handshake.  In that case the SSH override page was built
        without a controller and its daemon-owned rows were intentionally
        disabled.  Rebind the controller when the client arrives and refresh
        an already-built page from the authoritative daemon snapshot.
        """
        self.ssh_overrides_controller = controller
        self._ssh_overrides_unavailable = controller is None
        if controller is None or not hasattr(self, 'connect_timeout_row'):
            return

        rows = self._ssh_override_rows()
        try:
            snapshot = controller.load()
        except Exception:
            logger.debug(
                "Global SSH overrides controller unavailable during attach",
                exc_info=True,
            )
            self._ssh_overrides_unavailable = True
            for row in rows:
                row.set_sensitive(False)
            return

        self._apply_ssh_override_values_to_rows(snapshot)
        for row in rows:
            row.set_sensitive(True)
        self._advanced_ssh_last_good_snapshot = self._snapshot_advanced_ssh_rows()

    def _optional_ssh_number_row(self, title, field, *, step, initial, value):
        """A number row with a Not-set dropdown until the user opts in.

        Stored as before: 0 means the option is not sent. The row never shows
        that 0 -- unset is the first dropdown choice -- and its range is the
        model's own, so a saved value is never clamped by the widget.
        """
        from .optional_rows import OptionalIntRow

        _lower, upper = _SSH_OVERRIDE_RANGES[field]
        row = OptionalIntRow(
            title=title,
            lower=1,
            upper=upper,
            step=step,
            initial=initial,
            dont_set_label=_("Not set"),
            custom_label=_("Set"),
        )
        row.set_value(value)
        return row

    def _build_ssh_settings_preferences_page(self):
        """Build the SSH Options preferences page."""
        ssh_settings_page = Adw.PreferencesPage()
        ssh_settings_page.set_title("SSH")
        ssh_settings_page.set_icon_name("sliders-symbolic")

        # Group description wraps fully; ActionRow subtitles ellipsize at one
        # line by default, which is too tight for this precedence note.
        help_group = Adw.PreferencesGroup()
        help_group.set_title(_("Override SSH Configuration"))
        help_group.set_description(
            _("Options you set here are added to every SSH command. "
              "They win over your SSH configuration file and over each "
              "connection's own settings.")
        )

        # Two groups, because unset means different things in each. Under
        # Overrides, unset is "Not set" in a dropdown (nothing injected).
        # Under Application Behavior a switch is the app's own feature and
        # off simply means off.
        advanced_group = Adw.PreferencesGroup(title=_("Overrides"))
        app_group = Adw.PreferencesGroup(title=_("Application Behavior"))
        reset_group = Adw.PreferencesGroup()

        values = self._ssh_override_page_values()
        dont_set_label = _("Not set")

        # Connect timeout
        self.connect_timeout_row = self._optional_ssh_number_row(
            _("Connect Timeout (s)"), 'connect_timeout', step=1, initial=30,
            value=values['connect_timeout'],
        )
        advanced_group.add(self.connect_timeout_row)

        # Keepalive: one switch with its two numbers folded underneath. When
        # on (default), SSH Pilot sends ServerAlive options so dropped links
        # are detected. Unlike the overrides around it this is a fallback: it
        # is sent only for a host whose SSH configuration (its own block, a
        # `Host *` block, an included file) sets no ServerAliveInterval.
        from .optional_rows import SwitchExpanderRow

        self.apply_default_keepalive_row = SwitchExpanderRow(title=_("Keepalive"))
        self.apply_default_keepalive_row.set_active(
            bool(self.config.get_setting('ssh.apply_default_keepalive', True))
        )
        self.keepalive_interval_row = Adw.SpinRow.new_with_range(1, 86400, 5)
        self.keepalive_interval_row.set_title(_("ServerAlive Interval (s)"))
        self.keepalive_interval_row.set_value(
            int(self.config.get_setting('ssh.default_keepalive_interval', 15) or 15)
        )
        self.keepalive_count_row = Adw.SpinRow.new_with_range(1, 100, 1)
        self.keepalive_count_row.set_title(_("ServerAlive CountMax"))
        self.keepalive_count_row.set_value(
            int(self.config.get_setting('ssh.default_keepalive_count', 3) or 3)
        )
        self.apply_default_keepalive_row.add_row(self.keepalive_interval_row)
        self.apply_default_keepalive_row.add_row(self.keepalive_count_row)
        self._sync_keepalive_subtitle()
        app_group.add(self.apply_default_keepalive_row)

        # Strict host key / Compression — Not set / OpenSSH keywords, so
        # force-yes and force-no are both possible.
        from .optional_rows import OptionalChoiceRow

        self.strict_host_row = OptionalChoiceRow(
            title=_("StrictHostKeyChecking"),
            choices=_STRICT_HOST_KEY_CHOICES,
            dont_set_label=dont_set_label,
        )
        self.strict_host_row.set_value(str(values['strict_host_key_checking']))
        advanced_group.add(self.strict_host_row)

        self.compression_row = OptionalChoiceRow(
            title=_("Compression"),
            choices=("yes", "no"),
            dont_set_label=dont_set_label,
        )
        self.compression_row.set_value(str(values['compression'] or ""))
        advanced_group.add(self.compression_row)

        # AddressFamily: the keywords say little ("inet"), so they get labels.
        self.address_family_row = OptionalChoiceRow(
            title=_("AddressFamily"),
            choices=("inet", "inet6"),
            labels=(_("IPv4 only"), _("IPv6 only")),
            dont_set_label=dont_set_label,
        )
        self.address_family_row.set_value(str(values['address_family'] or ""))
        advanced_group.add(self.address_family_row)

        # Options without a row of their own: the same keyword/value list the
        # connection dialog's Advanced tab uses. A row is saved when it is
        # finished and OpenSSH accepts it, like every other row on the page.
        from .core.settings import (
            EXTRA_OPTIONS_ADDED_NOT_REPLACED,
            EXTRA_OPTIONS_WITH_OWN_SETTING,
        )
        from .ssh_option_list import (
            OPENSSH_KEYWORDS,
            SshOptionList,
            check_ssh_option,
            options_from_strings,
        )

        extra_group = Adw.PreferencesGroup(title=_("Additional Options"))
        own_setting = _("“{keyword}” has its own setting on this page.")
        added_note = _(
            "Added to each connection's own values; it does not replace them."
        )
        self.extra_options_list = SshOptionList(
            keywords=tuple(
                name for name in OPENSSH_KEYWORDS
                if name.lower() not in EXTRA_OPTIONS_WITH_OWN_SETTING
            ),
            validate=lambda keyword, value: check_ssh_option(
                keyword, value,
                reserved=EXTRA_OPTIONS_WITH_OWN_SETTING,
                reserved_message=own_setting,
            ),
            note=lambda keyword, _value: (
                added_note
                if keyword.lower() in EXTRA_OPTIONS_ADDED_NOT_REPLACED
                else None
            ),
        )
        self.extra_options_list.set_options(
            options_from_strings(values['extra_options'])
        )
        self.extra_options_list.connect(
            'changed', lambda _list: self._on_advanced_ssh_field_changed(None, None)
        )
        extra_group.add(self.extra_options_list)

        # Connection multiplexing (ControlMaster). When on, the first
        # connection to a host opens a master socket that later connections
        # reuse (no re-handshake) — faster reconnects and chatty operations.
        self.controlmaster_row = Adw.SwitchRow()
        self.controlmaster_row.set_title(_("Enable SSH connection multiplexing"))
        self.controlmaster_row.set_active(bool(self.config.get_setting('ssh.controlmaster', False)))
        app_group.add(self.controlmaster_row)
        if is_windows():
            # OpenSSH for Windows cannot multiplex connections.
            self.controlmaster_row.set_visible(False)

        # Legacy devices: re-enable algorithms current OpenSSH has turned off.
        # It weakens what the client will agree to, so unlike the other rows
        # it says so.
        self.legacy_algorithms_row = Adw.SwitchRow()
        self.legacy_algorithms_row.set_title(_("Legacy device compatibility"))
        self.legacy_algorithms_row.set_subtitle(
            _("Allows old, weaker algorithms that some older network devices need")
        )
        self.legacy_algorithms_row.set_active(bool(values['legacy_algorithms']))
        app_group.add(self.legacy_algorithms_row)

        # SSH verbosity (-v levels)
        self.verbosity_row = self._optional_ssh_number_row(
            _("SSH Verbosity (-v)"), 'verbosity', step=1, initial=1,
            value=values['verbosity'],
        )
        app_group.add(self.verbosity_row)

        # Debug logging toggle
        self.debug_enabled_row = Adw.SwitchRow()
        self.debug_enabled_row.set_title(_("Enable SSH Debug Logging"))
        self.debug_enabled_row.set_active(bool(values['debug_enabled']))
        app_group.add(self.debug_enabled_row)


        # Reset button
        # Use Adw.ActionRow for proper spacing and layout
        reset_row = Adw.ActionRow()
        reset_row.set_title(_("Reset Advanced SSH Settings"))
        reset_row.set_subtitle(_("Restore all advanced SSH settings to their default values"))

        reset_btn = Gtk.Button.new_with_label(_("Reset"))
        reset_btn.add_css_class('destructive-action')
        reset_btn.set_valign(Gtk.Align.CENTER)
        reset_btn.connect('clicked', self.on_reset_advanced_ssh)
        reset_row.add_suffix(reset_btn)

        reset_group.add(reset_row)

        ssh_settings_page.add(help_group)
        ssh_settings_page.add(advanced_group)
        ssh_settings_page.add(extra_group)
        ssh_settings_page.add(app_group)
        ssh_settings_page.add(reset_group)

        if self.ssh_overrides_controller is None:
            # No daemon overrides service: there is no authoritative owner for
            # the semantic fields, so they stay visible but disabled
            # rather than being persisted locally.
            for row in (
                self.connect_timeout_row,
                self.strict_host_row,
                self.compression_row,
                self.verbosity_row,
                self.debug_enabled_row,
                self.extra_options_list,
                self.address_family_row,
                self.legacy_algorithms_row,
            ):
                row.set_sensitive(False)

        # Ensure shortcut overview controls reflect current state. The
        # Terminal page sets the flag; this page can be built first (Settings
        # opened straight at an SSH option), so it falls back to the setting.
        pass_through = getattr(self, '_pass_through_enabled', None)
        if pass_through is None:
            pass_through = bool(self.config.get_setting('terminal.pass_through_mode', False))
        self._set_shortcut_controls_enabled(not pass_through)

        # Every row's displayed value is a claim about what's applied. Persist
        # it the moment the user changes it instead of leaving it pending
        # until Done is pressed, so the page never shows a value that wasn't
        # actually saved.
        for row in (
            self.apply_default_keepalive_row,
            self.controlmaster_row,
            self.debug_enabled_row,
            self.legacy_algorithms_row,
        ):
            row.connect('notify::active', self._on_advanced_ssh_field_changed)
        for row in (
            self.connect_timeout_row,
            self.keepalive_interval_row,
            self.keepalive_count_row,
            self.verbosity_row,
            self.strict_host_row,
            self.compression_row,
            self.address_family_row,
        ):
            row.connect('notify::value', self._on_advanced_ssh_field_changed)

        self._advanced_ssh_last_good_snapshot = self._snapshot_advanced_ssh_rows()

        return ssh_settings_page

    def _build_file_management_preferences_page(self):
        """Build the File Management preferences page."""
        # Create File Management preferences page
        file_management_page = Adw.PreferencesPage()
        file_management_page.set_title(_("File Management"))
        file_management_page.set_icon_name("folder-symbolic")

        # File Management group
        file_manager_group = Adw.PreferencesGroup(title=_("File Manager Options"))
        file_manager_group.set_description(
            _("These preferences only affect SSH Pilot's built-in SFTP file manager.")
        )

        self.open_file_manager_externally_row = Adw.SwitchRow()
        self.open_file_manager_externally_row.set_title(_("Open File Manager in Separate Window"))
        self.open_file_manager_externally_row.set_subtitle(
            _("Show the built-in file manager in its own window instead of a tab")
        )
        self.open_file_manager_externally_row.set_active(
            bool(self.config.get_setting('file_manager.open_externally', False))
        )
        self.open_file_manager_externally_row.connect(
            'notify::active', self.on_open_file_manager_externally_changed
        )

        file_manager_group.add(self.open_file_manager_externally_row)

        self.file_manager_single_pane_row = Adw.SwitchRow()
        self.file_manager_single_pane_row.set_title(_("Start With One Pane"))
        self.file_manager_single_pane_row.set_subtitle(
            _("Hide the left pane when a file manager opens; F3 shows it")
        )
        self.file_manager_single_pane_row.set_active(
            bool(self.config.get_setting('file_manager.single_pane', False))
        )
        self.file_manager_single_pane_row.connect(
            'notify::active', self.on_file_manager_single_pane_changed
        )
        file_manager_group.add(self.file_manager_single_pane_row)

        file_manager_defaults = {}
        try:
            defaults = self.config.get_default_config()
            file_manager_defaults = defaults.get('file_manager', {}) if isinstance(defaults, dict) else {}
        except Exception:
            file_manager_defaults = {}

        file_manager_config: Dict[str, Any] = {}
        if hasattr(self.config, 'get_file_manager_config'):
            try:
                file_manager_config = self.config.get_file_manager_config() or {}
            except Exception as exc:
                logger.debug("Failed to read file manager configuration: %s", exc)
                file_manager_config = {}

        def _fm_default_int(key: str, fallback: int) -> int:
            value = fallback
            if isinstance(file_manager_defaults, dict):
                try:
                    value = int(file_manager_defaults.get(key, fallback))
                except (TypeError, ValueError):
                    value = fallback
            return value

        def _fm_config_int(key: str, fallback: int) -> int:
            if isinstance(file_manager_config, dict):
                try:
                    value = int(file_manager_config.get(key, fallback))
                except (TypeError, ValueError):
                    value = fallback
                return value
            return fallback

        concurrent_default = max(1, min(10, _fm_default_int('max_concurrent_transfers', 4)))
        concurrent_value = max(
            1, min(10, _fm_config_int('max_concurrent_transfers', concurrent_default))
        )

        self.max_concurrent_transfers_row = Adw.SpinRow.new_with_range(1, 10, 1)
        self.max_concurrent_transfers_row.set_title(_("Concurrent Transfers"))
        self.max_concurrent_transfers_row.set_subtitle(
            _("How many file transfers may run at once. Dropbear hosts still "
              "run one at a time.")
        )
        self.max_concurrent_transfers_row.set_value(concurrent_value)
        self.max_concurrent_transfers_row.connect(
            'notify::value', self.on_max_concurrent_transfers_changed
        )
        file_manager_group.add(self.max_concurrent_transfers_row)

        file_management_page.add(file_manager_group)

        terminal_panes_group = Adw.PreferencesGroup(title=_("Terminal Panes"))
        terminal_panes_group.set_description(
            _("Terminals shown below a file manager tab, each under its file pane")
        )
        self.terminal_panes_row = Adw.ComboRow()
        self.terminal_panes_row.set_title(_("Visible Terminals"))
        self.terminal_panes_row.set_subtitle(
            _("Opened with each new file manager tab; the terminal button below a pane toggles its own")
        )
        panes_model = Gtk.StringList()
        # Order matches TERMINAL_PANE_CHOICES.
        for label in (_("None"), _("Remote"), _("Local"), _("Local and Remote")):
            panes_model.append(label)
        self.terminal_panes_row.set_model(panes_model)
        current_panes = file_manager_config.get('terminal_panes')
        self.terminal_panes_row.set_selected(
            TERMINAL_PANE_CHOICES.index(current_panes)
            if current_panes in TERMINAL_PANE_CHOICES else 0
        )
        self.terminal_panes_row.connect('notify::selected', self.on_terminal_panes_changed)
        terminal_panes_group.add(self.terminal_panes_row)

        self.terminal_follows_navigation_row = Adw.SwitchRow()
        self.terminal_follows_navigation_row.set_title(_("Follow Folder Navigation"))
        self.terminal_follows_navigation_row.set_subtitle(
            _("Change the terminal's folder when you open a folder in the file pane above it")
        )
        self.terminal_follows_navigation_row.set_active(
            bool(file_manager_config.get('terminal_follows_navigation', False))
        )
        self.terminal_follows_navigation_row.connect(
            'notify::active', self.on_terminal_follows_navigation_changed
        )
        terminal_panes_group.add(self.terminal_follows_navigation_row)

        file_management_page.add(terminal_panes_group)
        return file_management_page

    def _build_updates_preferences_page(self):
        """Build the Updates preferences page."""
        # Updates page
        updates_page = Adw.PreferencesPage()
        updates_page.set_title(_("Updates"))
        updates_page.set_icon_name("software-update-available-symbolic")

        updates_group = Adw.PreferencesGroup(title=_("Update Notifications"))
        updates_group.set_description(_("Configure how SSH Pilot checks for updates"))

        # Check for updates on startup switch
        self.check_updates_switch = Adw.SwitchRow()
        self.check_updates_switch.set_title(_("Check for updates on startup"))
        self.check_updates_switch.set_subtitle(_("Automatically check for new versions when the application starts"))
        self.check_updates_switch.set_active(
            self.config.get_setting('updates.check_on_startup', True)
        )
        self.check_updates_switch.connect('notify::active', self.on_check_updates_changed)
        updates_group.add(self.check_updates_switch)

        updates_page.add(updates_group)
        return updates_page

    def setup_preferences(self):
        """Set up preferences UI with current values"""
        try:
            # Build initial page immediately; register remaining page builders lazily
            general_page = self._build_general_preferences_page()

            self.add_page_to_layout(N_("General"), "settings-symbolic", general_page)
            self.add_page_to_layout(N_("Appearance"), "brush-monitor-symbolic", self._build_appearance_preferences_page)
            self.add_page_to_layout(N_("Sidebar"), "sidebar-show-symbolic", self._build_sidebar_preferences_page)
            self.add_page_to_layout(N_("Terminal"), "utilities-terminal-symbolic", self._build_terminal_preferences_page)
            self.add_page_to_layout(N_("File Management"), "folder-symbolic", self._build_file_management_preferences_page)
            self.add_page_to_layout(N_("Shortcuts"), "preferences-desktop-keyboard-shortcuts-symbolic", self._build_shortcuts_preferences_page)
            self.add_page_to_layout(N_("SSH Options"), "sliders-symbolic", self._build_ssh_settings_preferences_page)
            self.add_page_to_layout(N_("Security & Credentials"), "dialog-password-symbolic", self._build_security_preferences_page)
            self.add_page_to_layout(N_("Updates"), "software-update-available-symbolic", self._build_updates_preferences_page)
            self.add_page_to_layout(N_("Plugins"), "application-x-addon-symbolic", self._create_plugins_page)
            self.add_page_to_layout(N_("Command Snippets"), "modifier-key-symbolic", self._create_command_blocks_page)
            self.add_page_to_layout(N_("Advanced"), "applications-system-symbolic", self._build_advanced_preferences_page)

            self._schedule_idle_page_building()
            logger.info("Preferences window initialized")
        except Exception as e:
            logger.error(f"Failed to setup preferences: {e}")

    def on_view_shortcuts_clicked(self, _button):
        """Open the standalone shortcuts window from preferences."""

        if self.parent_window and hasattr(self.parent_window, 'show_shortcuts_window'):
            try:
                self.parent_window.show_shortcuts_window()
            except Exception as exc:
                logger.error("Failed to open shortcuts window: %s", exc)

    def on_pass_through_mode_toggled(self, switch, _pspec):
        """Persist changes to the terminal pass-through preference."""
        active = bool(switch.get_active())
        self._pass_through_enabled = active
        self._set_shortcut_controls_enabled(not active)
        try:
            self.config.set_setting('terminal.pass_through_mode', active)
        except Exception as exc:
            logger.error("Failed to update pass-through mode: %s", exc)

        if hasattr(self, 'shortcuts_editor_page') and self.shortcuts_editor_page is not None:
            try:
                self.shortcuts_editor_page.set_pass_through_enabled(active)
            except Exception as exc:
                logger.debug("Failed to propagate pass-through state to shortcut editor: %s", exc)

    def _resolve_secrets_controller(self):
        """The daemon-backed secrets controller reachable from this page, or ``None``.

        The controller lives on the main window that owns this Settings window. Never falls back to ``secret_storage``.
        """
        controller = getattr(self, 'parent_window', None)
        if controller is not None:
            controller = getattr(controller, 'secrets_controller', None)
            if controller is not None:
                return controller
        try:
            return getattr(self.parent_window, 'secrets_controller', None)
        except Exception:
            return None

    def _secrets_config_value(self, key, default=None):
        """Read one daemon-owned ``secrets.*`` value through the controller snapshot.

        Presentation-only read; the daemon owns mutations.
        """
        controller = self._resolve_secrets_controller()
        if controller is not None:
            try:
                configuration = controller.configuration()
                if configuration is None:
                    configuration = controller.load_configuration()
                value = getattr(configuration, key, None)
                if value is not None:
                    return value
            except Exception:
                logger.debug("Secret configuration read failed: %s", key, exc_info=True)
        return default

    def _secrets_current_backend(self, controller=None):
        """The daemon-owned selected backend name (fallback to config read for
        presentation when the daemon is unreachable)."""
        controller = controller or self._resolve_secrets_controller()
        if controller is not None:
            try:
                configuration = controller.configuration()
                if configuration is None:
                    configuration = controller.load_configuration()
                value = getattr(configuration, 'backend', None)
                if value:
                    return str(value)
            except Exception:
                logger.debug("Secret backend selection read failed", exc_info=True)
        return str(self.config.get_setting('secrets.backend', 'auto') or 'auto')

    def _registry_available_names(self):
        """Names of backends the daemon reports available, or ``None`` on failure."""
        registry = getattr(self, '_secret_registry', None)
        if registry is None:
            return None
        try:
            return {b.name for b in registry.backends if getattr(b, 'available', False)}
        except Exception:
            return None

    def _registry_session_backed(self, name):
        """Whether the named backend has a lock lifecycle (daemon registry)."""
        registry = getattr(self, '_secret_registry', None)
        if registry is not None:
            try:
                for backend in registry.backends:
                    if backend.name == (name or '').strip().lower():
                        return bool(getattr(backend, 'session_backed', False))
            except Exception:
                pass
        return name == 'bitwarden'

    def _current_secret_backend_name(self):
        try:
            index = self.secret_backend_row.get_selected()
            ids = getattr(self, '_secret_backend_ids', ['auto'])
            return ids[index] if 0 <= index < len(ids) else 'auto'
        except Exception:
            return self._secrets_current_backend() or 'auto'

    def _schedule_bitwarden_ui_refresh(self):
        """Probe Bitwarden readiness once on idle (avoid blocking Settings)."""
        if self._bw_ui_refresh_id is not None:
            return
        self._bw_ui_refresh_id = GLib.idle_add(self._refresh_bitwarden_ui_idle)

    def _refresh_bitwarden_ui_idle(self):
        self._bw_ui_refresh_id = None
        try:
            if self._current_secret_backend_name() == 'bitwarden':
                self._probe_bitwarden_async()
        except Exception as exc:
            logger.debug("Deferred Bitwarden UI refresh failed: %s", exc)
        return False

    def _set_secret_backend_model(self, available):
        """(Re)build the secret-backend combo model, labelling backends not in
        *available* as unavailable. Preserves the current selection index."""
        row = getattr(self, 'secret_backend_row', None)
        if row is None:
            return
        labels = getattr(self, '_secret_backend_labels', {})
        selected = row.get_selected()
        model = Gtk.StringList()
        model.append(_("Automatic"))
        for name in getattr(self, '_secret_backend_ordered', []):
            label = labels.get(name, name)
            if name not in available:
                label = _("{backend} (unavailable)").format(backend=label)
            model.append(label)
        self._secret_backend_selection_sync = True
        try:
            row.set_model(model)
            try:
                row.set_selected(selected)
            except Exception:
                pass
        finally:
            self._secret_backend_selection_sync = False

    def _refresh_secret_backend_availability(self):
        """Refresh backend availability from the daemon registry (off-thread) and
        refine the combo labels once done, keeping Settings responsive."""
        controller = self._resolve_secrets_controller()
        if controller is None:
            return

        def worker():
            registry = None
            available = None
            try:
                registry = controller.load_registry()
                self._secret_registry = registry
                available = {b.name for b in registry.backends
                             if getattr(b, 'available', False)}
            except Exception:
                available = None
            if available is not None:
                names = [b.name for b in registry.backends]
                GLib.idle_add(
                    lambda: (self._apply_registry_probe(names, available), False)[1]
                )

        threading.Thread(target=worker, daemon=True).start()

    def _apply_registry_probe(self, names, available):
        """Apply an async registry probe: reconcile the combo's backend list with
        the daemon's registry (the page may have been built from the fallback
        name set), then refresh the "(unavailable)" labels."""
        ordered = getattr(self, '_secret_backend_ordered', [])
        if set(names) != set(ordered):
            # The build used fallback names and the registry disagrees — rebuild
            # the id/order lists, keeping the current selection by name.
            current = self._current_secret_backend_name()
            preferred_order = ['libsecret', 'keyring', 'pass', 'bitwarden', 'rbw', 'keepassxc', 'agent']
            ordered = [n for n in preferred_order if n in names]
            ordered += [n for n in names if n not in preferred_order]
            ids = ['auto'] + ordered
            if current not in ids:
                ids.append(current)
                ordered = ordered + [current]
            self._secret_backend_ids = ids
            self._secret_backend_ordered = ordered
            self._set_secret_backend_model(available)
            self._secret_backend_selection_sync = True
            try:
                self.secret_backend_row.set_selected(ids.index(current))
            except Exception:
                pass
            finally:
                self._secret_backend_selection_sync = False
        else:
            self._set_secret_backend_model(available)
        return False

    def _probe_bitwarden_async(self):
        """Probe Bitwarden readiness on a worker thread, then update the status row.

        The daemon owns ``bw``; keeping the RPC off the main thread stops Settings
        from freezing. The logout button is only shown once a probe completes, so
        there is never an in-flight probe racing a state-changing action.
        """
        if self._bw_probe_in_flight:
            return
        self._bw_probe_in_flight = True
        self._apply_bitwarden_status_row(pending=True)
        controller = self._resolve_secrets_controller()

        def worker():
            try:
                from .bitwarden_setup import probe_bitwarden_status
                status = probe_bitwarden_status(controller)
            except Exception:
                status = None
            GLib.idle_add(lambda: (self._on_bitwarden_probe_done(status), False)[1])

        threading.Thread(target=worker, daemon=True).start()

    def _on_bitwarden_probe_done(self, status):
        self._bw_probe_in_flight = False
        try:
            if self._current_secret_backend_name() == 'bitwarden':
                self._apply_bitwarden_status_row(status)
        except Exception:
            logger.debug("Bitwarden status apply failed", exc_info=True)
        return False

    def _on_preferences_map(self, *_args):
        """Probe secret backends when Settings is shown on the Security page."""
        self._sync_split_show_content()
        if self._is_secrets_page_visible():
            self._ensure_secrets_page_probes()

    def _is_secrets_page_visible(self) -> bool:
        page_id = getattr(self, '_secrets_page_id', None)
        if not page_id:
            return False
        stack = getattr(self, 'content_stack', None)
        if stack is None:
            return False
        try:
            return stack.get_visible_child_name() == page_id
        except Exception:
            return False

    def _ensure_secrets_page_probes(self):
        """Run secret-backend availability + status probes once per Settings window.

        Deferred until the user opens Security & Credentials so opening Settings
        for other pages does not query vaults or show unlock/setup dialogs."""
        if getattr(self, '_secrets_page_probes_done', False):
            return
        self._secrets_page_probes_done = True
        self._refresh_secret_backend_availability()
        try:
            name = self._current_secret_backend_name()
            self._update_secret_rows_visibility(name, defer_status_probe=False)
        except Exception as exc:
            logger.debug("Deferred secret page probes failed: %s", exc)

    # -- rbw status row -----------------------------------------------------

    def _rbw_status_text(self, status=None, *, pending=False):
        """Status line for the rbw status row."""
        if pending or status is None:
            return _("Checking rbw status…")
        if not status.cli_installed:
            return _("The “rbw” command was not found.")
        if status.is_ready:
            return _("Configured and unlocked as {email}.").format(
                email=status.email or _("your account"))
        if not status.configured:
            return _("Installed but no account configured.")
        return _("Configured but the vault is locked.")

    def _apply_rbw_status_row(self, status=None, *, pending=False):
        """Update the rbw status row (message + action button labels)."""
        if not hasattr(self, 'rbw_status_row'):
            return
        self.rbw_status_row.set_subtitle(self._rbw_status_text(status, pending=pending))
        action_btn = getattr(self, '_rbw_status_btn', None)
        lock_btn = getattr(self, '_rbw_lock_btn', None)
        if pending or status is None:
            if action_btn is not None:
                action_btn.set_visible(False)
            if lock_btn is not None:
                lock_btn.set_visible(False)
            return
        if lock_btn is not None:
            lock_btn.set_visible(bool(status.unlocked))
        if action_btn is not None:
            action_btn.set_visible(not status.is_ready)
            action_btn.set_label(
                _("Set up…") if not status.configured else _("Unlock…"))

    def _probe_rbw_async(self):
        """Probe rbw readiness off the main thread, then fill in the status row."""
        if getattr(self, '_rbw_probe_in_flight', False):
            return
        self._rbw_probe_in_flight = True
        self._apply_rbw_status_row(pending=True)
        controller = self._resolve_secrets_controller()

        def worker():
            try:
                from .rbw_setup import probe_rbw_status
                status = probe_rbw_status(controller)
            except Exception:
                status = None
            GLib.idle_add(lambda: (self._on_rbw_probe_done(status), False)[1])

        threading.Thread(target=worker, daemon=True).start()

    def _on_rbw_probe_done(self, status):
        self._rbw_probe_in_flight = False
        try:
            if self._current_secret_backend_name() == 'rbw':
                self._apply_rbw_status_row(status)
        except Exception:
            logger.debug("rbw status apply failed", exc_info=True)
        return False

    def on_rbw_setup_clicked(self, _button):
        """Run the rbw configure / sign-in / unlock flow."""
        try:
            from .rbw_setup import run_rbw_setup

            def _done(_success):
                self._probe_rbw_async()

            run_rbw_setup(self, on_done=_done)
        except Exception as exc:
            logger.error("rbw setup failed: %s", exc)

    def on_rbw_lock_clicked(self, _button):
        """Lock the rbw agent through the daemon (``rbw lock``) off the main thread."""
        btn = getattr(self, '_rbw_lock_btn', None)
        if btn is not None:
            btn.set_sensitive(False)
        controller = self._resolve_secrets_controller()

        def worker():
            if controller is not None:
                try:
                    controller.rbw_lock()
                except Exception:
                    logger.debug("rbw lock failed", exc_info=True)
            GLib.idle_add(lambda: (self._after_rbw_lock(), False)[1])

        threading.Thread(target=worker, daemon=True).start()

    def _after_rbw_lock(self):
        btn = getattr(self, '_rbw_lock_btn', None)
        if btn is not None:
            btn.set_sensitive(True)
        self._probe_rbw_async()
        return False

    def _bitwarden_status_text(self, status=None, *, pending=False):
        """Status line for the Bitwarden status row."""
        if pending or status is None:
            return _("Checking Bitwarden status…")
        try:
            from .platform_utils import get_managed_bw_cli_path, resolve_bw_cli_path
            cli_path = resolve_bw_cli_path()
            install_path = get_managed_bw_cli_path()
        except Exception:
            cli_path = None
            install_path = None
        if not status.cli_installed:
            if install_path:
                return _(
                    "The “bw” command was not found.\n\n"
                    "SSH Pilot installs the CLI to:\n    {path}"
                ).format(path=install_path)
            return _("The “bw” command was not found.")
        path_line = ""
        if cli_path:
            path_line = "\n\n" + _("Using: {path}").format(path=cli_path)
        if status.is_ready:
            return _("Signed in and vault unlocked.{path}").format(path=path_line)
        if status.needs_login:
            return _("CLI found but you are not signed in.{path}").format(path=path_line)
        return _("CLI found but the vault is locked.{path}").format(path=path_line)

    def _apply_bitwarden_status_row(self, status=None, *, pending=False):
        """Update the Bitwarden status row (message + optional action buttons)."""
        if not hasattr(self, 'bw_status_row'):
            return
        self.bw_status_row.set_subtitle(
            self._bitwarden_status_text(status, pending=pending)
        )
        action_btn = getattr(self, '_bw_status_btn', None)
        logout_btn = getattr(self, '_bw_logout_btn', None)
        if action_btn is None and logout_btn is None:
            return
        if pending or status is None:
            if action_btn is not None:
                action_btn.set_visible(False)
            if logout_btn is not None:
                logout_btn.set_visible(False)
            return
        signed_in = status.cli_installed and not status.needs_login
        if logout_btn is not None:
            logout_btn.set_visible(signed_in)
        if action_btn is None:
            return
        if status.is_ready:
            action_btn.set_visible(False)
            return
        action_btn.set_visible(True)
        if not status.cli_installed:
            action_btn.set_label(_("Set up…"))
        elif status.needs_login:
            action_btn.set_label(_("Sign in…"))
        else:
            action_btn.set_label(_("Unlock…"))

    def _update_secret_rows_visibility(self, name, *, defer_status_probe=False):
        """Show the bw data-directory row only for the Bitwarden backend, and the
        session-timeout row only for session-backed backends."""
        try:
            name = (name or 'auto').strip().lower()
            session = False
            try:
                session = self._registry_session_backed(name)
            except Exception:
                session = name == 'bitwarden'
            if hasattr(self, 'bw_profile_row'):
                self.bw_profile_row.set_visible(name == 'bitwarden')
            if hasattr(self, 'bw_status_row'):
                self.bw_status_row.set_visible(name == 'bitwarden')
            if name == 'bitwarden':
                # Probe readiness off the main thread: ``bw status`` spawns a slow
                # Node process (1-3s) whenever the vault is locked or signed out, so
                # running it here would freeze Settings and can trip GNOME's
                # force-quit dialog after actions like logout. Show "Checking…" now
                # and fill the row in when the probe returns. ``defer_status_probe``
                # leaves the actual probe until the Security page is opened.
                self._apply_bitwarden_status_row(pending=True)
                if not defer_status_probe:
                    self._probe_bitwarden_async()
            if hasattr(self, 'rbw_status_row'):
                self.rbw_status_row.set_visible(name == 'rbw')
                if name == 'rbw':
                    self._apply_rbw_status_row(pending=True)
                    if not defer_status_probe:
                        self._probe_rbw_async()
            for attr in ('kdbx_db_row', 'kdbx_keyfile_row'):
                if hasattr(self, attr):
                    getattr(self, attr).set_visible(name == 'keepassxc')
            if hasattr(self, 'secret_session_timeout_row'):
                # rbw-agent has its own ``lock_timeout`` config; sshPilot's idle
                # timeout applies to in-process session vaults (bw / kdbx).
                self.secret_session_timeout_row.set_visible(session and name != 'rbw')
            if hasattr(self, 'forget_master_row'):
                self.forget_master_row.set_visible(session)
                self._refresh_forget_master_row()
            if hasattr(self, 'agent_no_store_row'):
                self.agent_no_store_row.set_visible(name == 'agent')
            if hasattr(self, 'secret_backend_row'):
                if name == 'agent':
                    hint = _(
                        "Credentials are not persisted — ssh-agent and SSH handle "
                        "authentication."
                    )
                elif name == 'bitwarden':
                    hint = _("Uses the bw CLI. See bitwarden.com/help/cli.")
                elif name == 'rbw':
                    hint = _("Uses the rbw CLI + agent. github.com/doy/rbw")
                else:
                    hint = ""
                try:
                    self.secret_backend_row.set_subtitle(hint)
                except Exception:
                    pass
        except Exception as exc:
            logger.debug("Failed to update secret rows visibility: %s", exc)

    def _refresh_forget_master_row(self):
        """Reflect whether a master password is currently saved (daemon-owned).

        The state query is a daemon RPC, so it runs on a worker thread: the
        controller rejects overlapping guarded operations, and the backend
        availability probe that runs when this page opens can hold the
        controller for seconds — a synchronous call here would both freeze
        Settings and lose that race. A refresh requested while one is in
        flight is coalesced and re-run once the in-flight one applies.
        """
        if not hasattr(self, 'forget_master_row'):
            return
        controller = self._resolve_secrets_controller()
        if controller is None:
            self._apply_forget_master_row(False)
            return
        if getattr(self, '_forget_master_probe_in_flight', False):
            self._forget_master_probe_pending = True
            return
        self._forget_master_probe_in_flight = True

        def worker():
            saved = None
            for _attempt in range(40):
                try:
                    state = controller.load_state()
                    saved = bool(getattr(state, 'remember_in_keyring', False))
                    break
                except RuntimeError:
                    # Another guarded op (e.g. the availability probe) holds the
                    # controller; wait it out off the main thread.
                    time.sleep(0.25)
                except Exception:
                    logger.debug("remembered-master state query failed", exc_info=True)
                    break
            GLib.idle_add(self._apply_forget_master_row, saved)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_forget_master_row(self, saved):
        """Apply a remembered-master query result to the row (main thread)."""
        self._forget_master_probe_in_flight = False
        if getattr(self, '_forget_master_probe_pending', False):
            self._forget_master_probe_pending = False
            self._refresh_forget_master_row()
            return False
        if saved is None:
            # The query never succeeded; leave the row untouched rather than
            # showing a wrong "Not saved" state.
            return False
        if hasattr(self, 'forget_master_row'):
            self.forget_master_row.set_subtitle(
                _("Remembered in your system keyring.") if saved
                else _("Not saved. Use “Remember master password” when unlocking.")
            )
        if hasattr(self, '_forget_master_btn'):
            self._forget_master_btn.set_sensitive(saved)
        return False

    def on_forget_master_password(self, _button):
        """Delete the remembered master password from the OS keyring (daemon-owned)."""
        controller = self._resolve_secrets_controller()
        if controller is not None:
            try:
                controller.forget_master_password()
                logger.info("Forgot saved vault master password")
            except Exception:
                logger.debug("Failed to forget master password", exc_info=True)
        self._refresh_forget_master_row()

    def on_secret_backend_changed(self, combo, _pspec):
        """Apply the selected secret storage backend through the daemon (revision-checked)."""
        if getattr(self, '_secret_backend_selection_sync', False):
            return
        controller = self._resolve_secrets_controller()
        if controller is None:
            logger.error("Secret storage backend change skipped: no daemon controller")
            return
        try:
            index = combo.get_selected()
            ids = getattr(self, '_secret_backend_ids', ['auto'])
            name = ids[index] if 0 <= index < len(ids) else 'auto'
            # The daemon owns the selection; the controller stages the revision it
            # last observed so a concurrent change can never be silently overwritten.
            try:
                controller.load_configuration()
            except Exception:
                logger.debug("Secret configuration preload failed", exc_info=True)
            try:
                controller.update_selection(name)
            except Exception as exc:
                logger.error("Secret storage backend update failed: %s", exc)
                self._set_secret_backend_model(
                    self._registry_available_names()
                    if self._registry_available_names() is not None
                    else set(self._secret_backend_ids)
                )
                return
            # Checked before _update_secret_rows_visibility(), which refreshes the
            # "Forget" row on its own background thread (_refresh_forget_master_row):
            # that thread's controller.load_state() call would otherwise race this
            # one on the same guarded controller, and the loser's RuntimeError(
            # "a secret backend operation is already in progress") was silently
            # swallowed as "no unlock needed" — skipping the unlock prompt on a
            # backend that actually needed it, on nearly every switch.
            needs_unlock = (
                name not in ('bitwarden', 'rbw')
                and self._selected_needs_unlock_from_state()
            )
            self._update_secret_rows_visibility(name)
            logger.info("Secret storage backend set to: %s", name)

            def _done(success):
                logger.info("Secret backend setup/unlock %s",
                            "succeeded" if success else "not completed")
                if name in ('bitwarden', 'rbw'):
                    try:
                        self._update_secret_rows_visibility(name)
                    except Exception:
                        logger.debug("Failed to refresh secret backend rows", exc_info=True)

            if name == 'bitwarden':
                self._setup_bitwarden_backend_async(_done)
                return
            if name == 'rbw':
                # Install/config wizard; locked vaults then use the same GTK
                # master-password dialog (with Remember) as Bitwarden/KeePass.
                from .rbw_setup import ensure_rbw_ready
                ensure_rbw_ready(self, _done)
                return
            # A session-backed backend must be unlocked before it can store/read.
            if needs_unlock:
                try:
                    from .secret_unlock_dialog import prompt_unlock

                    prompt_unlock(self, on_done=_done)
                except Exception as exc:
                    logger.error("Failed to prompt secret backend unlock: %s", exc)
        except Exception as exc:
            logger.error("Failed to update secret storage backend: %s", exc)

    def _selected_needs_unlock_from_state(self):
        """Whether the daemon reports the selected backend needs unlocking.

        Runs synchronously on the main thread, so this is a short, bounded
        retry (not the 10s background-thread one in
        _refresh_forget_master_row) — just enough to ride out a controller
        already held by an unrelated concurrent probe (e.g. the page-open
        Bitwarden/rbw availability check) without freezing the UI for long.
        Silently returning False here (the old behavior on any exception)
        meant a backend that genuinely needed unlocking looked unlocked,
        and the unlock prompt was skipped.
        """
        controller = self._resolve_secrets_controller()
        if controller is None:
            return False
        for attempt in range(8):
            try:
                state = controller.load_state()
                return bool(getattr(state, 'needs_unlock', False))
            except RuntimeError:
                if attempt < 7:
                    time.sleep(0.15)
                    continue
                logger.debug("secret backend state query still busy", exc_info=True)
                return False
            except Exception:
                logger.debug("secret backend state query failed", exc_info=True)
                return False
        return False

    def _setup_bitwarden_backend_async(self, on_done):
        """Probe Bitwarden off the main thread, then unlock or run setup as needed."""
        from .bitwarden_setup import progress_dialog
        _set_status, close = progress_dialog(
            self, _("Bitwarden"), _("Checking Bitwarden…"),
        )
        controller = self._resolve_secrets_controller()

        def worker():
            try:
                from .bitwarden_setup import probe_bitwarden_status
                status = probe_bitwarden_status(controller, force_refresh=True)
            except Exception:
                status = None
            GLib.idle_add(lambda: (
                self._after_bitwarden_setup_probe(status, on_done, close),
                False,
            )[1])

        threading.Thread(target=worker, daemon=True).start()

    def _after_bitwarden_setup_probe(self, status, on_done, close):
        close()
        from .bitwarden_setup import run_bitwarden_setup
        if status is not None and status.is_ready:
            on_done(True)   # already ready — just refresh the rows
            return
        # Signed in but locked → unlock only; otherwise run the full setup wizard.
        if (
            status is not None
            and status.cli_installed
            and not status.needs_login
            and self._selected_needs_unlock_from_state()
        ):
            try:
                from .secret_unlock_dialog import prompt_unlock
                prompt_unlock(self, on_done=on_done)
                return
            except Exception:
                logger.debug("Bitwarden unlock prompt failed", exc_info=True)
        run_bitwarden_setup(self, on_done=on_done)

    def _update_identity_rows_visibility(self, name):
        """Show the custom-socket row only when the 'custom' agent is selected."""
        try:
            if hasattr(self, 'identity_agent_socket_row'):
                self.identity_agent_socket_row.set_visible(
                    (name or '').strip().lower() == 'custom')
        except Exception as exc:
            logger.debug("Failed to update identity rows visibility: %s", exc)

    def _write_identity_agent_block(self):
        """Reconcile the managed `Host *` IdentityAgent block in ~/.ssh/config with the
        current selection (the identity manager resolves the socket; system/auto removes
        the block)."""
        try:
            from .identity import get_identity_manager
            directives = dict(get_identity_manager().selected_config_directives())
            socket = directives.get('IdentityAgent')
            cm = getattr(self.parent_window, 'connection_manager', None)
            if cm is not None and hasattr(cm, 'apply_global_identity_agent'):
                cm.apply_global_identity_agent(socket)
        except Exception as exc:
            logger.error("Failed to write managed IdentityAgent block: %s", exc)

    def on_identity_provider_changed(self, combo, _pspec):
        """Persist the selected default SSH agent and apply it live — writing/removing the
        managed `Host *` IdentityAgent block for fixed-socket agents."""
        try:
            index = combo.get_selected()
            ids = getattr(self, '_identity_provider_ids', ['auto'])
            name = ids[index] if 0 <= index < len(ids) else 'auto'
            self.config.set_setting('identity.provider', name)
            os.environ['SSHPILOT_IDENTITY_PROVIDER'] = name
            try:
                from .identity import get_identity_manager
                get_identity_manager().set_selected(name)
            except Exception:
                pass
            self._update_identity_rows_visibility(name)
            self._write_identity_agent_block()
            logger.info("Default SSH agent set to: %s", name)
        except Exception as exc:
            logger.error("Failed to update default SSH agent: %s", exc)

    def on_identity_agent_socket_changed(self, row):
        """Persist and propagate the custom agent socket; if 'custom' is selected, rewrite
        the managed IdentityAgent block."""
        try:
            socket = (row.get_text() or '').strip()
            self.config.set_setting('identity.agent_socket', socket)
            if socket:
                os.environ['SSHPILOT_IDENTITY_AGENT_SOCKET'] = socket
            else:
                os.environ.pop('SSHPILOT_IDENTITY_AGENT_SOCKET', None)
            selected = str(self.config.get_setting('identity.provider', 'auto')).strip().lower()
            if selected == 'custom':
                self._write_identity_agent_block()
        except Exception as exc:
            logger.error("Failed to update custom agent socket: %s", exc)

    def on_bw_setup_clicked(self, _button):
        """Run the Bitwarden CLI install / sign-in / unlock wizard."""
        try:
            from .bitwarden_setup import run_bitwarden_setup

            def _done(success):
                logger.info("Bitwarden setup %s",
                            "completed" if success else "not completed")
                try:
                    from .bitwarden_setup import invalidate_bitwarden_status_cache
                    invalidate_bitwarden_status_cache()
                    self._update_secret_rows_visibility('bitwarden')
                except Exception:
                    logger.debug("Failed to refresh Bitwarden rows after setup", exc_info=True)
                if success:
                    self._refresh_forget_master_row()

            run_bitwarden_setup(self, on_done=_done)
        except Exception as exc:
            logger.error("Bitwarden setup failed: %s", exc)

    def on_bw_logout_clicked(self, _button):
        """Sign out of Bitwarden through the daemon (``bw logout``) off the main thread."""
        controller = self._resolve_secrets_controller()
        if controller is None:
            return
        try:
            from .bitwarden_setup import invalidate_bitwarden_status_cache, progress_dialog

            logout_btn = getattr(self, '_bw_logout_btn', None)
            if logout_btn is not None:
                logout_btn.set_sensitive(False)

            cancelled = {"v": False}

            def _cancel():
                cancelled["v"] = True

            _set_status, close = progress_dialog(
                self, _("Bitwarden"), _("Signing out of Bitwarden…"), on_cancel=_cancel,
            )

            def worker():
                ok = False
                if not cancelled["v"]:
                    try:
                        # The daemon owns ``bw logout``; a completed RPC is success.
                        controller.bitwarden_logout()
                        ok = True
                    except Exception:
                        logger.debug("Bitwarden logout failed", exc_info=True)
                GLib.idle_add(lambda: (_after_logout(ok), False)[1])

            def _after_logout(ok):
                close()
                if logout_btn is not None:
                    logout_btn.set_sensitive(True)
                if cancelled["v"]:
                    return
                if not ok:
                    dlg = Adw.MessageDialog(
                        transient_for=self._dialog_parent(), modal=True,
                        heading=_("Log out failed"),
                        body=_(
                            "Could not sign out of Bitwarden. "
                            "Try running “bw logout” in a terminal."
                        ),
                    )
                    dlg.add_response('ok', _('OK'))
                    dlg.present()
                    return
                invalidate_bitwarden_status_cache()
                self._update_secret_rows_visibility('bitwarden')
                logger.info("Signed out of Bitwarden")

            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            logger.error("Bitwarden logout failed: %s", exc)
            logout_btn = getattr(self, '_bw_logout_btn', None)
            if logout_btn is not None:
                logout_btn.set_sensitive(True)

    def on_bw_profile_changed(self, row):
        """Persist the Bitwarden CLI data dir (account/profile) through the daemon.
        Changing the account re-locks the vault so a stale session can't leak across
        accounts."""
        controller = self._resolve_secrets_controller()
        if controller is None:
            logger.error("bw profile change skipped: no daemon controller")
            return
        try:
            profile = (row.get_text() or '').strip()
            try:
                controller.update_configuration({'bitwarden_profile': profile})
            except Exception as exc:
                logger.error("Failed to persist bw profile: %s", exc)
                return
            # Account changed → drop any cached session/items for the old account.
            try:
                controller.lock()
            except Exception:
                pass
        except Exception as exc:
            logger.error("Failed to update bw profile: %s", exc)

    def on_bw_profile_browse(self, _button):
        """Folder chooser for the bw data directory."""
        try:
            dialog = Gtk.FileDialog()
            dialog.set_title(_("Choose bw data directory"))

            def _picked(dlg, result):
                try:
                    folder = dlg.select_folder_finish(result)
                    if folder is not None and hasattr(self, 'bw_profile_row'):
                        self.bw_profile_row.set_text(folder.get_path() or '')
                except Exception:
                    pass  # user cancelled / no selection

            dialog.select_folder(self._dialog_parent(), None, _picked)
        except Exception as exc:
            logger.debug("bw profile browse failed: %s", exc)

    def _relock_selected_session_backend(self):
        controller = self._resolve_secrets_controller()
        if controller is None:
            return
        try:
            controller.lock()
        except Exception:
            pass

    def on_kdbx_database_changed(self, row):
        """Persist the KeePass database path through the daemon; re-lock on change."""
        controller = self._resolve_secrets_controller()
        if controller is None:
            logger.error("KeePass database change skipped: no daemon controller")
            return
        try:
            path = (row.get_text() or '').strip()
            try:
                controller.update_configuration({'keepassxc_database': path})
            except Exception as exc:
                logger.error("Failed to persist KeePass database path: %s", exc)
                return
            self._relock_selected_session_backend()
        except Exception as exc:
            logger.error("Failed to update KeePass database path: %s", exc)

    def on_kdbx_keyfile_changed(self, row):
        """Persist the KeePass key file path through the daemon; re-lock on change."""
        controller = self._resolve_secrets_controller()
        if controller is None:
            logger.error("KeePass key file change skipped: no daemon controller")
            return
        try:
            path = (row.get_text() or '').strip()
            try:
                controller.update_configuration({'keepassxc_keyfile': path})
            except Exception as exc:
                logger.error("Failed to persist KeePass key file path: %s", exc)
                return
            self._relock_selected_session_backend()
        except Exception as exc:
            logger.error("Failed to update KeePass key file path: %s", exc)

    def _kdbx_file_browse(self, title, row_attr):
        try:
            dialog = Gtk.FileDialog()
            dialog.set_title(title)

            def _picked(dlg, result):
                try:
                    f = dlg.open_finish(result)
                    if f is not None and hasattr(self, row_attr):
                        getattr(self, row_attr).set_text(f.get_path() or '')
                except Exception:
                    pass  # cancelled / no selection

            dialog.open(self._dialog_parent(), None, _picked)
        except Exception as exc:
            logger.debug("KDBX file browse failed: %s", exc)

    def on_kdbx_database_browse(self, _button):
        self._kdbx_file_browse(_("Choose KeePass database"), 'kdbx_db_row')

    def on_kdbx_keyfile_browse(self, _button):
        self._kdbx_file_browse(_("Choose key file"), 'kdbx_keyfile_row')

    def _kdbx_message(self, heading, body):
        d = Adw.MessageDialog(transient_for=self._dialog_parent(), modal=True, heading=heading, body=body)
        d.add_response('ok', _('OK'))
        d.present()

    def on_kdbx_create_database(self, _button):
        """Create a brand-new .kdbx, then point the backend at it and unlock it."""
        try:
            dialog = Gtk.FileDialog()
            dialog.set_title(_("Create KeePass Database"))
            dialog.set_initial_name("secrets.kdbx")
            filt = Gtk.FileFilter()
            filt.set_name(_("KeePass database (*.kdbx)"))
            filt.add_pattern("*.kdbx")
            filters = Gio.ListStore.new(Gtk.FileFilter)
            filters.append(filt)
            dialog.set_filters(filters)
            dialog.set_default_filter(filt)

            def _picked(dlg, result):
                try:
                    f = dlg.save_finish(result)
                except GLib.Error as e:
                    if getattr(e, 'code', None) != 2:
                        logger.debug("create db path selection failed: %s", e)
                    return
                if not f:
                    return
                path = f.get_path() or ""
                if not path.endswith(".kdbx"):
                    path += ".kdbx"
                if os.path.exists(path):
                    self._kdbx_message(
                        _("File already exists"),
                        _("A file already exists at that path. Use the open button to use it, "
                          "or choose a new name."))
                    return
                self._prompt_new_kdbx_password(path)

            dialog.save(self._dialog_parent(), None, _picked)
        except Exception as exc:
            logger.error("KDBX create dialog failed: %s", exc)

    def _prompt_new_kdbx_password(self, path):
        """Create the new database through the daemon.

        The master password is collected by the daemon through a protected
        interaction (never in this dialog); this only starts the daemon operation
        and reports the outcome.
        """
        controller = self._resolve_secrets_controller()
        if controller is None:
            self._kdbx_message(_("Cannot Create Database"),
                               _("The secret-backend daemon service is not available."))
            return
        keyfile = ''
        if hasattr(self, 'kdbx_keyfile_row'):
            keyfile = (self.kdbx_keyfile_row.get_text() or '').strip()

        from .bitwarden_setup import progress_dialog
        _set_status, close = progress_dialog(
            self, _("Create KeePass Database"),
            _("Creating the database… the master password prompt is shown by the daemon."),
        )

        def worker():
            try:
                result = controller.keepassxc_create_database(
                    path, keyfile=keyfile or None)
                state = getattr(getattr(result, 'state', None), 'value', None)
                ok = state == 'success'
                cancelled = state == 'interaction_required'
                message = "" if cancelled else format_secret_message(result)
            except Exception as exc:
                logger.debug("KDBX create failed: %s", exc)
                ok, message, cancelled = False, format_secret_error(exc), False
            GLib.idle_add(lambda: (
                self._after_create_kdbx(path, ok, message, cancelled, close), False)[1])

        threading.Thread(target=worker, daemon=True).start()

    def _after_create_kdbx(self, path, ok, message, cancelled, close):
        close()
        if cancelled:
            return
        if not ok:
            self._kdbx_message(
                _("Cannot Create Database"),
                message or _("Failed to create the database. Make sure pykeepass is "
                             "installed and the location is writable."))
            return
        # Point the row at the new file; the daemon already persists the path via
        # the create flow, and unlocking happened inside the daemon. Block the
        # ``changed`` handler: it would re-persist the path and lock the database
        # that was just unlocked.
        if hasattr(self, 'kdbx_db_row'):
            handler_id = getattr(self, '_kdbx_db_changed_id', None)
            try:
                if handler_id is not None:
                    self.kdbx_db_row.handler_block(handler_id)
                try:
                    self.kdbx_db_row.set_text(path)
                finally:
                    if handler_id is not None:
                        self.kdbx_db_row.handler_unblock(handler_id)
            except Exception:
                pass
        self._kdbx_message(_("Database Created"),
                           _("Created and unlocked:\n{path}").format(path=path))

    def on_secret_session_timeout_changed(self, row, _pspec):
        """Persist the session-backend idle unlock timeout through the daemon."""
        controller = self._resolve_secrets_controller()
        if controller is None:
            logger.error("Session timeout change skipped: no daemon controller")
            return
        try:
            minutes = int(row.get_value())
            controller.update_configuration({'session_timeout': max(0, minutes)})
        except Exception as exc:
            logger.error("Failed to update secret session timeout: %s", exc)

    def on_autocomplete_toggled(self, switch, _pspec):
        """Persist the terminal command-autocomplete preference."""
        try:
            self.config.set_setting('terminal.autocomplete', bool(switch.get_active()))
        except Exception as exc:
            logger.error("Failed to update autocomplete mode: %s", exc)

    def on_autocomplete_remote_toggled(self, switch, _pspec):
        """Persist the remote-history autocomplete opt-in."""
        try:
            self.config.set_setting('terminal.autocomplete_remote', bool(switch.get_active()))
        except Exception as exc:
            logger.error("Failed to update remote autocomplete mode: %s", exc)

    def on_macos_option_key_toggled(self, switch, _pspec):
        """Persist the macOS Option key passthrough preference."""
        self.config.set_setting(
            'terminal.macos_option_key_passthrough',
            bool(switch.get_active())
        )

    def on_copy_on_select_toggled(self, switch, _pspec):
        """Persist the terminal copy-on-selection preference."""
        try:
            self.config.set_setting('terminal.copy_on_select', bool(switch.get_active()))
        except Exception as exc:
            logger.error("Failed to update copy-on-select mode: %s", exc)

    def on_paste_on_right_click_toggled(self, switch, _pspec):
        """Persist the terminal paste-on-right-click preference."""
        try:
            self.config.set_setting('terminal.paste_on_right_click', bool(switch.get_active()))
        except Exception as exc:
            logger.error("Failed to update paste-on-right-click mode: %s", exc)

    def on_scrollback_lines_changed(self, row, _pspec):
        """Persist the terminal history length (open terminals follow it)."""
        try:
            self.config.set_setting(
                'terminal.scrollback_lines', clamp_scrollback_lines(row.get_value()))
        except Exception as exc:
            logger.error("Failed to update scrollback lines: %s", exc)

    def on_wheel_scroll_lines_changed(self, row, _pspec):
        """Persist VTE mouse-wheel lines-per-notch (applies immediately)."""
        try:
            value = max(1, min(int(row.get_value()), 10))
            self.config.set_setting('terminal.wheel_scroll_lines', value)
        except Exception as exc:
            logger.error("Failed to update wheel scroll lines: %s", exc)

    def on_confirm_quit_changed(self, switch, _pspec):
        """Persist "Ask before quitting" as the app-close policy."""
        try:
            policy = 'ask' if switch.get_active() else 'terminate'
            self.config.set_setting('terminal.daemon_app_close_policy', policy)
        except Exception as exc:
            logger.error("Failed to update app close policy: %s", exc)

    def on_daemon_idle_timeout_changed(self, row, _pspec):
        try:
            self.config.set_setting(
                'daemon.idle_shutdown_seconds',
                int(row.get_value()),
            )
        except Exception as exc:
            logger.error("Failed to update daemon idle timeout: %s", exc)

    def on_daemon_status_refresh_clicked(self, _button):
        self._refresh_daemon_status_row()

    def _refresh_daemon_status_row(self) -> bool:
        row = getattr(self, 'daemon_status_row', None)
        if row is None:
            return False
        try:
            from .api.daemon_client import DaemonClient

            client = DaemonClient(timeout=1.0, allow_api_mismatch=True)
            try:
                if client.api_mismatch:
                    # A daemon from a different build. Its status DTO is not
                    # guaranteed to decode against this build, and reading it
                    # would only turn a describable state into "Unavailable
                    # (ValueError)", so report the one fact that matters.
                    row.set_subtitle(
                        _("Running a different app version — restart required")
                    )
                    return False
                status = client.get_daemon_status()
                resources = status.resources
                sessions = ngettext(
                    "{count} session",
                    "{count} sessions",
                    resources.sessions_active,
                ).format(count=resources.sessions_active)
                clients = ngettext(
                    "{count} client",
                    "{count} clients",
                    resources.clients,
                ).format(count=resources.clients)
                row.set_subtitle(
                    _(
                        "{state} · instance {instance} · "
                        "{sessions} · {clients}"
                    ).format(
                        state=status.state.value,
                        instance=status.server_instance_id[:8],
                        sessions=sessions,
                        clients=clients,
                    )
                )
            finally:
                client.close()
        except Exception as exc:
            row.set_subtitle(_("Unavailable ({error})").format(error=type(exc).__name__))
        return False

    def on_daemon_restart_clicked(self, _button):
        dialog = Adw.AlertDialog(
            heading=_("Restart the background service?"),
            body=_(
                "Open terminal sessions, file browser connections, transfers "
                "and port forwards will be closed."
            ),
        )
        dialog.add_response('cancel', _("Cancel"))
        dialog.add_response('restart', _("Restart"))
        dialog.set_response_appearance('restart', Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')
        dialog.connect('response', self._on_daemon_restart_response)
        dialog.present(self._dialog_parent())

    def _on_daemon_restart_response(self, _dialog, response):
        if response != 'restart':
            return
        self._request_daemon_restart(
            on_complete=self._schedule_daemon_reconnect_after_restart,
        )

    @staticmethod
    def _describe_daemon_resources(codes) -> str:
        """Turn internal resource codes (``sessions``, ``sftp``, ...) into a
        natural-language list a non-technical user can act on."""
        labels = {
            "sessions": _("your open terminal sessions"),
            "sftp": _("open file browser connections"),
            "transfers": _("file transfers in progress"),
            "forwards": _("active port forwards"),
            "interactions": _("pending prompts (passwords or verification codes)"),
        }
        described = [labels.get(code, code) for code in codes]
        if not described:
            return _("unsaved live connections")
        if len(described) == 1:
            return described[0]
        return _("{most}, and {last}").format(
            most=", ".join(described[:-1]), last=described[-1]
        )

    def _prompt_operation_mode_restart(self):
        """Offer to restart the app so it comes up in the new workspace.

        Restarting is deliberately the whole answer here. Default and Isolated
        mode are separate workspaces, and a running window holds references to
        the one it was built against -- open tabs and their daemon sessions,
        the SSH config editor's document, the known-hosts editor's snapshot,
        connection dialogs. Enumerating and re-pointing each of those is a
        long tail; starting fresh has none of it, and is how operation-mode
        changes worked before the switch became a live transition.

        The daemon has already persisted and applied the new mode, so the
        relaunched app adopts it on its own. Declining is safe: the mode is
        in effect for anything started from here on, and the stale references
        are confined to what is already on screen.
        """
        dialog = Adw.AlertDialog(
            heading=_("Restart SSH Pilot?"),
            body=_(
                "The operation mode has changed. Restart to open the new "
                "configuration cleanly; until then, tabs and editors still "
                "show the previous one."
            ),
        )
        dialog.add_response("later", _("Later"))
        dialog.add_response("restart", _("Restart Now"))
        dialog.set_default_response("restart")
        dialog.set_close_response("later")
        dialog.set_response_appearance("restart", Adw.ResponseAppearance.SUGGESTED)

        def _on_response(_dialog, response):
            if response == "restart":
                self._restart_app_after_mode_change()

        dialog.connect("response", _on_response)
        dialog.present(self._dialog_parent())

    @staticmethod
    def _restart_app_after_mode_change():
        """Re-exec the app; the daemon keeps running in the new mode."""
        try:
            from .platform_utils import restart_app

            restart_app()
        except Exception:
            logger.error("Could not restart after an operation-mode change", exc_info=True)

    def _request_daemon_restart(self, *, on_complete, on_cancel=None):
        """Restart the daemon, confirming when live resources would be lost.

        ``on_cancel`` fires for every path that leaves the daemon untouched
        (user declined, forced restart itself failed, or the restart request
        could not even be sent) so a caller that disabled UI in anticipation
        of ``on_complete`` has a symmetric place to undo that.
        """
        try:
            from .api.daemon_client import DaemonClient
            from .api.models.daemon import RestartDaemonRequest

            client = DaemonClient(timeout=2.0, allow_api_mismatch=True)
            try:
                # Only control RPCs here, deliberately. This client may be
                # talking to a daemon from a different build, whose data DTOs
                # this build is not guaranteed to decode — a status probe
                # first would abort the restart on exactly the daemon the
                # restart exists to replace.
                result = client.restart_daemon(RestartDaemonRequest(force=False))
                if not result.accepted and result.confirmation:
                    warn = Adw.AlertDialog(
                        heading=_("Restart Required"),
                        body=_(
                            "Restarting the background service will close: "
                            "{resources}.\n\nThis cannot be undone. Restart now?"
                        ).format(
                            resources=self._describe_daemon_resources(result.will_lose)
                        ),
                    )
                    warn.add_response('cancel', _("Cancel"))
                    warn.add_response('force', _("Restart Now"))
                    warn.set_response_appearance(
                        'force', Adw.ResponseAppearance.DESTRUCTIVE
                    )
                    warn.set_default_response('cancel')
                    warn.set_close_response('cancel')

                    def _force(_d, resp, token=result.confirmation):
                        if resp != 'force':
                            if on_cancel is not None:
                                on_cancel()
                            return
                        accepted = False
                        error_body = None
                        forced = None
                        try:
                            forced = DaemonClient(timeout=2.0, allow_api_mismatch=True)
                            forced_result = forced.restart_daemon(
                                RestartDaemonRequest(force=True, confirmation=token)
                            )
                            accepted = bool(forced_result.accepted)
                            if not accepted:
                                error_body = forced_result.message or _(
                                    "The daemon rejected the forced restart."
                                )
                        except Exception as exc:
                            logger.error("Forced daemon restart failed: %s", exc)
                            error_body = str(exc)
                        finally:
                            if forced is not None:
                                forced.close()
                        if accepted:
                            on_complete()
                        else:
                            self._show_daemon_restart_error(
                                error_body or _("The daemon rejected the forced restart.")
                            )
                            if on_cancel is not None:
                                on_cancel()
                        self._refresh_daemon_status_row()

                    warn.connect('response', _force)
                    warn.present(self._dialog_parent())
                    return
                if result.accepted:
                    on_complete()
            finally:
                client.close()
        except Exception as exc:
            logger.error("Daemon restart failed: %s", exc)
            self._show_daemon_restart_error(str(exc))
            if on_cancel is not None:
                on_cancel()
        self._refresh_daemon_status_row()

    def _show_daemon_restart_error(self, body: str) -> None:
        """Present the safe, non-fatal error dialog for a failed daemon restart."""
        err = Adw.AlertDialog(
            heading=_("Could not restart daemon"),
            body=body,
        )
        err.add_response('ok', _("OK"))
        err.set_default_response('ok')
        err.set_close_response('ok')
        err.present(self._dialog_parent())

    def _schedule_daemon_reconnect_after_restart(self) -> None:
        """Ask the running application to spawn/reconnect after an explicit restart."""

        app = None
        if hasattr(self, "get_application"):
            try:
                app = self.get_application()
            except Exception:
                app = None
        if app is None and hasattr(self, "get_root"):
            root = self.get_root()
            if root and hasattr(root, "get_application"):
                try:
                    app = root.get_application()
                except Exception:
                    app = None
        if app is None and getattr(self, "parent_window", None):
            parent = self.parent_window
            if hasattr(parent, "get_application"):
                try:
                    app = parent.get_application()
                except Exception:
                    app = None
        if app is None:
            app = Gio.Application.get_default()

        request = getattr(app, "request_daemon_reconnect", None) if app else None
        if not callable(request):
            logger.debug("No application reconnect hook after daemon restart")
            return
        try:
            request(reason="preferences_restart", immediate=True)
        except Exception:
            logger.debug(
                "Failed to schedule daemon reconnect after restart",
                exc_info=True,
            )

    def _set_shortcut_controls_enabled(self, enabled: bool):
        for widget in (getattr(self, '_shortcuts_row', None), getattr(self, '_shortcuts_button', None)):
            if widget is None:
                continue
            try:
                widget.set_sensitive(bool(enabled))
            except Exception:
                logger.debug("Failed to update shortcut control sensitivity", exc_info=True)

    def on_font_button_clicked(self, button):
        """Handle font button click"""
        logger.info("Font button clicked")

        # Get current font from config
        current_font = self.config.get_setting('terminal.font', 'Monospace 12')

        # Create custom monospace font dialog
        font_dialog = MonospaceFontDialog(parent=self, current_font=current_font)

        def on_font_selected(font_string):
            self.font_row.set_subtitle(font_string)
            logger.info(f"Font selected: {font_string}")

            # Save to config
            self.config.set_setting('terminal.font', font_string)

            # Apply to all active terminals
            self.apply_font_to_terminals(font_string)

            # Interface monospace mode follows the terminal font family.
            if self.config.get_setting('ui.monospace_font', False):
                try:
                    from .sidebar import apply_interface_monospace_font
                    apply_interface_monospace_font(self.config)
                except Exception:
                    logger.debug("Failed to refresh interface monospace font", exc_info=True)

        font_dialog.set_callback(on_font_selected)
        font_dialog.present()

    def apply_font_to_terminals(self, font_string):
        """Apply font to all active terminal widgets"""
        try:
            parent_window = self.parent_window
            if parent_window and hasattr(parent_window, 'connection_to_terminals'):
                font_desc = Pango.FontDescription.from_string(font_string)
                count = 0
                for terms in parent_window.connection_to_terminals.values():
                    for terminal in terms:
                        # Use backend abstraction instead of direct vte access
                        if hasattr(terminal, 'backend') and terminal.backend:
                            terminal.backend.set_font(font_desc)
                            count += 1
                logger.info(f"Applied font {font_string} to {count} terminals")
        except Exception as e:
            logger.error(f"Failed to apply font to terminals: {e}")

    def on_language_changed(self, combo_row, param):
        """Persist the interface language and offer a restart.

        gettext resolved its catalogue at startup and every existing widget
        already holds translated text, so there is nothing to switch live.
        """
        selected = combo_row.get_selected()
        if selected >= len(self._language_codes):
            return
        code = self._language_codes[selected]
        if code == self.config.get_setting('ui.language', ''):
            return

        self.config.set_setting('ui.language', code)
        logger.info("Interface language set to %r", code or 'system default')
        self._prompt_restart_required(
            _("The interface language changes the next time SSH Pilot starts."))

    def _make_step_slider(self, values, saved, on_change, fmt=lambda v: f"{v:g}"):
        """A slider that only ever holds one of *values*; one wheel notch, one step.

        Snapped in change-value, before the slider moves: snapping in
        value-changed fought a drag (GTK set 1.9, the handler 2.0, the next
        pointer motion 1.9 again, and the knob jumped back and forth). GTK's
        own wheel step is a page.
        """
        step = values[1] - values[0]
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, values[0], values[-1], step)
        scale.get_adjustment().set_page_increment(step * 2)  # Page Up/Down: two steps
        scale.set_size_request(220, -1)
        scale.set_valign(Gtk.Align.CENTER)
        scale.set_draw_value(True)
        scale.set_value_pos(Gtk.PositionType.LEFT)
        scale.set_format_value_func(lambda _s, value: fmt(value))
        scale._step_values = tuple(values)
        try:
            scale.set_value(self._snap_step(scale, float(saved)))
        except (TypeError, ValueError):
            scale.set_value(values[0])
        scale.connect('change-value', self._on_step_change_value)
        wheel = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.BOTH_AXES
            | Gtk.EventControllerScrollFlags.DISCRETE)
        wheel.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        wheel.connect('scroll', self._on_step_scroll, scale)
        scale.add_controller(wheel)
        scale.connect('value-changed', lambda s: on_change(self._snap_step(s, s.get_value())))
        return scale

    @staticmethod
    def _snap_step(scale, value):
        """The value of *scale*'s steps nearest *value*."""
        return min(scale._step_values, key=lambda v: abs(v - value))

    def _on_step_change_value(self, scale, _scroll, value):
        scale.set_value(self._snap_step(scale, value))
        return True  # handled: GTK must not set the unsnapped value

    def _on_step_scroll(self, _controller, dx, dy, scale):
        step = -dy if dy else dx  # wheel up, or right, raises the value
        if not step:
            return False
        values = scale._step_values
        index = values.index(self._snap_step(scale, scale.get_value()))
        index = max(0, min(len(values) - 1, index + (1 if step > 0 else -1)))
        scale.set_value(values[index])
        return True

    def _build_icon_stroke_row(self):
        """Lucide's line width, 0.5 to 3 as lucide.dev offers; live while Lucide is on."""
        from . import icon_utils

        row = Adw.ActionRow(title=_("Icon Line Width"))
        scale = self._make_step_slider(
            icon_utils.LUCIDE_STROKES,
            self.config.get_setting('icon-theme-stroke', icon_utils.DEFAULT_LUCIDE_STROKE),
            self._on_icon_stroke_changed)
        # The default width, marked so it can be found again.
        scale.add_mark(icon_utils.DEFAULT_LUCIDE_STROKE, Gtk.PositionType.BOTTOM, None)
        row.add_suffix(scale)
        row.set_activatable_widget(scale)
        self.icon_stroke_row = row
        self.icon_stroke_scale = scale
        return row

    def _on_icon_stroke_changed(self, value):
        """Save the width and redraw if Lucide is on."""
        from . import icon_utils

        if value == self.config.get_setting('icon-theme-stroke', icon_utils.DEFAULT_LUCIDE_STROKE):
            return
        self.config.set_setting('icon-theme-stroke', value)
        icon_utils.set_lucide_stroke(value)

    def _build_material_rows(self):
        """Material Symbols' key options on the page; the rest in a small dialog.

        Style, line width (Material's weight, the same thing as Lucide's
        stroke, so the same label) and fill change the look most; grade and
        optical size are fine-tuning, behind "More Icon Options". All apply
        live while Material is on.
        """
        from . import material_icon_theme as mit

        saved = mit.MaterialOptions.from_config(self.config.get_setting)
        style = self._material_combo(
            _("Icon Style"), [_("Outlined"), _("Rounded"), _("Sharp")],
            list(mit.STYLES), saved.style, 'style')
        weight = Adw.ActionRow(title=_("Icon Line Width"))
        weight_scale = self._make_step_slider(
            mit.WEIGHTS, saved.weight,
            lambda v: self._on_material_option('weight', int(v)), fmt=lambda v: f"{v:.0f}")
        weight_scale.add_mark(400, Gtk.PositionType.BOTTOM, None)  # Google's default
        weight.add_suffix(weight_scale)
        weight.set_activatable_widget(weight_scale)
        self.material_weight_row = weight
        self.material_weight_scale = weight_scale
        fill = Adw.SwitchRow(title=_("Filled Icons"))
        fill.set_active(saved.fill)
        fill.connect('notify::active', lambda r, _p: self._on_material_option('fill', r.get_active()))
        more = Adw.ActionRow(title=_("More Icon Options"))
        more.add_suffix(Gtk.Image.new_from_icon_name('go-next-symbolic'))
        more.set_activatable(True)
        more.connect('activated', lambda _r: self._show_material_options_dialog())
        self.material_more_row = more
        self._material_rows = (style, weight, fill, more)
        return self._material_rows

    def _material_combo(self, title, labels, values, current, key):
        row = Adw.ComboRow(title=title)
        model = Gtk.StringList()
        for label in labels:
            model.append(label)
        row.set_model(model)
        row.set_selected(values.index(current))
        row.connect('notify::selected', lambda r, _p: self._on_material_option(
            key, values[r.get_selected()]))
        return row

    def _build_material_fine_rows(self):
        """Grade and optical size, as Google's site offers them (numbers there too)."""
        from . import material_icon_theme as mit

        saved = mit.MaterialOptions.from_config(self.config.get_setting)
        grade = self._material_combo(
            _("Icon Grade"), [f"{g:+d}" if g else "0" for g in mit.GRADES],
            list(mit.GRADES), saved.grade, 'grade')
        optical = self._material_combo(
            _("Icon Optical Size"),
            [_("Automatic")] + [str(s) for s in mit.OPTICAL_SIZES[1:]],
            list(mit.OPTICAL_SIZES), saved.optical_size, 'optical-size')
        return grade, optical

    def _show_material_options_dialog(self):
        """The small dialog with Material's fine-tuning options."""
        group = Adw.PreferencesGroup()
        for row in self._build_material_fine_rows():
            group.add(row)
        page = Adw.PreferencesPage()
        page.add(group)
        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        view.set_content(page)
        dialog = Adw.Dialog(title=_("More Icon Options"))
        dialog.set_content_width(480)
        dialog.set_child(view)
        self.material_options_dialog = dialog
        dialog.present(self._dialog_parent())
        return dialog

    def _on_material_option(self, key, value):
        """Save one Material option and redraw if Material is on."""
        from . import icon_utils
        from . import material_icon_theme as mit

        setting = f'icon-theme-material.{key}'
        if self.config.get_setting(setting, None) == value:
            return
        self.config.set_setting(setting, value)
        icon_utils.set_material_options(mit.MaterialOptions.from_config(self.config.get_setting))

    def _build_ui_icon_size_row(self):
        """The size of the interface's icons, for every icon theme; applies live."""
        from . import ui_icon_size

        row = Adw.ComboRow(title=_("Interface Icon Size"))
        model = Gtk.StringList()
        for size in ui_icon_size.SIZES:
            model.append(_("{size} px").format(size=size))
        row.set_model(model)
        saved = ui_icon_size.effective_size(self.config.get_setting)
        sizes = list(ui_icon_size.SIZES)
        row.set_selected(sizes.index(saved) if saved in sizes else sizes.index(
            ui_icon_size.DEFAULT_SIZE))
        row.connect('notify::selected', self._on_ui_icon_size_changed)
        self.ui_icon_size_row = row
        return row

    def _on_ui_icon_size_changed(self, row, _param):
        from . import ui_icon_size

        sizes = ui_icon_size.SIZES
        if row.get_selected() >= len(sizes):
            return
        size = sizes[row.get_selected()]
        if size == ui_icon_size.effective_size(self.config.get_setting):
            return
        # Kept for the current icon theme; the others keep theirs.
        theme = self.config.get_setting('icon-theme', 'default')
        self.config.set_setting(ui_icon_size.setting_key(theme), size)
        ui_icon_size.apply(size)

    def _update_icon_option_rows(self):
        """Each theme's options show while that theme is chosen."""
        family = self.config.get_setting('icon-theme', 'default')
        if getattr(self, 'icon_stroke_row', None) is not None:
            self.icon_stroke_row.set_visible(family == 'lucide')
        for row in getattr(self, '_material_rows', ()):
            row.set_visible(family == 'material')

    def _follow_theme_icon_size(self):
        """The icons take the new theme's own size (chosen, or its default)."""
        from . import ui_icon_size

        size = ui_icon_size.effective_size(self.config.get_setting)
        ui_icon_size.apply(size)
        row = getattr(self, 'ui_icon_size_row', None)
        if row is not None and size in ui_icon_size.SIZES:
            row.set_selected(list(ui_icon_size.SIZES).index(size))  # not saved: equal

    def on_icon_theme_changed(self, combo_row, param):
        """Persist the icon theme and switch to it at once.

        Every bundled icon resolves by name through the app's GTK icon
        theme, so the switch redraws the icons on screen. Only when the
        default icons could not be written as a theme does it wait for a
        restart.
        """
        from . import icon_utils
        from . import material_icon_theme as mit

        selected = combo_row.get_selected()
        if selected >= len(self._icon_theme_values):
            return
        value = self._icon_theme_values[selected]
        if value == self.config.get_setting('icon-theme', 'default'):
            return
        self.config.set_setting('icon-theme', value)
        logger.info("Icon theme set to %r", value)
        self._update_icon_option_rows()
        self._follow_theme_icon_size()
        if icon_utils.icon_theme_changes_live():
            icon_utils.apply_icon_theme(
                value,
                self.config.get_setting('icon-theme-stroke', icon_utils.DEFAULT_LUCIDE_STROKE),
                mit.MaterialOptions.from_config(self.config.get_setting))
        else:
            self._prompt_restart_required(
                _("The icon theme changes the next time SSH Pilot starts."))

    def on_theme_changed(self, combo_row, param):
        """Handle theme selection change"""
        selected = combo_row.get_selected()
        theme_names = ["Follow System", "Light", "Dark"]
        selected_theme = theme_names[selected] if selected < len(theme_names) else "Follow System"

        logger.info(f"Theme changed to: {selected_theme}")

        # Apply theme immediately
        style_manager = Adw.StyleManager.get_default()

        if selected == 0:  # Follow System
            style_manager.set_color_scheme(Adw.ColorScheme.DEFAULT)
            self.config.set_setting('app-theme', 'default')
        elif selected == 1:  # Light
            style_manager.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
            self.config.set_setting('app-theme', 'light')
        elif selected == 2:  # Dark
            style_manager.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
            self.config.set_setting('app-theme', 'dark')

    def on_group_color_display_changed(self, combo_row, _param):
        """Persist sidebar group color display preference changes."""
        if getattr(self, '_group_display_sync', False):
            return

        try:
            selected_index = combo_row.get_selected()
        except Exception:
            selected_index = 0

        try:
            mode = self._group_color_display_values[selected_index]
        except Exception:
            mode = 'fill'

        try:
            current_mode = str(
                self.config.get_setting('ui.group_color_display', 'dot')
            ).lower()
        except Exception:
            current_mode = 'fill'

        if current_mode == mode:
            return

        try:
            self.config.set_setting('ui.group_color_display', mode)
        except Exception as exc:
            logger.error("Failed to update group color display preference: %s", exc)
            return

        self._sync_rounded_corners_row(mode)
        if mode == 'grip':
            self._ensure_drag_handles_shown()

        if not getattr(self, '_config_signal_id', None):
            self._trigger_sidebar_refresh()

    def _ensure_drag_handles_shown(self) -> None:
        """Colored Grips colours the drag handles, so choosing it turns
        Display Drag Handles back on (through the switch when it is built,
        so it shows the change and refreshes the sidebar)."""
        try:
            if bool(self.config.get_setting('ui.sidebar_show_drag_handles', True)):
                return
            switch = getattr(self, 'show_drag_handles_switch', None)
            if switch is not None:
                switch.set_active(True)
            else:
                self.config.set_setting('ui.sidebar_show_drag_handles', True)
        except Exception as exc:
            logger.error("Failed to turn drag handles on for Colored Grips: %s", exc)

    def on_group_color_child_rows_toggled(self, switch_row, _param):
        if getattr(self, '_child_rows_color_sync', False):
            return

        new_value = bool(switch_row.get_active())

        try:
            current_value = bool(
                self.config.get_setting('ui.group_color_child_rows', True)
            )
        except Exception:
            current_value = True

        if new_value == current_value:
            return

        try:
            self.config.set_setting('ui.group_color_child_rows', new_value)
        except Exception as exc:
            logger.error(
                "Failed to update child row group color preference: %s", exc,
            )
            self._sync_group_color_child_rows(current_value)
            return

        if not getattr(self, '_config_signal_id', None):
            self._trigger_sidebar_refresh()

    def on_use_group_color_in_tab_toggled(self, switch_row, _param):
        if getattr(self, '_tab_color_sync', False):
            return

        new_value = bool(switch_row.get_active())

        try:
            current_value = bool(
                self.config.get_setting('ui.use_group_color_in_tab', False)
            )
        except Exception:
            current_value = False

        if new_value == current_value:
            self._trigger_terminal_style_refresh()
            return

        try:
            self.config.set_setting('ui.use_group_color_in_tab', new_value)
        except Exception as exc:
            logger.error(
                "Failed to update tab group color preference: %s", exc,
            )
            self._sync_use_group_color_in_tab(current_value)
            return

        if not getattr(self, '_config_signal_id', None):
            self._trigger_terminal_style_refresh()

    def on_use_group_color_in_terminal_toggled(self, switch_row, _param):
        if getattr(self, '_terminal_color_sync', False):
            return

        new_value = bool(switch_row.get_active())

        try:
            current_value = bool(
                self.config.get_setting('ui.use_group_color_in_terminal', False)
            )
        except Exception:
            current_value = False

        if new_value == current_value:
            self._trigger_terminal_style_refresh()
            return

        try:
            self.config.set_setting('ui.use_group_color_in_terminal', new_value)
        except Exception as exc:
            logger.error(
                "Failed to update terminal group color preference: %s", exc,
            )
            self._sync_use_group_color_in_terminal(current_value)
            return

        if not getattr(self, '_config_signal_id', None):
            self._trigger_terminal_style_refresh()




    def _trigger_sidebar_refresh(self):
        parent = self.parent_window
        if not parent:
            return

        if hasattr(parent, 'rebuild_connection_list'):
            try:
                parent.rebuild_connection_list()
            except Exception as exc:
                logger.debug("Failed to rebuild connection list after preference change: %s", exc)

    def _trigger_terminal_style_refresh(self):
        parent = self.parent_window
        if not parent:
            return

        manager = getattr(parent, 'terminal_manager', None)
        if not manager or not hasattr(manager, 'restyle_open_terminals'):
            return

        try:
            manager.restyle_open_terminals()
        except Exception as exc:
            logger.debug(
                "Failed to restyle terminals after preference change: %s", exc
            )

    def _create_plugins_page(self):
        """Build the Plugins preferences page (enable/disable, install/remove)."""
        self._plugins_page = Adw.PreferencesPage()
        self._plugin_groups = []
        self._populate_plugins_page()
        return self._plugins_page

    def _rebuild_plugins_page(self):
        """Re-render the page in place after an install/remove."""
        page = getattr(self, '_plugins_page', None)
        if page is None:
            return
        for group in getattr(self, '_plugin_groups', []):
            try:
                page.remove(group)
            except Exception:
                pass
        self._plugin_groups = []
        self._populate_plugins_page()

    def _populate_plugins_page(self):
        from .plugins.loader import discover_plugins, _user_plugin_dir

        page = self._plugins_page
        try:
            infos = discover_plugins()
        except Exception:
            logger.exception("Plugin discovery failed")
            infos = []
        loaded_ids = {
            getattr(p, 'plugin_id', None)
            for p in getattr(self.parent_window, 'loaded_plugins', []) or []
        }
        disabled = set(self.config.get_setting('plugins.disabled', []) or [])
        enabled = set(self.config.get_setting('plugins.enabled', []) or [])

        def _subtitle(info):
            if not info.api_compatible:
                return _("Incompatible (targets API v{version})").format(version=info.api_version)
            if info.required:
                return _("Required — always enabled")
            if info.plugin_id in loaded_ids:
                return _("Active")
            return _("Inactive")

        builtin_group = Adw.PreferencesGroup(title=_("Built-in Plugins"))
        builtin_group.set_description(_("Changes take effect after restarting SSH Pilot"))
        for info in [i for i in infos if i.builtin]:
            # ActionRow + manual switch so the suffixes order as
            # gear, toggle, info (the SwitchRow toggle is forced to the far end).
            row = Adw.ActionRow()
            row.set_title(info.name)
            row.set_subtitle(_subtitle(info))
            togglable = not (info.required or not info.api_compatible)
            switch = self._make_plugin_switch(
                info.required or info.plugin_id not in disabled, togglable)
            if togglable:
                switch.connect(
                    'notify::active',
                    lambda s, _p, pid=info.plugin_id, r=row:
                        self._on_builtin_plugin_toggled(pid, s.get_active(), r),
                )
                row.set_activatable_widget(switch)
            self._add_plugin_page_gear(row, info.plugin_id)  # gear (leftmost)
            row.add_suffix(switch)                            # toggle
            self._add_plugin_info(row, info)                  # info
            builtin_group.add(row)
        page.add(builtin_group)
        self._plugin_groups.append(builtin_group)

        user_group = Adw.PreferencesGroup(title=_("User Plugins"))
        user_group.set_description(
            _("Third-party plugins run with full application privileges; "
              "only enable plugins you trust. Restart required."))
        user_group.set_header_suffix(self._make_install_button())
        user_infos = [i for i in infos if not i.builtin]
        # pid -> (row, info, update_button); the update button is built hidden and
        # revealed by the async registry load when a newer version is available.
        self._user_plugin_rows = {}
        if user_infos:
            for info in user_infos:
                # ActionRow + manual switch so suffixes order as
                # gear, toggle, info, update, delete (delete stays rightmost).
                row = Adw.ActionRow()
                row.set_title(info.name)
                row.set_subtitle(_subtitle(info))
                switch = self._make_plugin_switch(
                    info.plugin_id in enabled, info.api_compatible)
                if info.api_compatible:
                    switch.connect(
                        'notify::active',
                        lambda s, _p, pid=info.plugin_id, perms=info.permissions, r=row:
                            self._on_user_plugin_toggled(pid, s.get_active(), r,
                                                         perms, switch=s),
                    )
                    row.set_activatable_widget(switch)
                self._add_plugin_page_gear(row, info.plugin_id)  # gear (leftmost)
                row.add_suffix(switch)                            # toggle
                self._add_plugin_info(row, info)                  # info
                update_btn = Gtk.Button()
                update_btn.set_icon_name('software-update-available-symbolic')
                update_btn.add_css_class('flat')
                update_btn.add_css_class('accent')
                update_btn.set_valign(Gtk.Align.CENTER)
                update_btn.set_visible(False)
                row.add_suffix(update_btn)                         # update (hidden)
                self._user_plugin_rows[info.plugin_id] = (row, info, update_btn)
                remove = Gtk.Button()
                remove.set_icon_name('user-trash-symbolic')
                remove.add_css_class('flat')
                remove.add_css_class('error')
                remove.set_valign(Gtk.Align.CENTER)
                remove.set_tooltip_text(_("Remove plugin"))
                remove.connect('clicked',
                               lambda _b, i=info: self._confirm_remove_plugin(i))
                row.add_suffix(remove)                            # delete (rightmost)
                user_group.add(row)
        else:
            empty_row = Adw.ActionRow()
            empty_row.set_title(_("No user plugins installed"))
            empty_row.set_subtitle(str(_user_plugin_dir()))
            user_group.add(empty_row)
        page.add(user_group)
        self._plugin_groups.append(user_group)

        # Available plugins fetched from the discovery registry. Installed/builtin
        # ids are filtered out; toggling one on downloads + verifies + installs it.
        self._installed_ids = {i.plugin_id for i in infos}
        self._available_group = Adw.PreferencesGroup(title=_("Available Plugins"))
        self._available_group.set_description(
            _("From the SSH Pilot plugin registry. Toggling one on downloads, "
              "verifies, and installs it (restart to load)."))
        self._available_loading = Adw.ActionRow(title=_("Checking the plugin registry…"))
        spinner = Gtk.Spinner()
        spinner.start()
        self._available_loading.add_prefix(spinner)
        self._available_group.add(self._available_loading)
        page.add(self._available_group)
        self._plugin_groups.append(self._available_group)
        self._load_registry_async()

    # --- available plugins (discovery registry) ----------------------
    def _registry_url(self):
        from .plugins.registry_client import DEFAULT_REGISTRY_URL
        return self.config.get_setting('plugins.registry_url', DEFAULT_REGISTRY_URL) \
            or DEFAULT_REGISTRY_URL

    def _load_registry_async(self):
        url = self._registry_url()
        group = self._available_group

        def worker():
            from .plugins import registry_client
            try:
                entries = registry_client.list_entries(registry_client.fetch_index(url))
            except Exception as exc:
                GLib.idle_add(self._on_registry_loaded, group, None, str(exc))
                return
            GLib.idle_add(self._on_registry_loaded, group, entries, None)
        threading.Thread(target=worker, daemon=True).start()

    def _on_registry_loaded(self, group, entries, error):
        if group is not getattr(self, '_available_group', None):
            return  # page was rebuilt; ignore a stale fetch
        if self._available_loading is not None:
            try:
                group.remove(self._available_loading)
            except Exception:
                pass
            self._available_loading = None
        self._available_rows = []  # _build_available_row appends here

        def _note(title, subtitle=None):
            row = Adw.ActionRow(title=title)
            if subtitle:
                row.set_subtitle(subtitle)
            group.add(row)
            self._available_rows.append(row)

        if error is not None:
            _note(_("Couldn't reach the plugin registry"), error)
            return
        shown = 0
        for entry in entries or []:
            if entry['id'] in getattr(self, '_installed_ids', set()):
                continue  # already installed or a built-in
            group.add(self._build_available_row(entry))
            shown += 1
        if shown == 0:
            _note(_("No new plugins available"))
        # Flag installed user plugins that have a newer version in the registry.
        self._apply_plugin_updates(entries)

    def _apply_plugin_updates(self, entries):
        """Reveal the per-row update button when the registry has a newer,
        compatible version than the installed plugin's manifest version."""
        # Keep the entries so the per-plugin info dialog can fall back to the
        # registry's homepage when a manifest doesn't declare one.
        self._registry_entries = list(entries or [])
        from .update_checker import compare_versions
        rows = getattr(self, '_user_plugin_rows', {})
        by_id = {e['id']: e for e in (entries or [])}
        for pid, (row, info, update_btn) in rows.items():
            entry = by_id.get(pid)
            installed = getattr(info, 'version', None)
            latest = entry.get('version') if entry else None
            if (entry is None or not entry.get('compatible', True)
                    or not installed or not latest):
                continue
            if not compare_versions(installed, latest):
                continue  # up to date (latest not greater)
            update_btn.set_tooltip_text(
                _("Update available (v{installed} → v{latest})").format(
                    installed=installed, latest=latest))
            if not getattr(update_btn, '_wired', False):
                update_btn.connect(
                    'clicked', lambda b, e=entry: self._on_update_clicked(b, e))
                update_btn._wired = True
            update_btn.set_visible(True)

    def _on_update_clicked(self, button, entry):
        button.set_sensitive(False)
        button.set_tooltip_text(_("Updating…"))

        def on_fail():
            button.set_sensitive(True)
            button.set_tooltip_text(_("Update available"))

        self._start_registry_install(entry, on_fail)

    def _available_subtitle(self, entry):
        bits = [b for b in (entry.get('description'),
                            (_("by {author}").format(author=entry['author']) if entry.get('author') else None),
                            ("v" + entry['version']) if entry.get('version') else None) if b]
        return " · ".join(bits)

    def _build_available_row(self, entry):
        row = Adw.SwitchRow()
        row.set_title(entry['name'])
        row.set_subtitle(self._available_subtitle(entry))
        row.set_active(False)
        self._add_permissions_info(row, entry.get('permissions'))
        if not entry.get('compatible', True):
            row.set_sensitive(False)
            row.set_subtitle(_("Incompatible (targets API v{version})").format(
                version=entry.get('api_version')))
        else:
            row.connect('notify::active',
                        lambda r, _p, e=entry: self._on_available_plugin_toggled(e, r))
        # keep a handle so _on_registry_loaded can clear it on refresh
        self._available_rows = getattr(self, '_available_rows', [])
        self._available_rows.append(row)
        return row

    def _on_available_plugin_toggled(self, entry, row):
        if getattr(self, '_suppress_toggle', False) or not row.get_active():
            return

        def revert():
            self._suppress_toggle = True
            row.set_active(False)
            self._suppress_toggle = False
            row.set_sensitive(True)
            row.set_subtitle(self._available_subtitle(entry))

        row.set_sensitive(False)
        row.set_subtitle(_("Fetching…"))
        self._start_registry_install(entry, revert)

    def _start_registry_install(self, entry, on_fail):
        """Download + verify a registry package off-thread, then install it.
        Shared by the Available-Plugins toggle and the per-row update button.
        ``on_fail`` re-enables/reverts the triggering widget."""
        def worker():
            from .plugins.registry_client import download_package
            try:
                tmpdir = tempfile.mkdtemp(prefix='sshpilot-reg-')
                dest = os.path.join(tmpdir, 'package.zip')
                download_package(entry['download_url'], entry['checksum_url'], dest)
            except Exception as exc:
                GLib.idle_add(self._registry_fetch_failed, str(exc), on_fail)
                return
            GLib.idle_add(self._registry_fetch_done, dest, tmpdir, on_fail)
        threading.Thread(target=worker, daemon=True).start()

    def _registry_fetch_failed(self, msg, revert):
        revert()
        self._alert(_("Download failed"), msg)

    def _registry_fetch_done(self, dest, tmpdir, revert):
        try:
            # _install_plugin_from_zip extracts synchronously, so the downloaded
            # zip is no longer needed once it returns (consent runs off the
            # extracted copy).
            self._install_plugin_from_zip(Path(dest), verified=True, on_abort=revert)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    # --- plugin install / remove -------------------------------------
    def _make_install_button(self):
        button = Gtk.MenuButton()
        button.set_icon_name('list-add-symbolic')
        button.set_tooltip_text(_("Install a plugin"))
        button.add_css_class('flat')
        popover = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)
        for label, handler in ((_("From folder…"), self._install_from_folder),
                               (_("From ZIP file…"), self._install_from_zip)):
            b = Gtk.Button(label=label)
            b.add_css_class('flat')
            b.set_halign(Gtk.Align.FILL)
            b.get_child().set_halign(Gtk.Align.START)
            b.connect('clicked', lambda _b, h=handler: (popover.popdown(), h()))
            box.append(b)
        popover.set_child(box)
        button.set_popover(popover)
        return button

    def _alert(self, heading, body):
        dlg = Adw.AlertDialog(heading=heading, body=body)
        dlg.add_response('ok', _("OK"))
        dlg.present(self._dialog_parent())

    def _prompt_restart_required(self, body):
        """Alert that a change needs a restart, with Later / Restart Now."""
        dlg = Adw.AlertDialog(heading=_("Restart Required"), body=body)
        dlg.add_response('later', _("Later"))
        dlg.add_response('restart', _("Restart Now"))
        dlg.set_default_response('restart')
        dlg.set_close_response('later')
        dlg.set_response_appearance('restart', Adw.ResponseAppearance.SUGGESTED)

        def _on_response(_d, response):
            if response == 'restart':
                from .platform_utils import restart_app
                restart_app()

        dlg.connect('response', _on_response)
        dlg.present(self._dialog_parent())

    def _add_permissions_info(self, row, permissions):
        """Add an info button to a plugin row listing its declared permissions."""
        if not permissions:
            return
        btn = Gtk.MenuButton()
        btn.set_icon_name('dialog-information-symbolic')
        btn.add_css_class('flat')
        btn.set_valign(Gtk.Align.CENTER)
        btn.set_tooltip_text(_("Permissions"))
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        for m in ('set_margin_top', 'set_margin_bottom', 'set_margin_start', 'set_margin_end'):
            getattr(box, m)(8)
        head = Gtk.Label(label=_("Declared permissions"))
        head.add_css_class('heading')
        head.set_halign(Gtk.Align.START)
        box.append(head)
        for p in permissions:
            lbl = Gtk.Label(label="• " + str(p))
            lbl.set_halign(Gtk.Align.START)
            box.append(lbl)
        pop.set_child(box)
        btn.set_popover(pop)
        row.add_suffix(btn)

    def _plugin_homepage(self, info):
        """Source/homepage URL for an installed plugin: its manifest's
        ``homepage`` if present, else the registry entry's homepage."""
        url = getattr(info, 'homepage', None)
        if url:
            return url
        for entry in getattr(self, '_registry_entries', []):
            if entry.get('id') == info.plugin_id:
                return entry.get('homepage') or None
        return None

    def _make_plugin_switch(self, active, sensitive=True):
        """A right-aligned toggle for a plugin ActionRow (replaces SwitchRow's
        built-in switch, which is forced to the far end and can't be reordered)."""
        sw = Gtk.Switch()
        sw.set_active(bool(active))
        sw.set_valign(Gtk.Align.CENTER)
        sw.set_sensitive(bool(sensitive))
        return sw

    def _add_plugin_info(self, row, info):
        """Add an info button to an installed plugin row. Opens a dialog with
        the plugin's version, API level, declared permissions, and a clickable
        link to its source (replaces the old declare-only permissions popover)."""
        from sshpilot import icon_utils
        btn = Gtk.Button()
        btn.set_child(icon_utils.new_image_from_icon_name('info-outline-symbolic', 16))
        btn.add_css_class('flat')
        btn.add_css_class('image-button')
        btn.set_valign(Gtk.Align.CENTER)
        btn.set_tooltip_text(_("Plugin info"))
        btn.connect('clicked', lambda _b, i=info: self._show_plugin_info(i))
        row.add_suffix(btn)

    def _show_plugin_info(self, info):
        dlg = Adw.AlertDialog(heading=info.name)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        def _field(caption, value):
            lbl = Gtk.Label()
            lbl.set_markup(
                f"<b>{GLib.markup_escape_text(caption)}:</b> "
                f"{GLib.markup_escape_text(str(value))}")
            lbl.set_halign(Gtk.Align.START)
            lbl.set_xalign(0)
            lbl.set_wrap(True)
            box.append(lbl)

        _field(_("Version"), getattr(info, 'version', None) or "—")
        if getattr(info, 'api_version', None) is not None:
            _field(_("API version"), info.api_version)
        if info.permissions:
            _field(_("Permissions"), ", ".join(info.permissions))

        url = self._plugin_homepage(info)
        if url:
            link = Gtk.LinkButton.new_with_label(url, _("View source ↗"))
            link.set_halign(Gtk.Align.START)
            box.append(link)
        else:
            _field(_("Source"), _("unknown"))

        dlg.set_extra_child(box)
        dlg.add_response('close', _("Close"))
        dlg.present(self._dialog_parent())

    def _plugin_consent(self, *, name, permissions, action, on_accept,
                        on_decline=None, sha256=None, verified=False):
        """Trust dialog shown before enabling/installing third-party code:
        lists declared permissions and (for a .zip) the archive's SHA-256, with
        an optional expected-hash check."""
        dlg = Adw.AlertDialog(
            heading=_("{action} “{name}”?").format(action=action, name=name),
            body=_("Plugins run with full application privileges and are not "
                   "sandboxed. Only continue if you trust the source."))
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        head = Gtk.Label(label=_("Requested permissions:") if permissions
                         else _("No special permissions declared."))
        head.add_css_class('heading')
        head.set_halign(Gtk.Align.START)
        head.set_wrap(True)
        body.append(head)
        if permissions:
            lbl = Gtk.Label(label="\n".join("• " + str(p) for p in permissions))
            lbl.set_halign(Gtk.Align.START)
            lbl.set_xalign(0)
            body.append(lbl)
        note = Gtk.Label(label=_("Permissions are declared by the author for "
                                 "transparency; they are not enforced. Changes "
                                 "take effect after restarting SSH Pilot."))
        note.add_css_class('dim-label')
        note.add_css_class('caption')
        note.set_halign(Gtk.Align.START)
        note.set_xalign(0)
        note.set_wrap(True)
        body.append(note)
        expected_entry = None
        if sha256 is not None:
            sha_head = Gtk.Label(label=_("SHA-256"))
            sha_head.add_css_class('heading')
            sha_head.set_halign(Gtk.Align.START)
            sha_val = Gtk.Label(label=sha256)
            sha_val.add_css_class('caption')
            sha_val.set_selectable(True)
            sha_val.set_wrap(True)
            sha_val.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            sha_val.set_xalign(0)
            sha_val.set_halign(Gtk.Align.START)
            body.append(sha_head)
            body.append(sha_val)
            if verified:
                ok = Gtk.Label(label=_("✓ Verified against the registry checksum"))
                ok.add_css_class('success')
                ok.add_css_class('caption')
                ok.set_halign(Gtk.Align.START)
                body.append(ok)
            else:
                expected_entry = Gtk.Entry()
                expected_entry.set_placeholder_text(_("Expected SHA-256 (optional)"))
                body.append(expected_entry)
        dlg.set_extra_child(body)
        dlg.add_response('cancel', _("Cancel"))
        dlg.add_response('ok', action)
        dlg.set_response_appearance('ok', Adw.ResponseAppearance.SUGGESTED)

        def _resp(_d, response):
            if response != 'ok':
                if on_decline:
                    on_decline()
                return
            if sha256 is not None and expected_entry is not None:
                want = expected_entry.get_text().strip()
                if want and want.lower() != sha256.lower():
                    self._alert(_("Checksum mismatch"),
                                _("The archive's SHA-256 doesn't match the "
                                  "expected value; install cancelled."))
                    if on_decline:
                        on_decline()
                    return
            on_accept()
        dlg.connect('response', _resp)
        dlg.present(self._dialog_parent())

    def _install_from_folder(self):
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Select plugin folder"))

        def _done(dlg, result):
            try:
                gfile = dlg.select_folder_finish(result)
            except Exception:
                return
            if gfile and gfile.get_path():
                self._install_plugin_from_dir(Path(gfile.get_path()))
        dialog.select_folder(self._dialog_parent(), None, _done)

    def _install_from_zip(self):
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Select plugin ZIP"))
        try:
            filt = Gtk.FileFilter()
            filt.set_name(_("ZIP archives"))
            filt.add_pattern('*.zip')
            filters = Gio.ListStore.new(Gtk.FileFilter)
            filters.append(filt)
            dialog.set_filters(filters)
        except Exception:
            pass

        def _done(dlg, result):
            try:
                gfile = dlg.open_finish(result)
            except Exception:
                return
            if gfile and gfile.get_path():
                self._install_plugin_from_zip(Path(gfile.get_path()))
        dialog.open(self._dialog_parent(), None, _done)

    @staticmethod
    def _locate_manifest_dir(root: Path):
        """The directory containing plugin.json: root itself, or its single
        plugin subdirectory (handles zips that wrap the plugin in a folder)."""
        if (root / 'plugin.json').is_file():
            return root
        candidates = [d for d in root.iterdir()
                      if d.is_dir() and (d / 'plugin.json').is_file()]
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def _sha256_file(path) -> str:
        h = hashlib.sha256()
        with open(path, 'rb') as fh:
            for chunk in iter(lambda: fh.read(65536), b''):
                h.update(chunk)
        return h.hexdigest()

    @classmethod
    def _verify_sha256(cls, path, expected):
        """True/False if an expected hash is given, else None (nothing to check)."""
        expected = (expected or '').strip().lower()
        if not expected:
            return None
        return cls._sha256_file(path) == expected

    def _install_plugin_from_zip(self, zip_path: Path, verified: bool = False,
                                 on_abort=None):
        try:
            # Read once: hashing the path and then extracting whatever is at
            # that path later let anyone who can write its folder swap the
            # archive after the checksum check.
            with open(zip_path, 'rb') as handle:
                archive = handle.read(_PLUGIN_ZIP_MAX_BYTES + 1)
            if len(archive) > _PLUGIN_ZIP_MAX_BYTES:
                raise _PluginArchiveTooLarge()
            sha256 = hashlib.sha256(archive).hexdigest()
            tmp = Path(tempfile.mkdtemp(prefix='sshpilot-plugin-'))
            with zipfile.ZipFile(io.BytesIO(archive)) as zf:
                # Unpacked before the trust prompt: bound what it expands to.
                infos = zf.infolist()
                if (len(infos) > _PLUGIN_ZIP_MAX_MEMBERS
                        or sum(info.file_size for info in infos) > _PLUGIN_UNPACKED_MAX_BYTES):
                    shutil.rmtree(tmp, ignore_errors=True)
                    raise _PluginArchiveTooLarge()
                for member in zf.namelist():
                    # zip-slip guard: refuse paths escaping the temp dir.
                    dest = (tmp / member).resolve()
                    if not str(dest).startswith(str(tmp.resolve()) + os.sep) and dest != tmp.resolve():
                        self._alert(_("Install failed"),
                                    _("The archive contains an unsafe path."))
                        shutil.rmtree(tmp, ignore_errors=True)
                        if on_abort:
                            on_abort()
                        return
                zf.extractall(tmp)
            self._install_plugin_from_dir(tmp, _cleanup=tmp, sha256=sha256,
                                          verified=verified, on_abort=on_abort)
        except _PluginArchiveTooLarge:
            self._alert(_("Install failed"), _("The archive is too large."))
            if on_abort:
                on_abort()
        except Exception as exc:
            logger.exception("plugin zip install failed")
            self._alert(_("Install failed"), str(exc))
            if on_abort:
                on_abort()

    def _install_plugin_from_dir(self, src: Path, _cleanup: Optional[Path] = None,
                                 sha256: Optional[str] = None, verified: bool = False,
                                 on_abort=None):
        from .plugins.loader import _user_plugin_dir, discover_plugins, is_valid_plugin_id
        from .plugins.api import API_VERSION

        def _abort(heading=None, body=None):
            if _cleanup is not None:
                shutil.rmtree(_cleanup, ignore_errors=True)
            if heading is not None:
                self._alert(heading, body)
            if on_abort:
                on_abort()

        mdir = self._locate_manifest_dir(src)
        if mdir is None:
            return _abort(_("Install failed"), _("No plugin.json found."))
        try:
            meta = json.loads((mdir / 'plugin.json').read_text(encoding='utf-8'))
        except Exception as exc:
            return _abort(_("Install failed"), _("Invalid plugin.json: {error}").format(error=exc))
        pid = meta.get('id')
        if not pid:
            return _abort(_("Install failed"), _("plugin.json has no 'id'."))
        if not is_valid_plugin_id(pid):
            # The id names the install directory, so it must not be a path.
            return _abort(_("Install failed"),
                          _("Invalid plugin.json: {error}").format(error=f"id {pid!r}"))
        if meta.get('api_version') != API_VERSION[0]:
            return _abort(_("Incompatible plugin"),
                          _("This plugin targets API v{required}, but this app provides v{provided}.").format(
                              required=meta.get('api_version'), provided=API_VERSION[0]))
        if not (mdir / '__init__.py').is_file():
            return _abort(_("Install failed"), _("The plugin has no __init__.py."))
        builtin_ids = {i.plugin_id for i in discover_plugins() if i.builtin}
        if pid in builtin_ids:
            return _abort(_("Install failed"),
                          _("'{plugin}' conflicts with a built-in plugin.").format(plugin=pid))

        dest = _user_plugin_dir() / pid
        permissions = [str(p) for p in (meta.get('permissions') or []) if isinstance(p, str)]

        def _proceed():
            if dest.exists():
                confirm = Adw.AlertDialog(
                    heading=_("Replace plugin?"),
                    body=_("A plugin '{plugin}' is already installed. Replace it?").format(plugin=pid))
                confirm.add_response('cancel', _("Cancel"))
                confirm.add_response('replace', _("Replace"))
                confirm.set_response_appearance('replace', Adw.ResponseAppearance.DESTRUCTIVE)

                def _resp(dlg, response):
                    if response == 'replace':
                        self._finish_install(mdir, dest, meta, _cleanup)
                    else:
                        _abort()
                confirm.connect('response', _resp)
                confirm.present(self._dialog_parent())
                return
            self._finish_install(mdir, dest, meta, _cleanup)

        # Trust gate: show permissions + the archive's SHA-256 before installing.
        self._plugin_consent(name=meta.get('name', pid), permissions=permissions,
                             sha256=sha256, verified=verified, action=_("Install"),
                             on_accept=_proceed, on_decline=lambda: _abort())

    def _finish_install(self, mdir: Path, dest: Path, meta: dict,
                        cleanup: Optional[Path]):
        from .plugins.loader import _user_plugin_dir, is_valid_plugin_id

        try:
            # Second line of defence: never replace anything but one plugin
            # directory directly under the user plugin directory.
            if (not is_valid_plugin_id(dest.name)
                    or dest.parent.resolve() != _user_plugin_dir().resolve()):
                raise ValueError(f"refusing to install outside the plugin folder: {dest}")
            if dest.exists():
                shutil.rmtree(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(mdir, dest)
        except Exception as exc:
            logger.exception("plugin copy failed")
            self._alert(_("Install failed"), str(exc))
            return
        finally:
            if cleanup is not None:
                shutil.rmtree(cleanup, ignore_errors=True)
        pid = meta['id']
        enabled = set(self.config.get_setting('plugins.enabled', []) or [])
        enabled.add(pid)
        self.config.set_setting('plugins.enabled', sorted(enabled))
        self._rebuild_plugins_page()
        self._alert(_("Plugin installed"),
                    _("Installed '{plugin}'. Restart SSH Pilot to load it.").format(
                        plugin=meta.get('name', pid)))

    def _confirm_remove_plugin(self, info):
        confirm = Adw.AlertDialog(
            heading=_("Remove plugin?"),
            body=_("Delete '{name}' from disk? This cannot be undone.").format(name=info.name))
        confirm.add_response('cancel', _("Cancel"))
        confirm.add_response('remove', _("Remove"))
        confirm.set_response_appearance('remove', Adw.ResponseAppearance.DESTRUCTIVE)
        confirm.connect('response',
                        lambda _d, r, i=info: self._remove_plugin(i) if r == 'remove' else None)
        confirm.present(self._dialog_parent())

    def _remove_plugin(self, info):
        try:
            shutil.rmtree(info.path)
        except Exception as exc:
            logger.exception("plugin remove failed")
            self._alert(_("Remove failed"), str(exc))
            return
        for key in ('plugins.enabled', 'plugins.disabled'):
            ids = set(self.config.get_setting(key, []) or [])
            if info.plugin_id in ids:
                ids.discard(info.plugin_id)
                self.config.set_setting(key, sorted(ids))
        self._rebuild_plugins_page()
        self._alert(_("Plugin removed"),
                    _("Removed '{name}'. Restart SSH Pilot to unload it if it was active.").format(
                        name=info.name))

    def _add_plugin_page_gear(self, row, plugin_id):
        """If an *active* plugin has registered a UI page, add a gear button to
        its row that opens that page (and closes Preferences)."""
        host = getattr(self.parent_window, 'plugin_host', None)
        ui = getattr(host, 'ui', None) if host else None
        pages = ui.page_ids_for_plugin(plugin_id) if ui else []
        if not pages:
            return
        from sshpilot import icon_utils
        gear = Gtk.Button()
        # Sized like the other icon buttons (16px symbolic + .image-button) so the
        # bundled icon doesn't change row height.
        gear.set_child(icon_utils.new_image_from_icon_name('settings-symbolic', 16))
        gear.add_css_class('flat')
        gear.add_css_class('image-button')
        gear.set_valign(Gtk.Align.CENTER)
        gear.set_tooltip_text(_("Open plugin page"))
        gear.connect('clicked', lambda _b, fid=pages[0]: self._open_plugin_page(fid))
        # Added as the first suffix → leftmost of the action cluster, before the
        # toggle (gear, toggle, info, delete).
        row.add_suffix(gear)

    def _open_plugin_page(self, full_id):
        host = getattr(self.parent_window, 'plugin_host', None)
        ui = getattr(host, 'ui', None) if host else None
        if ui is not None:
            ui.open_page(full_id)
        # The plugin tab opens in the main window, which Settings (transient
        # for it) covers: step out of Settings and bring the tab forward.
        if self.parent_window is not None:
            leave = getattr(self.parent_window, 'leave_preferences', None)
            if callable(leave):
                leave()
            self.parent_window.present()

    def _mark_plugin_restart_needed(self, row=None):
        """Subtitle + dialog: plugins load/unload only on the next launch."""
        if row is not None:
            row.set_subtitle(_("Restart SSH Pilot to apply"))
        self._prompt_restart_required(
            _("Plugins load and unload only after restarting SSH Pilot."))

    def _on_builtin_plugin_toggled(self, plugin_id, active, row=None):
        disabled = set(self.config.get_setting('plugins.disabled', []) or [])
        if active:
            disabled.discard(plugin_id)
        else:
            disabled.add(plugin_id)
        self.config.set_setting('plugins.disabled', sorted(disabled))
        self._mark_plugin_restart_needed(row)

    def _set_user_plugin_enabled(self, plugin_id, on):
        enabled = set(self.config.get_setting('plugins.enabled', []) or [])
        if on:
            enabled.add(plugin_id)
        else:
            enabled.discard(plugin_id)
        self.config.set_setting('plugins.enabled', sorted(enabled))

    def _on_user_plugin_toggled(self, plugin_id, active, row=None,
                                permissions=None, switch=None):
        if getattr(self, '_suppress_toggle', False):
            return
        if not active:
            self._set_user_plugin_enabled(plugin_id, False)
            self._mark_plugin_restart_needed(row)
            return

        # Enabling runs third-party code with full privileges — get consent first.
        def _accept():
            self._set_user_plugin_enabled(plugin_id, True)
            self._mark_plugin_restart_needed(row)

        def _decline():
            # Revert the toggle (the manual switch; ActionRow has no set_active).
            target = switch if switch is not None else row
            if target is not None:
                self._suppress_toggle = True
                target.set_active(False)
                self._suppress_toggle = False

        self._plugin_consent(name=plugin_id, permissions=permissions or [],
                             action=_("Enable"), on_accept=_accept, on_decline=_decline)

    def _create_command_blocks_page(self):
        """Build the Command Snippets preferences page."""
        page = Adw.PreferencesPage()

        group = Adw.PreferencesGroup(title=_("Behavior"))

        insert_only_row = Adw.SwitchRow()
        insert_only_row.set_title(_("Insert Only (no execute)"))
        insert_only_row.set_subtitle(_("Paste the command into the terminal without running it"))
        insert_only_row.set_active(bool(self.config.get_setting('command_blocks.insert_only', False)))
        insert_only_row.connect('notify::active', lambda r, _: self.config.set_setting('command_blocks.insert_only', r.get_active()))
        group.add(insert_only_row)

        page.add(group)
        return page

    def _sync_group_color_display_row(self, value):
        if not hasattr(self, 'group_color_display_row') or self.group_color_display_row is None:
            return

        try:
            normalized = str(value).lower()
        except Exception:
            normalized = 'fill'

        if normalized not in getattr(self, '_group_color_display_values', list(GROUP_COLOR_DISPLAY_MODES)):
            normalized = 'fill'

        target_index = self._group_color_display_values.index(normalized)
        if self.group_color_display_row.get_selected() == target_index:
            return

        self._group_display_sync = True
        try:
            self.group_color_display_row.set_selected(target_index)
        finally:
            self._group_display_sync = False

    def _sync_group_tab_color_switch(self, value):
        if not hasattr(self, 'group_color_tab_switch') or self.group_color_tab_switch is None:
            return

        desired_state = bool(value)
        if self.group_color_tab_switch.get_active() == desired_state:
            return

        self._group_tab_color_sync = True
        try:
            self.group_color_tab_switch.set_active(desired_state)
        finally:
            self._group_tab_color_sync = False

    def _sync_group_terminal_color_switch(self, value):
        if not hasattr(self, 'group_color_terminal_switch') or self.group_color_terminal_switch is None:
            return

        desired_state = bool(value)
        if self.group_color_terminal_switch.get_active() == desired_state:
            return

        self._group_terminal_color_sync = True
        try:
            self.group_color_terminal_switch.set_active(desired_state)
        finally:
            self._group_terminal_color_sync = False

    def _on_config_setting_changed(self, _config, key, value):
        if key in ('app-startup-behavior', 'ui.sidebar_hide_on_startup'):
            # Deferred: the change may come from one of these controls while
            # its radio group is mid-toggle, and setting a radio re-entrantly
            # there leaves two of them active.
            if not getattr(self, '_startup_layout_sync_pending', False):
                self._startup_layout_sync_pending = True
                GLib.idle_add(self._sync_startup_layout_controls)
        if key.startswith(('ui.group_color', 'ui.sidebar_')):
            self._schedule_group_preview_refresh()
        if key == 'terminal.theme':
            self._sync_terminal_theme_chooser()
        elif key == 'terminal.custom_themes':
            self._sync_terminal_theme_chooser(rebuild=True)
        elif key == 'ui.group_color_display':
            self._sync_group_color_display_row(value)
            self._sync_rounded_corners_row(value)
            self._trigger_sidebar_refresh()
        elif key == 'ui.group_color_child_rows':
            self._sync_group_color_child_rows(value)
            self._trigger_sidebar_refresh()
        elif key == 'ui.use_group_color_in_tab':
            self._sync_use_group_color_in_tab(value)
            self._trigger_terminal_style_refresh()
        elif key == 'ui.use_group_color_in_terminal':
            self._sync_use_group_color_in_terminal(value)
            self._trigger_terminal_style_refresh()
        elif key == 'terminal.encoding':
            if self._suppress_encoding_config_handler:
                return
            # Don't show toast if the change was initiated by user selection
            notify_user = not self._user_initiated_encoding_change
            self._user_initiated_encoding_change = False  # Reset flag
            GLib.idle_add(self._sync_encoding_row_selection, value or '', notify_user)

    def _sync_group_color_child_rows(self, value):
        if not hasattr(self, 'child_rows_color_row') or self.child_rows_color_row is None:
            return

        target_state = bool(value)
        if self.child_rows_color_row.get_active() == target_state:
            return

        self._child_rows_color_sync = True
        try:
            self.child_rows_color_row.set_active(target_state)
        finally:
            self._child_rows_color_sync = False

    def _sync_use_group_color_in_tab(self, value):
        if not hasattr(self, 'tab_group_color_row') or self.tab_group_color_row is None:
            return

        target_state = bool(value)
        if self.tab_group_color_row.get_active() == target_state:
            return

        self._tab_color_sync = True
        try:
            self.tab_group_color_row.set_active(target_state)
        finally:
            self._tab_color_sync = False

    def _sync_use_group_color_in_terminal(self, value):
        if not hasattr(self, 'terminal_group_color_row') or self.terminal_group_color_row is None:
            return

        target_state = bool(value)
        if self.terminal_group_color_row.get_active() == target_state:
            return

        self._terminal_color_sync = True
        try:
            self.terminal_group_color_row.set_active(target_state)
        finally:
            self._terminal_color_sync = False


    def _on_destroy(self, *_args):
        if getattr(self, '_config_signal_id', None) and hasattr(self.config, 'disconnect'):
            try:
                self.config.disconnect(self._config_signal_id)
            except Exception:
                pass
            self._config_signal_id = None

    def on_accent_color_changed(self, color_button):
        """Handle accent color change"""
        color = color_button.get_rgba()
        color_str = color.to_string()
        self.config.set_setting('accent-color-override', color_str)
        logger.info(f"Accent color changed to: {color_str}")
        self.refresh_color_buttons()
        self.apply_color_overrides()

    def on_reset_colors_clicked(self, button):
        """Reset color overrides to default"""
        self.config.set_setting('accent-color-override', None)
        self.refresh_color_buttons()
        logger.info("Accent color override reset to default")
        self.apply_color_overrides()

    def refresh_color_buttons(self):
        """Update color button appearance to reflect settings"""
        self._set_color_button(
            self.accent_color_button,
            self.accent_color_row,
            'accent-color-override',
            Gdk.RGBA(0.2, 0.5, 0.9, 1.0),
            _('Using system accent color'),
        )

    def _set_color_button(self, button, row, setting_name, default_rgba, default_subtitle):
        saved_color = self.config.get_setting(setting_name, None)
        if saved_color:
            color = Gdk.RGBA()
            color.parse(saved_color)
            button.set_rgba(color)
            button.set_opacity(1.0)
            row.set_subtitle(saved_color)
        else:
            button.set_rgba(default_rgba)
            button.set_opacity(0.4)
            row.set_subtitle(default_subtitle)

    def apply_color_overrides(self):
        """Apply color overrides to the application"""
        try:
            accent_color = self.config.get_setting('accent-color-override', None)

            if not accent_color:
                self.remove_color_override_provider()
                return

            from .accent_override_css import build_accent_override_css

            provider = Gtk.CssProvider()
            provider.load_from_data(build_accent_override_css(accent_color).encode('utf-8'))

            display = Gdk.Display.get_default()
            if display:
                self.remove_color_override_provider()
                Gtk.StyleContext.add_provider_for_display(
                    display,
                    provider,
                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
                )
                display._color_override_provider = provider
                logger.info("Applied accent color override")

        except Exception as e:
            logger.error(f"Failed to apply color overrides: {e}")

    def remove_color_override_provider(self):
        """Remove color override CSS provider"""
        try:
            display = Gdk.Display.get_default()
            if display and hasattr(display, '_color_override_provider'):
                Gtk.StyleContext.remove_provider_for_display(display, display._color_override_provider)
                delattr(display, '_color_override_provider')
        except Exception as e:
            logger.error(f"Failed to remove color override provider: {e}")

    def _sync_keepalive_subtitle(self):
        """Show the values the keepalive switch sends on its collapsed row."""
        self.apply_default_keepalive_row.set_subtitle(
            _(
                "ServerAliveInterval {interval}, ServerAliveCountMax {count}. "
                "Used for hosts whose SSH configuration sets no keepalive."
            ).format(
                interval=int(self.keepalive_interval_row.get_value()),
                count=int(self.keepalive_count_row.get_value()),
            )
        )

    def _extra_ssh_option_strings(self):
        """The usable Additional Options rows as stored ``Keyword=value`` strings."""
        option_list = getattr(self, 'extra_options_list', None)
        if option_list is None:
            return []
        from .ssh_option_list import strings_from_options

        return list(strings_from_options(option_list.get_options()))

    def _show_applied_extra_ssh_options(self, options):
        """Make the Additional Options rows show *options* as the saved value."""
        option_list = getattr(self, 'extra_options_list', None)
        if option_list is None:
            return
        from .ssh_option_list import options_from_strings

        option_list.set_options(options_from_strings(options))

    def _collect_ssh_override_patch(self):
        """Read the SSH override fields from the page rows."""
        return {
            "connect_timeout": int(self.connect_timeout_row.get_value()),
            "strict_host_key_checking": str(self.strict_host_row.get_value() or ""),
            "compression": str(self.compression_row.get_value() or ""),
            "verbosity": int(self.verbosity_row.get_value()),
            "debug_enabled": bool(self.debug_enabled_row.get_active()),
            "extra_options": self._extra_ssh_option_strings(),
            "address_family": str(self.address_family_row.get_value() or ""),
            "legacy_algorithms": bool(self.legacy_algorithms_row.get_active()),
        }

    def _apply_ssh_override_values_to_rows(self, snapshot):
        """Populate the page rows from a daemon ``GlobalSshOverrides``.

        Every row on this page autosaves on change, so setting values here
        (already-saved daemon state) must not re-trigger a save.
        """
        self._suppress_advanced_ssh_autosave = True
        try:
            self.connect_timeout_row.set_value(int(snapshot.connect_timeout))
            self.strict_host_row.set_value(str(snapshot.strict_host_key_checking or ""))
            self.compression_row.set_value(str(snapshot.compression or ""))
            self.verbosity_row.set_value(int(snapshot.verbosity))
            self.debug_enabled_row.set_active(bool(snapshot.debug_enabled))
            self._show_applied_extra_ssh_options(snapshot.extra_options)
            self.address_family_row.set_value(str(snapshot.address_family or ""))
            self.legacy_algorithms_row.set_active(bool(snapshot.legacy_algorithms))
        finally:
            self._suppress_advanced_ssh_autosave = False

    def _snapshot_advanced_ssh_rows(self):
        """Read every row on the Advanced SSH page into a plain dict."""
        snapshot = dict(self._collect_ssh_override_patch())
        snapshot['apply_default_keepalive'] = bool(self.apply_default_keepalive_row.get_active())
        snapshot['default_keepalive_interval'] = int(self.keepalive_interval_row.get_value())
        snapshot['default_keepalive_count'] = int(self.keepalive_count_row.get_value())
        snapshot['controlmaster'] = bool(self.controlmaster_row.get_active())
        return snapshot

    def _restore_advanced_ssh_rows(self, snapshot):
        """Write a snapshot from ``_snapshot_advanced_ssh_rows`` back to the rows.

        Used to roll a row back to its last-saved value after a failed
        autosave, so the page never displays a value that isn't actually
        applied. Guarded so the restore itself doesn't re-trigger a save.
        """
        self._suppress_advanced_ssh_autosave = True
        try:
            self.connect_timeout_row.set_value(snapshot['connect_timeout'])
            self.keepalive_interval_row.set_value(snapshot['default_keepalive_interval'])
            self.keepalive_count_row.set_value(snapshot['default_keepalive_count'])
            self.strict_host_row.set_value(str(snapshot.get('strict_host_key_checking') or ""))
            self.compression_row.set_value(str(snapshot.get('compression') or ""))
            self.verbosity_row.set_value(snapshot['verbosity'])
            self.debug_enabled_row.set_active(snapshot['debug_enabled'])
            self._show_applied_extra_ssh_options(snapshot.get('extra_options', ()))
            self.address_family_row.set_value(str(snapshot.get('address_family') or ""))
            self.legacy_algorithms_row.set_active(bool(snapshot.get('legacy_algorithms', False)))
            self.apply_default_keepalive_row.set_active(snapshot['apply_default_keepalive'])
            self.controlmaster_row.set_active(snapshot['controlmaster'])
        finally:
            self._suppress_advanced_ssh_autosave = False

    def _on_advanced_ssh_field_changed(self, row, _pspec):
        """Persist an Advanced SSH row the instant its value changes.

        Every row's displayed value is a claim about what's applied right
        now, so none of them can wait for Done. On failure the whole page is
        rolled back to its last-saved snapshot so it never shows a value that
        didn't actually save.
        """
        if self._suppress_advanced_ssh_autosave:
            return
        if self.save_advanced_ssh_settings():
            self._advanced_ssh_last_good_snapshot = self._snapshot_advanced_ssh_rows()
        else:
            self._show_ssh_save_failure()
            if self._advanced_ssh_last_good_snapshot is not None:
                self._restore_advanced_ssh_rows(self._advanced_ssh_last_good_snapshot)

    def save_advanced_ssh_settings(self):
        """Persist advanced SSH settings from the preferences UI.

        Config-owned rows (``ssh.apply_default_keepalive``, ``ssh.controlmaster``,
        file-manager settings) persist first — each ``set_setting`` writes the
        file immediately.  The daemon-owned SSH override fields are
        submitted through the controller last; on success the legacy Config
        cache is refreshed from the authoritative file without writing it back,
        so a later Config-owned write cannot clobber the daemon state.

        Before any Config-owned write the legacy cache is refreshed from the
        authoritative file.  A stale cache would otherwise rewrite an older
        SSH-overrides revision back to disk on the first ``set_setting``,
        silently clobbering a concurrent daemon mutation.  If that strict
        refresh fails nothing is written: the method returns ``False``.

        Returns ``True`` on success.  On a validation, revision-conflict,
        unsupported-capability, or persistence failure the daemon mutation
        failed: the page stays open, the controller snapshot is preserved, and
        no ControlMaster sessions are expired.  The Config-owned rows that the
        page rolls back on failure are rewound on disk too, so the file and the
        rows can never disagree about what is applied.
        """
        config_owned_rollback = {}
        try:
            controller = self.ssh_overrides_controller
            page_built = hasattr(self, 'connect_timeout_row')

            if page_built and getattr(self, "_ssh_overrides_unavailable", False):
                logger.info("Cannot save SSH overrides while the daemon is unavailable")
                return False

            # 0. Refresh the legacy cache from the authoritative file before
            #    any Config-owned write.  A stale cache would rewrite an older
            #    SSH-overrides revision back to disk on the first set_setting,
            #    clobbering a concurrent daemon mutation.
            if controller is not None and page_built:
                try:
                    self.config.reload_json_cache_strict()
                except Exception:
                    logger.warning(
                        "Failed to reload config cache before SSH overrides save",
                        exc_info=True,
                    )
                    return False

            # 1. Config-owned rows persist first (each set_setting saves now).
            #    ``set_setting`` writes the file immediately and has no
            #    rollback, so the pre-write values are captured here: if the
            #    daemon mutation below fails, ``_on_advanced_ssh_field_changed``
            #    rolls these two rows back and the file has to follow, or the
            #    switch would report a value opposite to the one in effect.
            #    Only the keys ``_restore_advanced_ssh_rows`` rolls back are
            #    captured; the file-manager keys are not restored there, so
            #    rewinding them would create the very divergence this prevents.
            if hasattr(self, 'apply_default_keepalive_row'):
                config_owned_rollback['ssh.apply_default_keepalive'] = bool(
                    self.config.get_setting('ssh.apply_default_keepalive', True)
                )
                self.config.set_setting(
                    'ssh.apply_default_keepalive',
                    bool(self.apply_default_keepalive_row.get_active()),
                )
                for key, row, default in (
                    ('ssh.default_keepalive_interval', self.keepalive_interval_row, 15),
                    ('ssh.default_keepalive_count', self.keepalive_count_row, 3),
                ):
                    config_owned_rollback[key] = int(
                        self.config.get_setting(key, default) or default
                    )
                    self.config.set_setting(key, int(row.get_value()))
                self._sync_keepalive_subtitle()
            if hasattr(self, 'controlmaster_row'):
                config_owned_rollback['ssh.controlmaster'] = bool(
                    self.config.get_setting('ssh.controlmaster', False)
                )
                self.config.set_setting(
                    'ssh.controlmaster',
                    bool(self.controlmaster_row.get_active()),
                )

            if getattr(self, 'open_file_manager_externally_row', None) is not None:
                self.config.set_setting(
                    'file_manager.open_externally',
                    bool(self.open_file_manager_externally_row.get_active()),
                )
            if getattr(self, 'file_manager_single_pane_row', None) is not None:
                self.config.set_setting(
                    'file_manager.single_pane',
                    bool(self.file_manager_single_pane_row.get_active()),
                )
            if getattr(self, 'max_concurrent_transfers_row', None) is not None:
                concurrent_value = max(
                    1, min(10, int(self.max_concurrent_transfers_row.get_value()))
                )
                self.config.set_setting(
                    'file_manager.max_concurrent_transfers', concurrent_value
                )

            # 2. The daemon-owned fields go through the controller last.
            if controller is not None and page_built:
                try:
                    controller.update(self._collect_ssh_override_patch())
                except Exception as exc:
                    code = getattr(getattr(exc, "code", None), "value", None)
                    if code in {"transport_closed", "transport_timeout", "daemon_unavailable"}:
                        self.mark_daemon_unavailable()
                        logger.info(
                            "Cannot save SSH overrides while the daemon is unavailable"
                        )
                    else:
                        logger.error(
                            "Failed to save global SSH overrides type=%s code=%s",
                            type(exc).__name__,
                            code,
                        )
                    self._rollback_config_owned_ssh_rows(config_owned_rollback)
                    return False

            # 3. Refresh the legacy cache from the authoritative file so a
            #    later Config-owned write cannot clobber the daemon state.
            if controller is not None and page_built:
                try:
                    self.config.reload_json_cache_strict()
                except Exception:
                    logger.warning(
                        "Failed to reload config cache after SSH overrides save",
                        exc_info=True,
                    )

            manager = None
            if self.parent_window and hasattr(self.parent_window, 'connection_manager'):
                manager = self.parent_window.connection_manager
            if manager and hasattr(manager, 'invalidate_cached_commands'):
                manager.invalidate_cached_commands()
            return True
        except Exception as e:
            logger.error(f"Failed to save advanced SSH settings: {e}")
            self._rollback_config_owned_ssh_rows(config_owned_rollback)
            return False

    def _rollback_config_owned_ssh_rows(self, previous):
        """Rewind the Config-owned SSH keys captured before a failed save.

        ``Config.set_setting`` writes the file the moment it is called, so a
        daemon mutation that fails afterwards leaves the Config-owned keys
        already persisted while the page rolls its rows back — the switch would
        then report the opposite of what ``get_ssh_config`` composes into every
        launch.  Best-effort: a failure to rewind is logged, never raised, so it
        cannot mask the original save error.
        """
        for key, value in (previous or {}).items():
            try:
                self.config.set_setting(key, value)
            except Exception:
                logger.warning(
                    "Failed to roll back Config-owned SSH setting %s", key,
                    exc_info=True,
                )

    def _apply_default_advanced_settings(self):
        """Restore advanced SSH settings to defaults and update the UI.

        Config-owned rows persist first; the daemon-owned SSH override
        fields reset through the controller last.  Returns ``True`` on
        success.  On a daemon failure the page keeps its state and no
        ControlMaster sessions are expired.

        Before any Config-owned write the legacy cache is refreshed from the
        authoritative file so a stale cache cannot rewrite an older
        SSH-overrides revision back to disk.  If that strict refresh fails
        nothing is written: the method returns ``False``.
        """
        try:
            defaults = self.config.get_default_config().get('ssh', {})
            controller = self.ssh_overrides_controller
            page_built = hasattr(self, 'connect_timeout_row')

            # 0. Refresh the legacy cache from the authoritative file before
            #    any Config-owned write (same clobber protection as the save
            #    path).  A malformed file aborts before anything is written.
            if controller is not None and page_built:
                try:
                    self.config.reload_json_cache_strict()
                except Exception:
                    logger.warning(
                        "Failed to reload config cache before SSH overrides reset",
                        exc_info=True,
                    )
                    return False

            # Config-owned rows first (each set_setting saves immediately).
            # These .set_active() calls mirror a save that already happened
            # above, so the autosave handler must not re-trigger on them.
            self._suppress_advanced_ssh_autosave = True
            try:
                if hasattr(self, 'apply_default_keepalive_row'):
                    default_apply = bool(defaults.get('apply_default_keepalive', True))
                    self.config.set_setting('ssh.apply_default_keepalive', default_apply)
                    self.apply_default_keepalive_row.set_active(default_apply)
                    for key, row in (
                        ('default_keepalive_interval', self.keepalive_interval_row),
                        ('default_keepalive_count', self.keepalive_count_row),
                    ):
                        self.config.set_setting(f'ssh.{key}', int(defaults[key]))
                        row.set_value(int(defaults[key]))
                    self._sync_keepalive_subtitle()
                if hasattr(self, 'controlmaster_row'):
                    self.config.set_setting('ssh.controlmaster', False)
                    self.controlmaster_row.set_active(False)
            finally:
                self._suppress_advanced_ssh_autosave = False

            if controller is None:
                # No Preferences row exists for this Config-owned key, but the
                # legacy no-controller reset restored it to its default.
                self.config.set_setting(
                    'ssh.auto_add_host_keys', defaults.get('auto_add_host_keys')
                )

            # The daemon-owned fields reset through the controller last.
            if controller is not None and page_built:
                try:
                    snapshot = controller.reset()
                except Exception as exc:
                    logger.error(f"Failed to reset global SSH overrides: {exc}")
                    self._refresh_advanced_ssh_snapshot()
                    return False
                self._apply_ssh_override_values_to_rows(snapshot)
                try:
                    self.config.reload_json_cache_strict()
                except Exception:
                    logger.warning(
                        "Failed to reload config cache after SSH overrides reset",
                        exc_info=True,
                    )

            manager = None
            if self.parent_window and hasattr(self.parent_window, 'connection_manager'):
                manager = self.parent_window.connection_manager
            if manager and hasattr(manager, 'invalidate_cached_commands'):
                manager.invalidate_cached_commands()
            if page_built:
                self._advanced_ssh_last_good_snapshot = self._snapshot_advanced_ssh_rows()
            return True
        except Exception as e:
            logger.error(f"Failed to apply default advanced SSH settings: {e}")
            self._refresh_advanced_ssh_snapshot()
            return False

    def _refresh_advanced_ssh_snapshot(self):
        """Re-baseline the last-good snapshot to what the rows now show.

        A failed reset still persists the Config-owned keys and still moves
        their rows, so the rows *are* what is on disk.  Leaving the snapshot
        at its pre-reset value would make the next failed edit restore that
        stale value through ``_restore_advanced_ssh_rows`` — under autosave
        suppression, so nothing writes it — leaving the switch contradicting
        the file it claims to describe.  Best-effort: a failure to re-baseline
        is logged, never raised, so it cannot mask the original error.
        """
        if not hasattr(self, 'connect_timeout_row'):
            return
        try:
            self._advanced_ssh_last_good_snapshot = self._snapshot_advanced_ssh_rows()
        except Exception:
            logger.warning(
                "Failed to refresh the advanced SSH last-good snapshot",
                exc_info=True,
            )

    def on_reset_advanced_ssh(self, *args):
        """Ask before resetting: the button wipes every value on the page."""
        dialog = Adw.AlertDialog(
            heading=_("Reset SSH options?"),
            body=_(
                "All settings on this page return to their defaults. "
                "Per-connection settings are not changed."
            ),
        )
        dialog.add_response('cancel', _("Cancel"))
        dialog.add_response('reset', _("Reset"))
        dialog.set_response_appearance('reset', Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')
        dialog.connect('response', self._on_reset_advanced_ssh_response)
        dialog.present(self._dialog_parent())

    def _on_reset_advanced_ssh_response(self, _dialog, response):
        if response == 'reset':
            self.reset_advanced_ssh()

    def reset_advanced_ssh(self):
        """Reset only advanced SSH keys to defaults and update UI.

        A failed reset is a *partial* reset — the Config-owned keys are
        already persisted while the daemon-owned fields keep their old
        values — so the failure is surfaced rather than discarded, the same
        way a failed save is.  Silently swallowing it left the user looking at
        a page where Reset had visibly worked on half the rows.
        """
        try:
            if not self._apply_default_advanced_settings():
                self._show_ssh_save_failure()
        except Exception as e:
            logger.error(f"Failed to reset advanced SSH settings: {e}")
            self._show_ssh_save_failure()

    def on_operation_mode_toggled(self, button):
        """Request a daemon-owned live switch between SSH configuration scopes."""
        try:
            if getattr(self, "_suppress_operation_mode_toggle", False):
                return
            if not button.get_active():
                return
            if getattr(self, "_operation_mode_request_in_flight", False):
                return

            from .api.models.daemon import OperationMode, SetOperationModeRequest

            requested = (
                OperationMode.ISOLATED
                if self.isolated_mode_radio.get_active()
                else OperationMode.DEFAULT
            )
            owner = getattr(self, "parent_window", None)
            client = getattr(self, "client", None) or getattr(owner, "client", None)
            bridge = getattr(self, "client_bridge", None) or getattr(owner, "client_bridge", None)
            try:
                from .api.capabilities import Capability
                mode_supported = (
                    client is not None
                    and client.get_capabilities().supports(Capability.OPERATION_MODE)
                )
            except Exception:
                mode_supported = False
            if client is None or bridge is None or not mode_supported:
                if owner is not None and hasattr(owner, "_show_daemon_unavailable_dialog"):
                    owner._show_daemon_unavailable_dialog()
                return

            self._operation_mode_request_in_flight = True
            self._set_operation_mode_controls_sensitive(False)
            previous_mode = self._confirmed_operation_mode
            if previous_mode is None:
                raise RuntimeError("operation mode has not been confirmed by the daemon")

            def _restore():
                # A rejected/recovery result is not a new confirmation. Keep
                # the last mode confirmed by this Preferences instance.
                self._set_operation_mode_radios(
                    previous_mode is OperationMode.ISOLATED
                )

            def _on_success(result):
                try:
                    if not result.accepted:
                        _restore()
                        if owner is not None and getattr(result, "recovery_required", False):
                            if hasattr(owner, "_show_operation_mode_recovery"):
                                owner._show_operation_mode_recovery(result.message)
                        elif getattr(result, "conflict", False):
                            # Live sessions/transfers/forwards are blocking a
                            # live switch. Restore the previous "restart to
                            # apply" UX instead of a bare rejection dialog,
                            # via the existing restart-with-confirmation flow.
                            def _on_restart_complete(mode=requested):
                                if owner is not None:
                                    owner._requested_operation_mode = mode
                                    # The daemon restart already closed every
                                    # session the user agreed to lose, so the
                                    # app restarts without asking again --
                                    # once the reconnected daemon confirms the
                                    # mode actually applied.
                                    owner._pending_mode_change_restart = True
                                self._schedule_daemon_reconnect_after_restart()

                            def _on_restart_cancelled():
                                # Nothing changed (no restart, no mode
                                # switch): the controls we disabled below in
                                # anticipation of a restart must not stay
                                # stuck disabled just because the user (or
                                # the forced restart itself) declined.
                                self._set_operation_mode_controls_sensitive(True)

                            self._request_daemon_restart(
                                on_complete=_on_restart_complete,
                                on_cancel=_on_restart_cancelled,
                            )
                        elif owner is not None and hasattr(owner, "_show_operation_mode_rejection"):
                            owner._show_operation_mode_rejection(result.message)
                        return
                    isolated = result.active_mode is OperationMode.ISOLATED
                    self._set_operation_mode_radios(isolated)
                    self._confirmed_operation_mode = result.active_mode
                    if owner is not None:
                        apply_mode = getattr(owner, "_apply_confirmed_operation_mode", None)
                        if callable(apply_mode):
                            apply_mode(result.active_mode)
                    self._update_operation_mode_styles()
                    self._populate_operation_mode_files(result)
                    if result.active_mode is not previous_mode:
                        # The two modes are separate workspaces, and this
                        # window was built against the one being left: open
                        # tabs, editors and dialogs all still refer to the
                        # other root's connections. Restarting is how this
                        # used to work, and it is what makes the whole class
                        # of stale references go away rather than chasing
                        # each widget. The daemon has already persisted the
                        # new mode, so the relaunched app comes up in it.
                        self._prompt_operation_mode_restart()
                finally:
                    self._operation_mode_request_in_flight = False
                    self._set_operation_mode_controls_sensitive(
                        bool(result.accepted) and not getattr(result, "recovery_required", False)
                    )

            def _on_error(error):
                try:
                    _restore()
                    if owner is not None and hasattr(owner, "_show_daemon_unavailable_dialog"):
                        owner._show_daemon_unavailable_dialog(error)
                    else:
                        logger.error("Operation mode unavailable: %s", error)
                finally:
                    self._operation_mode_request_in_flight = False
                    # A transport failure is not a rejected transition. Keep
                    # both controls unavailable until a daemon status result
                    # confirms that retrying is safe.
                    self._set_operation_mode_controls_sensitive(False)

            bridge.submit(
                lambda: client.set_operation_mode(SetOperationModeRequest(mode=requested)),
                on_success=_on_success,
                on_error=_on_error,
            )

        except Exception as e:
            self._operation_mode_request_in_flight = False
            self._set_operation_mode_controls_sensitive(False)
            logger.error(f"Failed to toggle isolated SSH mode: {e}")

    def _update_operation_mode_styles(self):
        """Ensure neither operation mode row appears disabled."""
        for row in (self.default_mode_row, self.isolated_mode_row):
            row.remove_css_class('dim-label')

    def _initialize_encoding_selector(self, appearance_group):
        self.encoding_row = Adw.ComboRow()
        self.encoding_row.set_title(_("Encoding"))
        self.encoding_row.set_subtitle(_("Character encoding for the integrated terminal"))

        self._encoding_options = self._collect_supported_encodings()
        self._encoding_codes = [code for code, _unused in self._encoding_options]

        encoding_list = Gtk.StringList()
        for code, description in self._encoding_options:
            display_label = description or code
            if description and description != code:
                display_label = f"{code} — {description}"
            encoding_list.append(display_label)

        self.encoding_row.set_model(encoding_list)
        self.encoding_row.connect('notify::selected', self.on_encoding_selection_changed)
        appearance_group.add(self.encoding_row)

        current_encoding = self.config.get_setting('terminal.encoding', 'UTF-8')
        self._sync_encoding_row_selection(current_encoding, notify_user=True)

        # Update visibility based on current backend
        self._update_encoding_row_visibility()

    def _is_pyxterm_backend(self) -> bool:
        backend = (self.config.get_setting('terminal.backend', 'vte') or 'vte').lower()
        return backend in ('pyxterm', 'pyxterm2')

    def _is_gtkghostty_backend(self) -> bool:
        backend = (self.config.get_setting('terminal.backend', 'vte') or 'vte').lower()
        return backend == 'gtkghostty'

    def _collect_supported_encodings(self):
        """Collect supported encodings based on current backend"""
        # For PyXterm.js backend, provide xterm.js compatible encodings
        # According to https://xtermjs.org/docs/guides/encoding/
        # xterm.js uses UTF-8/UTF-16 natively, legacy encodings via luit/iconv
        if self._is_pyxterm_backend():
            # xterm.js native encodings
            options = [
                ('UTF-8', 'Unicode (UTF-8)'),
                ('UTF-16', 'Unicode (UTF-16)'),
            ]

            # Legacy encodings, transcoded at the PTY bridge level (luit)
            options.extend(LEGACY_ENCODINGS)
            return options

        # gtkghostty converts legacy encodings in the widget (UTF-16 is not
        # ASCII-compatible, so it is not offered).
        if self._is_gtkghostty_backend():
            return [('UTF-8', 'Unicode (UTF-8)'), *LEGACY_ENCODINGS]

        # VTE (GTK4) is UTF-8-only and set_encoding is unsupported, so there is
        # nothing to enumerate — and the encoding row is hidden for VTE anyway
        # (_update_encoding_row_visibility). Return a static list instead of
        # instantiating a throwaway Vte.Terminal() on the main thread.
        return [('UTF-8', 'Unicode (UTF-8)')]

    def _sync_encoding_row_selection(self, encoding, notify_user=False):
        if not hasattr(self, 'encoding_row') or self.encoding_row is None:
            return

        requested = encoding.strip() if isinstance(encoding, str) else ''
        fallback_code = self._encoding_codes[0] if self._encoding_codes else 'UTF-8'
        fallback_required = False
        index = 0

        canonical_index = None
        if requested:
            if requested in self._encoding_codes:
                canonical_index = self._encoding_codes.index(requested)
            else:
                lower_requested = requested.lower()
                for idx, code in enumerate(self._encoding_codes):
                    if code.lower() == lower_requested:
                        canonical_index = idx
                        break
            if canonical_index is not None:
                index = canonical_index
            else:
                fallback_required = True
        else:
            canonical_index = 0 if self._encoding_codes else None

        if canonical_index is None:
            try:
                index = self._encoding_codes.index(fallback_code)
            except ValueError:
                index = 0
            target_code = fallback_code
        else:
            target_code = self._encoding_codes[index]
            if fallback_required:
                target_code = fallback_code
                index = self._encoding_codes.index(target_code) if target_code in self._encoding_codes else 0
        if fallback_required and canonical_index is None:
            target_code = fallback_code
            index = self._encoding_codes.index(target_code) if target_code in self._encoding_codes else 0

        if self.encoding_row.get_selected() != index:
            self._encoding_selection_sync = True
            try:
                self.encoding_row.set_selected(index)
            finally:
                self._encoding_selection_sync = False

        if not requested:
            self._update_encoding_config_if_needed(target_code)
        elif fallback_required:
            if notify_user:
                self._handle_invalid_encoding_selection(requested or encoding, target_code)
            self._update_encoding_config_if_needed(target_code)
        elif target_code != requested:
            self._update_encoding_config_if_needed(target_code)

    def _handle_invalid_encoding_selection(self, requested, fallback):
        message = _(
            "Encoding '{requested}' is not available. Using {fallback} instead."
        ).format(requested=requested, fallback=fallback)
        logger.warning(message)
        self._show_toast(message)

    def add_toast(self, toast):
        """Show *toast* on Settings, or on the main window once Settings is hidden."""
        overlay = self.toast_overlay if self.get_visible() else None
        if overlay is None:
            overlay = getattr(self.parent_window, 'toast_overlay', None)
        if overlay is None:
            raise RuntimeError('no toast overlay')
        overlay.add_toast(toast)

    def _show_toast(self, message):
        try:
            toast = Adw.Toast.new(message)
            self.add_toast(toast)
        except Exception:
            # Fallback to logging when toast overlay isn't available
            logger.info(message)

    def _show_ssh_save_failure(self):
        """Surface a failed daemon SSH overrides save (narrow failure state)."""
        try:
            self._show_toast(
                _("Could not save SSH settings. Please check the values and try again.")
            )
        except Exception:
            logger.error(
                "Failed to save global SSH overrides; preferences kept open"
            )

    def _update_encoding_config_if_needed(self, target_code):
        current_value = self.config.get_setting('terminal.encoding', 'UTF-8')
        if current_value == target_code:
            return
        self._suppress_encoding_config_handler = True
        try:
            self.config.set_setting('terminal.encoding', target_code)
        finally:
            self._suppress_encoding_config_handler = False

    def _update_encoding_row_visibility(self):
        """Update encoding row visibility based on current backend"""
        if not hasattr(self, 'encoding_row') or self.encoding_row is None:
            return

        current_backend = (self.config.get_setting('terminal.backend', 'vte') or 'vte').lower()

        # Hide encoding dropdown for VTE backend (VTE handles encoding internally)
        # Show encoding dropdown for PyXterm.js backend (encoding handled at PTY bridge level)
        if current_backend in ('vte', 'pyte'):
            self.encoding_row.set_visible(False)
            logger.debug("Hiding encoding dropdown for VTE backend")
            return

        if self._is_pyxterm_backend() or self._is_gtkghostty_backend():
            self.encoding_row.set_visible(True)
            # Refresh the encoding options for this backend
            self._encoding_options = self._collect_supported_encodings()
            self._encoding_codes = [code for code, _unused in self._encoding_options]

            # Update the model
            encoding_list = Gtk.StringList()
            for code, description in self._encoding_options:
                display_label = description or code
                if description and description != code:
                    display_label = f"{code} — {description}"
                encoding_list.append(display_label)
            # A new model resets the selection to UTF-8; that is not the
            # user's choice, so it must not be saved (the sync below restores
            # the configured encoding).
            self._encoding_selection_sync = True
            try:
                self.encoding_row.set_model(encoding_list)
            finally:
                self._encoding_selection_sync = False

            # Sync selection
            current_encoding = self.config.get_setting('terminal.encoding', 'UTF-8')
            self._sync_encoding_row_selection(current_encoding, notify_user=False)
            logger.debug("Showing encoding dropdown for %s", current_backend)
            return

        # Default: show for unknown backends
        self.encoding_row.set_visible(True)

    def _update_autocomplete_visibility(self):
        """Show autocomplete options only when PyXterm backend is selected."""
        is_pyxterm = self._is_pyxterm_backend()
        if hasattr(self, 'autocomplete_switch') and self.autocomplete_switch:
            self.autocomplete_switch.set_visible(is_pyxterm)
        if hasattr(self, 'autocomplete_remote_switch') and self.autocomplete_remote_switch:
            self.autocomplete_remote_switch.set_visible(is_pyxterm)

    def _update_wheel_scroll_visibility(self):
        """Show mouse-wheel scroll lines only for the VTE backend."""
        row = getattr(self, 'wheel_scroll_lines_row', None)
        if row is not None:
            row.set_visible(not self._is_pyxterm_backend())

    def on_encoding_selection_changed(self, combo_row, _param):
        if self._encoding_selection_sync:
            return

        index = combo_row.get_selected()
        if index < 0 or index >= len(self._encoding_codes):
            return

        target_code = self._encoding_codes[index]
        # Mark this as a user-initiated change to suppress toast
        self._user_initiated_encoding_change = True
        self._update_encoding_config_if_needed(target_code)

    def _detect_pyxterm_backend(self):
        """Detect the embedded PyXterm.js backend (memoized, see module helper)."""
        return _detect_pyxterm_backend()

    def _build_backend_choices(self):
        from .terminal_backends import VTE_AVAILABLE

        choices = []
        if VTE_AVAILABLE:
            choices.append(
                {
                    'id': 'vte',
                    'label': _('VTE (default)'),
                    'description': _('Native GTK terminal'),
                    'available': True,
                    'error': None,
                }
            )
        import importlib.util

        pyte_available = importlib.util.find_spec('pyte') is not None
        try:
            from .ghostty_terminal_model import load_libghostty
            load_libghostty()
            ghostty_error = None
        except Exception as exc:  # noqa: BLE001
            ghostty_error = str(exc)
        # Where VTE exists the built-in backend is opt-in: list it only once
        # pyte or libghostty-vt is installed, so Linux/macOS Preferences are
        # unchanged otherwise.
        legacy_models = pyte_available or not VTE_AVAILABLE
        if legacy_models or ghostty_error is None:
            # The built-in backend is listed once per emulator model
            # (``terminal.builtin_model``); both entries share the 'pyte' id.
            from .terminal_model_common import default_builtin_model
            # "(default)" marks the model a fresh install uses where the
            # built-in backend is the only one (no VTE): libvterm on Windows.
            default_model = None if VTE_AVAILABLE else default_builtin_model()
            builtin = []
            if legacy_models:
                builtin.append(
                    {
                        'id': 'pyte',
                        'model': 'pyte',
                        'label': (
                            (_('pyte (default)') if default_model == 'pyte' else _('pyte'))
                            if pyte_available else _('pyte (unavailable)')
                        ),
                        'description': (
                            _('Pure-Python terminal emulator drawn with GTK')
                            if pyte_available else _('Requires the pyte Python package')
                        ),
                        'available': pyte_available,
                        'error': None if pyte_available else 'pyte is not installed',
                    }
                )
                try:
                    from .vterm_terminal_model import load_libvterm
                    load_libvterm()
                    vterm_error = None
                except Exception as exc:  # noqa: BLE001
                    vterm_error = str(exc)
                builtin.append(
                    {
                        'id': 'pyte',
                        'model': 'vterm',
                        'label': (
                            (_('libvterm (default)') if default_model == 'vterm' else _('libvterm'))
                            if vterm_error is None else _('libvterm (unavailable)')
                        ),
                        'description': (
                            _('Native terminal emulator drawn with GTK, faster on bulk output')
                            if vterm_error is None else _('Requires the libvterm library')
                        ),
                        'available': vterm_error is None,
                        'error': vterm_error,
                    }
                )
            if default_model == 'vterm':
                builtin.reverse()  # the default first
            # Bundled on Windows only; elsewhere listed once the library loads.
            if ghostty_error is None or is_windows():
                builtin.append(
                    {
                        'id': 'pyte',
                        'model': 'ghostty',
                        # Same engine as the gtkghostty entry below, drawn by
                        # sshPilot's own (Python) view; the name says which.
                        'label': (
                            _('libghostty-vt (built-in view)') if ghostty_error is None
                            else _('libghostty-vt (built-in view, unavailable)')
                        ),
                        'description': (
                            _("Ghostty's engine drawn by SSH Pilot's built-in view, fastest on bulk output")
                            if ghostty_error is None else _('Requires the libghostty-vt library')
                        ),
                        'available': ghostty_error is None,
                        'error': ghostty_error,
                    }
                )
            choices.extend(builtin)
        # The gtkghostty widget: listed wherever its typelib is installed.
        gtkghostty_available, gtkghostty_error = self._detect_gtkghostty_backend()
        if gtkghostty_available:
            choices.append(
                {
                    'id': 'gtkghostty',
                    # Named after its project (github.com/mfat/gtkghostty).
                    'label': 'gtkghostty',
                    'description': _(
                        "Experimental: Ghostty's engine in its own GTK widget, "
                        "with input methods and the kitty keyboard protocol"
                    ),
                    'available': True,
                    'error': None,
                }
            )
        # PyXterm.js is not supported on macOS or Windows (no WebKitGTK there)
        if not is_macos() and not is_windows():
            pyxterm_available, pyxterm_error = self._detect_pyxterm_backend()
            if pyxterm_available:
                choices.append(
                    {
                        'id': 'pyxterm',
                        'label': 'xterm.js',
                        'description': _('Web-based terminal running in WebKitGTK'),
                        'available': True,
                        'error': None,
                    }
                )
            else:
                choices.append(
                    {
                        'id': 'pyxterm',
                        'label': _('xterm.js (unavailable)'),
                        'description': _('Requires WebKitGTK 6.0'),
                        'available': False,
                        'error': pyxterm_error,
                    }
                )
        return choices

    @staticmethod
    def _detect_gtkghostty_backend():
        try:
            from .terminal_backend_gtkghostty import gtkghostty_available
        except ImportError as exc:
            return False, str(exc)
        return gtkghostty_available()

    def _backend_choice_index(self, backend_id) -> int:
        """Index of the choice for ``backend_id`` and the configured built-in model."""
        backend_id = (backend_id or '').lower()
        from .terminal_model_common import default_builtin_model
        default = default_builtin_model()
        model = (self.config.get_setting('terminal.builtin_model', default) or default).lower()
        fallback = None
        for i, choice in enumerate(self._backend_choice_data):
            if choice['id'] != backend_id:
                continue
            if choice.get('model') in (None, model):
                return i
            if fallback is None:
                fallback = i
        return fallback if fallback is not None else 0

    def _update_backend_row_subtitle(self, index: int):
        if not hasattr(self, 'backend_row'):
            return
        if 0 <= index < len(self._backend_choice_data):
            desc = self._backend_choice_data[index].get('description')
            if desc:
                self.backend_row.set_subtitle(desc)

    def _on_backend_row_changed(self, combo_row, _param):
        index = combo_row.get_selected()
        if index < 0 or index >= len(self._backend_choice_data):
            return
        option = self._backend_choice_data[index]
        if not option.get('available'):
            combo_row.set_selected(self._backend_last_valid_index)
            logger.warning("PyXterm backend unavailable: %s", option.get('error'))
            return

        backend_id = option.get('id', 'vte')
        current_backend = self.config.get_setting('terminal.backend', 'vte')

        # If backend (and built-in emulator model) hasn't actually changed, do nothing
        if index == self._backend_choice_index(current_backend):
            return

        # Check if there are any open terminal tabs
        open_terminals = self._get_open_terminals()

        if open_terminals:
            # Show info dialog explaining the change only applies to new terminals
            self._show_backend_change_info(backend_id, open_terminals, index)
        else:
            # No open terminals, proceed with backend switch
            self._apply_backend_change(index, backend_id)

    def _get_open_terminals(self):
        """Get all currently open terminal tabs (connected or not)"""
        terminals = []
        if not self.parent_window:
            return terminals

        # Check active_terminals
        active_terminals = getattr(self.parent_window, 'active_terminals', {})
        for connection, terminal in active_terminals.items():
            if terminal:
                terminals.append((connection, terminal))

        # Also check connection_to_terminals for any other terminals
        connection_to_terminals = getattr(self.parent_window, 'connection_to_terminals', {})
        for connection, terminal_list in connection_to_terminals.items():
            for terminal in terminal_list:
                if terminal:
                    # Avoid duplicates
                    if (connection, terminal) not in terminals:
                        terminals.append((connection, terminal))

        # Check tab_view for any terminal pages. Other pages (the Start page,
        # file manager, Host Info) are not terminals; terminals inside split
        # views are already listed by the registries above.
        from .terminal import TerminalWidget
        tab_view = getattr(self.parent_window, 'tab_view', None)
        if tab_view is not None and hasattr(tab_view, 'get_n_pages'):
            try:
                for page_idx in range(tab_view.get_n_pages()):
                    page = tab_view.get_nth_page(page_idx)
                    if page is None:
                        continue
                    terminal = page.get_child()
                    if not isinstance(terminal, TerminalWidget):
                        continue
                    if terminal not in [t for _unused, t in terminals]:
                        # Try to find the connection for this terminal
                        terminal_to_connection = getattr(self.parent_window, 'terminal_to_connection', {})
                        connection = terminal_to_connection.get(terminal)
                        if connection:
                            terminals.append((connection, terminal))
                        else:
                            # Terminal without connection (e.g., local terminal)
                            terminals.append((None, terminal))
            except Exception:
                pass

        return terminals

    def _show_backend_change_info(self, backend_id, open_terminals, index):
        """Switch, then say that only new tabs use the new backend."""
        self._apply_backend_change(index, backend_id)
        model = self._backend_choice_data[index].get('model')
        builtin_name = {'vterm': 'libvterm', 'ghostty': _('libghostty-vt (built-in view)')}.get(model, 'pyte')
        backend_name = {'pyxterm': 'xterm.js', 'pyte': builtin_name, 'gtkghostty': 'gtkghostty'}.get(
            backend_id.lower(), 'VTE'
        )
        dialog = Adw.AlertDialog(
            heading=_("Terminal backend switched to {backend}").format(backend=backend_name),
            body=_("Only new terminal tabs will use the selected backend."),
        )
        dialog.add_response("ok", _("OK"))
        dialog.present(self._dialog_parent())

    def _apply_backend_change(self, index, backend_id):
        """Apply the backend change (only affects new terminals, not existing ones)"""
        self._backend_last_valid_index = index
        self.config.set_setting('terminal.backend', backend_id)
        model = self._backend_choice_data[index].get('model')
        if model:
            self.config.set_setting('terminal.builtin_model', model)
        self._update_backend_row_subtitle(index)

        if backend_id in ('pyxterm', 'pyxterm2'):
            try:
                from .xterm_prewarm import schedule_xterm_prewarm
                schedule_xterm_prewarm(self.config)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Failed to schedule PyXterm prewarm after backend switch: %s", exc)

        # Update encoding row visibility when backend changes
        self._update_encoding_row_visibility()

        # Update autocomplete visibility (only available with PyXterm)
        self._update_autocomplete_visibility()

        # Wheel scroll lines only apply to VTE history scrolling
        self._update_wheel_scroll_visibility()

        # Note: We do NOT call refresh_backends() here
        # This ensures existing terminals keep their current backend
        # Only new terminals will use the new backend setting
        logger.info(f"Terminal backend changed to {backend_id} (will apply to new terminals only)")

    def _is_selectable_scheme(self, scheme_key):
        """A built-in scheme offered in the picker, or a custom one."""
        themes = getattr(self.config, 'terminal_themes', {}) or {}
        if scheme_key not in themes:
            return False
        return scheme_key in SCHEME_KEYS or self.config.is_custom_theme(scheme_key)

    def _on_new_terminal_theme(self):
        from .terminal_theme_editor import edit_custom_theme
        edit_custom_theme(self, self.config)

    def _on_edit_terminal_theme(self, scheme_key):
        from .terminal_theme_editor import edit_custom_theme
        edit_custom_theme(self, self.config, scheme_key)

    def _on_delete_terminal_theme(self, scheme_key):
        from .terminal_theme_editor import confirm_delete_custom_theme
        confirm_delete_custom_theme(self, self.config, scheme_key)

    def _sync_terminal_theme_chooser(self, rebuild=False):
        """Mirror the theme catalog and selection after a config change."""
        chooser = getattr(self, 'terminal_theme_chooser', None)
        if chooser is None:
            return
        selected = str(self.config.get_setting('terminal.theme', 'default'))
        if rebuild:
            chooser.set_themes(
                getattr(self.config, 'terminal_themes', {}) or {},
                selected,
                self.config.custom_theme_keys(),
            )
        else:
            chooser.set_selected(selected)

    def _on_terminal_theme_selected(self, scheme_key):
        """Persist a palette selection and apply it to active terminals."""
        if not self._is_selectable_scheme(scheme_key):
            scheme_key = SCHEME_KEYS[0]

        logger.info("Terminal color scheme changed to: %s", scheme_key)
        self.config.set_setting('terminal.theme', scheme_key)
        self.apply_color_scheme_to_terminals(scheme_key)

    def on_sidebar_mode_changed(self, combo_row, _param):
        """Persist Full/Compact sidebar presentation and refresh the list."""
        try:
            idx = combo_row.get_selected()
            values = getattr(self, '_sidebar_mode_values', ['full', 'compact'])
            mode = values[idx] if 0 <= idx < len(values) else 'full'
            self.config.set_setting('ui.sidebar_mode', mode)
            self._update_sidebar_mode_dependent_sensitivity()
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error("Failed to update sidebar mode preference: %s", exc)

    def _update_sidebar_mode_dependent_sensitivity(self):
        """Grey out chrome toggles while Compact mode is selected."""
        compact = False
        try:
            mode = str(self.config.get_setting('ui.sidebar_mode', 'full') or 'full').lower()
            compact = mode == 'compact'
        except Exception:
            compact = False
        for row in getattr(self, '_sidebar_mode_dependent_rows', None) or []:
            try:
                row.set_sensitive(not compact)
            except Exception:
                logger.debug(
                    "Failed to update sidebar mode-dependent row sensitivity",
                    exc_info=True,
                )

    def on_sidebar_row_style_changed(self, combo_row, *args):
        """Persist the Cards/Flat row style for sidebar connection rows."""
        try:
            active = combo_row.get_selected() == 1
            self.config.set_setting('ui.sidebar_flat_rows', active)
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error("Failed to update sidebar flat rows preference: %s", exc)

    def _sync_rounded_corners_row(self, mode=None) -> None:
        """Grey out Rounded Corners while Accent Bars square the rows."""
        row = getattr(self, 'sidebar_rounded_corners_row', None)
        if row is None:
            return
        if mode is None:
            try:
                mode = self.config.get_setting('ui.group_color_display', 'dot')
            except Exception:
                mode = 'dot'
        bar = str(mode).lower() == 'bar'
        row.set_sensitive(not bar)
        row.set_subtitle(
            _("Accent Bars always use square corners") if bar
            else _("Round the corners of connection rows")
        )

    def on_sidebar_rounded_corners_changed(self, switch, *args):
        """Persist Rounded Corners (stored inverted as ui.sidebar_square_rows)."""
        try:
            self.config.set_setting('ui.sidebar_square_rows', not switch.get_active())
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
            self._schedule_group_preview_refresh()
        except Exception as exc:
            logger.error("Failed to update sidebar rounded corners preference: %s", exc)

    def on_sidebar_show_local_terminal_changed(self, switch, *args):
        """Persist and rebuild so the pinned Local Terminal row appears or hides."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_local_terminal', active)
            if self.parent_window and hasattr(
                self.parent_window, 'rebuild_connection_list'
            ):
                self.parent_window.rebuild_connection_list()
        except Exception as exc:
            logger.error(
                "Failed to update sidebar show local terminal preference: %s", exc
            )

    def on_interface_monospace_font_changed(self, switch, *args):
        """Persist and apply monospace typeface for the whole interface."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.monospace_font', active)
            from .sidebar import apply_interface_monospace_font
            apply_interface_monospace_font(self.config)
        except Exception as exc:
            logger.error("Failed to update interface monospace font preference: %s", exc)

    def on_sidebar_show_user_hostname_changed(self, switch, *args):
        """Persist the preference for showing user@hostname in sidebar."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_user_hostname', active)
            # Update sidebar if window is available
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error("Failed to update sidebar show user hostname preference: %s", exc)

    def on_sidebar_show_group_count_changed(self, switch, *args):
        """Persist the preference for showing connection count in groups."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_group_count', active)
            # Update sidebar if window is available
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error("Failed to update sidebar show group count preference: %s", exc)

    def on_sidebar_show_connection_status_changed(self, switch, *args):
        """Persist the preference for showing connection status in sidebar."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_connection_status', active)
            # Update sidebar if window is available
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error("Failed to update sidebar show connection status preference: %s", exc)

    def on_sidebar_show_port_forwarding_changed(self, switch, *args):
        """Persist the preference for showing the port forwarding icon in the sidebar."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_port_forwarding', active)
            # Update sidebar if window is available
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error("Failed to update sidebar show port forwarding preference: %s", exc)

    def on_sidebar_show_connection_icon_changed(self, switch, *args):
        """Persist the preference for showing connection icon in sidebar."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_connection_icon', active)
            # Update sidebar if window is available
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error("Failed to update sidebar show connection icon preference: %s", exc)

    def on_sidebar_show_drag_handles_changed(self, switch, *args):
        """Persist the preference for the sidebar rows' drag grips."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_drag_handles', active)
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error("Failed to update sidebar drag handles preference: %s", exc)

    def on_sidebar_show_group_icon_changed(self, switch, *args):
        """Persist the preference for showing the group icon in sidebar."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_group_icon', active)
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error("Failed to update sidebar show group icon preference: %s", exc)

    def on_sidebar_show_file_manager_button_changed(self, switch, *args):
        """Persist the preference for the connection-row file manager button."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_file_manager_button', active)
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error(
                "Failed to update sidebar show file manager button preference: %s", exc
            )

    def on_sidebar_show_dashboard_button_changed(self, switch, *args):
        """Persist the preference for the connection-row Dashboard button."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_dashboard_button', active)
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error(
                "Failed to update sidebar show dashboard button preference: %s", exc
            )

    def on_sidebar_show_split_view_button_changed(self, switch, *args):
        """Persist the preference for the group-row split view button."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('ui.sidebar_show_split_view_button', active)
            if self.parent_window and hasattr(self.parent_window, 'update_sidebar_display'):
                self.parent_window.update_sidebar_display()
        except Exception as exc:
            logger.error(
                "Failed to update sidebar show split view button preference: %s", exc
            )

    def on_open_file_manager_externally_changed(self, switch, *args):
        """Persist whether the file manager should open in a separate window."""
        try:
            active = bool(switch.get_active())
            self.config.set_setting('file_manager.open_externally', active)
        except Exception as exc:
            logger.error("Failed to update external file manager preference: %s", exc)

    def on_file_manager_single_pane_changed(self, switch, *args):
        """Persist whether new file managers start with the left pane hidden."""
        try:
            self.config.set_setting('file_manager.single_pane', bool(switch.get_active()))
        except Exception as exc:
            logger.error("Failed to update file manager single pane preference: %s", exc)

    def on_terminal_panes_changed(self, row, *args):
        """Persist which terminals a new file manager tab opens."""
        try:
            index = int(row.get_selected())
            if 0 <= index < len(TERMINAL_PANE_CHOICES):
                self.config.set_setting(
                    'file_manager.terminal_panes', TERMINAL_PANE_CHOICES[index]
                )
        except Exception as exc:
            logger.error("Failed to update terminal panes preference: %s", exc)

    def on_terminal_follows_navigation_changed(self, switch, *args):
        """Persist whether terminal panes follow file-pane navigation."""
        try:
            self.config.set_setting(
                'file_manager.terminal_follows_navigation', bool(switch.get_active())
            )
        except Exception as exc:
            logger.error("Failed to update terminal navigation preference: %s", exc)

    def on_max_concurrent_transfers_changed(self, row, *args):
        """Persist the concurrent-transfer cap as soon as it changes."""
        try:
            self.config.set_setting(
                'file_manager.max_concurrent_transfers',
                max(1, min(10, int(row.get_value()))),
            )
        except Exception as exc:
            logger.error("Failed to update concurrent transfers preference: %s", exc)

    def on_confirm_disconnect_changed(self, switch, *args):
        """Handle confirm disconnect setting change"""
        confirm = switch.get_active()
        logger.info(f"Confirm before disconnect setting changed to: {confirm}")
        self.config.set_setting('confirm-disconnect', confirm)

    def on_logging_level_changed(self, combo_row, _param):
        """Persist the chosen log level and apply it on the fly."""
        level = 'debug' if combo_row.get_selected() == 1 else 'info'
        try:
            self.config.set_setting('logging.level', level)
        except Exception as exc:
            logger.error("Failed to update logging.level: %s", exc)
            return
        # Apply immediately to the running process so the user sees the
        # change without restarting. CLI overrides still win if the app was
        # launched with --verbose / --quiet.
        quiet = False
        verbose = False
        application = None
        try:
            import logging as _logging
            from .logging_support import set_managed_handler_level

            try:
                application = self.parent_window.get_application()
            except Exception:
                application = None
            quiet = bool(getattr(application, 'quiet_override', False))
            verbose = bool(getattr(application, 'verbose_override', False))
            effective = 'warning' if quiet else 'debug' if verbose else level
            target = set_managed_handler_level(effective)
            _logging.getLogger('sshpilot').setLevel(target)
        except Exception as exc:
            logger.debug("Could not apply log level on the fly: %s", exc)

        # The daemon owns its handlers. Forward the typed request through the
        # existing GTK client bridge so a transient/unavailable daemon does not
        # turn a successful preference save into an operational failure.
        owner = self.parent_window
        client = getattr(self, 'client', None) or getattr(owner, 'client', None)
        bridge = getattr(self, 'client_bridge', None) or getattr(owner, 'client_bridge', None)
        if client is None:
            selection = getattr(application, '_api_client_selection', None)
            client = getattr(selection, 'client', None)
        if bridge is None:
            bridge = getattr(application, '_api_client_bridge', None)
        from .api.capabilities import Capability
        try:
            supports_daemon_control = client is not None and client.get_capabilities().supports(
                Capability.DAEMON_CONTROL
            )
        except Exception:
            supports_daemon_control = False
        if client is not None and bridge is not None and supports_daemon_control:
            try:
                from .api.models.daemon import DaemonLogLevel, SetDaemonLogLevelRequest

                daemon_level = (
                    DaemonLogLevel.WARNING
                    if quiet
                    else DaemonLogLevel.DEBUG
                    if verbose
                    else DaemonLogLevel(level)
                )
                bridge.submit(
                    lambda: client.set_daemon_log_level(
                        SetDaemonLogLevelRequest(level=daemon_level)
                    ),
                    on_success=lambda _result: None,
                    on_error=lambda error: logger.debug(
                        "Daemon log level update unavailable type=%s",
                        type(error).__name__,
                    ),
                )
            except Exception as exc:
                logger.debug(
                    "Could not schedule daemon log level update type=%s",
                    type(exc).__name__,
                )

    def on_check_updates_changed(self, switch, *args):
        """Handle check for updates on startup setting change"""
        check_on_startup = switch.get_active()
        logger.info(f"Check for updates on startup changed to: {check_on_startup}")
        self.config.set_setting('updates.check_on_startup', check_on_startup)
        from .installer_update_choice import mirror_choice
        mirror_choice(check_on_startup)

    def on_startup_behavior_changed(self, radio_button, *args):
        """Handle startup behavior radio button change"""
        if self.terminal_startup_radio.get_active():
            behavior = 'terminal'
        elif getattr(self, 'previous_session_startup_radio', None) and self.previous_session_startup_radio.get_active():
            behavior = 'previous-session'
        elif getattr(self, 'saved_session_startup_radio', None) and self.saved_session_startup_radio.get_active():
            behavior = 'saved-session'
        else:
            behavior = 'welcome'
        logger.info(f"App startup behavior changed to: {behavior}")
        self.config.set_setting('app-startup-behavior', behavior)

        # The saved-session selector is only relevant when that option is chosen.
        target = getattr(self, 'startup_session_box', None) or getattr(self, 'startup_session_row', None)
        if target is not None:
            target.set_sensitive(
                behavior == 'saved-session' and bool(getattr(self, '_startup_session_names', []))
            )
        if behavior == 'saved-session':
            self._persist_shown_startup_session()

    def on_startup_session_changed(self, combo_row, *args):
        """Persist the chosen startup session name."""
        names = getattr(self, '_startup_session_names', [])
        if not names:
            return
        index = combo_row.get_selected()
        if 0 <= index < len(names):
            name = names[index]
            logger.info(f"Startup session changed to: {name}")
            self.config.set_setting('app-startup-session-name', name)

    def on_terminal_choice_changed(self, radio_button, *args):
        """Handle terminal choice radio button change"""
        use_external = self.external_terminal_radio.get_active()
        logger.info(f"Terminal choice changed to: {'external' if use_external else 'built-in'}")

        # Enable/disable external terminal options
        self.external_terminal_box.set_sensitive(use_external)

        # Save preference
        self.config.set_setting('use-external-terminal', use_external)

    def on_terminal_dropdown_changed(self, dropdown, *args):
        """Handle terminal dropdown selection change"""
        selected = dropdown.get_selected()
        if selected is None or selected < 0:
            return

        # Get the selected terminal from the model
        model = dropdown.get_model()
        if model and selected < model.get_n_items():
            terminal_name = model.get_string(selected)
            logger.info(f"Terminal dropdown selection changed to: {terminal_name}")

            # Show/hide custom path entry based on selection
            if hasattr(self, 'custom_terminal_box'):
                if terminal_name == "Custom":
                    self.custom_terminal_box.set_visible(True)
                else:
                    self.custom_terminal_box.set_visible(False)

            # Save the selected terminal
            if terminal_name != "Custom":
                command = self.terminal_commands.get(terminal_name, terminal_name)
                self.config.set_setting('external-terminal', command)

    def on_custom_terminal_path_changed(self, entry, *args):
        """Handle custom terminal path entry change"""
        custom_path = entry.get_text().strip()
        logger.info(f"Custom terminal path changed to: {custom_path}")

        # Save the path if not empty
        if custom_path:
            self.config.set_setting('custom-terminal-path', custom_path)
            self.config.set_setting('external-terminal', 'custom')
        else:
            # Clear empty path
            self.config.set_setting('custom-terminal-path', '')

    def _populate_terminal_dropdown(self):
        """Populate the terminal dropdown with available terminals"""
        try:
            # Create string list for dropdown
            terminals_list = Gtk.StringList()

            # Mapping of terminal labels to their launch commands
            common_terminals = [
                ("gnome-terminal", "gnome-terminal"),
                ("ptyxis", "ptyxis"),
                ("konsole", "konsole"),
                ("xfce4-terminal", "xfce4-terminal"),
                ("alacritty", "alacritty"),
                ("kitty", "kitty"),
                ("terminator", "terminator"),
                ("tilix", "tilix"),
                ("xterm", "xterm"),
                ("guake", "guake"),
                ("ghostty", "ghostty"),
                ("foot", "foot"),
                ("blackbox", "blackbox"),
            ]

            # Append macOS terminals when running on macOS
            if is_macos():
                common_terminals.extend(
                    [
                        ("Terminal", "open -a Terminal"),
                        ("iTerm2", "open -a iTerm"),
                        ("Alacritty", "open -a Alacritty"),
                        ("Ghostty", "open -a Ghostty"),
                        ("Warp", "open -a Warp"),
                    ]
                )

            if is_windows():
                common_terminals = [
                    ("Windows Terminal", "wt.exe"),
                    ("PowerShell", "pwsh.exe"),
                    ("Windows PowerShell", "powershell.exe"),
                    ("Command Prompt", "cmd.exe"),
                ]

            # Prepare mapping for later lookup
            self.terminal_commands = {}

            def _macos_app_exists(app_name: str) -> bool:
                """Check if a macOS .app bundle exists"""
                app_dirs = [
                    "/Applications",
                    "/Applications/Utilities",
                    "/System/Applications",
                    "/System/Applications/Utilities",
                ]
                for dir_path in app_dirs:
                    if os.path.exists(os.path.join(dir_path, f"{app_name}.app")):
                        return True
                return False

            # Check which terminals are available
            available_terminals = []
            for label, command in common_terminals:
                try:
                    if command.startswith("open -a "):
                        app_name = command.split("open -a ", 1)[1]
                        if _macos_app_exists(app_name):
                            available_terminals.append((label, command))
                    else:
                        if shutil.which(command):
                            available_terminals.append((label, command))
                except Exception:
                    continue

            # Add available terminals to dropdown and mapping
            for label, command in available_terminals:
                terminals_list.append(label)
                self.terminal_commands[label] = command

            # The stored value remains the technical identifier ``custom``;
            # only the dropdown's presentation is localized.
            terminals_list.append(_("Custom"))

            # Set the model
            self.terminal_dropdown.set_model(terminals_list)

            logger.info(
                f"Populated terminal dropdown with {len(available_terminals)} available terminals"
            )

        except Exception as e:
            logger.error(f"Failed to populate terminal dropdown: {e}")

    def _set_terminal_dropdown_selection(self, terminal_name):
        """Set the dropdown selection to the specified terminal"""
        try:
            model = self.terminal_dropdown.get_model()
            if not model:
                return

            custom_label = _("Custom")
            # Map the stored technical identifier to its localized label.
            if terminal_name == 'custom':
                terminal_label = custom_label
            else:
                # Try to find corresponding label for stored command
                terminal_label = None
                for label, command in self.terminal_commands.items():
                    if terminal_name == command or terminal_name == label:
                        terminal_label = label
                        break
                if terminal_label is None:
                    terminal_label = terminal_name

            # Find the terminal in the model
            for i in range(model.get_n_items()):
                if model.get_string(i) == terminal_label:
                    self.terminal_dropdown.set_selected(i)

                    # Show/hide custom path entry based on selection
                    if hasattr(self, 'custom_terminal_box'):
                        if terminal_label == custom_label:
                            self.custom_terminal_box.set_visible(True)
                        else:
                            self.custom_terminal_box.set_visible(False)
                    return

            # If not found, default to first available terminal
            if model.get_n_items() > 0:
                self.terminal_dropdown.set_selected(0)

        except Exception as e:
            logger.error(f"Failed to set terminal dropdown selection: {e}")



    def apply_color_scheme_to_terminals(self, scheme_key):
        """Apply color scheme to all active terminal widgets"""
        try:
            parent_window = self.parent_window
            if parent_window and hasattr(parent_window, 'connection_to_terminals'):
                count = 0
                for terms in parent_window.connection_to_terminals.values():
                    for terminal in terms:
                        if hasattr(terminal, 'apply_theme'):
                            terminal.apply_theme(scheme_key)
                            count += 1
                logger.info(f"Applied color scheme {scheme_key} to {count} terminals")
        except Exception as e:
            logger.error(f"Failed to apply color scheme to terminals: {e}")
