"""EasyEnv's mark at any line weight, for the bundled icon themes.

The mark (resources/icons/scalable/actions/easyenv-symbolic.svg) is filled
bands about 2.1 units wide on the 24 grid the themes draw on. Each theme
draws its lines thinner or thicker than that, so the build scripts ask for
the mark at their own width: the same shape, its outline moved in or out by
Inkscape (shrunk: the bands minus a stroke around their edge; grown: plus
one), placed with the 2-unit margin the other icons have.

Used by build-lucide-icon-theme.py and build-material-icon-theme.py.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SOURCE = REPO / "src" / "sshpilot" / "resources" / "icons" / "scalable" / "actions" / "easyenv-symbolic.svg"
NAME = "easyenv-symbolic"

_BOX = 277.0          # the source's viewBox
_BAND = 29.12         # its bands' width in that box (the hexagon's side)
_MARGIN = 2.0         # on the 24 grid, as the other icons
_SCALE = (24 - 2 * _MARGIN) / _BOX
#: The bands' width on the 24 grid as the mark comes.
BAND = _BAND * _SCALE

_SVG_NS = "{http://www.w3.org/2000/svg}"
_NUMBER = re.compile(r"-?\d*\.\d+(?:e-?\d+)?")


def _round(match: re.Match) -> str:
    text = f"{float(match.group()):.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _placed_path() -> str:
    """The mark's path on the 24 grid, with the margin."""
    from fontTools.pens.svgPathPen import SVGPathPen
    from fontTools.pens.transformPen import TransformPen
    from fontTools.svgLib.path import parse_path

    root = ET.parse(SOURCE).getroot()
    paths = [el.get("d") for el in root.iter(f"{_SVG_NS}path")]
    pen = SVGPathPen(None)
    placed = TransformPen(pen, (_SCALE, 0, 0, _SCALE, _MARGIN, _MARGIN))
    for d in paths:
        parse_path(d, placed)
    return pen.getCommands()


def drawings(widths) -> dict:
    """{width: path data} -- the mark with bands *width* units wide on the 24 grid."""
    widths = sorted(set(round(float(w), 3) for w in widths))
    base = _placed_path()
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        commands = []
        for width in widths:
            offset = (width - BAND) / 2  # per side: <0 shrinks, >0 grows
            src, dst = work / f"in-{width}.svg", work / f"out-{width}.svg"
            if abs(offset) < 0.005:
                dst.write_text(f'<svg xmlns="http://www.w3.org/2000/svg"><path d="{base}"/></svg>')
                continue
            src.write_text(
                '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">'
                f'<path id="mark" d="{base}" fill="#000"/>'
                f'<path id="edge" d="{base}" fill="none" stroke="#000" '
                f'stroke-width="{2 * abs(offset):.4f}" stroke-linejoin="round"/></svg>')
            combine = "path-union" if offset > 0 else "path-difference"
            commands.append(
                f"file-open:{src};select-by-id:edge;object-stroke-to-path;"
                f"select-all:all;{combine};export-plain-svg;"
                f"export-filename:{dst};export-do;file-close\n")
        if commands:
            subprocess.run(["inkscape", "--shell"], input="".join(commands) + "quit\n",
                           text=True, check=True, capture_output=True,
                           env={**os.environ, "INKSCAPE_PROFILE_DIR": str(work / "profile")})
        for width in widths:
            root = ET.parse(work / f"out-{width}.svg").getroot()
            paths = [el.get("d") for el in root.iter(f"{_SVG_NS}path") if el.get("d")]
            if not paths or any(el.get("transform") for el in root.iter(f"{_SVG_NS}path")):
                raise SystemExit(f"EasyEnv mark at {width}: Inkscape gave no usable outline")
            out[width] = _NUMBER.sub(_round, " ".join(paths))
    return out


SVG = """\
<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24">
  <!-- EasyEnv's mark, its bands {width} units wide to match this theme's lines. -->
  <path fill="#2e3436" d="{d}"/>
</svg>
"""
