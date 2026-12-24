"""About / help / keyboard-shortcuts window for MainWindow.

Extracted verbatim from window.py as a mixin (matching WindowActions /
WindowBroadcastMixin / WindowSessionMixin) to shrink the window.py god-object.
MainWindow inherits this; methods keep their signatures and `self.` state
access, so this is a pure code move with no behavior change.
"""

import logging

from gi.repository import Adw, Gio, Gtk
from gettext import gettext as _

from .platform_utils import is_macos
from .shortcut_utils import DOUBLE_SHIFT_SHORTCUT, TOGGLE_FULLSCREEN_ACTION

logger = logging.getLogger(__name__)

APP_ICON_NAME = 'io.github.mfat.sshpilot'


def _use_bundled_app_icon(about):
    """Show the app icon from our GResource in *about*.

    Adw.AboutDialog resolves ``application-icon`` by name through the
    system icon theme, where a stale fixed-size copy (e.g. a 128x128 one
    left in ~/.local/share/icons) outranks the current scalable icon.
    Swap the dialog's icon image to the bundled file so it always shows
    the art this build ships.
    """
    from . import icon_utils

    # Before present() an Adw.Dialog's content hangs off get_child(),
    # not its widget children.
    stack = [w for w in (about, about.get_child()) if w is not None]
    while stack:
        widget = stack.pop()
        if (isinstance(widget, Gtk.Image)
                and widget.get_icon_name() == APP_ICON_NAME):
            widget.set_from_gicon(icon_utils.get_gicon_for_icon_name(APP_ICON_NAME))
            return True
        child = widget.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    logger.debug("About dialog icon image not found; keeping themed icon")
    return False

#: Actions listed in the overview's General group, rendered from whatever
#: accelerator is configured for each — never a hard-coded label.
GENERAL_SHORTCUT_ACTIONS = [
    ('toggle_sidebar', _('Toggle Sidebar')),
    (TOGGLE_FULLSCREEN_ACTION, _('Toggle Fullscreen')),
    ('omnisearch', _('Omnisearch')),
    ('quit', _('Quit')),
    ('preferences', _('Settings')),
    ('help', _('Documentation')),
    ('shortcuts', _('Keyboard Shortcuts')),
    ('edit-ssh-config', _('SSH Config Editor')),
]


class WindowHelpMixin:
    """About dialog, help-URL launcher, and the keyboard-shortcuts window."""

    def show_about_dialog(self):
        """Show about dialog"""
        # Use Adw.AboutDialog to get support-url and issue-url properties
        about = Adw.AboutDialog()
        about.set_application_name('SSH Pilot')
        try:
            from . import __version__ as APP_VERSION
        except Exception:
            APP_VERSION = "0.0.0"
        about.set_version(APP_VERSION)
        about.set_application_icon(APP_ICON_NAME)
        about.set_license_type(Gtk.License.GPL_3_0)
        about.set_website('https://sshpilot.app')
        about.set_issue_url('https://github.com/mfat/sshpilot/issues')
        about.set_copyright('© 2025 mFat')
        about.set_developers(['mFat <newmfat@gmail.com>'])
        about.set_translator_credits('')
        _use_bundled_app_icon(about)

        # Present the dialog as a child of this window
        about.present(self)

    def open_help_url(self):
        """Open the SSH Pilot wiki using a portal-friendly launcher."""
        url = "https://github.com/mfat/sshpilot/wiki"
        try:
            Gio.AppInfo.launch_default_for_uri(url, None)
            logger.info("Opened help URL via default handler: %s", url)
            return
        except Exception as exc:
            logger.debug("Portal-friendly launcher failed for %s: %s", url, exc)

        # Fall back to old webbrowser module as a last resort
        try:
            import webbrowser

            if not webbrowser.open(url):
                raise RuntimeError("webbrowser.open returned False")
            logger.info("Opened help URL via webbrowser fallback: %s", url)
            return
        except Exception as exc:
            logger.error("Failed to open help URL: %s", exc)

        # Display a minimal error dialog if all launchers fail
        try:
            dialog = Gtk.MessageDialog(
                transient_for=self,
                modal=True,
                message_type=Gtk.MessageType.ERROR,
                buttons=Gtk.ButtonsType.OK,
                text=_("Failed to open help"),
                secondary_text=_("Please open this page manually:\n{url}").format(
                    url=url
                ),
            )
            dialog.present()
        except Exception:
            pass

    def show_shortcuts_window(self):
        """Display keyboard shortcuts using Gtk.ShortcutsWindow"""
        # Always rebuild to show current shortcuts (including user customizations)
        self._shortcuts_window = self._build_shortcuts_window()
        try:
            self.set_help_overlay(self._shortcuts_window)
        except Exception:
            pass
        self._shortcuts_window.present()

    def _build_shortcuts_window(self):
        mac = is_macos()
        primary = '<Meta>' if mac else '<primary>'

        win = Gtk.ShortcutsWindow(transient_for=self, modal=True)
        win.set_title(_('Keyboard Shortcuts'))

        # Don't set custom titlebar for ShortcutsWindow to avoid GTK stack issues
        # The edit shortcuts functionality can be accessed via the main menu instead

        section = Gtk.ShortcutsSection()
        section.set_property('title', _('Keyboard Shortcuts'))

        # Use enhanced static shortcuts that can show customizations without causing crashes
        self._add_safe_current_shortcuts(section, primary)

        win.add_section(section)
        return win

    def _add_safe_current_shortcuts(self, section, primary):
        """Add shortcuts with current customizations using a safe approach"""
        # Get current shortcuts safely
        current_shortcuts = self._get_safe_current_shortcuts()
        
        # General shortcuts group
        group_general = Gtk.ShortcutsGroup(title=_('General'))

        # Add general shortcuts with current values
        general_actions = GENERAL_SHORTCUT_ACTIONS
        
        for action_name, title in general_actions:
            shortcuts = current_shortcuts.get(action_name)
            if shortcuts:
                if shortcuts == [DOUBLE_SHIFT_SHORTCUT]:
                    # "+" is one key after the other; a space means "or".
                    accelerator = 'Shift_L+Shift_L'
                else:
                    accelerator = ' '.join(shortcuts)
                group_general.add_shortcut(Gtk.ShortcutsShortcut(
                    title=title, accelerator=accelerator))
        
        section.add_group(group_general)

        # Connection management shortcuts
        group_connections = Gtk.ShortcutsGroup(title=_('Connection Management'))
        connection_actions = [
            ('new-connection', _('New Connection')),
            ('search', _('Search')),
            ('toggle-list', _('Focus Connection List')),
            ('open-new-connection-tab', _('Open New Tab')),
            ('new-key', _('Copy Key to Server')),
            ('manage-files', _('Manage Files')),
        ]
        
        for action_name, title in connection_actions:
            shortcuts = current_shortcuts.get(action_name)
            if shortcuts:
                accelerator = ' '.join(shortcuts)
                group_connections.add_shortcut(Gtk.ShortcutsShortcut(
                    title=title, accelerator=accelerator))
        
        section.add_group(group_connections)

        # Terminal shortcuts
        group_terminal = Gtk.ShortcutsGroup(title=_('Terminal'))
        terminal_actions = [
            ('local-terminal', _('Local Terminal')),
            ('terminal-search', _('Search in Terminal')),
            ('broadcast-command', _('Broadcast Command')),
            ('toggle-command-blocks', _('Command Snippets')),
            ('previous-command', _('Previous Command')),
            ('next-command', _('Next Command')),
        ]

        for action_name, title in terminal_actions:
            shortcuts = current_shortcuts.get(action_name)
            if action_name == 'toggle-command-blocks':
                # Always list Command Snippets (default has no accelerator).
                # ShortcutsShortcut exposes subtitle as a GObject property only —
                # there is no set_subtitle() helper.
                if shortcuts:
                    group_terminal.add_shortcut(Gtk.ShortcutsShortcut(
                        title=title, accelerator=' '.join(shortcuts)))
                else:
                    group_terminal.add_shortcut(Gtk.ShortcutsShortcut(
                        title=title,
                        subtitle=_('No shortcut assigned'),
                    ))
            elif shortcuts:
                accelerator = ' '.join(shortcuts)
                group_terminal.add_shortcut(Gtk.ShortcutsShortcut(
                    title=title, accelerator=accelerator))
        
        section.add_group(group_terminal)

        # Tab navigation shortcuts
        group_tabs = Gtk.ShortcutsGroup(title=_('Tab Management'))
        tab_actions = [
            ('tab-next', _('Next Tab')),
            ('tab-prev', _('Previous Tab')),
            ('tab-move-left', _('Move Tab Left')),
            ('tab-move-right', _('Move Tab Right')),
            ('tab-close', _('Close Tab')),
            ('tab-overview', _('Tab Overview')),
            ('new-split-view-tab', _('New Split View Tab')),
        ]
        
        for action_name, title in tab_actions:
            shortcuts = current_shortcuts.get(action_name)
            if shortcuts:
                accelerator = ' '.join(shortcuts)
                group_tabs.add_shortcut(Gtk.ShortcutsShortcut(
                    title=title, accelerator=accelerator))
        
        section.add_group(group_tabs)

        # Split view shortcuts — registered, customizable actions; show their
        # current (possibly overridden) accelerators like every other group.
        # None is assigned by default: no group then, not an empty heading.
        group_split = Gtk.ShortcutsGroup(title=_('Split View'))
        split_actions = [
            ('split-focus-next', _('Next Pane')),
            ('split-focus-prev', _('Previous Pane')),
            ('split-focus-left', _('Focus pane left')),
            ('split-focus-down', _('Focus pane down')),
            ('split-focus-up', _('Focus pane up')),
            ('split-focus-right', _('Focus pane right')),
            ('split-resize-left', _('Resize pane left')),
            ('split-resize-down', _('Resize pane down')),
            ('split-resize-up', _('Resize pane up')),
            ('split-resize-right', _('Resize pane right')),
            ('split-layout-horizontal', _('Side-by-side layout')),
            ('split-layout-vertical', _('Top / bottom layout')),
            ('split-add-pane', _('Add pane')),
        ]
        has_split_shortcuts = False
        for action_name, title in split_actions:
            shortcuts = current_shortcuts.get(action_name)
            if shortcuts:
                has_split_shortcuts = True
                accelerator = ' '.join(shortcuts)
                group_split.add_shortcut(Gtk.ShortcutsShortcut(
                    title=title, accelerator=accelerator))
        if has_split_shortcuts:
            section.add_group(group_split)

    def _get_safe_current_shortcuts(self):
        """Safely get current shortcuts including customizations"""
        shortcuts = {}
        try:
            app = self.get_application()
            if not app:
                return shortcuts
            
            # Get defaults first
            if hasattr(app, 'get_registered_shortcut_defaults'):
                defaults = app.get_registered_shortcut_defaults()
                shortcuts.update(defaults)
            
            # Apply overrides
            if hasattr(app, 'config') and app.config:
                for action_name in list(shortcuts.keys()):
                    try:
                        override = app.config.get_shortcut_override(action_name)
                        if override is not None:
                            if override:  # Not empty
                                shortcuts[action_name] = override
                            else:  # Disabled
                                shortcuts.pop(action_name, None)
                    except Exception:
                        continue
            
        except Exception as e:
            logger.debug(f"Error getting current shortcuts: {e}")
        
        return shortcuts
