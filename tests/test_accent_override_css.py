"""Custom accents must leave sidebar selection to the GTK theme."""

from sshpilot.accent_override_css import build_accent_override_css


def test_accent_selection_only_targets_non_sidebar_lists():
    css = build_accent_override_css('#ff00aa')
    assert '@define-color accent_bg_color #ff00aa;' in css
    assert '@define-color theme_selected_bg_color #ff00aa;' in css
    selectors = [line.strip() for line in css.splitlines() if ':selected' in line]
    assert selectors == ['list:not(.navigation-sidebar) > row:not(.navigation-sidebar):selected {']


def test_accent_override_refuses_anything_but_a_colour():
    # ANT-2026-E4PPBWI5: the value is pasted into application-wide CSS.
    import pytest

    from sshpilot.accent_override_css import build_accent_override_css

    for colour in ("rgb(53,132,228)", "rgba(53,132,228,0.5)", "#3584e4", "red"):
        assert colour in build_accent_override_css(colour)
    for bad in ('red; @import url("file:///dev/ptmx")', "rgb(1,2,3)} * {", ""):
        with pytest.raises(ValueError):
            build_accent_override_css(bad)
