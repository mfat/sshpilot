"""What the stored default terminal backend means on each system."""

import sys
import types

import pytest

from sshpilot import terminal_backends as tb


@pytest.fixture
def no_vte(monkeypatch):
    monkeypatch.setattr(tb, "VTE_AVAILABLE", False)
    monkeypatch.delenv("SSHPILOT_TERMINAL_MODEL", raising=False)


def _widget(monkeypatch, available):
    module = types.ModuleType("sshpilot.terminal_backend_gtkghostty")
    module.gtkghostty_available = lambda: (available, None if available else "broken")
    monkeypatch.setitem(sys.modules, "sshpilot.terminal_backend_gtkghostty", module)


def test_vte_stays_the_default_where_it_exists(monkeypatch):
    monkeypatch.setattr(tb, "VTE_AVAILABLE", True)
    _widget(monkeypatch, True)
    assert [tb.resolve_backend_name(n) for n in ("vte", None, "")] == ["vte"] * 3


def test_without_vte_the_default_is_gtkghostty(monkeypatch, no_vte):
    _widget(monkeypatch, True)
    assert [tb.resolve_backend_name(n) for n in ("vte", "VTE", None)] == ["gtkghostty"] * 3


def test_the_users_own_choice_is_kept(monkeypatch, no_vte):
    _widget(monkeypatch, True)
    assert tb.resolve_backend_name("pyte") == "pyte"


def test_a_widget_that_cannot_load_falls_back_to_the_builtin_view(monkeypatch, no_vte):
    _widget(monkeypatch, False)
    assert tb.resolve_backend_name("vte") == "pyte"
    monkeypatch.setitem(sys.modules, "sshpilot.terminal_backend_gtkghostty", None)  # ImportError
    assert tb.resolve_backend_name("vte") == "pyte"


def test_asking_for_an_emulator_uses_the_builtin_view(monkeypatch, no_vte):
    _widget(monkeypatch, True)
    monkeypatch.setenv("SSHPILOT_TERMINAL_MODEL", "vterm")
    assert tb.resolve_backend_name("vte") == "pyte"
