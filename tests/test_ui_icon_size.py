"""Settings > Appearance > Interface Icon Size: one CSS rule above the theme."""

from sshpilot import ui_icon_size


def test_rule_sizes_normal_and_inherited_icons_and_keeps_the_rail_bigger():
    css = ui_icon_size.css_for(20)
    assert "window, .normal-icons { -gtk-icon-size: 20px; }" in css
    assert ".view-rail button image { -gtk-icon-size: 24px; }" in css
    # The window controls keep the theme's size.
    assert "windowcontrols image { -gtk-icon-size: 16px; }" in css
    # Only these rules: large icons, check boxes and status pages keep the
    # sizes the theme gives them.
    assert css.count("{") == 3


def test_offered_sizes_start_at_the_themes_own():
    assert ui_icon_size.SIZES == (16, 18, 20, 24)
    assert ui_icon_size.DEFAULT_SIZE == 16
    # Until a size is chosen, Lucide's icons are 20px, the others the theme's 16px.
    assert ui_icon_size.default_size("lucide") == 20
    assert ui_icon_size.default_size("default") == 16
    assert ui_icon_size.default_size("material") == 16
    chosen = {"icon-theme": "lucide"}
    assert ui_icon_size.effective_size(lambda k, d=None: chosen.get(k, d)) == 20
    chosen["ui.icon-size"] = 18
    assert ui_icon_size.effective_size(lambda k, d=None: chosen.get(k, d)) == 18
