# sshpilot-windows.spec: the Windows build (python.org Python + gvsbuild GTK 4).
#
#   powershell -File packaging\windows\build.ps1
#
# One Analysis of run.py, two executables in one folder:
#   sshPilot.exe      windowed: the GUI
#   sshpilot-cli.exe  console:  the daemon (--daemon), askpass
#                     (--internal-askpass) and rbw's pinentry
#                     (--internal-rbw-pinentry). A windowed exe has no console
#                     to hand OpenSSH's children, and no stdout for helpers.
# Bundled beside them: the patched libvterm-0.dll, and Microsoft's conpty.dll
# with its OpenConsole.exe (both from vendor/, see docs/running-on-windows.md),
# and gtk4-frdp for RDP connections in a tab (vendor/gtk, from fetch-gtk.py).

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules, copy_metadata
from PyInstaller.utils.hooks.gi import GiModuleInfo

ROOT = Path(SPECPATH).resolve().parents[1]
VENDOR = ROOT / "vendor"
ARCH = "x64"

entry_py = str(ROOT / "run.py")
icon_file = ROOT / "packaging" / "windows" / "sshpilot.ico"


def _require(path: Path, hint: str) -> str:
    if not path.is_file():
        raise SystemExit(f"missing {path}: {hint}")
    return str(path)


binaries = [
    (_require(VENDOR / "libvterm" / ARCH / "libvterm-0.dll",
              "run packaging/windows/libvterm/build.py --compiler msvc"), "."),
    (_require(VENDOR / "libghostty-vt" / ARCH / "ghostty-vt.dll",
              "run packaging/windows/libghostty-vt/build.py"), "."),
    (_require(VENDOR / "conpty" / ARCH / "conpty.dll", "run scripts/fetch-conpty.py"), "."),
    (_require(VENDOR / "conpty" / ARCH / "OpenConsole.exe", "run scripts/fetch-conpty.py"), "."),
]
datas = [
    (str(ROOT / "src" / "sshpilot" / "resources"), "sshpilot/resources"),
    (str(ROOT / "data" / "icons" / "hicolor" / "scalable" / "apps" / "io.github.mfat.sshpilot.svg"), "share/icons"),
]
datas += collect_data_files("sshpilot", includes=["**/*.gresource", "**/*.ui", "**/*.css", "**/*.svg", "**/*.json", "**/*.mo", "**/*.js", "**/*.html"])
datas += collect_data_files("sshpilot.plugins.builtin", includes=["**/plugin.json"])
for name in ("keyring", "certifi", "cryptography"):
    try:
        datas += copy_metadata(name)
    except Exception as exc:  # optional metadata
        print(f"WARNING: no metadata for {name}: {exc}")
try:
    datas += collect_data_files("certifi")
except Exception:
    pass

# gtk4-frdp: no PyInstaller hook knows the GtkFrdp namespace, so collect its
# typelib and DLL here. The dependency scan brings FreeRDP, WinPR and OpenSSL
# from vendor/gtk/bin (build.ps1 puts it on PATH).
frdp = GiModuleInfo("GtkFrdp", "4.0")
if not frdp.available:
    raise SystemExit("missing GtkFrdp-4.0 typelib: run scripts/fetch-gtk.py")
frdp_binaries, frdp_datas, frdp_hiddenimports = frdp.collect_typelib_data()
binaries += frdp_binaries
datas += frdp_datas
for _name in ("LICENSE", "third-party.json"):
    datas.append((_require(VENDOR / "libghostty-vt" / ARCH / _name,
                           "run packaging/windows/libghostty-vt/build.py"), "share/licenses/libghostty-vt"))
datas.append((_require(VENDOR / "gtk" / "share" / "licenses" / "gtk4-frdp" / "NOTICE",
                       "run scripts/fetch-gtk.py"), "share/licenses/gtk4-frdp"))
datas.append((_require(VENDOR / "gtk" / "share" / "licenses" / "gtk4-frdp" / "COPYING",
                       "run scripts/fetch-gtk.py"), "share/licenses/gtk4-frdp"))

# gtkghostty, the widget behind the opt-in "gtkghostty" terminal backend.
# Optional until fetch-gtk.py pins a release: without it the backend is
# simply not offered. Its ghostty-vt.dll is the same libghostty-vt 1.0.0 as
# the one above, so the bundle keeps a single copy.
ghostty_widget = GiModuleInfo("GtkGhostty", "1")
ghostty_hiddenimports = []
if ghostty_widget.available:
    _binaries, _datas, ghostty_hiddenimports = ghostty_widget.collect_typelib_data()
    binaries += _binaries
    datas += _datas
    for _name in ("COPYING", "NOTICE"):
        datas.append((_require(VENDOR / "gtk" / "share" / "licenses" / "gtkghostty" / _name,
                               "run scripts/fetch-gtk.py"), "share/licenses/gtkghostty"))
else:
    print("gtkghostty not installed: the gtkghostty terminal backend is not bundled")

hiddenimports = collect_submodules("gi")
hiddenimports += frdp_hiddenimports
hiddenimports += ghostty_hiddenimports
hiddenimports += ["gi._gi_cairo", "gi.repository.cairo", "cairo"]
hiddenimports += ["sshpilot.daemon.cli", "sshpilot.daemon.askpass_helper"]
hiddenimports += collect_submodules("sshpilot")
hiddenimports += ["keyring", "keyring.backends", "keyring.backends.Windows", "win32ctypes", "win32ctypes.core"]
hiddenimports += ["certifi", "cryptography", "yaml", "psutil", "pyte"]
# fontTools draws the Material Symbols icon theme; imported lazily, so collected here.
for optional in ("pykeepass", "lxml", "Cryptodome", "argon2", "fontTools"):
    try:
        hiddenimports += collect_submodules(optional)
        binaries += collect_dynamic_libs(optional)
    except Exception:
        pass

gi_hooksconfig = {
    "gi": {
        "module-versions": {"Gtk": "4.0", "Gdk": "4.0", "GtkSource": "5", "Adw": "1"},
        "icons": ["Adwaita", "hicolor"],
        "themes": ["Adwaita"],
    },
}

a = Analysis(
    [entry_py],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hooksconfig=gi_hooksconfig,
    # VTE, WebKitGTK and the Unix-only modules do not exist on Windows.
    excludes=["gi.repository.Vte", "gi.repository.WebKit", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure, a.zipped_data)

common = dict(
    exclude_binaries=True,
    icon=str(icon_file) if icon_file.is_file() else None,
    upx=False,
    version=None,
)
gui = EXE(pyz, a.scripts, [], name="sshPilot", console=False, **common)
cli = EXE(pyz, a.scripts, [], name="sshpilot-cli", console=True, **common)

coll = COLLECT(
    gui,
    cli,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="sshPilot",
)
