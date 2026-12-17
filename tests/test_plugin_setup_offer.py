"""A failed plugin connection asks its plugin what is missing; nothing else does."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from sshpilot import terminal_manager as tm
from sshpilot.gtk import setup_dialog
from sshpilot.plugins import registry as registry_mod
from sshpilot.plugins.api import ProtocolBackend


class _Plain(ProtocolBackend):
    protocol_id = "plain"

    def capabilities(self):
        return frozenset()

    def build_spawn(self, connection, ctx):
        raise NotImplementedError


class _Checking(_Plain):
    protocol_id = "checking"

    def check_setup(self, data, ctx):
        return None


@pytest.fixture
def offer(monkeypatch):
    monkeypatch.setattr(registry_mod, "_registry", None)
    registry = registry_mod.protocol_registry()
    registry.register(_Plain(), plugin_id="plain")
    registry.register(_Checking(), plugin_id="checking")
    checks = []
    monkeypatch.setattr(
        setup_dialog, "check_setup_async",
        lambda backend, plugin_id, data, on_required, on_nothing: checks.append(
            (plugin_id, data, on_nothing)))
    client = MagicMock()
    client.get_connection.return_value = SimpleNamespace(plugin_data={"instance_id": "i-1"})
    bridge = SimpleNamespace(submit=lambda work, on_success, on_error: on_success(work()))
    manager = SimpleNamespace(window=SimpleNamespace(client=client, client_bridge=bridge))

    def fail(protocol, terminal=None):
        terminal = terminal or SimpleNamespace(
            connection=SimpleNamespace(protocol=protocol, id="c1"))
        tm.TerminalManager._offer_plugin_setup(manager, terminal)
        return terminal

    return fail, checks


def test_only_a_plugin_that_checks_is_asked(offer):
    fail, checks = offer
    fail("ssh")
    fail("plain")
    fail("unknown")
    assert checks == []
    fail("checking")
    assert [(plugin, data) for plugin, data, _ in checks] == [
        ("checking", {"instance_id": "i-1"})]


def test_a_failure_reported_twice_asks_once_until_answered(offer):
    fail, checks = offer
    terminal = fail("checking")
    fail("checking", terminal)
    assert len(checks) == 1
    checks[0][2]()  # nothing was missing
    fail("checking", terminal)
    assert len(checks) == 2


@pytest.mark.parametrize("exit_info, asked", [
    (SimpleNamespace(exit_code=255), True),  # the tool gave up
    (SimpleNamespace(exit_code=0), False),  # the user typed exit
    (SimpleNamespace(exit_code=None, signal=15), False),  # the tab was closed
    (None, False),
])
def test_a_lost_connection_counts_only_when_its_program_failed(exit_info, asked):
    """A slow refusal is "connected" first, then lost, never "failed"."""
    tried = []
    manager = SimpleNamespace(
        window=MagicMock(_rows_for_connection=lambda _c: []),
        _ended_with_error=tm.TerminalManager._ended_with_error,
        _try_plugin_setup=tried.append,
    )
    terminal = SimpleNamespace(
        connection=SimpleNamespace(nickname="n", username="", hostname=""),
        _daemon_controller=SimpleNamespace(tab_state=SimpleNamespace(exit_info=exit_info)),
    )
    tm.TerminalManager.on_terminal_disconnected(manager, terminal)
    assert bool(tried) is asked
