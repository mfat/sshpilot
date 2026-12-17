"""The bundled Lucide icon theme: its files, and how the app switches to it."""

import configparser
import runpy
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from sshpilot import icon_utils

REPO = Path(__file__).resolve().parent.parent
THEME = icon_utils.icon_themes_dir() / "sshpilot-lucide"
ACTIONS = THEME / "scalable" / "actions"
SVG_NS = "{http://www.w3.org/2000/svg}"


def _theme_files():
    return sorted(ACTIONS.glob("*.svg"))


def test_theme_ships_inside_the_package_with_its_licence():
    # GTK reads named themes only from files, so the theme must be installed
    # with the package (pyproject's resources/**/* and Meson's install_subdir).
    assert THEME.is_relative_to(REPO / "src" / "sshpilot" / "resources")
    assert (THEME / "LICENSE").read_text(encoding="utf-8").startswith("ISC License")
    assert len(_theme_files()) > 100


def test_index_theme_declares_the_directory_the_icons_are_in():
    index = configparser.ConfigParser()
    index.read(THEME / "index.theme", encoding="utf-8")
    theme = index["Icon Theme"]
    assert theme["Directories"] == "scalable/actions"
    assert theme["Inherits"].split(",")[0] == "Adwaita"
    assert index["scalable/actions"]["Type"] == "Scalable"


@pytest.mark.parametrize("svg", _theme_files(), ids=lambda p: p.stem)
def test_every_icon_is_a_recolourable_symbolic_icon(svg):
    # GTK recolours a symbolic icon by setting the fill of its shapes: a
    # stroke-only line drawing would come out filled solid or not at all.
    assert svg.stem.endswith(("-symbolic", "-symbolic-rtl"))
    root = ET.parse(svg).getroot()
    assert root.get("viewBox") == "0 0 24 24"
    shapes = [el for el in root.iter() if el.tag != f"{SVG_NS}svg"]
    assert shapes and all(el.tag == f"{SVG_NS}path" for el in shapes)
    for path in shapes:
        assert path.get("fill") == "#2e3436"
        assert path.get("stroke") is None


def test_theme_files_match_the_build_script():
    # The SVGs are generated: a mapping changed without rebuilding (or a
    # hand-added file) shows up here.
    script = runpy.run_path(str(REPO / "scripts" / "build-lucide-icon-theme.py"))
    assert {p.stem for p in _theme_files()} == set(script["ICONS"])


def test_rtl_variants_point_the_other_way():
    # GTK looks up name-rtl first in right-to-left languages (fa): the back
    # chevron must point right there.
    assert (ACTIONS / "go-previous-symbolic-rtl.svg").read_text() == \
        (ACTIONS / "go-next-symbolic.svg").read_text()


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


def test_default_choice_leaves_the_icons_alone(monkeypatch):
    def _fail():
        raise AssertionError("the default icons need no display or settings")

    monkeypatch.setattr(icon_utils.Gdk.Display, "get_default", staticmethod(_fail))
    assert icon_utils.apply_icon_theme("default") is False
    assert icon_utils.apply_icon_theme("no-such-theme") is False
    assert icon_utils.active_theme_icon_names() == frozenset()


def test_desktop_wrapper_puts_the_bundled_theme_before_the_desktops(monkeypatch, tmp_path):
    monkeypatch.setattr(icon_utils.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    base = icon_utils._write_desktop_wrapper("sshpilot-lucide", "breeze")
    index = configparser.ConfigParser()
    index.read(base / "sshpilot-lucide-on-desktop" / "index.theme", encoding="utf-8")
    assert index["Icon Theme"]["Inherits"] == "sshpilot-lucide,breeze,Adwaita,hicolor"

    # On GNOME the desktop theme is Adwaita itself: named once.
    icon_utils._write_desktop_wrapper("sshpilot-lucide", "Adwaita")
    index.read(base / "sshpilot-lucide-on-desktop" / "index.theme", encoding="utf-8")
    assert index["Icon Theme"]["Inherits"] == "sshpilot-lucide,Adwaita,hicolor"


def test_desktop_wrapper_failure_is_not_fatal(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(icon_utils.GLib, "get_user_cache_dir", lambda: str(blocker))
    assert icon_utils._write_desktop_wrapper("sshpilot-lucide", "breeze") is None
