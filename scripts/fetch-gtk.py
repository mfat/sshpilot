#!/usr/bin/env python3
"""Fetch the pinned gvsbuild GTK 4 runtime for python.org Python on Windows.

gvsbuild (github.com/wingtk/gvsbuild) builds GTK 4, libadwaita,
GtkSourceView 5 and PyGObject with Visual Studio, matching python.org
(MSVC) Python. The release zip carries the DLLs, typelibs and data under
``bin``/``lib``/``share`` and PyGObject and pycairo wheels under ``wheels``.
This script downloads the pinned release, checks its SHA-256 (and fails on a
mismatch), and extracts it into ``vendor/gtk``.

It then adds gtk4-frdp (github.com/mfat/gtk4-frdp), built against that same
gvsbuild release, for RDP connections in a tab: its DLLs (with FreeRDP, WinPR
and OpenSSL) go into ``bin``, the GtkFrdp-4.0 typelib into
``lib/girepository-1.0`` and its licence files into
``share/licenses/gtk4-frdp``. Same pinning and checksum rule.

And gtkghostty (github.com/mfat/gtkghostty), the libghostty-vt terminal
widget behind the opt-in "gtkghostty" backend, built against that same
release: ``gtkghostty-1.dll`` and ``ghostty-vt.dll`` into ``bin``, the
GtkGhostty-1 typelib into ``lib/girepository-1.0``, licences into
``share/licenses``. Same pinning and checksum rule; ``--gtkghostty-zip``
takes a local build of the zip instead (packaging/windows/build-gvsbuild.ps1
in that repo).

    py -3.14 scripts/fetch-gtk.py
    py -3.14 -m pip install vendor/gtk/wheels/PyGObject-*.whl vendor/gtk/wheels/pycairo-*.whl

Then put ``vendor\\gtk\\bin`` on PATH (``scripts/run-windows.ps1`` does).
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

VERSION = "2026.8.0"
ASSET = f"GTK4_Gvsbuild_{VERSION}_x64.zip"
URL = f"https://github.com/wingtk/gvsbuild/releases/download/{VERSION}/{ASSET}"
#: The digest GitHub publishes for this release asset.
SHA256 = "1f95a92d037f5292da05e6ab1037032ff21ddb7b20d4ac8e83e3674c864c07b0"

FRDP_VERSION = "0.3.1"
FRDP_ASSET = f"gtk4-frdp-{FRDP_VERSION}-gvsbuild-{VERSION}-x64.zip"
FRDP_URL = f"https://github.com/mfat/gtk4-frdp/releases/download/v{FRDP_VERSION}/{FRDP_ASSET}"
FRDP_SHA256 = "3c90a50a4a125cbd0ed4a8c619ea20e82ddfb62f2049404d3cdd9b5b570182b3"
#: Files at the top of the gtk4-frdp zip that are not part of the prefix.
FRDP_LICENCE_FILES = ("COPYING", "NOTICE")

GTKGHOSTTY_VERSION = "0.11.0"
GTKGHOSTTY_ASSET = f"gtkghostty-{GTKGHOSTTY_VERSION}-gvsbuild-{VERSION}-x64.zip"
GTKGHOSTTY_URL = (
    f"https://github.com/mfat/gtkghostty/releases/download/v{GTKGHOSTTY_VERSION}/{GTKGHOSTTY_ASSET}"
)
#: The asset's SHA-256 (the .sha256 CI publishes beside it). None skips it.
GTKGHOSTTY_SHA256: str | None = "7c63de0ec6056b238d950170ba3842e8f15d32541010ac29ee5310604c451dee"
GTKGHOSTTY_LICENCE_FILES = ("COPYING", "NOTICE")

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_extract(archive: zipfile.ZipFile, destination: Path) -> None:
    root = destination.resolve()
    for member in archive.infolist():
        name = PurePosixPath(member.filename.replace("\\", "/"))
        if name.is_absolute() or ".." in name.parts:
            raise SystemExit(f"refusing unsafe path in archive: {member.filename}")
        target = (destination / Path(*name.parts)).resolve()
        if root not in target.parents and target != root:
            raise SystemExit(f"refusing path outside the destination: {member.filename}")
        if member.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(member) as source, open(target, "wb") as out:
            shutil.copyfileobj(source, out)


def _download(url: str, asset: str, sha256: str) -> Path:
    """Download ``asset`` into vendor/ once and return it, checksum verified."""
    archive_path = VENDOR / asset
    if not archive_path.exists():
        print(f"Downloading {url}")
        with tempfile.NamedTemporaryFile(dir=VENDOR, delete=False, suffix=".part") as part:
            temporary = Path(part.name)
        try:
            with urllib.request.urlopen(url, timeout=120) as response, open(temporary, "wb") as out:
                shutil.copyfileobj(response, out, 1 << 20)
            temporary.replace(archive_path)
        finally:
            temporary.unlink(missing_ok=True)
    actual = _sha256(archive_path)
    if actual != sha256:
        archive_path.unlink()
        raise SystemExit(f"SHA-256 mismatch for {asset}: expected {sha256}, got {actual}")
    return archive_path


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dest", type=Path, default=VENDOR / "gtk")
    parser.add_argument("--gtkghostty-zip", type=Path, default=None,
                        help="a local gtkghostty gvsbuild zip, instead of the pinned release")
    args = parser.parse_args(argv)

    VENDOR.mkdir(parents=True, exist_ok=True)
    archive_path = _download(URL, ASSET, SHA256)
    frdp_path = _download(FRDP_URL, FRDP_ASSET, FRDP_SHA256)
    ghostty_path = args.gtkghostty_zip
    if ghostty_path is None and GTKGHOSTTY_SHA256:
        ghostty_path = _download(GTKGHOSTTY_URL, GTKGHOSTTY_ASSET, GTKGHOSTTY_SHA256)

    if args.dest.exists():
        shutil.rmtree(args.dest)
    args.dest.mkdir(parents=True)
    with zipfile.ZipFile(archive_path) as archive:
        _safe_extract(archive, args.dest)
    with zipfile.ZipFile(frdp_path) as archive:
        _safe_extract(archive, args.dest)
    licences = args.dest / "share" / "licenses" / "gtk4-frdp"
    licences.mkdir(parents=True, exist_ok=True)
    for name in FRDP_LICENCE_FILES:
        (args.dest / name).replace(licences / name)
    versions = f"gvsbuild {VERSION}\ngtk4-frdp {FRDP_VERSION}\n"
    if ghostty_path is not None:
        with zipfile.ZipFile(ghostty_path) as archive:
            _safe_extract(archive, args.dest)
        licences = args.dest / "share" / "licenses" / "gtkghostty"
        licences.mkdir(parents=True, exist_ok=True)
        for name in GTKGHOSTTY_LICENCE_FILES:
            (args.dest / name).replace(licences / name)
        versions += f"gtkghostty {GTKGHOSTTY_VERSION}"
        versions += f" (local {ghostty_path.name})\n" if args.gtkghostty_zip else "\n"
    else:
        print("gtkghostty: no pinned release yet, skipped (see --gtkghostty-zip)")
    (args.dest / "VERSION").write_text(versions, encoding="utf-8")
    print(args.dest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
