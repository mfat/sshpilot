"""Explicit Command Blocks one-shot versus interactive-terminal routing."""

from unittest.mock import ANY, Mock, patch

from sshpilot.command_blocks import (
    CommandBlocksPanel,
    DEFAULT_COMMANDS,
    EXECUTION_MODE_INTERACTIVE_TERMINAL,
    EXECUTION_MODE_ONE_SHOT,
    _execution_mode,
)


def test_streaming_and_pty_defaults_are_explicitly_interactive():
    by_id = {command["id"]: command for command in DEFAULT_COMMANDS}
    for command_id in ("c-dlogs", "c-dexec", "c-syslog", "c-journal"):
        assert _execution_mode(by_id[command_id]) == EXECUTION_MODE_INTERACTIVE_TERMINAL
    assert _execution_mode(by_id["c-dps"]) == EXECUTION_MODE_ONE_SHOT


def test_legacy_interactive_default_without_mode_stays_interactive():
    assert _execution_mode({"id": "c-dexec"}) == (
        EXECUTION_MODE_INTERACTIVE_TERMINAL
    )


def test_explicit_one_shot_overrides_legacy_interactive_default():
    assert _execution_mode(
        {"id": "c-dexec", "execution_mode": EXECUTION_MODE_ONE_SHOT}
    ) == EXECUTION_MODE_ONE_SHOT


def test_command_text_does_not_infer_interactive_execution():
    assert _execution_mode({"id": "custom", "command": "tail -f anything"}) == (
        EXECUTION_MODE_ONE_SHOT
    )


def test_multiselect_always_routes_through_terminal_session_route():
    panel = object.__new__(CommandBlocksPanel)
    panel._submit_connections = Mock()
    panel._run_interactive_connections = Mock()
    connections = [Mock(), Mock()]
    panel._dispatch_to_target("uptime", connections=connections)
    panel._run_interactive_connections.assert_called_once_with(
        connections, "uptime", None
    )
    panel._submit_connections.assert_not_called()


def test_single_connection_uses_terminal_session_route():
    panel = object.__new__(CommandBlocksPanel)
    panel._submit_connections = Mock()
    panel._run_interactive_connections = Mock()
    connection = Mock()
    panel._dispatch_to_target("uptime", connection=connection)
    panel._run_interactive_connections.assert_called_once_with(
        [connection], "uptime", None
    )
    panel._submit_connections.assert_not_called()


def test_snippet_broadcast_opens_the_banner_instead_of_running_hidden():
    panel = object.__new__(CommandBlocksPanel)
    panel.window = Mock()
    cmd = {"id": "custom", "command": "top", "execution_mode": EXECUTION_MODE_INTERACTIVE_TERMINAL}
    with patch("sshpilot.command_blocks.GLib.idle_add", side_effect=lambda call: call()):
        panel._broadcast_command(cmd)
    panel.window.broadcast_snippet.assert_called_once_with(cmd)


def test_interactive_target_insertion_preserves_insert_only():
    terminal = Mock(is_connected=True)
    CommandBlocksPanel._feed_interactive_when_connected(
        terminal, "vim file", insert_only=True
    )
    terminal.insert_text.assert_called_once_with("vim file", None)
    terminal.feed_child_data.assert_not_called()


def test_interactive_target_execution_appends_newline_when_not_insert_only():
    terminal = Mock(is_connected=True)
    CommandBlocksPanel._feed_interactive_when_connected(
        terminal, "tail -f file", insert_only=False
    )
    terminal.feed_child_data.assert_called_once_with(b"tail -f file\n")


def test_delayed_interactive_target_preserves_insert_only_after_connection():
    terminal = Mock(is_connected=False)
    CommandBlocksPanel._feed_interactive_when_connected(
        terminal, "vim file", insert_only=True
    )
    connected = terminal.connect.call_args.args[1]
    with patch("sshpilot.command_blocks.GObject.signal_handler_disconnect"):
        connected(terminal)
    terminal.insert_text.assert_called_once_with("vim file", None)
    terminal.feed_child_data.assert_not_called()


def test_single_connection_reuses_existing_terminal_without_opening_new():
    panel = object.__new__(CommandBlocksPanel)
    panel.store = Mock()
    panel.store._config.get_setting.return_value = False
    existing = Mock(is_connected=True)
    connection = Mock()
    panel.window = Mock(
        active_terminals={connection: existing},
        connection_to_terminals={connection: [existing]},
    )
    panel.window._page_for_child.return_value = Mock()
    manager = Mock()
    panel.window.terminal_manager = manager
    panel._feed_interactive_when_connected = Mock()

    panel._run_interactive_connections([connection], "uptime", "cmd1")

    panel.window.terminal_manager.connect_to_host.assert_not_called()
    panel._feed_interactive_when_connected.assert_called_once_with(
        existing, "uptime", insert_only=False, on_delivered=ANY
    )
    panel.window.tab_view.set_selected_page.assert_called_once_with(
        panel.window._page_for_child.return_value
    )
    # Not used until the terminal takes it, and then counted once.
    panel.store.record_use.assert_not_called()
    delivered = panel._feed_interactive_when_connected.call_args.kwargs["on_delivered"]
    delivered()
    delivered()
    panel.store.record_use.assert_called_once_with("cmd1")


def test_single_connection_opens_new_terminal_when_none_is_open():
    panel = object.__new__(CommandBlocksPanel)
    panel.store = Mock()
    panel.store._config.get_setting.return_value = False
    connection = Mock()
    new_terminal = Mock(is_connected=True)
    panel.window = Mock(active_terminals={}, connection_to_terminals={})
    manager = Mock()
    panel.window.terminal_manager = manager

    def _connect(conn, force_new):
        panel.window.active_terminals[conn] = new_terminal

    manager.connect_to_host.side_effect = _connect
    panel._feed_interactive_when_connected = Mock()

    panel._run_interactive_connections([connection], "uptime", "cmd1")

    manager.connect_to_host.assert_called_once_with(connection, force_new=True)
    panel._feed_interactive_when_connected.assert_called_once_with(
        new_terminal, "uptime", insert_only=False, on_delivered=ANY
    )


def test_host_selector_execution_hides_command_panel_when_open():
    panel = object.__new__(CommandBlocksPanel)
    panel.store = Mock()
    panel.store._config.get_setting.return_value = False
    connection = Mock()
    new_terminal = Mock(is_connected=True)
    panel.window = Mock(
        active_terminals={},
        connection_to_terminals={},
        _command_popup=Mock(visible=True),
    )

    def _connect(conn, force_new):
        panel.window.active_terminals[conn] = new_terminal

    panel.window.terminal_manager.connect_to_host.side_effect = _connect
    panel._feed_interactive_when_connected = Mock()

    with patch(
        "sshpilot.command_blocks.GLib.idle_add",
        side_effect=lambda callback: callback(),
    ):
        panel._run_interactive_connections([connection], "uptime", "cmd1")

    panel.window._toggle_command_blocks_panel.assert_called_once_with(False)


def test_custom_command_dialog_routes_through_terminal_session():
    from sshpilot import command_blocks

    panel = object.__new__(CommandBlocksPanel)
    panel.window = Mock()
    panel._dispatch_to_target = Mock()
    dialog = Mock()
    entry = Mock()
    entry.get_text.return_value = "top"

    with (
        patch.object(command_blocks.Adw, "AlertDialog", return_value=dialog),
        patch.object(command_blocks.Gtk, "Entry", return_value=entry),
        patch.object(command_blocks.Gtk, "Box", return_value=Mock()),
    ):
        panel._show_custom_command_dialog(connection="host")

    response = next(call.args[1] for call in dialog.connect.call_args_list if call.args[0] == "response")
    response(dialog, "run")
    panel._dispatch_to_target.assert_called_once_with(
        "top",
        None,
        connection="host",
        group=None,
        connections=None,
    )


def test_rename_folder_updates_store_and_refreshes():
    panel = object.__new__(CommandBlocksPanel)
    panel.store = Mock()
    panel.refresh = Mock()
    panel._rename_folder({"id": "f1", "name": "Old"}, "New")
    panel.store.update_folder.assert_called_once_with("f1", name="New")
    panel.refresh.assert_called_once()


def test_delete_folder_removes_it_and_refreshes():
    panel = object.__new__(CommandBlocksPanel)
    panel.store = Mock()
    panel.refresh = Mock()
    panel._show_toast = Mock()
    panel._delete_folder({"id": "f1", "name": "Old"})
    panel.store.delete_folder.assert_called_once_with("f1")
    panel.refresh.assert_called_once()
    panel._show_toast.assert_called_once()


def test_split_view_panes_get_the_command_only_after_their_session_starts():
    """Run Command on several hosts opens a split view whose pane sessions
    start later; feeding at once wrote into a terminal with no session and
    the command was lost."""
    import types

    fed = []

    class Pane:
        _daemon_mode = False

        def run_when_shell_ready(self, callback):
            callback()

        def feed_child_data(self, data):
            fed.append(data)

    polls = []
    panel = CommandBlocksPanel.__new__(CommandBlocksPanel)
    panel.window = types.SimpleNamespace(_is_quitting=False)
    pane = Pane()
    with patch("sshpilot.command_blocks.GLib.timeout_add",
               lambda _ms, fn: polls.append(fn)):
        panel._feed_interactive_when_session_started(pane, "hostname", insert_only=False)
        assert fed == [] and len(polls) == 1        # waiting, nothing written yet
        polls.pop()()                                # still not started
        assert fed == [] and len(polls) == 1
        pane._daemon_mode = True
        polls.pop()()
    assert fed == [b"hostname\n"]


def test_group_commands_and_split_view_include_nested_groups():
    """A group's Split View / Run Command took only its direct members."""
    from sshpilot.groups import GroupManager

    gm = GroupManager.__new__(GroupManager)
    gm.groups = {
        "prod": {"connections": ["db01", "web01"], "children": ["apps", "old"], "order": 0},
        "apps": {"connections": ["app01", "app02"], "children": ["edge"], "order": 0,
                 "name": "App servers"},
        "edge": {"connections": ["app01", "edge01"], "children": [], "order": 0},
        "old": {"connections": ["legacy01"], "children": [], "order": 1, "name": "Old"},
    }
    assert gm.connections_in_tree("prod") == [
        "db01", "web01", "app01", "app02", "edge01", "legacy01"]
    assert gm.connections_in_tree("missing") == []


def test_a_refused_snippet_is_said_and_not_counted():
    panel = object.__new__(CommandBlocksPanel)
    panel.store = Mock()
    panel.store._config.get_setting.return_value = False
    panel.window = Mock(_command_popup=None)
    panel._show_toast = Mock()
    panel._feed_terminal("uptime", "cmd1", Mock(feed_child_data=lambda _data: False))
    panel.store.record_use.assert_not_called()
    panel._show_toast.assert_called_once()


def test_insert_only_is_pasted_not_typed():
    panel = object.__new__(CommandBlocksPanel)
    panel.store = Mock()
    panel.store._config.get_setting.return_value = True
    panel.window = Mock(_command_popup=None)
    terminal = Mock()
    panel._feed_terminal("echo first\necho second", "cmd1", terminal)
    terminal.feed_child_data.assert_not_called()
    text, inserted = terminal.insert_text.call_args.args
    assert text == "echo first\necho second"
    panel.store.record_use.assert_not_called()  # the question can be cancelled
    inserted()
    panel.store.record_use.assert_called_once_with("cmd1")


def test_placeholder_preview_is_what_gets_sent():
    from sshpilot.command_blocks import PlaceholderDialog

    dialog = Mock()
    dialog._cmd = {"command": "ls /srv/${directory} ${flags} ${other}"}
    dialog._entries = {
        "directory": Mock(get_text=lambda: ""),
        # A value that looks like a placeholder stays text.
        "flags": Mock(get_text=lambda: "${directory}"),
    }
    dialog._filled = lambda: PlaceholderDialog._filled(dialog)
    PlaceholderDialog._update_preview(dialog)
    PlaceholderDialog._on_confirm(dialog)
    shown = dialog._preview.set_text.call_args.args[0]
    dialog.emit.assert_called_once_with("send", shown)
    assert shown == "ls /srv/ ${directory} ${other}"
