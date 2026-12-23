"""Accent-override CSS keeps the full navigation-sidebar selection ladder."""

from sshpilot.accent_override_css import (
    NAVIGATION_SIDEBAR_SELECTION_CSS,
    build_accent_override_css,
)


def test_navigation_sidebar_selection_includes_hover_and_active():
    css = NAVIGATION_SIDEBAR_SELECTION_CSS
    assert 'alpha(@window_fg_color, 0.18)' in css
    assert 'alpha(@window_fg_color, 0.22)' in css
    assert 'alpha(@window_fg_color, 0.26)' in css
    assert 'row:selected:hover' in css
    assert 'row:selected:active' in css
    assert 'sidebar-section-header:selected' in css


def test_selection_rules_reset_a_theme_background_image():
    # Issue #1476: Zorin OS paints the selected row with a background-image in
    # the text colour; overriding only background-color left the name invisible.
    for css in (NAVIGATION_SIDEBAR_SELECTION_CSS, build_accent_override_css('#ff00aa')):
        rules = [rule for rule in css.split('}')
                 if 'background-color: alpha(@window_fg_color' in rule]
        assert len(rules) == 3
        for rule in rules:
            assert 'background-image: none;' in rule


def test_build_accent_override_css_embeds_shared_selection_ladder():
    css = build_accent_override_css('#ff00aa')
    assert '@define-color accent_bg_color #ff00aa;' in css
    assert 'theme_selected_bg_color #ff00aa' in css
    assert 'alpha(@window_fg_color, 0.18)' in css
    assert 'alpha(@window_fg_color, 0.22)' in css
    assert 'alpha(@window_fg_color, 0.26)' in css
    assert 'row:selected:hover' in css


def test_focus_rests_at_selected_shade_not_hover():
    # A clicked row is selected and focused; sharing the hover shade with
    # :focus would make hover a no-op on it.
    css = NAVIGATION_SIDEBAR_SELECTION_CSS
    hover_rule = css[css.index('row:selected:hover'):]
    hover_rule = hover_rule[:hover_rule.index('}')]
    assert ':focus' not in hover_rule
    rest_rule = css[:css.index('alpha(@window_fg_color, 0.18)')]
    assert 'row:selected:focus' in rest_rule


def test_accent_override_refuses_anything_but_a_colour():
    # ANT-2026-E4PPBWI5: the value is pasted into application-wide CSS.
    import pytest

    from sshpilot.accent_override_css import build_accent_override_css

    for colour in ("rgb(53,132,228)", "rgba(53,132,228,0.5)", "#3584e4", "red"):
        assert colour in build_accent_override_css(colour)
    for bad in ('red; @import url("file:///dev/ptmx")', "rgb(1,2,3)} * {", ""):
        with pytest.raises(ValueError):
            build_accent_override_css(bad)
