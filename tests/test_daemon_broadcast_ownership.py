"""GTK broadcast target selection routes one typed request to the daemon."""

from unittest.mock import Mock, patch

from sshpilot.api.models.terminal import BroadcastTerminalInputRequest
from sshpilot.terminal_manager import TerminalManager


def _terminal(name, session_id=None):
    terminal = Mock()
    terminal.connection.nickname = name
    terminal.is_daemon_backed = True
    terminal.daemon_tab_state = Mock(session_id=session_id or f"session-{name}")
    return terminal


def _manager(terminals):
    window = Mock()
    window.client = Mock()
    window.client_bridge = Mock()
    manager = TerminalManager(window)
    return window, manager, patch.object(manager, "iter_ssh_terminals", return_value=terminals)


def test_submits_one_typed_session_request_without_terminal_injection():
    first, second = _terminal("one", "session-one"), _terminal("two", "session-two")
    window, manager, terminals = _manager([first, second])
    with terminals:
        manager.broadcast_command("uptime")
    operation = window.client_bridge.submit.call_args.args[0]
    operation()
    request = window.client.broadcast_terminal_input.call_args.args[0]
    assert isinstance(request, BroadcastTerminalInputRequest)
    assert request.session_ids == ("session-one", "session-two")
    assert request.command == "uptime"
    window.client.start_broadcast_command.assert_not_called()


def test_session_targets_are_deduplicated():
    window, manager, terminals = _manager(
        [_terminal("one", "session-one"), _terminal("duplicate", "session-one")]
    )
    with terminals:
        assert manager.broadcast_session_ids() == ("session-one",)


def test_empty_target_set_does_not_submit():
    window, manager, terminals = _manager([])
    with terminals:
        assert manager.broadcast_command("uptime") is None
    window.client_bridge.submit.assert_not_called()


def test_empty_command_does_not_submit():
    window, manager, terminals = _manager([_terminal("one")])
    with terminals:
        assert manager.broadcast_command("  ") is None
    window.client_bridge.submit.assert_not_called()


def test_a_terminal_in_the_middle_of_a_paste_gets_the_command_behind_it():
    free, pasting = _terminal("one", "session-one"), _terminal("two", "session-two")
    pasting._daemon_controller.input_is_held = True
    window, manager, terminals = _manager([free, pasting])
    done = Mock()
    with terminals:
        manager.broadcast_command("uptime", on_success=done)
    submit = window.client_bridge.submit.call_args
    submit.args[0]()
    request = window.client.broadcast_terminal_input.call_args.args[0]
    assert request.session_ids == ("session-one",)
    pasting.feed_child_data.assert_not_called()  # only once the others took it
    submit.kwargs["on_success"]("ok")
    pasting.feed_child_data.assert_called_once_with(b"uptime\n")
    done.assert_called_once_with("ok")


def test_only_pasting_terminals_need_no_daemon_broadcast():
    pasting = _terminal("one", "session-one")
    pasting._daemon_controller.input_is_held = True
    window, manager, terminals = _manager([pasting])
    done = Mock()
    with terminals:
        assert manager.broadcast_command("uptime", on_success=done)
    window.client_bridge.submit.assert_not_called()
    pasting.feed_child_data.assert_called_once_with(b"uptime\n")
    done.assert_called_once()
