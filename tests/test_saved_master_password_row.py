"""Settings' "Saved master password" row: on macOS only while one is saved."""

import pytest

pytest.importorskip("gi")

from sshpilot import preferences


class _Widget:
    def __init__(self):
        self.visible = True

    def set_visible(self, visible):
        self.visible = visible

    def set_subtitle(self, _text):
        pass

    def set_sensitive(self, _sensitive):
        pass


@pytest.mark.parametrize("platform, session, saved, visible", [
    ("darwin", True, True, True),
    ("darwin", True, False, False),
    ("darwin", False, True, False),
    ("linux", True, False, True),
])
def test_row_visibility(monkeypatch, platform, session, saved, visible):
    monkeypatch.setattr(preferences.sys, "platform", platform)

    class _Window:
        _apply_forget_master_row = preferences.PreferencesWindow._apply_forget_master_row
        _forget_master_row_applies = session

    window = _Window()
    window.forget_master_row, window._forget_master_btn = _Widget(), _Widget()
    window._apply_forget_master_row(saved)
    assert window.forget_master_row.visible is visible
