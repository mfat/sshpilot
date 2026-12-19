"""Every icon the app names ships with the app.

Windows, macOS and desktops without the Adwaita icon theme only have the
icons bundled in the app's resources, which the icon theme searches by name
(main.load_resources) and icon_utils loads directly. A name that is only in
the system theme shows a missing-icon placeholder there.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "sshpilot"
RESOURCES = SRC / "resources"


def _bundled_names() -> set[str]:
    xml = (RESOURCES / "sshpilot.gresource.xml").read_text(encoding="utf-8")
    names = set()
    for alias, path in re.findall(r'<file(?: alias="([^"]+)")?[^>]*>([^<]+)</file>', xml):
        if not path.startswith("icons/scalable/actions/"):
            continue
        assert (RESOURCES / path).is_file(), f"listed but missing: {path}"
        name = alias or path.rsplit("/", 1)[-1]
        if name.endswith(".svg"):
            names.add(name[: -len(".svg")])
    return names


def _named_icons() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    pattern = re.compile(r"""["']([a-z0-9-]+-symbolic)["']""")
    sources = list(SRC.rglob("*.py")) + list((RESOURCES / "ui").glob("*.ui"))
    for path in sources:
        for name in pattern.findall(path.read_text(encoding="utf-8")):
            found.setdefault(name, set()).add(str(path.relative_to(SRC)))
    return found


def _shipped_beside(name: str, path: str) -> bool:
    """A plugin may ship its own icons in an icons/ folder next to its code
    and add that folder to the icon theme itself (EasyEnv's ee-* icons)."""
    return (SRC / path).parent.joinpath("icons", f"{name}.svg").is_file()


# GTK's own window controls ask for these; they keep the desktop's look on
# purpose (icon_utils._NOT_IN_DEFAULT_THEME), so the app need not ship them.
_DESKTOP_ICONS = frozenset({
    "window-minimize-symbolic", "window-maximize-symbolic", "window-restore-symbolic",
})


def test_every_named_icon_is_bundled():
    used = _named_icons()
    assert len(used) > 100  # the scan found the app's icons
    bundled = _bundled_names()
    missing = {
        name: sorted(paths) for name, paths in used.items()
        if name not in bundled
        and name not in _DESKTOP_ICONS
        and not all(_shipped_beside(name, path) for path in paths)
    }
    assert not missing, f"not bundled with the app: {missing}"


def test_every_icon_file_is_listed():
    xml = (RESOURCES / "sshpilot.gresource.xml").read_text(encoding="utf-8")
    unlisted = sorted(
        path.name for path in (RESOURCES / "icons" / "scalable" / "actions").glob("*.svg")
        if f"icons/scalable/actions/{path.name}" not in xml
    )
    assert not unlisted, f"icon files missing from sshpilot.gresource.xml: {unlisted}"
