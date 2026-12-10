"""PyXterm font size: Pango/CSS points → xterm.js CSS pixels."""

from sshpilot.terminal_backends import pango_points_to_xterm_px


def test_points_to_css_pixels_standard_sizes():
    # CSS: 1pt = 96/72 px → 12pt = 16px (matches Preferences preview using Npt).
    assert pango_points_to_xterm_px(12) == 16
    assert pango_points_to_xterm_px(9) == 12
    assert pango_points_to_xterm_px(18) == 24


def test_points_to_css_pixels_with_zoom_scale():
    assert pango_points_to_xterm_px(12, scale=1.5) == 24
    assert pango_points_to_xterm_px(12, scale=0.5) == 8


def test_points_to_css_pixels_minimum_is_one():
    assert pango_points_to_xterm_px(0) == 1
    assert pango_points_to_xterm_px(0.1, scale=0.1) == 1


def test_font_family_cannot_break_out_of_the_script(monkeypatch):
    # ANT-2026-3KBBTV4Y: the family can come from an imported backup and is
    # placed in a script run by the page that types into the shell.
    import json

    from sshpilot import terminal_backends as tb

    scripts = []
    backend = tb.PyXtermTerminalBackend.__new__(tb.PyXtermTerminalBackend)
    backend.available = True
    backend._base_font_size = None
    backend._font_scale = 1.0
    monkeypatch.setattr(backend, "_run_javascript", lambda js, *a, **k: scripts.append(js),
                        raising=False)
    family = "\\'; alert(1); var x='"
    monkeypatch.setattr(tb, "Pango", type("Pango", (), {"SCALE": 1024}))

    class _Desc:
        def get_family(self):
            return family

        def get_size(self):
            return 12 * tb.Pango.SCALE

    backend.set_font(_Desc())
    assert scripts, "set_font produced no script"
    assert f"fontFamily = {json.dumps(family)};" in scripts[0]
