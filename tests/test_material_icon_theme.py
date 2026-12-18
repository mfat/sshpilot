"""The Material Symbols icon theme: its bundled fonts, and the themes drawn from them."""

import json
import runpy
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from sshpilot import material_icon_theme as mit

REPO = Path(__file__).resolve().parent.parent
SVG_NS = "{http://www.w3.org/2000/svg}"

fonttools = pytest.importorskip("fontTools.varLib.instancer")


def _script():
    return runpy.run_path(str(REPO / "scripts" / "build-material-icon-theme.py"))


def test_bundle_matches_the_build_script_and_keeps_every_axis():
    from fontTools.ttLib import TTFont

    data = json.loads((mit.data_dir() / "icons.json").read_text(encoding="utf-8"))
    script = _script()
    assert set(data["icons"]) == set(script["ICONS"])
    assert (mit.data_dir() / "LICENSE").read_text().lstrip().startswith("Apache License")
    for style in mit.STYLES:
        font = TTFont(mit.data_dir() / f"MaterialSymbols{style.title()}.ttf")
        axes = {a.axisTag: (a.minValue, a.maxValue) for a in font["fvar"].axes}
        assert axes["wght"] == (100, 700) and axes["FILL"] == (0, 1)
        assert axes["opsz"] == (20, 48) and axes["GRAD"][0] <= -25 and axes["GRAD"][1] >= 200
        cmap = font.getBestCmap()
        assert all(int(i["codepoint"], 16) in cmap for i in data["icons"].values())


def test_draws_the_same_names_as_lucide():
    lucide = runpy.run_path(str(REPO / "scripts" / "build-lucide-icon-theme.py"))
    assert mit.icon_names() == frozenset(lucide["ICONS"]) | frozenset(lucide["EXTRA"])


def test_easyenv_mark_follows_materials_line_width(monkeypatch, tmp_path):
    from fontTools.pens.areaPen import AreaPen
    from fontTools.svgLib.path import parse_path

    data = json.loads((mit.data_dir() / "icons.json").read_text(encoding="utf-8"))
    widths = data["easyenv"]["widths"]
    # Measured from Material's own lines: about 2 units at weight 400, size 24.
    assert widths["24,0,400"] == 2.0
    assert widths["20,0,100"] < widths["20,0,400"] < widths["20,0,700"]
    assert widths["20,200,400"] > widths["20,0,400"] > widths["20,-25,400"] or \
        widths["20,-25,400"] <= widths["20,0,400"] < widths["20,200,400"]
    assert set(f"{w:g}" for w in widths.values()) <= set(data["easyenv"]["drawings"])

    monkeypatch.setattr(mit.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    base = tmp_path / "sshpilot" / "material-icon-themes"

    def ink(weight):
        options = mit.MaterialOptions(weight=weight, optical_size=20)
        svg = base / mit.ensure_theme(options) / "20/actions/easyenv-symbolic.svg"
        pen = AreaPen()
        for d in _paths(svg):
            parse_path(d, pen)
        return abs(pen.value)

    assert ink(100) < ink(400) < ink(700)


def test_options_are_what_googles_site_offers():
    assert mit.STYLES == ("outlined", "rounded", "sharp")
    assert mit.WEIGHTS == (100, 200, 300, 400, 500, 600, 700)
    assert mit.GRADES == (-25, 0, 200)
    assert mit.OPTICAL_SIZES == ("auto", 20, 24, 40, 48)


def test_saved_options_out_of_range_fall_back_to_the_defaults():
    saved = {"icon-theme-material.weight": 450, "icon-theme-material.style": "bold",
             "icon-theme-material.grade": 200, "icon-theme-material.optical-size": 30}
    options = mit.MaterialOptions.from_config(lambda k, d=None: saved.get(k, d))
    assert options == mit.MaterialOptions(grade=200)


def test_theme_names_differ_per_option():
    names = {mit.theme_name(mit.MaterialOptions(**o)) for o in (
        {}, {"style": "sharp"}, {"fill": True}, {"weight": 700}, {"grade": -25},
        {"optical_size": 48})}
    assert len(names) == 6
    assert "-gm25-" in mit.theme_name(mit.MaterialOptions(grade=-25))


def _paths(svg):
    root = ET.parse(svg).getroot()
    shapes = [el for el in root.iter() if el.tag != f"{SVG_NS}svg"]
    assert shapes and all(el.tag == f"{SVG_NS}path" and el.get("fill") == "#2e3436"
                          for el in shapes), svg.name
    return [el.get("d") for el in shapes]


def test_automatic_optical_size_draws_one_directory_per_size(monkeypatch, tmp_path):
    monkeypatch.setattr(mit.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    name = mit.ensure_theme(mit.MaterialOptions())
    theme = tmp_path / "sshpilot" / "material-icon-themes" / name
    index = (theme / "index.theme").read_text()
    assert "Directories=20/actions,24/actions,40/actions,48/actions" in index
    for opsz in (20, 24, 40, 48):
        svgs = list((theme / f"{opsz}/actions").glob("*.svg"))
        assert {p.stem for p in svgs} == mit.icon_names()
        for svg in svgs:
            _paths(svg)  # recolourable: filled paths only
    # Drawn once, then reused.
    assert mit.ensure_theme(mit.MaterialOptions()) == name


def test_axes_change_the_drawing_and_favourites_keep_their_fill(monkeypatch, tmp_path):
    monkeypatch.setattr(mit.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    base = tmp_path / "sshpilot" / "material-icon-themes"

    def drawing(options, icon):
        name = mit.ensure_theme(options)
        return _paths(base / name / f"{options.optical_size}/actions/{icon}.svg")

    thin = mit.MaterialOptions(weight=100, optical_size=20)
    assert drawing(thin, "settings-symbolic") != drawing(
        mit.MaterialOptions(weight=700, optical_size=20), "settings-symbolic")
    filled = mit.MaterialOptions(fill=True, optical_size=20)
    assert drawing(thin, "folder-symbolic") != drawing(filled, "folder-symbolic")
    # A favourite is filled, an empty star outlined, whatever Fill says.
    assert drawing(mit.MaterialOptions(optical_size=20), "starred-symbolic") == \
        drawing(filled, "starred-symbolic")
    assert drawing(mit.MaterialOptions(optical_size=20), "non-starred-symbolic") == \
        drawing(filled, "non-starred-symbolic")


def test_old_themes_are_pruned(monkeypatch, tmp_path):
    monkeypatch.setattr(mit.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    for weight in (100, 200, 300, 400, 500, 600):
        mit.ensure_theme(mit.MaterialOptions(weight=weight, optical_size=20))
    kept = list((tmp_path / "sshpilot" / "material-icon-themes").glob("sshpilot-material-*"))
    assert len(kept) == 4


def test_glyphs_that_overflow_at_the_extremes_are_fitted_in(monkeypatch, tmp_path):
    # wifi is wider than the em square at grade 200 (-90..1050 of 960):
    # left as it is, its ends would be cut off.
    from fontTools.pens.boundsPen import BoundsPen
    from fontTools.svgLib.path import parse_path

    monkeypatch.setattr(mit.GLib, "get_user_cache_dir", lambda: str(tmp_path))
    options = mit.MaterialOptions(style="outlined", grade=200, weight=700, optical_size=20)
    theme = tmp_path / "sshpilot" / "material-icon-themes" / mit.ensure_theme(options)
    for svg in (theme / "20/actions").glob("*.svg"):
        if "-rtl" in svg.stem or svg.stem == "view-sort-ascending-symbolic":
            continue  # mirrored: the transform moves them back into the box
        for d in _paths(svg):
            pen = BoundsPen(None)
            parse_path(d, pen)
            x0, y0, x1, y1 = pen.bounds
            if svg.stem == "easyenv-symbolic":  # drawn on the 24 grid, not the font's box
                assert 0 <= x0 and x1 <= 24 and 0 <= y0 and y1 <= 24, pen.bounds
                continue
            assert x0 >= -0.5 and x1 <= 960.5 and y0 >= -960.5 and y1 <= 0.5, (svg.stem, pen.bounds)
