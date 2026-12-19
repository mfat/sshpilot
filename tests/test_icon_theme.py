"""The bundled Lucide icon theme: its files, and how the app switches to it."""

import configparser
import runpy
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from sshpilot import icon_utils

REPO = Path(__file__).resolve().parent.parent
THEMES = [icon_utils.icon_themes_dir() / icon_utils.lucide_theme_name(w)
          for w in icon_utils.LUCIDE_STROKES]
DEFAULT_THEME = icon_utils.icon_themes_dir() / "sshpilot-lucide-150"
SVG_NS = "{http://www.w3.org/2000/svg}"


def _theme_files(theme=DEFAULT_THEME):
    return sorted((theme / "scalable" / "actions").glob("*.svg"))


def test_one_theme_per_line_width_lucide_offers():
    # 0.5 to 3 in quarter steps, as lucide.dev; the build script makes the same.
    script = runpy.run_path(str(REPO / "scripts" / "build-lucide-icon-theme.py"))
    assert tuple(script["STROKES"]) == icon_utils.LUCIDE_STROKES
    assert icon_utils.LUCIDE_STROKES[0] == 0.5 and icon_utils.LUCIDE_STROKES[-1] == 3.0
    assert sorted(p.name for p in icon_utils.icon_themes_dir().iterdir()) == \
        sorted(script["theme_dir_name"](w) for w in icon_utils.LUCIDE_STROKES)
    assert icon_utils.lucide_theme_name(icon_utils.DEFAULT_LUCIDE_STROKE) == DEFAULT_THEME.name


@pytest.mark.parametrize("theme", THEMES, ids=lambda p: p.name)
def test_each_theme_ships_inside_the_package_with_its_licence(theme):
    # GTK reads named themes only from files, so the themes must be installed
    # with the package (pyproject's resources/**/* and Meson's install_subdir).
    assert theme.is_relative_to(REPO / "src" / "sshpilot" / "resources")
    assert (theme / "LICENSE").read_text(encoding="utf-8").startswith("ISC License")
    index = configparser.ConfigParser()
    index.read(theme / "index.theme", encoding="utf-8")
    assert index["Icon Theme"]["Directories"] == "scalable/actions"
    # hicolor only: GTK searches a theme's own parents before the next theme
    # in the app's wrapper, and an Adwaita parent would beat the default icons.
    assert index["Icon Theme"]["Inherits"] == "hicolor"
    assert index["scalable/actions"]["Type"] == "Scalable"


def _symbolic_problem(svg):
    if not svg.stem.endswith(("-symbolic", "-symbolic-rtl")):
        return "not named as a symbolic icon"
    root = ET.parse(svg).getroot()
    if root.get("viewBox") != "0 0 24 24":
        return "viewBox is not Lucide's 24 grid"
    shapes = [el for el in root.iter() if el.tag != f"{SVG_NS}svg"]
    if not shapes or any(el.tag != f"{SVG_NS}path" for el in shapes):
        return "holds something other than paths"
    if any(el.get("fill") != "#2e3436" or el.get("stroke") is not None for el in shapes):
        return "a path is not a plain filled outline"
    return None


@pytest.mark.parametrize("theme", THEMES, ids=lambda p: p.name)
def test_every_icon_is_a_recolourable_symbolic_icon(theme):
    # GTK recolours a symbolic icon by setting the fill of its shapes: a
    # stroke-only line drawing comes out as a solid blob.
    problems = {svg.stem: why for svg in _theme_files(theme)
                if (why := _symbolic_problem(svg))}
    assert not problems


@pytest.mark.parametrize("theme", THEMES, ids=lambda p: p.name)
def test_theme_files_match_the_build_script(theme):
    # The SVGs are generated: a mapping changed without rebuilding (or a
    # hand-added file) shows up here; every width draws the same names, which
    # is what lets the width change live.
    script = runpy.run_path(str(REPO / "scripts" / "build-lucide-icon-theme.py"))
    assert {p.stem for p in _theme_files(theme)} == set(script["ICONS"]) | set(script["EXTRA"])


def test_widths_really_differ():
    thin = (THEMES[0] / "scalable/actions/settings-symbolic.svg").read_text()
    thick = (THEMES[-1] / "scalable/actions/settings-symbolic.svg").read_text()
    assert thin != thick


def test_rtl_variants_point_the_other_way():
    # GTK looks up name-rtl first in right-to-left languages (fa): the back
    # chevron must point right there.
    actions = DEFAULT_THEME / "scalable" / "actions"
    assert (actions / "go-previous-symbolic-rtl.svg").read_text() == \
        (actions / "go-next-symbolic.svg").read_text()


@pytest.mark.parametrize("stroke, theme", [
    (2.0, "sshpilot-lucide-200"), (0.5, "sshpilot-lucide-050"),
    (3.0, "sshpilot-lucide-300"), (1.3, "sshpilot-lucide-125"),
    (9, "sshpilot-lucide-300"), (0, "sshpilot-lucide-050"),
    ("junk", "sshpilot-lucide-150"), (None, "sshpilot-lucide-150"),
])
def test_saved_width_snaps_to_a_built_theme(stroke, theme):
    assert icon_utils.lucide_theme_name(stroke) == theme


def test_width_change_does_nothing_without_lucide(monkeypatch):
    monkeypatch.setattr(icon_utils, "_theme_icon_names", frozenset())
    assert icon_utils.set_lucide_stroke(1.0) is False


class _ThemedIcon:
    def __init__(self, name):
        self.name = name

    @classmethod
    def new(cls, name):
        return cls(name)


class _FileIcon:
    def __init__(self, file):
        self.file = file

    @classmethod
    def new(cls, file):
        return cls(file)


def test_resolver_names_theme_icons_and_keeps_bundled_files_for_the_rest(monkeypatch):
    monkeypatch.setattr(icon_utils.Gio, "ThemedIcon", _ThemedIcon)
    monkeypatch.setattr(icon_utils.Gio, "FileIcon", _FileIcon)
    monkeypatch.setattr(icon_utils.Gio, "File",
                        type("_File", (), {"new_for_uri": staticmethod(lambda uri: uri)}))
    monkeypatch.setattr(icon_utils, "_theme_icon_names", frozenset({"list-add-symbolic"}))
    icon_utils._gicon_cache.clear()
    try:
        drawn = icon_utils.get_gicon_for_icon_name("list-add-symbolic")
        assert isinstance(drawn, _ThemedIcon) and drawn.name == "list-add-symbolic"
        # Not drawn by the theme (a brand mark): still the bundled file.
        bundled = icon_utils.get_gicon_for_icon_name("brand-docker-symbolic")
        assert isinstance(bundled, _FileIcon)
        assert bundled.file.endswith("/brand-docker-symbolic.svg")
    finally:
        icon_utils._gicon_cache.clear()


def test_default_choice_without_a_display_changes_nothing(monkeypatch):
    monkeypatch.setattr(icon_utils.Gdk.Display, "get_default", staticmethod(lambda: None))
    assert icon_utils.apply_icon_theme("default") is False
    assert icon_utils.apply_icon_theme("no-such-theme") is False
    assert icon_utils.active_theme_icon_names() == frozenset()


def test_desktop_wrapper_puts_the_bundled_theme_before_the_desktops(monkeypatch, tmp_path):
    monkeypatch.setattr(icon_utils.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    base = icon_utils._write_desktop_wrapper("sshpilot-lucide-200", "breeze")
    index = configparser.ConfigParser()
    index.read(base / "sshpilot-lucide-200-on-desktop" / "index.theme", encoding="utf-8")
    assert index["Icon Theme"]["Inherits"] == "sshpilot-lucide-200,breeze,Adwaita,hicolor"

    # On GNOME the desktop theme is Adwaita itself: named once.
    icon_utils._write_desktop_wrapper("sshpilot-lucide-200", "Adwaita")
    index.read(base / "sshpilot-lucide-200-on-desktop" / "index.theme", encoding="utf-8")
    assert index["Icon Theme"]["Inherits"] == "sshpilot-lucide-200,Adwaita,hicolor"


def test_desktop_wrapper_failure_is_not_fatal(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(icon_utils.GLib, "get_user_cache_dir", lambda: str(blocker))
    assert icon_utils._write_desktop_wrapper("sshpilot-lucide-200", "breeze") is None


@pytest.mark.parametrize("script", ["build-lucide-icon-theme.py", "build-material-icon-theme.py"])
def test_themes_leave_the_window_controls_alone(script):
    # GTK's minimize/maximize/close buttons ask for these names; a bundled
    # theme drawing them would restyle the window's own controls. The app's
    # close buttons ask for sshpilot-close-symbolic instead.
    icons = runpy.run_path(str(REPO / "scripts" / script))["ICONS"]
    window_controls = {"window-close-symbolic", "window-minimize-symbolic",
                       "window-maximize-symbolic", "window-restore-symbolic"}
    assert not window_controls & set(icons)
    assert "sshpilot-close-symbolic" in icons


def test_app_close_buttons_do_not_ask_for_the_window_control_name():
    src = REPO / "src" / "sshpilot"
    users = [p.relative_to(src) for p in src.rglob("*.py")
             if "examples" not in p.parts and p.name != "icon_utils.py"
             and "window-close-symbolic" in p.read_text(encoding="utf-8")]
    assert not users


@pytest.mark.parametrize("script, connection, server", [
    ("build-lucide-icon-theme.py", "server", "server"),
    ("build-material-icon-theme.py", "dns", "dns")])
def test_saved_connections_have_their_own_picture(script, connection, server):
    # Both themes draw a server. This computer keeps its own picture.
    icons = runpy.run_path(str(REPO / "scripts" / script))["ICONS"]
    assert icons["sshpilot-connection-symbolic"][0] == connection
    assert icons["network-server-symbolic"][0] == server
    assert icons["computer-symbolic"][0] not in (connection, server)


def test_host_rows_ask_for_the_connection_icon():
    src = (REPO / "src" / "sshpilot" / "sidebar.py").read_text(encoding="utf-8")
    assert 'new_image_from_icon_name("sshpilot-connection-symbolic")' in src


def test_easyenv_mark_is_as_heavy_as_each_lucide_width():
    # Its bands follow the theme's line width: thin in the thin theme, heavy
    # in the heavy one, and different from the bundled default drawing.
    from fontTools.pens.areaPen import AreaPen
    from fontTools.svgLib.path import parse_path

    def ink(theme):
        root = ET.parse(theme / "scalable/actions/easyenv-symbolic.svg").getroot()
        pen = AreaPen()
        for path in root.iter(f"{SVG_NS}path"):
            parse_path(path.get("d"), pen)
        return abs(pen.value)

    areas = [ink(theme) for theme in THEMES]
    assert areas == sorted(areas) and areas[0] < areas[-1] / 3


# --- The default icons as a theme (what makes a theme change live) ----------

def test_with_the_default_theme_bundled_icons_resolve_by_name(monkeypatch):
    monkeypatch.setattr(icon_utils.Gio, "ThemedIcon", _ThemedIcon)
    monkeypatch.setattr(icon_utils, "_theme_icon_names", frozenset())
    monkeypatch.setattr(icon_utils, "_default_theme_names",
                        frozenset({"brand-docker-symbolic"}))
    icon_utils._gicon_cache.clear()
    try:
        icon = icon_utils.get_gicon_for_icon_name("brand-docker-symbolic")
        assert isinstance(icon, _ThemedIcon) and icon.name == "brand-docker-symbolic"
    finally:
        icon_utils._gicon_cache.clear()


def test_wrapper_puts_the_default_icons_between_the_theme_and_the_desktop(monkeypatch, tmp_path):
    monkeypatch.setattr(icon_utils.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(icon_utils, "_default_theme_names", frozenset({"list-add-symbolic"}))
    base = icon_utils._write_desktop_wrapper("sshpilot-lucide-200", "breeze")
    index = configparser.ConfigParser()
    index.read(base / "sshpilot-lucide-200-on-desktop" / "index.theme", encoding="utf-8")
    assert index["Icon Theme"]["Inherits"] == (
        "sshpilot-lucide-200,sshpilot-default,breeze,Adwaita,hicolor")
    base = icon_utils._write_desktop_wrapper(icon_utils.DEFAULT_THEME, "breeze")
    index = configparser.ConfigParser()
    index.read(base / "sshpilot-default-on-desktop" / "index.theme", encoding="utf-8")
    assert index["Icon Theme"]["Inherits"] == "sshpilot-default,breeze,Adwaita,hicolor"


def test_lucide_dots_are_two_pixel_discs_on_whole_pixels():
    # Lucide's own dots are as wide as the lines: a grey smudge at 16 pixels.
    script = runpy.run_path(str(REPO / "scripts" / "build-lucide-icon-theme.py"))
    on_pixel = lambda v: (v / 1.5) == int(v / 1.5)  # noqa: E731
    for name in ("info-outline-symbolic", "warning-outline-symbolic",
                 "help-browser-symbolic"):
        _old, x, y = script["ICONS"][name][1]["dot"]
        assert on_pixel(x) and on_pixel(y)
    assert script["DOT_RADIUS"] * 2 / 1.5 == 2
    _old, _x, top, bottom = script["ICONS"]["warning-outline-symbolic"][1]["line"]
    assert on_pixel(top) and on_pixel(bottom)


def test_lucide_info_stroke_is_heavier_than_the_lines_up_to_two_pixels():
    script = runpy.run_path(str(REPO / "scripts" / "build-lucide-icon-theme.py"))
    assert script["ICONS"]["info-outline-symbolic"][1]["bold"] == "M12 16v-4"
    for stroke in script["STROKES"]:
        width = script["_bold_width"](stroke)
        assert width >= stroke and width <= max(stroke, 3)
        if stroke < 3:
            assert width > stroke
