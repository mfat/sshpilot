"""Which optional editor settings the RDP tab honours (gtk4-frdp >= 0.3)."""

import sys
import types

import pytest

pytest.importorskip("gi")
rdp_tab = pytest.importorskip("sshpilot.rdp_tab")


def _fake_widget(monkeypatch, properties):
    display = types.SimpleNamespace(
        find_property=lambda name: object() if name in properties else None)
    module = types.ModuleType("gi.repository.GtkFrdp")
    module.Display = display
    monkeypatch.setitem(sys.modules, "gi.repository.GtkFrdp", module)
    import gi.repository

    monkeypatch.setattr(gi.repository, "GtkFrdp", module, raising=False)
    monkeypatch.setattr(rdp_tab, "embedded_rdp_available", lambda: True)


def test_new_widget_supports_scale_and_shared_folder(monkeypatch):
    _fake_widget(monkeypatch, {"desktop-scale-factor", "shared-folder"})
    monkeypatch.setattr("sshpilot.platform.detect.is_flatpak", lambda: False)
    assert rdp_tab.embedded_rdp_supported_options() == {"scale", "shared_folder"}


def test_older_widget_supports_neither(monkeypatch):
    _fake_widget(monkeypatch, set())
    monkeypatch.setattr("sshpilot.platform.detect.is_flatpak", lambda: False)
    assert rdp_tab.embedded_rdp_supported_options() == frozenset()


def test_flatpak_keeps_the_shared_folder_in_the_window(monkeypatch):
    # The sandbox can read only ~/.ssh; FreeRDP's window runs on the host.
    _fake_widget(monkeypatch, {"desktop-scale-factor", "shared-folder"})
    monkeypatch.setattr("sshpilot.platform.detect.is_flatpak", lambda: True)
    assert rdp_tab.embedded_rdp_supported_options() == {"scale"}


def test_no_widget_supports_nothing(monkeypatch):
    monkeypatch.setattr(rdp_tab, "embedded_rdp_available", lambda: False)
    assert rdp_tab.embedded_rdp_supported_options() == frozenset()
