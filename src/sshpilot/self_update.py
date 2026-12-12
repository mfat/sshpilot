"""Download a new release and put it in place, where the app may do that.

Two builds update themselves: the AppImage and the Windows installer's
install. Every other package belongs to its package manager (or, for the
portable zip, to the user), so :func:`install_kind` is ``None`` there and the
update banner keeps opening the download page.

The steps are :func:`prepare` (download into the cache and check the SHA-256
published with the release), :func:`stage` (the AppImage only: swap the file;
the running app keeps the old one open) and :func:`launch_requested`, which
``main()`` calls once the app has quit: it starts the new AppImage, or the
installer, which waits for our files to be free and reopens the app.

The checksum comes from the same release as the download. It catches a broken
or incomplete file, not a release published by someone else.

No GTK here; :mod:`sshpilot.gtk.update_flow` shows the progress.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from . import __version__, appimage_env
from .platform.detect import is_windows
from .platform.fs import makedirs_private

logger = logging.getLogger(__name__)

APPIMAGE = "appimage"
WINDOWS_INSTALLER = "windows-installer"

_VERSION = re.compile(r"\d+(?:\.\d+)+")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 256 * 1024
_TIMEOUT = 30
# Launch options worth keeping over the restart; a host to connect to is not.
_KEPT_OPTIONS = ("--isolated", "--verbose", "-v", "--quiet", "-q")


class UpdateError(Exception):
    """The update could not be downloaded, checked or put in place."""


class UpdateCancelled(Exception):
    """The user cancelled the download."""


@dataclass(frozen=True)
class PreparedUpdate:
    """A downloaded and checked release file."""

    version: str
    kind: str
    path: str
    sha256: str


_requested: Optional[PreparedUpdate] = None


# --- what can be updated ---------------------------------------------------


def install_kind() -> Optional[str]:
    """How this copy can update itself, or ``None`` when it must not."""
    if is_windows():
        return WINDOWS_INSTALLER if _is_windows_install() else None
    target = _appimage_path()
    if target and os.access(os.path.dirname(target), os.W_OK):
        return APPIMAGE
    return None


def _appimage_path() -> Optional[str]:
    """The AppImage file this process runs from."""
    if not appimage_env.active():
        return None
    path = os.environ.get("APPIMAGE")
    if not path or not os.path.isfile(path):
        return None
    return os.path.realpath(path)


def _is_windows_install() -> bool:
    """Whether the running exe is the one the installer registered.

    A portable copy next to an installed one must not update the other.
    """
    if not getattr(sys, "frozen", False):
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\sshPilot") as key:
            installed, _type = winreg.QueryValueEx(key, "InstallDir")
        return os.path.samefile(installed, os.path.dirname(sys.executable))
    except OSError:
        return False


def _asset_name(kind: str, version: str) -> str:
    machine = {"amd64": "x86_64", "aarch64": "aarch64"}.get(
        platform.machine().lower(), platform.machine().lower()
    )
    if kind == WINDOWS_INSTALLER:
        return f"SSHPilot-{version}-windows-{machine}-setup.exe"
    return f"sshpilot-{version}-linux-{machine}.AppImage"


# --- download ----------------------------------------------------------------


def _open(url: str, accept: str = "*/*"):
    from .update_checker import _ssl_context

    if urlsplit(url).scheme != "https":
        raise UpdateError(f"not an https address: {url}")
    request = Request(
        url, headers={"User-Agent": f"sshPilot/{__version__}", "Accept": accept}
    )
    response = urlopen(request, timeout=_TIMEOUT, context=_ssl_context())
    if urlsplit(response.geturl()).scheme != "https":
        response.close()
        raise UpdateError("redirected away from https")
    return response


def _latest_release() -> dict:
    from .update_checker import GITHUB_API_URL

    with _open(GITHUB_API_URL, "application/vnd.github+json") as response:
        return json.loads(response.read().decode("utf-8"))


def _published_sha256(asset: dict, assets: dict) -> str:
    """The asset's checksum: its ``.sha256`` file, else GitHub's digest."""
    listed = assets.get(asset["name"] + ".sha256")
    if listed is not None:
        with _open(listed["browser_download_url"]) as response:
            words = response.read(4096).decode("ascii", "replace").split()
        value = words[0].lower() if words else ""
    else:
        value = str(asset.get("digest") or "").lower().removeprefix("sha256:")
    if not _SHA256.fullmatch(value):
        raise UpdateError(f"no checksum published for {asset['name']}")
    return value


def download_dir() -> str:
    if is_windows():
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "sshpilot", "updates")


def discard_downloads(keep: Optional[str] = None) -> None:
    """Remove downloaded release files, except the one named *keep*."""
    folder = download_dir()
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if name == keep:
            continue
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            # The installer that just ran may still be open; next time.
            logger.debug("Could not remove old download %s", name, exc_info=True)


def _file_sha256(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def prepare(
    kind: str,
    on_progress: Callable[[int], None] = lambda _percent: None,
    cancel: Optional[threading.Event] = None,
) -> PreparedUpdate:
    """Download and check the latest release's file (blocking).

    *on_progress* gets each whole percent once. Raises
    :class:`UpdateCancelled` or :class:`UpdateError`.
    """
    cancel = cancel or threading.Event()
    try:
        return _prepare(kind, on_progress, cancel)
    except (UpdateError, UpdateCancelled):
        raise
    except Exception as exc:
        # Network, JSON and disk errors alike: the update did not happen.
        raise UpdateError(f"{type(exc).__name__}: {exc}") from exc


def _prepare(kind, on_progress, cancel) -> PreparedUpdate:
    from .update_checker import compare_versions

    release = _latest_release()
    version = str(release.get("tag_name", "")).removeprefix("v")
    # The version becomes part of a file name.
    if not _VERSION.fullmatch(version):
        raise UpdateError(f"unexpected version {version!r}")
    if not compare_versions(__version__, version):
        raise UpdateError(f"{version} is not newer than {__version__}")
    assets = {asset["name"]: asset for asset in release.get("assets", [])}
    name = _asset_name(kind, version)
    asset = assets.get(name)
    if asset is None:
        # Builds are attached some minutes after the release appears.
        raise UpdateError(f"the release has no {name}")
    sha256 = _published_sha256(asset, assets)

    folder = download_dir()
    makedirs_private(folder)
    discard_downloads(keep=name)
    path = os.path.join(folder, name)
    prepared = PreparedUpdate(version, kind, path, sha256)
    if os.path.isfile(path) and _file_sha256(path) == sha256:
        return prepared

    partial = path + ".part"
    try:
        _download(asset, partial, sha256, on_progress, cancel)
        os.replace(partial, path)
    except BaseException:
        try:
            os.remove(partial)
        except OSError:
            pass
        raise
    return prepared


def _download(asset, partial, sha256, on_progress, cancel) -> None:
    size = int(asset["size"])
    digest = hashlib.sha256()
    done = 0
    shown = -1
    with _open(asset["browser_download_url"]) as response, open(partial, "wb") as out:
        while True:
            if cancel.is_set():
                raise UpdateCancelled()
            chunk = response.read(_CHUNK)
            if not chunk:
                break
            done += len(chunk)
            if done > size:
                raise UpdateError("the download is larger than published")
            digest.update(chunk)
            out.write(chunk)
            percent = done * 100 // size
            if percent != shown:
                shown = percent
                on_progress(percent)
    if cancel.is_set():
        raise UpdateCancelled()
    if done != size or digest.hexdigest() != sha256:
        raise UpdateError("the download does not match its published checksum")


# --- putting it in place -------------------------------------------------------


def stage(update: PreparedUpdate) -> None:
    """Do what can be done while the app still runs (blocking).

    For the AppImage that is the whole update: the new file takes the old
    one's name, so shortcuts keep working, in one step, so a failure leaves
    the old file. The installer runs after the app has quit.
    """
    if update.kind != APPIMAGE:
        if not os.path.isfile(update.path):
            raise UpdateError("the downloaded installer is gone")
        return
    target = _appimage_path()
    if target is None:
        raise UpdateError("the AppImage is gone")
    new = os.path.join(
        os.path.dirname(target), f".{os.path.basename(target)}.new"
    )
    try:
        # Already swapped when the user went back from the quit question.
        if _file_sha256(target) == update.sha256:
            return
        mode = os.stat(target).st_mode & 0o777
        # The cache may be on another file system: copy, then rename.
        shutil.copyfile(update.path, new)
        if _file_sha256(new) != update.sha256:
            raise UpdateError("the copied file does not match its checksum")
        os.chmod(new, mode | 0o500)
        with open(new, "rb") as handle:
            os.fsync(handle.fileno())
        os.replace(new, target)
    except OSError as exc:
        raise UpdateError(f"{type(exc).__name__}: {exc}") from exc
    finally:
        try:
            os.remove(new)
        except OSError:
            pass


def request_restart(update: PreparedUpdate) -> None:
    """Start *update* when the app quits; see :func:`take_restart_request`."""
    global _requested
    _requested = update


def take_restart_request() -> Optional[PreparedUpdate]:
    """Withdraw and return the request.

    A quit may stop at a question (open terminals, transfers). The quit code
    takes the request before asking and puts it back once the quit goes on,
    so a later, ordinary quit does not update and reopen the app.
    """
    global _requested
    update, _requested = _requested, None
    return update


def launch_requested() -> None:
    """Start the new version or its installer. Called after the app has quit."""
    update = take_restart_request()
    if update is None:
        return
    try:
        if update.kind == APPIMAGE:
            _launch_appimage()
            discard_downloads()  # it was copied into place
        else:
            _launch_installer(update)
    except Exception:
        logger.exception("Could not start the update to %s", update.version)


def _launch_appimage() -> None:
    target = _appimage_path()
    if target is None:
        raise UpdateError("the AppImage is gone")
    # A new process, not exec: the AppImage runtime's keep-alive pipe would
    # survive an exec and keep the old image mounted for the new one's life.
    subprocess.Popen(
        [target, *(arg for arg in sys.argv[1:] if arg in _KEPT_OPTIONS)],
        env=appimage_env.host_environment(os.environ),
        cwd=appimage_env.host_cwd(),
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )


def _launch_installer(update: PreparedUpdate) -> None:
    # Our PyInstaller bootloader's state must not reach the installer, nor the
    # new sshPilot.exe it starts, which would take itself for our child.
    env = {
        name: value for name, value in os.environ.items()
        if not name.upper().startswith(("_PYI_", "_MEIPASS"))
    }
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    try:
        import ctypes

        ctypes.windll.kernel32.SetDllDirectoryW(None)
    except Exception:
        logger.debug("Could not reset the DLL directory", exc_info=True)
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    # Not started in our own folder: the installer replaces it.
    subprocess.Popen(
        [update.path, "/UPDATE"],
        env=env,
        cwd=os.path.dirname(update.path),
        creationflags=flags,
        close_fds=True,
    )
