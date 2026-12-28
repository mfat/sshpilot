from __future__ import annotations

import logging
from gettext import gettext as _
from typing import Dict, Iterable, List, Optional

import gi
gi.require_version('Adw', '1')
gi.require_version('Gtk', '4.0')
from gi.repository import Adw, Gdk, Gtk

from .accessibility import set_accessible_name
from .shortcut_utils import DOUBLE_SHIFT_SHORTCUT, install_esc_to_close

logger = logging.getLogger(__name__)


_GtkBoxBase = getattr(Gtk, 'Box', object)

try:
    PreferencesPageBase = Adw.PreferencesPage  # type: ignore[attr-defined]
except AttributeError:

    class PreferencesPageBase(_GtkBoxBase):  # type: ignore[misc]
        """Fallback widget used in test environments without libadwaita."""

        def __init__(self, *args, **kwargs):
            try:
                super().__init__(*args, **kwargs)  # type: ignore[misc]
            except Exception:
                pass
            self._fallback_children: List[object] = []

        def add(self, child):  # type: ignore[override]
            self._fallback_children.append(child)

        def append(self, child):  # type: ignore[override]
            self._fallback_children.append(child)

        def add_css_class(self, *_args):  # type: ignore[override]
            return None

        def set_title(self, *_args):  # type: ignore[override]
            return None

        def set_icon_name(self, *_args):  # type: ignore[override]
            return None


ACTION_LABELS: Dict[str, str] = {
    'quit': _('Quit'),
    'new-connection': _('New Connection'),
    'open-new-connection-tab': _('Open New Connection Tab'),
    'toggle-list': _('Focus Connection List'),
    'search': _('Search'),
    'omnisearch': _('Omnisearch'),
    'terminal-search': _('Search in Terminal'),
    'new-key': _('Copy Key to Server'),
    'manage-files': _('Manage Files'),
    'edit-ssh-config': _('SSH Config Editor'),
    'advanced-ssh-config': _('Advanced Configuration'),
    'local-terminal': _('Local Terminal'),
    'preferences': _('Settings'),
    'tab-close': _('Close Tab'),
    'broadcast-command': _('Broadcast Command'),
    'previous-command': _('Previous Command'),
    'next-command': _('Next Command'),
    'help': _('Documentation'),
    'shortcuts': _('Keyboard Shortcuts'),
    'tab-next': _('Next Tab'),
    'tab-prev': _('Previous Tab'),
    'tab-move-left': _('Move Tab Left'),
    'tab-move-right': _('Move Tab Right'),
    'tab-overview': _('Tab Overview'),
    'new-split-view-tab': _('New Split View Tab'),
    'toggle-command-blocks': _('Command Snippets'),
    'toggle_sidebar': _('Toggle Sidebar'),
    'toggle-fullscreen': _('Toggle Fullscreen'),
    'split-focus-next': _('Next Pane'),
    'split-focus-prev': _('Previous Pane'),
    'split-focus-left': _('Focus Pane Left'),
    'split-focus-down': _('Focus Pane Down'),
    'split-focus-up': _('Focus Pane Up'),
    'split-focus-right': _('Focus Pane Right'),
    'split-resize-left': _('Resize Pane Left'),
    'split-resize-down': _('Resize Pane Down'),
    'split-resize-up': _('Resize Pane Up'),
    'split-resize-right': _('Resize Pane Right'),
    'split-layout-horizontal': _('Split Side by Side'),
    'split-layout-vertical': _('Split Top / Bottom'),
    'split-add-pane': _('Add Pane'),
}

PASS_THROUGH_NOTICE = _('Shortcuts disabled while terminal pass-through mode is active')


def _get_action_label(name: str) -> str:
    label = ACTION_LABELS.get(name)
    if label:
        return label
    return name.replace('-', ' ').title()


_MODIFIER_NAMES = (
    (Gdk.ModifierType.CONTROL_MASK, {'ctrl', 'control'}),
    (Gdk.ModifierType.SHIFT_MASK, {'shift'}),
    (Gdk.ModifierType.ALT_MASK, {'alt', 'option'}),
    (Gdk.ModifierType.META_MASK, {'cmd', 'command', 'meta'}),
    (Gdk.ModifierType.SUPER_MASK, {'super', 'win'}),
)


def _accelerator_has_keys(accel: str, keys: List[str]) -> bool:
    """Whether every one of *keys* ("ctrl", "p") is part of *accel*.

    The last may be half typed: "ctrl+pa" finds Ctrl+Page Up. One letter is
    that key, so "ctrl+p" does not.
    """
    success, keyval, modifiers = Gtk.accelerator_parse(accel)
    if not success or not keyval:
        return False
    names = set()
    for mask, words in _MODIFIER_NAMES:
        if modifiers & mask:
            names |= words
    for text in (Gdk.keyval_name(keyval) or '', Gtk.accelerator_get_label(keyval, 0)):
        names |= {text.lower(), text.lower().replace('_', ' ')}
    *whole, last = keys
    if not all(key in names for key in whole):
        return False
    return last in names or (
        len(last) > 1 and any(name.startswith(last) for name in names)
    )


def shortcut_matches(query: str, title: str, accels: Optional[List[str]], shown: str) -> bool:
    """Whether an action is found by its name or, as in "ctrl+shift+p", its keys."""
    query = query.lower().strip()
    if '+' in query.strip('+'):
        keys = [part.strip() for part in query.split('+') if part.strip()]
        return any(_accelerator_has_keys(accel, keys) for accel in accels or [])
    text = f'{title} {shown}'.lower()
    return all(word.strip('+') in text for word in query.split())


@Gtk.Template(resource_path="/io/github/mfat/sshpilot/ui/shortcut_capture_dialog.ui")
class _ShortcutCaptureDialog(Adw.Window):
    """Modal dialog that captures a shortcut press."""

    __gtype_name__ = "SshPilotShortcutCaptureDialog"

    def __init__(self, parent: Adw.Window, on_selected):
        super().__init__(transient_for=parent)
        self._on_selected = on_selected
        self._handled = False

        controller = Gtk.EventControllerKey()
        controller.connect('key-pressed', self._on_key_pressed)
        self.add_controller(controller)

    def _on_key_pressed(self, _controller, keyval: int, keycode: int, state: Gdk.ModifierType) -> bool:
        if self._handled:
            return True

        if keyval == Gdk.KEY_Escape:
            self.close()
            return True

        # Mask modifiers to GTK's default accelerator mask
        modifiers = state & Gtk.accelerator_get_default_mod_mask()

        # Shift turns Tab into a key of its own; shortcuts are written with Tab.
        if keyval == Gdk.KEY_ISO_Left_Tab:
            keyval = Gdk.KEY_Tab

        # GTK calls every Tab combination invalid, yet Ctrl+Tab works. Tab and
        # Shift+Tab alone stay with the terminal and keyboard navigation.
        tab_combo = keyval == Gdk.KEY_Tab and modifiers & ~Gdk.ModifierType.SHIFT_MASK
        if not tab_combo and not Gtk.accelerator_valid(keyval, modifiers):
            return True

        accelerator = Gtk.accelerator_name_with_keycode(None, keyval, keycode, modifiers)
        if not accelerator:
            accelerator = Gtk.accelerator_name(keyval, modifiers)

        if accelerator:
            self._handled = True
            try:
                self._on_selected(accelerator)
            finally:
                self.close()
        return True


class ShortcutsPreferencesPage(PreferencesPageBase):
    """Preferences page that provides shortcut editing widgets."""

    def __init__(
        self,
        parent_widget: Optional[Gtk.Widget],
        app=None,
        config=None,
        owner_window: Optional[Gtk.Widget] = None,
    ):
        super().__init__()

        self._transient_parent = parent_widget
        self._owner_window = owner_window or parent_widget
        self._app = app
        if self._app is None and parent_widget is not None and hasattr(parent_widget, 'get_application'):
            try:
                self._app = parent_widget.get_application()
                logger.debug(f"Got application from parent widget: {self._app}")
            except Exception as e:
                logger.debug(f"Failed to get application from parent widget: {e}")
                self._app = None
        self._config = config or getattr(self._app, 'config', None)
        logger.debug(f"Shortcut editor initialized with app: {self._app}, config: {self._config}")

        self._rows: Dict[str, Dict[str, Gtk.Widget]] = {}
        self._pending_overrides: Dict[str, List[str]] = {}
        self._default_shortcuts: Dict[str, Optional[List[str]]] = {}
        self._shortcuts_container: Optional[Gtk.Box] = None
        self._editor_root: Optional[Gtk.Box] = None
        if self._config is not None:
            try:
                self._pass_through_enabled = bool(
                    self._config.get_setting('terminal.pass_through_mode', False)
                )
            except Exception:
                self._pass_through_enabled = False
        else:
            self._pass_through_enabled = False

        if self._config is not None:
            try:
                stored = self._config.get_shortcut_overrides()
                if isinstance(stored, dict):
                    self._pending_overrides = {
                        name: value for name, value in stored.items() if isinstance(value, list)
                    }
            except Exception as exc:
                logger.error('Failed to load shortcut overrides: %s', exc)

        if self._app is not None:
            try:
                defaults = self._app.get_registered_shortcut_defaults()
                if isinstance(defaults, dict):
                    self._default_shortcuts = defaults
            except Exception as exc:
                logger.error('Failed to load default shortcuts: %s', exc)

        self._action_names = self._collect_actions()
        logger.debug(f"Shortcut editor collected {len(self._action_names)} actions: {self._action_names}")
        self._groups_list: List[Adw.PreferencesGroup] = []

        self._pass_through_notice = self._create_pass_through_notice_widget()
        self._shortcuts_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._shortcuts_container.set_margin_top(12)
        self._shortcuts_container.set_margin_bottom(12)
        self._shortcuts_container.set_margin_start(12)
        self._shortcuts_container.set_margin_end(12)

        if hasattr(self, 'add_css_class'):
            try:
                self.add_css_class('shortcut-editor-page')
            except Exception:
                pass

        self._search_entry = Gtk.SearchEntry()
        self._search_entry.set_placeholder_text(_('Search shortcuts'))
        set_accessible_name(self._search_entry, _('Search shortcuts'))
        self._search_entry.connect('search-changed', lambda _e: self._apply_search())
        self._search_entry.connect('stop-search', lambda e: e.set_text(''))
        self._no_results = Gtk.Label(label=_('No results'))
        self._no_results.add_css_class('dim-label')
        self._no_results.set_margin_top(24)
        self._no_results.set_visible(False)

        # A group like the others: Settings takes the groups one by one.
        search_group = Adw.PreferencesGroup(title=_('Customize Shortcuts'))
        search_group.add(self._search_entry)
        search_group.add(self._no_results)
        self._groups_list.append(search_group)
        self._shortcuts_container.append(search_group)

        #: (group, its action names), for the search.
        self._group_rows: List[tuple] = []
        self._build_groups()
        logger.debug(f"Shortcut editor built {len(self._groups_list)} groups")

    def _collect_actions(self) -> List[str]:
        names: List[str] = []
        order: Iterable[str] = []
        if self._app is not None:
            try:
                order = self._app.get_registered_action_order()
                logger.debug(f"Got action order from app: {list(order)}")
            except Exception as e:
                logger.debug(f"Failed to get action order from app: {e}")
                order = []

        logger.debug(f"Default shortcuts: {self._default_shortcuts}")
        logger.debug(f"Pending overrides: {self._pending_overrides}")

        for name in order:
            default = self._default_shortcuts.get(name)
            override = self._pending_overrides.get(name)
            if default is None and override is None:
                continue
            names.append(name)
            logger.debug(f"Added action to names: {name} (default: {default}, override: {override})")
        
        logger.debug(f"Final action names: {names}")
        return names

    def _build_groups(self):
        # Group shortcuts by category for better UX
        general_group = Adw.PreferencesGroup()
        general_group.set_title(_('General'))

        connection_group = Adw.PreferencesGroup()
        connection_group.set_title(_('Connection Management'))

        terminal_group = Adw.PreferencesGroup()
        terminal_group.set_title(_('Terminal'))

        tab_group = Adw.PreferencesGroup()
        tab_group.set_title(_('Tab Management'))

        split_group = Adw.PreferencesGroup()
        split_group.set_title(_('Split View'))
        split_group.set_description(_('Active whenever a split view tab is open.'))

        # Categorize actions
        general_actions = [
            'quit', 'preferences', 'help', 'shortcuts', 'toggle_sidebar',
            'omnisearch',
        ]
        connection_actions = [
            'new-connection',
            'open-new-connection-tab',
            'toggle-list',
            'search',
            'new-key',
            'manage-files',
            'edit-ssh-config',
            'advanced-ssh-config',
        ]
        terminal_actions = ['local-terminal', 'terminal-search', 'broadcast-command', 'toggle-command-blocks',
                            'previous-command', 'next-command']
        tab_actions = ['tab-next', 'tab-prev', 'tab-move-left', 'tab-move-right',
                       'tab-close', 'tab-overview', 'new-split-view-tab']
        split_actions = [
            'split-focus-next', 'split-focus-prev',
            'split-focus-left', 'split-focus-down', 'split-focus-up', 'split-focus-right',
            'split-resize-left', 'split-resize-down', 'split-resize-up', 'split-resize-right',
            'split-layout-horizontal', 'split-layout-vertical', 'split-add-pane',
        ]

        for name in self._action_names:
            row = Adw.ActionRow()
            row.set_title(_get_action_label(name))

            current_shortcuts = self._get_effective_shortcuts(name)
            if current_shortcuts is None or len(current_shortcuts) == 0:
                subtitle = _('No shortcut assigned')
                is_enabled = False
            else:
                subtitle = self._format_accelerators(current_shortcuts)
                is_enabled = True

            enable_switch = Gtk.Switch()
            enable_switch.set_active(is_enabled)
            enable_switch.set_valign(Gtk.Align.CENTER)
            enable_switch.connect('notify::active', self._on_switch_toggled, name)
            row.add_suffix(enable_switch)

            from sshpilot import icon_utils
            assign_button = Gtk.Button()
            icon_utils.set_button_icon(assign_button, 'input-keyboard-symbolic')
            assign_button.set_tooltip_text(_('Assign new shortcut'))
            assign_button.add_css_class('flat')
            assign_button.set_valign(Gtk.Align.CENTER)
            assign_button.connect('clicked', self._on_assign_clicked, name)
            row.add_suffix(assign_button)

            default_shortcuts = self._default_shortcuts.get(name)
            reset_button = Gtk.Button()
            icon_utils.set_button_icon(reset_button, 'edit-undo-symbolic')
            reset_button.set_tooltip_text(_('Reset to default'))
            reset_button.add_css_class('flat')
            reset_button.set_valign(Gtk.Align.CENTER)
            reset_button.set_visible(
                not self._accelerators_equal(current_shortcuts, default_shortcuts)
            )
            reset_button.connect('clicked', self._on_reset_clicked, name)
            row.add_suffix(reset_button)

            self._rows[name] = {
                'row': row,
                'switch': enable_switch,
                'assign_button': assign_button,
                'reset_button': reset_button,
                'base_subtitle': subtitle,
            }

            row.set_subtitle(subtitle)

            if name in general_actions:
                general_group.add(row)
                logger.debug(f"Added {name} to General group")
            elif name in connection_actions:
                connection_group.add(row)
                logger.debug(f"Added {name} to Connection Management group")
            elif name in terminal_actions:
                terminal_group.add(row)
                logger.debug(f"Added {name} to Terminal group")
            elif name in tab_actions:
                tab_group.add(row)
                logger.debug(f"Added {name} to Tab Management group")
            elif name in split_actions:
                split_group.add(row)
                logger.debug(f"Added {name} to Split View group")
            else:
                general_group.add(row)
                logger.debug(f"Added {name} to General group (fallback)")

        def _names_in(*actions):
            return [name for name in self._action_names if name in actions]

        listed = (*connection_actions, *terminal_actions, *tab_actions, *split_actions)
        self._group_rows = [
            # General also takes what no other group lists.
            (general_group, [name for name in self._action_names if name not in listed]),
            (connection_group, _names_in(*connection_actions)),
            (terminal_group, _names_in(*terminal_actions)),
            (tab_group, _names_in(*tab_actions)),
            (split_group, _names_in(*split_actions)),
        ]

        for group in (general_group, connection_group, terminal_group, tab_group, split_group):
            try:
                group.add_css_class('boxed-list')
            except Exception:
                pass
            self._groups_list.append(group)
            if self._shortcuts_container is not None:
                try:
                    self._shortcuts_container.append(group)
                except AttributeError:
                    self._shortcuts_container.add(group)
            logger.debug(f"Prepared group '{group.get_title()}' with {len(list(group))} children")

        self.set_pass_through_enabled(self._pass_through_enabled)

    def _apply_search(self):
        """Show the actions that match; a group with none is hidden too."""
        query = self._search_entry.get_text()
        found = False
        for group, names in self._group_rows:
            any_shown = False
            for name in names:
                row = self._rows[name]['row']
                accels = self._get_effective_shortcuts(name)
                match = shortcut_matches(
                    query, row.get_title(), accels, self._rows[name]['base_subtitle']
                )
                row.set_visible(match)
                any_shown = any_shown or match
            # An empty group has always been shown; only a search hides one.
            group.set_visible(any_shown or not query.strip())
            found = found or any_shown
        self._no_results.set_visible(not found)

    def _create_pass_through_notice_widget(self) -> Gtk.Widget:
        message = PASS_THROUGH_NOTICE
        if hasattr(Adw, 'Banner'):
            try:
                banner = Adw.Banner.new(message)
                banner.set_revealed(False)
                banner.add_css_class('warning')
                banner.set_margin_top(12)
                banner.set_margin_start(12)
                banner.set_margin_end(12)
                return banner
            except Exception:
                pass

        label = Gtk.Label(label=message)
        label.set_wrap(True)
        label.set_visible(False)
        label.add_css_class('warning')
        label.set_margin_top(12)
        label.set_margin_bottom(0)
        label.set_margin_start(12)
        label.set_margin_end(12)
        return label

    def get_pass_through_notice_widget(self) -> Gtk.Widget:
        return self._pass_through_notice

    def get_shortcuts_container(self) -> Gtk.Widget:
        if self._shortcuts_container is None:
            self._shortcuts_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        return self._shortcuts_container

    def create_editor_widget(self) -> Gtk.Widget:
        if self._editor_root is None:
            container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            container.set_margin_bottom(12)
            notice_widget = self.get_pass_through_notice_widget()
            shortcuts_container = self.get_shortcuts_container()
            for widget in (notice_widget, shortcuts_container):
                parent = widget.get_parent()
                if parent is not None:
                    remove_method = getattr(parent, 'remove', None)
                    if callable(remove_method):
                        remove_method(widget)
            container.append(notice_widget)
            container.append(shortcuts_container)
            self._editor_root = container
        else:
            parent = self._editor_root.get_parent()
            if parent is not None:
                remove_method = getattr(parent, 'remove', None)
                if callable(remove_method):
                    remove_method(self._editor_root)
        return self._editor_root

    def iter_groups(self) -> Iterable[Adw.PreferencesGroup]:
        """Yield the preference groups managed by this page."""

        yield from self._groups_list

    def _add_group_widget(self, group: Adw.PreferencesGroup):
        add_method = getattr(self, 'add', None)
        if callable(add_method):
            add_method(group)
            return

        append_method = getattr(self, 'append', None)
        if callable(append_method):
            append_method(group)
            return

        raise AttributeError('Unable to attach preferences group to shortcuts page')

    def _format_accelerators(self, accelerators: Optional[List[str]]) -> str:
        if accelerators is None:
            return _('None')
        if len(accelerators) == 0:
            return _('Disabled')

        labels: List[str] = []
        for accel in accelerators:
            if accel == DOUBLE_SHIFT_SHORTCUT:
                labels.append(_('Double Shift'))
                continue
            success, keyval, modifiers = Gtk.accelerator_parse(accel)
            if not success or (keyval == 0 and modifiers == 0):
                labels.append(accel)
            else:
                labels.append(Gtk.accelerator_get_label(keyval, modifiers))
        return ', '.join(labels) if labels else _('None')

    def _get_effective_shortcuts(self, action_name: str) -> Optional[List[str]]:
        if action_name in self._pending_overrides:
            return self._pending_overrides[action_name]
        return self._default_shortcuts.get(action_name)

    @staticmethod
    def _accelerators_equal(
        a: Optional[List[str]], b: Optional[List[str]]
    ) -> bool:
        """Compare accelerator lists semantically (``<primary>q`` == ``<Control>q``)."""

        def canonical(accels: Optional[List[str]]):
            if accels is None:
                return None
            result = []
            for accel in accels:
                success, keyval, mods = Gtk.accelerator_parse(accel)
                result.append((keyval, int(mods)) if success else (0, 0, accel))
            return result

        return canonical(a) == canonical(b)

    def _on_switch_toggled(self, switch: Gtk.Switch, _pspec, action_name: str):
        if switch.get_active():
            default = self._default_shortcuts.get(action_name)
            if default:
                self._attempt_set_override(action_name, default)
            else:
                self._on_assign_clicked(None, action_name)
        else:
            self._attempt_set_override(action_name, [])

    def _on_assign_clicked(self, _button, action_name: str):
        dialog_parent = self._transient_parent or self.get_root()
        dialog = _ShortcutCaptureDialog(
            dialog_parent,
            lambda accel: self._attempt_set_override(action_name, [accel]),
        )

        def _on_close_request(closing_dialog):
            if not closing_dialog._handled:
                self._update_row_display(action_name)

        dialog.connect('close-request', _on_close_request)
        dialog.present()

    def _on_reset_clicked(self, _button, action_name: str):
        self._attempt_set_override(action_name, None)

    def _attempt_set_override(self, action_name: str, accelerators: Optional[List[str]]):
        if accelerators and len(accelerators) > 1:
            accelerators = accelerators[:1]

        if accelerators and len(accelerators) == 1:
            conflict = self._find_conflict(action_name, accelerators[0])
            if conflict:
                self._show_conflict_dialog(
                    action_name, accelerators[0], conflict
                )
                return

        default = self._default_shortcuts.get(action_name)
        normalized: Optional[List[str]]
        if accelerators is None:
            normalized = None
        else:
            normalized = list(accelerators)
            if default is not None and self._accelerators_equal(normalized, default):
                normalized = None

        if normalized is None:
            self._pending_overrides.pop(action_name, None)
        else:
            self._pending_overrides[action_name] = normalized

        if self._config is not None:
            try:
                self._config.set_shortcut_override(action_name, normalized)
            except Exception as exc:
                logger.error('Failed to persist shortcut override for %s: %s', action_name, exc)

        self._update_row_display(action_name)
        self._apply_shortcuts()

    def _update_row_display(self, action_name: str):
        row_data = self._rows.get(action_name)
        if row_data is not None:
            row = row_data['row']
            switch = row_data['switch']

            current_shortcuts = self._get_effective_shortcuts(action_name)
            if current_shortcuts is None or len(current_shortcuts) == 0:
                subtitle = _('No shortcut assigned')
                is_enabled = False
            else:
                subtitle = self._format_accelerators(current_shortcuts)
                is_enabled = True

            row_data['base_subtitle'] = subtitle
            row.set_subtitle(subtitle)

            reset_button = row_data.get('reset_button')
            if reset_button is not None:
                default_shortcuts = self._default_shortcuts.get(action_name)
                reset_button.set_visible(
                    not self._accelerators_equal(current_shortcuts, default_shortcuts)
                )

            switch.handler_block_by_func(self._on_switch_toggled)
            switch.set_active(is_enabled)
            switch.handler_unblock_by_func(self._on_switch_toggled)

            self._apply_pass_through_state_to_row(action_name)

    def _find_conflict(self, action_name: str, accelerator: str) -> Optional[str]:
        for other in self._action_names:
            if other == action_name:
                continue
            current = self._get_effective_shortcuts(other)
            if not current:
                continue
            if any(
                self._accelerators_equal([accelerator], [candidate])
                for candidate in current
            ):
                return other
        return None

    def _replace_conflicting_shortcut(
        self, action_name: str, accelerator: str, conflict_action: str
    ):
        current = self._get_effective_shortcuts(conflict_action) or []
        remaining = [
            candidate
            for candidate in current
            if not self._accelerators_equal([accelerator], [candidate])
        ]
        self._attempt_set_override(conflict_action, remaining)
        self._attempt_set_override(action_name, [accelerator])

    def _show_conflict_dialog(
        self, action_name: str, accelerator: str, conflict_action: str
    ):
        dialog_parent = self._transient_parent or self.get_root()
        dialog = Adw.MessageDialog(
            transient_for=dialog_parent,
            modal=True,
            heading=_('Shortcut Already In Use'),
            body=_(
                'This shortcut is already assigned to “{action}”. '
                'Replacing it will disable that assignment.'
            ).format(action=_get_action_label(conflict_action)),
        )
        dialog.add_response('cancel', _('Cancel'))
        dialog.add_response('replace', _('Replace'))
        dialog.set_default_response('replace')
        dialog.set_close_response('cancel')
        dialog.set_response_appearance(
            'replace', Adw.ResponseAppearance.SUGGESTED
        )

        def _on_response(response_dialog, response: str):
            if response == 'replace':
                self._replace_conflicting_shortcut(
                    action_name, accelerator, conflict_action
                )
            else:
                self._update_row_display(action_name)
            response_dialog.close()

        dialog.connect('response', _on_response)
        dialog.present()

    def _apply_shortcuts(self):
        if self._app is None:
            return

        try:
            self._app.apply_shortcut_overrides()
            owner = self._owner_window
            if owner is not None and hasattr(owner, '_shortcuts_window'):
                owner._shortcuts_window = None
        except Exception as exc:
            logger.error('Failed to reapply shortcuts: %s', exc)

    def flush_changes(self):
        """Flush pending overrides to the application."""

        self._apply_shortcuts()


    def set_pass_through_enabled(self, enabled: bool):
        self._pass_through_enabled = bool(enabled)
        notice_widget = getattr(self, '_pass_through_notice', None)
        if notice_widget is not None:
            if hasattr(notice_widget, 'set_revealed'):
                try:
                    notice_widget.set_revealed(self._pass_through_enabled)
                except Exception:
                    notice_widget.set_visible(self._pass_through_enabled)
            else:
                notice_widget.set_visible(self._pass_through_enabled)

        if self._shortcuts_container is not None:
            parent = None
            try:
                parent = self._shortcuts_container.get_parent()
            except Exception:
                parent = None
            if parent is not None:
                self._shortcuts_container.set_sensitive(not self._pass_through_enabled)

        for name in self._rows:
            self._apply_pass_through_state_to_row(name)

    def _apply_pass_through_state_to_row(self, action_name: str):
        row_data = self._rows.get(action_name)
        if not row_data:
            return

        row = row_data['row']
        try:
            row.set_sensitive(not self._pass_through_enabled)
        except Exception:
            logger.debug('Failed to update sensitivity for row %s', action_name)
        base = row_data.get('base_subtitle', row.get_subtitle() or '')
        if row.get_subtitle() != base:
            row.set_subtitle(base)

        notice = PASS_THROUGH_NOTICE

        for key in ('switch', 'assign_button', 'reset_button'):
            widget = row_data.get(key)
            if widget is not None:
                try:
                    widget.set_sensitive(not self._pass_through_enabled)
                except Exception:
                    logger.debug('Failed to update sensitivity for %s control', key)

        row.set_tooltip_text(notice if self._pass_through_enabled else None)


@Gtk.Template(resource_path="/io/github/mfat/sshpilot/ui/shortcut_editor_window.ui")
class ShortcutEditorWindow(Adw.Window):
    """Window that allows editing of application keyboard shortcuts."""

    __gtype_name__ = "SshPilotShortcutEditorWindow"

    pass_through_switch = Gtk.Template.Child()
    editor_scrolled = Gtk.Template.Child()

    def __init__(self, parent_window):
        super().__init__(transient_for=parent_window)
        install_esc_to_close(self)

        self._parent_window = parent_window
        self._app = parent_window.get_application()
        self._config = getattr(self._app, 'config', None)

        pass_through_active = False
        if self._config is not None:
            try:
                pass_through_active = bool(
                    self._config.get_setting('terminal.pass_through_mode', False)
                )
            except Exception:
                pass

        self.pass_through_switch.set_active(pass_through_active)
        self.pass_through_switch.connect('notify::active', self._on_pass_through_switch_toggled)

        self._preferences_page = ShortcutsPreferencesPage(
            parent_widget=self,
            app=self._app,
            config=self._config,
            owner_window=self._parent_window,
        )
        editor_widget = self._preferences_page.create_editor_widget()
        self.editor_scrolled.set_child(editor_widget)

        self._preferences_page.set_pass_through_enabled(pass_through_active)

        self.connect('close-request', self._on_close_request)

    def _on_pass_through_switch_toggled(self, switch: Gtk.Switch, _pspec):
        active = bool(switch.get_active())
        self._preferences_page.set_pass_through_enabled(active)
        if self._config is not None:
            try:
                self._config.set_setting('terminal.pass_through_mode', active)
            except Exception as exc:
                logger.error('Failed to persist pass-through mode: %s', exc)

    def _on_close_request(self, *_args):
        self._preferences_page.flush_changes()
        return False


__all__ = ['ShortcutEditorWindow', 'ShortcutsPreferencesPage']
