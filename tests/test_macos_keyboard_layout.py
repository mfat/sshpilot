"""The Latin layout lookup behind Cmd shortcuts under Persian etc. (GH #1497)."""

import sys

import pytest

from sshpilot.platform.macos import keyboard_layout


@pytest.mark.skipif(sys.platform == "darwin", reason="other systems")
def test_other_systems_get_no_answer():
    assert keyboard_layout.latin_character(9) is None


def test_a_failing_system_call_gives_no_answer(monkeypatch):
    def broken():
        raise OSError("no Carbon")

    monkeypatch.setattr(keyboard_layout.sys, "platform", "darwin")
    monkeypatch.setattr(keyboard_layout, "_libraries", broken)

    assert keyboard_layout.latin_character(9) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="reads the real macOS layout")
@pytest.mark.parametrize(
    ("keycode", "expected"),
    # Tab, F1 and an out-of-range code type nothing a shortcut can name.
    [(9, "v"), (8, "c"), (0, "a"), (29, "0"), (48, None), (122, None), (500, None)],
)
def test_macos_names_the_key(keycode, expected):
    """Assumes a US or ABC layout, as on the CI machines."""
    assert keyboard_layout.latin_character(keycode) == expected
