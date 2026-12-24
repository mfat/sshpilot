#!/usr/bin/env python3
"""Build the bundled Lucide icon theme from a Lucide checkout.

    git clone --depth 1 https://github.com/lucide-icons/lucide /tmp/lucide
    scripts/build-lucide-icon-theme.py /tmp/lucide

Writes one theme per line width in STROKES to
src/sshpilot/resources/icon-themes/sshpilot-lucide-<width x 100>/: an
index.theme, the Lucide licence, and one SVG per GTK icon name in ICONS.

Lucide draws 2-unit lines on a 24-unit grid, and lucide.dev lets you pick
0.5 to 3. GTK recolours a symbolic icon by setting the *fill* of its shapes
-- a line drawing comes out as solid blobs -- so Inkscape turns each
drawing's lines into one filled outline, once per width: Settings offers
the widths built here.

Needs Inkscape 1.x on PATH.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUT = REPO / "src" / "sshpilot" / "resources" / "icon-themes"

# Line widths on the 24 grid, as lucide.dev offers them; 2 is Lucide's default.
# Keep in step with sshpilot.icon_utils.LUCIDE_STROKES.
STROKES = (0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.25, 2.5, 2.75, 3.0)


def theme_dir_name(stroke: float) -> str:
    """sshpilot-lucide-200 for Lucide's default 2-unit lines."""
    return f"sshpilot-lucide-{round(stroke * 100):03d}"

# GTK icon name -> Lucide icon, with options:
#   fill: shapes filled as well as outlined
#   flip: mirrored, for the right-to-left (-rtl) variants GTK looks up first
#   dot: (Lucide's dot path, x, y) -- that dot redrawn as a filled disc two
#        pixels across (DOT_RADIUS) at x, y. Lucide draws a dot as a line too
#        short to see, as wide as the lines: at 16 pixels that is a grey
#        smudge between two pixel rows. Put x, y on a pixel corner (a
#        multiple of 1.5 on the 24 grid) so the disc lands on whole pixels.
#   line: (Lucide's vertical line path, x, top, bottom) -- that line redrawn
#        so its rounded ends reach top and bottom at every line width; on
#        multiples of 1.5 they end on whole pixels.
#   bold: Lucide's path of a stroke drawn heavier than the other lines (see
#        _bold_width): the i of the info icon, thin and grey next to its dot.
# Icons not listed keep the default look: brand marks (Docker, Bitwarden),
# the solid colour dots of groups and status, and the symlink badge drawn
# over full-colour file icons, where a line drawing gets lost. EasyEnv's mark
# is drawn too, its bands as wide as each theme's lines (EXTRA below).
ICONS: dict[str, tuple[str, dict]] = {}

#: Drawn from other sources than Lucide: EasyEnv's mark (icon_theme_easyenv).
EXTRA = ("easyenv-symbolic",)


def _add(lucide: str, *names: str, **opts) -> None:
    for name in names:
        if name in ICONS:
            raise SystemExit(f"{name} is mapped twice")
        ICONS[name] = (lucide, opts)


# Navigation. GTK's go-*/pan-* are chevrons; so are Lucide's.
_add("chevron-left", "go-previous-symbolic", "pan-start-symbolic")
_add("chevron-right", "go-next-symbolic", "pan-end-symbolic")
_add("chevron-up", "go-up-symbolic", "pan-up-symbolic",
     "adw-expander-arrow-symbolic")  # libadwaita rotates it; drawn pointing up
_add("chevron-down", "go-down-symbolic", "pan-down-symbolic")
_add("chevron-right", "go-previous-symbolic-rtl", "pan-start-symbolic-rtl")
_add("chevron-left", "go-next-symbolic-rtl", "pan-end-symbolic-rtl")
_add("arrow-up-to-line", "top-large-symbolic")
_add("arrow-down-to-line", "bottom-large-symbolic", "go-bottom-symbolic")
_add("house", "go-home-symbolic")
_add("external-link", "external-link-symbolic", "adw-external-link-symbolic")

# Header controls. GTK's own window controls (minimize, maximize, restore,
# close) are left alone: they ask for the window-* names, which no bundled
# theme draws. The app's close buttons ask for sshpilot-close instead.
_add("x", "sshpilot-close-symbolic", "split-pane-close-symbolic",
     "process-stop-symbolic")
_add("minus", "list-remove-symbolic", "value-decrease-symbolic")
_add("menu", "open-menu-symbolic")
_add("ellipsis-vertical", "view-more-symbolic")
_add("ellipsis", "view-more-horizontal-symbolic")
_add("panel-left", "sidebar-show-symbolic")
_add("square-plus", "adw-tab-new-symbolic")
_add("pin", "view-pin-symbolic", "adw-tab-unpin-symbolic")
_add("app-window", "split-pane-unsplit-symbolic")  # "Move to Own Tab"

# Editing.
_add("plus", "list-add-symbolic", "plus-large-symbolic", "value-increase-symbolic")
_add("copy", "edit-copy-symbolic")
_add("scissors", "edit-cut-symbolic")
_add("clipboard-paste", "edit-paste-symbolic")
_add("undo-2", "edit-undo-symbolic")
_add("redo-2", "edit-redo-symbolic")
_add("trash", "user-trash-symbolic", "edit-delete-symbolic")
_add("delete", "edit-clear-symbolic")  # the backspace key, as GTK's own
_add("delete", "edit-clear-symbolic-rtl", flip=True)
_add("brush-cleaning", "edit-clear-all-symbolic")  # Docker: clear the log
_add("search", "system-search-symbolic", "edit-find-symbolic")
_add("pencil", "document-edit-symbolic", "adw-entry-edit-symbolic")
_add("check", "object-select-symbolic", "adw-entry-apply-symbolic",
     "emblem-ok-symbolic", "success-small-symbolic")
_add("grip-vertical", "list-drag-handle-symbolic")
_add("tag", "tag-symbolic")
_add("star", "non-starred-symbolic")
_add("star", "starred-symbolic", fill=True)

# Files and documents.
_add("folder", "folder-symbolic")
# The file manager: the "Manage Files" buttons, its tabs, window and panes.
_add("folder-open", "folder-open-symbolic", "document-open-symbolic",
     "file-cabinet-symbolic", "folder-remote-symbolic")
_add("folder-plus", "folder-new-symbolic")
_add("download", "folder-download-symbolic")   # Docker: pull an image
_add("file-text", "text-x-generic-symbolic")
_add("file-plus", "document-new-symbolic")
_add("file-pen-line", "text-editor-symbolic")
_add("file-up", "document-send-symbolic")      # Upload
_add("radio", "radio-wave-symbolic")           # Broadcast Command
_add("file-cog", "document-properties-symbolic")
_add("file-cog", "document-config-rail-symbolic")
_add("save", "document-save-symbolic")
_add("rotate-ccw-clock", "document-open-recent-symbolic")
_add("archive", "archive-symbolic")
_add("scroll-text", "view-paged-symbolic")     # Docker: Logs
_add("arrow-up", "arrow1-up-symbolic")
_add("arrow-down", "arrow1-down-symbolic")
_add("arrow-down-up", "vertical-arrows-long-symbolic")  # SCP transfer

# Views and layout.
_add("rotate-cw", "view-refresh-symbolic")
_add("eye", "view-reveal-symbolic")
_add("eye-off", "view-conceal-symbolic")
_add("maximize-2", "view-fullscreen-symbolic")
_add("minimize-2", "view-restore-symbolic")
_add("zoom-in", "zoom-in-symbolic")
_add("zoom-out", "zoom-out-symbolic")
_add("scan", "zoom-fit-best-symbolic")
_add("layout-grid", "view-grid-symbolic")
_add("list", "view-list-symbolic")
# One pane and two panes side by side: the same frame, with and without
# the divider. Splitting a terminal uses the same pictures.
_add("square", "view-single-pane-symbolic")
_add("columns-2", "view-dual-symbolic", "terminal-split-horizontal-symbolic")
_add("rows-2", "terminal-split-vertical-symbolic")
_add("arrow-up-narrow-wide", "view-sort-ascending-symbolic")
_add("arrow-down-wide-narrow", "view-sort-descending-symbolic")
# Advanced Configuration views.
_add("list-tree", "sshpilot-advcfg-directives-symbolic")
_add("list-checks", "sshpilot-advcfg-effective-symbolic")
_add("code", "sshpilot-advcfg-raw-symbolic")

# Media (Docker start/pause/stop): one set, as the HIG asks.
_add("play", "media-playback-start-symbolic")
_add("pause", "media-playback-pause-symbolic")
_add("square", "media-playback-stop-symbolic")

# Messages and status.
_add("info", "dialog-information-symbolic", "info-outline-symbolic",
     "help-about-symbolic", dot=("M12 8h.01", 12, 7.5), bold="M12 16v-4")
_add("triangle-exclamation-point", "dialog-warning-symbolic",
     "warning-outline-symbolic", dot=("M12 17h.01", 12, 16.5),
     line=("M12 9v4", 12, 7.5, 13.5))
_add("circle-x", "dialog-error-symbolic", "error-outline-symbolic")
_add("circle-question-mark", "dialog-question-symbolic", "help-browser-symbolic",
     dot=("M12 17h.01", 12, 18))
_add("circle-check", "check-round-outline2-symbolic")
_add("arrow-big-up-dash", "caps-lock-symbolic")
# Connection state in the sidebar, recoloured green/amber/red.
_add("shield-check", "wired-lock-closed-symbolic")
_add("shield-ellipsis", "wired-lock-dots-symbolic")
_add("shield-off", "wired-lock-none-symbolic")

# Security and identity.
_add("lock", "channel-secure-symbolic")
_add("key-round", "dialog-password-symbolic")
_add("shield-user", "security-high-symbolic")  # "System port (requires root)"
_add("user", "avatar-default-symbolic")        # login profiles
_add("users", "system-users-symbolic")

# Hosts, network and machine.
# A remote machine and a saved connection (host rows, their tabs and
# pickers): a server; this computer: a monitor.
_add("server", "network-server-symbolic")
_add("server", "sshpilot-connection-symbolic")
_add("server", "connections-rail-symbolic")
_add("monitor", "computer-symbolic")
_add("network", "network-symbolic", "network-workgroup-symbolic",
     "sliders-symbolic")                          # SSH Options
_add("wifi", "network-wireless-symbolic")
_add("ethernet-port", "network-idle-symbolic")   # wired interface
_add("arrow-left-right", "network-transmit-receive-symbolic")
_add("unplug", "network-offline-symbolic")       # RDP: disconnected
_add("forward", "mail-forward-symbolic")         # port forwarding
_add("route", "connector-symbolic")
_add("waypoints", "execute-to-symbolic")         # route through jump hosts
_add("ear", "ear-symbolic")                      # forward: listens
_add("target", "target-symbolic")                # forward: connects to
_add("power", "system-shutdown-symbolic")        # Wake-on-LAN
_add("globe", "web-browser-symbolic")
_add("square-terminal", "utilities-terminal-symbolic")
_add("square-chevron-right", "application-x-executable-symbolic")  # a command
_add("cpu", "processor-symbolic")
_add("memory-stick", "memory-symbolic")
_add("hard-drive", "drive-harddisk-symbolic")
_add("gauge", "speedometer-symbolic")
_add("clock", "clock-symbolic")

# Settings and its pages.
_add("settings", "settings-symbolic", "emblem-system-symbolic")
_add("settings", "settings-rail-symbolic")
_add("sliders-horizontal", "applications-system-symbolic",
     "preferences-system-symbolic")              # "Advanced"
_add("paintbrush", "brush-monitor-symbolic")     # General, terminal theme
_add("palette", "color-symbolic")                # Appearance
_add("command", "modifier-key-symbolic")         # Command Snippets
_add("puzzle", "application-x-addon-symbolic")   # Plugins
_add("circle-fading-arrow-up", "software-update-available-symbolic")
_add("keyboard", "input-keyboard-symbolic", "preferences-desktop-keyboard-symbolic",
     "preferences-desktop-keyboard-shortcuts-symbolic")
_add("contrast", "dark-mode-symbolic")
_add("sun", "weather-clear-symbolic")
_add("moon", "weather-clear-night-symbolic")


INDEX_THEME = """\
# Built by scripts/build-lucide-icon-theme.py from
# https://github.com/lucide-icons/lucide at {commit}.
# Do not edit the SVGs by hand: change the script and run it again.
[Icon Theme]
Name=sshPilot Lucide ({stroke})
Comment=Lucide icons (ISC licence) with {stroke}-unit lines, as GTK symbolic icons
Inherits=hicolor
Directories=scalable/actions

[scalable/actions]
Size=16
MinSize=8
MaxSize=512
Type=Scalable
Context=Actions
"""

SVG = """\
<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24">
  <!-- Lucide "{lucide}" (https://lucide.dev), ISC licence; see LICENSE. -->
{paths}
</svg>
"""

_SVG_NS = "{http://www.w3.org/2000/svg}"


def _swap(text: str, source: Path, old: str, new: str) -> str:
    """Replace Lucide's one <path d="*old*" /> with *new*."""
    if text.count(f'<path d="{old}" />') != 1:
        raise SystemExit(f"{source.name}: no single {old!r} to redraw")
    return text.replace(f'<path d="{old}" />', new)


#: Two pixels across at 16 (3 on the 24 grid) in every theme: as wide as the
#: heaviest lines, and centred on a pixel corner it stays sharp. Any wider
#: and it lands between pixels and crowds the stem below it.
DOT_RADIUS = 1.5


def _bold_width(stroke: float) -> float:
    """Half as heavy again as the lines, up to two pixels (3 on the 24 grid):
    two pixels on a line centred on a pixel corner stay sharp, and match
    the dot. Lines already that heavy are left as they are."""
    return min(1.5 * stroke, max(stroke, 3))


def _prepare(source: Path, stroke: float, fill: bool, dot: tuple | None,
             line: tuple | None, bold: str | None, work: Path) -> tuple[Path, Path]:
    """Write *source* with *stroke*-wide lines; return it and its outline's path."""
    text = source.read_text(encoding="utf-8")
    if 'stroke-width="2"' not in text:
        raise SystemExit(f"{source.name}: no stroke-width=\"2\" to change")
    text = text.replace('stroke-width="2"', f'stroke-width="{stroke}"', 1)
    if fill:
        text = text.replace('fill="none"', 'fill="#000"', 1)
    if dot:
        old, x, y = dot
        text = _swap(text, source, old,
                     f'<circle cx="{x}" cy="{y}" r="{DOT_RADIUS:g}" '
                     f'fill="#000" stroke="none" />')
    if line:
        old, x, top, bottom = line
        text = _swap(text, source, old,
                     f'<path d="M{x} {bottom - stroke / 2:g}V{top + stroke / 2:g}" />')
    if bold:
        text = _swap(text, source, bold,
                     f'<path d="{bold}" stroke-width="{_bold_width(stroke):g}" />')
    tag = (f"{source.stem}-{stroke}-{int(fill)}-{int(bool(dot))}-{int(bool(line))}"
           f"-{int(bool(bold))}")
    prepared = work / f"in-{tag}.svg"
    prepared.write_text(text, encoding="utf-8")
    return prepared, work / f"out-{tag}.svg"


def _convert_all(pairs: list[tuple[Path, Path]], work: Path) -> None:
    """Turn every prepared drawing's lines into one filled outline.

    One Inkscape in shell mode: separate Inkscapes running side by side abort.
    """
    commands = "".join(
        f"file-open:{src};select-all:all;object-stroke-to-path;select-all:all;"
        f"path-union;export-plain-svg;export-filename:{dst};export-do;file-close\n"
        for src, dst in pairs) + "quit\n"
    subprocess.run(["inkscape", "--shell"], input=commands, text=True, check=True,
                   capture_output=True,
                   env={**os.environ, "INKSCAPE_PROFILE_DIR": str(work / "profile")})


_NUMBER = re.compile(r"-?\d*\.\d+(?:e-?\d+)?")


def _round(match: re.Match) -> str:
    """Three decimals: a thousandth of the 24 grid, far below a pixel."""
    text = f"{float(match.group()):.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _read_outline(result: Path, name: str) -> list[str]:
    """The path data of a converted drawing, which must be outlines only.

    A filled drawing comes back as its fill and its outline, kept as separate
    paths: joined into one, the outline's inner edge would cut a hole.
    """
    if not result.is_file():
        raise SystemExit(f"{name}: Inkscape wrote no outline")
    root = ET.parse(result).getroot()
    paths = []
    for el in root.iter():
        if el.tag == f"{_SVG_NS}path":
            if el.get("transform"):
                raise SystemExit(f"{name}: outline came back transformed")
            paths.append(_NUMBER.sub(_round, el.get("d")))
        elif el.tag.replace(_SVG_NS, "") in {"circle", "rect", "line", "polyline",
                                             "polygon", "ellipse"}:
            raise SystemExit(f"{name}: a {el.tag} survived the conversion")
    if not paths:
        raise SystemExit(f"{name}: Inkscape produced no outline")
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("lucide", type=Path, help="a checkout of lucide-icons/lucide")
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()

    icons_dir = args.lucide / "icons"
    missing = sorted({lucide for lucide, _ in ICONS.values()
                      if not (icons_dir / f"{lucide}.svg").is_file()})
    if missing:
        raise SystemExit("not in this Lucide checkout: " + ", ".join(missing))
    if shutil.which("inkscape") is None:
        raise SystemExit("Inkscape is needed to turn lines into outlines")

    commit = subprocess.run(["git", "-C", str(args.lucide), "rev-parse", "HEAD"],
                            capture_output=True, text=True).stdout.strip() or "unknown"

    jobs = {}
    for stroke in STROKES:
        for lucide, opts in ICONS.values():
            jobs[(lucide, stroke, bool(opts.get("fill")), opts.get("dot"),
                  opts.get("line"), opts.get("bold"))] = None
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for key in jobs:
            jobs[key] = _prepare(icons_dir / f"{key[0]}.svg", *key[1:], work)
        _convert_all(list(jobs.values()), work)
        outlines = {key: _read_outline(dst, key[0]) for key, (_src, dst) in jobs.items()}

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import icon_theme_easyenv
    easyenv = icon_theme_easyenv.drawings(STROKES)

    for old in args.out.glob("sshpilot-lucide*"):
        shutil.rmtree(old)
    for stroke in STROKES:
        theme = args.out / theme_dir_name(stroke)
        actions = theme / "scalable" / "actions"
        actions.mkdir(parents=True)
        for name, (lucide, opts) in sorted(ICONS.items()):
            key = (lucide, stroke, bool(opts.get("fill")), opts.get("dot"),
                   opts.get("line"), opts.get("bold"))
            transform = ' transform="matrix(-1 0 0 1 24 0)"' if opts.get("flip") else ""
            (actions / f"{name}.svg").write_text(
                SVG.format(lucide=lucide, paths="\n".join(
                    f'  <path fill="#2e3436"{transform} d="{d}"/>' for d in outlines[key])),
                encoding="utf-8")
        (actions / f"{icon_theme_easyenv.NAME}.svg").write_text(
            icon_theme_easyenv.SVG.format(width=f"{stroke:g}", d=easyenv[round(stroke, 3)]),
            encoding="utf-8")
        (theme / "index.theme").write_text(
            INDEX_THEME.format(commit=commit, stroke=f"{stroke:g}"), encoding="utf-8")
        shutil.copyfile(args.lucide / "LICENSE", theme / "LICENSE")
    print(f"{len(ICONS)} icons x {len(STROKES)} line widths -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
