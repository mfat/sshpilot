"""The Material Symbols icon theme, drawn for the options chosen in Settings.

Google's Material Symbols are variable fonts with four axes -- fill, grade,
optical size and weight -- and three styles. Every combination prebuilt
would come to well over 100 MB, so the app ships the three fonts cut down to
its own icons (resources/material-symbols/, made by
scripts/build-material-icon-theme.py) and draws a GTK icon theme from them
for the options chosen, into the cache. Drawing takes a second or two; a
theme once drawn is reused.

Needs fontTools at run time; :func:`available` says whether it is there.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional, Tuple

from gi.repository import GLib

logger = logging.getLogger(__name__)

#: The choices Settings offers, as Google's Material Symbols site does.
STYLES = ("outlined", "rounded", "sharp")
WEIGHTS = (100, 200, 300, 400, 500, 600, 700)
GRADES = (-25, 0, 200)
OPTICAL_SIZES = ("auto", 20, 24, 40, 48)

# Automatic optical size: one theme directory per optical size, each used
# for the display sizes it was drawn for (GTK picks the directory whose size
# range holds the size asked for). (opsz, nominal size, min size, max size)
_AUTO_DIRECTORIES = ((20, 16, 1, 21), (24, 24, 22, 31), (40, 40, 32, 43), (48, 48, 44, 512))


@dataclass(frozen=True)
class MaterialOptions:
    style: str = "rounded"
    fill: bool = False
    weight: int = 400
    grade: int = 0
    optical_size: object = "auto"  # "auto" or one of 20, 24, 40, 48

    @classmethod
    def from_config(cls, get_setting) -> "MaterialOptions":
        """The saved options, each one put back in range if it is not."""
        def pick(key, allowed, default):
            value = get_setting(key, default)
            return value if value in allowed else default

        return cls(
            style=pick("icon-theme-material.style", STYLES, "rounded"),
            fill=bool(get_setting("icon-theme-material.fill", False)),
            weight=pick("icon-theme-material.weight", WEIGHTS, 400),
            grade=pick("icon-theme-material.grade", GRADES, 0),
            optical_size=pick("icon-theme-material.optical-size", OPTICAL_SIZES, "auto"),
        )


def data_dir() -> Path:
    return Path(__file__).resolve().parent / "resources" / "material-symbols"


def themes_dir() -> Path:
    """Where drawn themes are kept: a GTK icon theme search path."""
    return Path(GLib.get_user_cache_dir()) / "sshpilot" / "material-icon-themes"


@lru_cache(maxsize=1)
def _data() -> Tuple[dict, str]:
    """icons.json, and a short hash of it (a new mapping, new themes)."""
    raw = (data_dir() / "icons.json").read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()[:8]


def _mapping() -> Tuple[Dict[str, dict], str]:
    data, version = _data()
    return data["icons"], version


def icon_names() -> frozenset:
    """The GTK icon names the theme draws (EasyEnv's mark among them)."""
    try:
        data, _version = _data()
        easyenv = data.get("easyenv", {}).get("name")
        return frozenset(data["icons"]) | ({easyenv} if easyenv else set())
    except (OSError, ValueError, KeyError):
        return frozenset()


def available() -> bool:
    """Whether the theme can be drawn: fontTools and the bundled fonts present."""
    try:
        import fontTools.varLib.instancer  # noqa: F401
    except ImportError:
        return False
    return bool(icon_names()) and all(
        (data_dir() / f"MaterialSymbols{style.title()}.ttf").is_file() for style in STYLES)


# Bumped when the drawn theme's layout changes, so cached themes are redrawn
# (2: inherits hicolor only).
_FORMAT = 2


def theme_name(options: MaterialOptions) -> str:
    """The theme's name: every option in it, and the mapping it was drawn from."""
    _icons, version = _mapping()
    version = f"{version}v{_FORMAT}"
    grade = f"m{-options.grade}" if options.grade < 0 else str(options.grade)
    return (f"sshpilot-material-{options.style}-w{options.weight}-f{int(options.fill)}"
            f"-g{grade}-o{options.optical_size}-{version}")


def _directories(options: MaterialOptions):
    if options.optical_size == "auto":
        return _AUTO_DIRECTORIES
    size = int(options.optical_size)
    return ((size, 16, 1, 512),)


def _index_theme(options: MaterialOptions, directories) -> str:
    dirs = [f"{opsz}/actions" for opsz, *_ in directories]
    text = (
        "# Drawn by sshPilot from Google's Material Symbols (Apache-2.0); safe to delete.\n"
        "[Icon Theme]\n"
        f"Name=sshPilot Material Symbols ({options.style}, weight {options.weight})\n"
        # hicolor only: GTK would search an Adwaita parent before the
        # default icons that follow this theme in the app's wrapper.
        "Inherits=hicolor\n"
        f"Directories={','.join(dirs)}\n"
    )
    for (opsz, size, low, high), directory in zip(directories, dirs):
        text += (f"\n[{directory}]\nSize={size}\nMinSize={low}\nMaxSize={high}\n"
                 "Type=Scalable\nContext=Actions\n")
    return text


_SVG = ('<?xml version="1.0" encoding="UTF-8"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        'viewBox="0 -960 960 960">\n'
        '  <!-- Material Symbols "{glyph}" (Google, Apache-2.0) -->\n'
        '  <path fill="#2e3436"{transform} d="{d}"/>\n</svg>\n')
_EASYENV_SVG = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                '<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
                'viewBox="0 0 24 24">\n'
                "  <!-- EasyEnv's mark, its bands {width} units wide as this theme's lines. -->\n"
                '  <path fill="#2e3436" d="{d}"/>\n</svg>\n')
_FLIPS = {"h": ' transform="matrix(-1 0 0 1 960 0)"',
          "v": ' transform="matrix(1 0 0 -1 0 -960)"'}


_BOX = 960  # Material Symbols' em square


def _fit(bounds) -> tuple:
    """The pen transform for a glyph: y flipped (fonts point up, SVG down), and
    moved or shrunk into the em square if it overflows it -- a few glyphs do
    at the axes' extremes (wifi at grade 200, key at weight 700), and the
    SVG would cut them off."""
    if bounds is None:
        return (1, 0, 0, -1, 0, 0)
    x0, y0, x1, y1 = bounds
    if x0 >= 0 and y0 >= 0 and x1 <= _BOX and y1 <= _BOX:
        return (1, 0, 0, -1, 0, 0)
    scale = min(1.0, _BOX / (x1 - x0), _BOX / (y1 - y0))

    def centre(low, high):
        half = scale * (high - low) / 2
        return min(max((low + high) / 2, half), _BOX - half)

    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    return (scale, 0, 0, -scale, centre(x0, x1) - scale * cx, -(centre(y0, y1) - scale * cy))


def _draw(options: MaterialOptions, target: Path) -> None:
    """Write the theme for *options* into the empty directory *target*."""
    from fontTools.pens.boundsPen import BoundsPen
    from fontTools.pens.svgPathPen import SVGPathPen
    from fontTools.pens.transformPen import TransformPen
    from fontTools.ttLib import TTFont
    from fontTools.varLib.instancer import instantiateVariableFont

    icons, _version = _mapping()
    easyenv = _data()[0].get("easyenv")
    font_path = data_dir() / f"MaterialSymbols{options.style.title()}.ttf"
    directories = _directories(options)
    for opsz, size, _low, _high in directories:
        actions = target / f"{opsz}/actions"
        actions.mkdir(parents=True)
        drawn = {}  # fill -> (glyph set, cmap)
        for name, icon in icons.items():
            fill = icon.get("fill", options.fill)
            if fill not in drawn:
                font = instantiateVariableFont(TTFont(font_path), {
                    "FILL": 1 if fill else 0, "GRAD": options.grade,
                    "opsz": opsz, "wght": options.weight})
                drawn[fill] = (font.getGlyphSet(), font.getBestCmap())
            glyphs, cmap = drawn[fill]
            glyph = glyphs[cmap[int(icon["codepoint"], 16)]]
            bounds = BoundsPen(glyphs)
            glyph.draw(bounds)
            pen = SVGPathPen(glyphs)
            glyph.draw(TransformPen(pen, _fit(bounds.bounds)))
            (actions / f"{name}.svg").write_text(_SVG.format(
                size=size, glyph=icon["glyph"], transform=_FLIPS.get(icon.get("flip"), ""),
                d=pen.getCommands()), encoding="utf-8")
        if easyenv:
            width = easyenv["widths"][f"{opsz},{options.grade},{options.weight}"]
            (actions / f"{easyenv['name']}.svg").write_text(_EASYENV_SVG.format(
                size=size, width=f"{width:g}", d=easyenv["drawings"][f"{width:g}"]),
                encoding="utf-8")
    (target / "index.theme").write_text(_index_theme(options, directories), encoding="utf-8")


def ensure_theme(options: MaterialOptions) -> Optional[str]:
    """Draw the theme for *options* unless it already is; its name, or None.

    Safe to call from a worker thread: the theme is drawn into a temporary
    directory and moved into place whole, so GTK never sees half of one.
    """
    name = theme_name(options)
    base = themes_dir()
    final = base / name
    if (final / "index.theme").is_file():
        return name
    try:
        base.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=".drawing-", dir=base))
        try:
            _draw(options, work)
            os.replace(work, final)
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
    except OSError as exc:
        if (final / "index.theme").is_file():  # another instance drew it first
            return name
        logger.warning("Could not draw the Material icon theme %s: %s", name, exc)
        return None
    except Exception:
        logger.exception("Could not draw the Material icon theme %s", name)
        return None
    _prune(base, keep=name)
    return name


def _prune(base: Path, keep: str, kept: int = 4) -> None:
    """Drop all but the few most recently drawn themes (each about 1 MB)."""
    themes = sorted((p for p in base.glob("sshpilot-material-*") if p.name != keep),
                    key=lambda p: p.stat().st_mtime, reverse=True)
    for old in themes[kept - 1:]:
        shutil.rmtree(old, ignore_errors=True)
