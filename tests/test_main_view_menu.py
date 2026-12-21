"""Functional commands exposed by the in-window View submenu."""

import types


class _Menu:
    def __init__(self):
        self.entries = []

    def append(self, label, action):
        self.entries.append(('item', label, action))

    def append_section(self, label, section):
        self.entries.append(('section', label, section))

    def append_submenu(self, label, submenu):
        self.entries.append(('submenu', label, submenu))

    def append_item(self, item):
        self.entries.append(('item-object', item))


class _MenuItem:
    def __init__(self):
        self.attributes = {}

    def set_attribute_value(self, name, value):
        self.attributes[name] = value


class _StringVariant:
    def __init__(self, _type, value):
        self.value = value


def test_view_submenu_exposes_titlebar_commands(monkeypatch):
    from sshpilot import window as window_module

    monkeypatch.setattr(window_module.Gio, 'Menu', _Menu)
    monkeypatch.setattr(window_module.Gio, 'MenuItem', _MenuItem)
    monkeypatch.setattr(window_module.GLib, 'Variant', _StringVariant)

    stub = types.SimpleNamespace(
        _plugins_menu_section=None,
    )

    menu = window_module.MainWindow.create_menu(stub)
    submenus = [
        child
        for kind, _label, section in menu.entries
        if kind == 'section'
        for child in section.entries
        if child[0] == 'submenu'
    ]
    view_menu = next(submenu for _kind, label, submenu in submenus if label == 'View')

    assert view_menu.entries == [
        ('item', 'Toggle Full Screen', 'win.toggle-fullscreen'),
        ('item', 'Status Bar', 'win.show-status-bar'),
        ('item', 'Split View Button', 'win.headerbar-split-view'),
        ('item', 'Tab Overview Button', 'win.headerbar-tab-button'),
        ('item', 'Command Snippets Button', 'win.headerbar-commands'),
        ('item', 'Broadcast Command Button', 'win.headerbar-broadcast'),
        ('item', 'Terminal Theme Button', 'win.headerbar-terminal-theme'),
        ('item', 'Theme Menu', 'win.headerbar-theme-menu'),
        ('item', 'Local Terminal Button', 'win.headerbar-local-terminal'),
        ('item', 'Transfers Button', 'win.headerbar-transfers'),
    ]

    first_section = menu.entries[0][2]
    custom_item = first_section.entries[0][1]
    assert custom_item.attributes['custom'].value == 'theme-selector'

    root_items = [
        entry
        for kind, _label, section in menu.entries
        if kind == 'section'
        for entry in section.entries
        if entry[0] == 'item'
    ]
    assert ('item', 'New Group', 'win.create-group') in root_items
    assert ('item', 'Command Snippets', 'win.toggle-command-blocks') in root_items
    assert ('item', 'New Local Terminal', 'app.local-terminal') in root_items
    assert ('item', 'New Split View', 'win.new-split-view') in root_items


def test_headerbar_menu_action_updates_shared_preference(monkeypatch):
    from sshpilot import actions

    class Variant:
        def __init__(self, value):
            self.value = value

        def get_boolean(self):
            return self.value

    class Action:
        def __init__(self, name, state):
            self.name = name
            self.state = state
            self.callback = None

        @classmethod
        def new_stateful(cls, name, _parameter_type, state):
            return cls(name, state)

        def connect(self, _signal, callback):
            self.callback = callback

        def get_name(self):
            return self.name

        def get_state(self):
            return self.state

        def set_state(self, state):
            self.state = state

        def change_state(self, state):
            self.callback(self, state)

    monkeypatch.setattr(actions.Gio, 'SimpleAction', Action)
    monkeypatch.setattr(
        actions.GLib,
        'Variant',
        types.SimpleNamespace(new_boolean=Variant),
    )

    class Config:
        def __init__(self):
            self.values = {}

        def get_setting(self, key, default=None):
            return self.values.get(key, default)

        def set_setting(self, key, value):
            self.values[key] = value

    class Window:
        def __init__(self):
            self.config = Config()
            self.actions = {}
            self.update_count = 0

        def add_action(self, action):
            self.actions[action.get_name()] = action

        def update_headerbar_buttons(self):
            self.update_count += 1

    window = Window()
    actions._register_headerbar_visibility_actions(window)
    # The sidebar toggle is always shown: the View menu cannot hide it.
    assert 'headerbar-sidebar-toggle' not in window.actions
    action = window.actions['headerbar-tab-button']

    assert action.get_state().get_boolean() is True
    action.change_state(Variant(False))
    assert window.config.values['ui.headerbar_show_tab_button'] is False
    assert action.get_state().get_boolean() is False
    assert window.update_count == 1

    # Hidden by default; the View menu can turn it on.
    theme_action = window.actions['headerbar-terminal-theme']
    assert theme_action.get_state().get_boolean() is False
    assert window.actions['headerbar-commands'].get_state().get_boolean() is False
    theme_action.change_state(Variant(True))
    assert window.config.values['ui.headerbar_show_terminal_theme'] is True
    assert theme_action.get_state().get_boolean() is True
    assert window.update_count == 2


def test_view_menu_status_bar_switch_follows_and_drives_setting(monkeypatch):
    """View ▸ Status Bar writes ui.show_status_bar and follows Settings."""
    from sshpilot import actions

    class Variant:
        def __init__(self, value):
            self.value = value

        def get_boolean(self):
            return self.value

    class Action:
        def __init__(self, name, state):
            self.name = name
            self.state = state
            self.callback = None

        @classmethod
        def new_stateful(cls, name, _parameter_type, state):
            return cls(name, state)

        def connect(self, _signal, callback):
            self.callback = callback

        def get_name(self):
            return self.name

        def get_state(self):
            return self.state

        def set_state(self, state):
            self.state = state

        def change_state(self, state):
            self.callback(self, state)

    monkeypatch.setattr(actions.Gio, 'SimpleAction', Action)
    monkeypatch.setattr(
        actions.GLib, 'Variant', types.SimpleNamespace(new_boolean=Variant),
    )

    class Config:
        def __init__(self):
            self.values = {}
            self.listeners = []

        def get_setting(self, key, default=None):
            return self.values.get(key, default)

        def set_setting(self, key, value):
            self.values[key] = value
            for listener in self.listeners:
                listener(self, key, value)

        def connect(self, signal, callback):
            assert signal == 'setting-changed'
            self.listeners.append(callback)

    window = types.SimpleNamespace(
        config=Config(), actions={},
        update_headerbar_buttons=lambda: None,
    )
    window.add_action = lambda a: window.actions.__setitem__(a.get_name(), a)

    actions._register_headerbar_visibility_actions(window)
    action = window.actions['show-status-bar']
    assert action.get_state().get_boolean() is True

    action.change_state(Variant(False))
    assert window.config.values['ui.show_status_bar'] is False
    assert action.get_state().get_boolean() is False

    # Settings ▸ Interface ▸ Status Bar flips the switch: the check follows.
    window.config.set_setting('ui.show_status_bar', True)
    assert action.get_state().get_boolean() is True
    # Unrelated settings leave it alone.
    window.config.set_setting('ui.status_bar_monospace', False)
    assert action.get_state().get_boolean() is True
