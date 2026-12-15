"""The RDP editor marks settings that open the connection in FreeRDP's window."""

import pytest

pytest.importorskip("gi")

from sshpilot import connection_dialog_rdp  # noqa: E402
from sshpilot.rdp_view_policy import WINDOW_ONLY_FIELDS, unsupported_options  # noqa: E402


class FakeRow:
    def __init__(self):
        self.suffixes = []
        self.handlers = {}

    def add_suffix(self, widget):
        self.suffixes.append(widget)

    def connect(self, signal, callback):
        self.handlers[signal] = callback


def _widgets(values):
    return {key: (None, FakeRow(), (lambda v=value: v), None)
            for key, value in values.items()}


@pytest.fixture(autouse=True)
def fake_pill(monkeypatch):
    class Pill:
        def __init__(self, text):
            self.text, self.visible, self._tooltip = text, True, ""

        def set_visible(self, visible):
            self.visible = visible

    import sshpilot.advanced_config_widgets as widgets

    monkeypatch.setattr(widgets, "pill", lambda text="", style="muted": Pill(text))
    monkeypatch.setattr(widgets, "ensure_shared_css", lambda: None)


ALL = {key: "" for key in WINDOW_ONLY_FIELDS} | {"host": "", "clipboard": True}


def test_every_window_only_setting_is_marked():
    pills = connection_dialog_rdp.mark_window_only_rows(
        _widgets(ALL), tab_support=lambda: frozenset())
    assert set(pills) == set(WINDOW_ONLY_FIELDS)
    assert all(p.text == "Not supported in tab mode" and p._tooltip for p in pills.values())


def test_settings_the_widget_supports_are_not_marked():
    pills = connection_dialog_rdp.mark_window_only_rows(
        _widgets(ALL), tab_support=lambda: frozenset({"scale", "shared_folder"}))
    assert "scale" not in pills and "shared_folder" not in pills
    assert "printer" in pills


def test_nothing_is_marked_without_rdp_tabs():
    assert connection_dialog_rdp.mark_window_only_rows(
        _widgets(ALL), tab_support=lambda: None) == {}


def test_scale_mode_is_marked_only_for_full_screen():
    mode = {"value": "resize"}
    widgets = {"display_mode": (None, FakeRow(), lambda: mode["value"], None)}
    pill = connection_dialog_rdp.mark_window_only_rows(
        widgets, tab_support=lambda: frozenset())["display_mode"]
    assert not pill.visible
    mode["value"] = "fullscreen"
    widgets["display_mode"][1].handlers["notify::selected"]()
    assert pill.visible


def test_marked_fields_are_exactly_what_sends_a_connection_to_the_window():
    set_all = {"display_mode": "fullscreen", "scale": "200", "multimon": True,
               "microphone": True, "printer": True, "shared_folder": "~/x",
               "security": "nla", "admin": True, "gateway": "gw", "extra_rdp_args": "/x"}
    assert unsupported_options(set_all) == WINDOW_ONLY_FIELDS
