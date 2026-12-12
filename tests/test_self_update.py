"""The AppImage and the Windows install update themselves (self_update.py)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import types

import pytest

from sshpilot import self_update, update_checker

NEW = b"new release file" * 1000
NEW_SHA = hashlib.sha256(NEW).hexdigest()


class Response(io.BytesIO):
    def __init__(self, data, url):
        super().__init__(data)
        self._url = url

    def geturl(self):
        return self._url


@pytest.fixture(autouse=True)
def no_request():
    self_update.take_restart_request()
    yield
    self_update.take_restart_request()


@pytest.fixture
def github(monkeypatch, tmp_path):
    """A fake release server; ``files`` maps URLs to their bytes."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "cache"))
    monkeypatch.setattr(self_update.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(self_update, "__version__", "1.0.0")
    base = "https://example.test/"
    name = "sshpilot-1.1.0-linux-x86_64.AppImage"
    state = types.SimpleNamespace(
        files={
            base + name: NEW,
            base + name + ".sha256": f"{NEW_SHA}  {name}\n".encode(),
        },
        release={
            "tag_name": "v1.1.0",
            "assets": [
                {"name": name, "size": len(NEW), "browser_download_url": base + name},
                {"name": name + ".sha256", "size": 1,
                 "browser_download_url": base + name + ".sha256"},
            ],
        },
        opened=[],
        url=base + name,
    )

    def urlopen(request, timeout, context):
        url = request.full_url
        state.opened.append(url)
        if url == update_checker.GITHUB_API_URL:
            return Response(json.dumps(state.release).encode(), url)
        return Response(state.files[url], url)

    monkeypatch.setattr(self_update, "urlopen", urlopen)
    return state


def leftovers():
    folder = self_update.download_dir()
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def test_prepare_downloads_and_checks(github):
    seen = []
    update = self_update.prepare(self_update.APPIMAGE, seen.append)

    assert update.version == "1.1.0"
    assert open(update.path, "rb").read() == NEW
    assert seen[-1] == 100
    assert len(seen) == len(set(seen))


def test_a_finished_download_is_reused(github):
    self_update.prepare(self_update.APPIMAGE)
    github.opened.clear()

    self_update.prepare(self_update.APPIMAGE)

    assert github.url not in github.opened


def test_older_downloads_are_removed(github):
    os.makedirs(self_update.download_dir())
    open(os.path.join(self_update.download_dir(), "old.AppImage"), "w").close()

    update = self_update.prepare(self_update.APPIMAGE)

    assert leftovers() == [os.path.basename(update.path)]


@pytest.mark.parametrize("data", [NEW[:-1], NEW[:-1] + b"X", NEW + b"X"])
def test_a_damaged_download_is_refused(github, data):
    github.files[github.url] = data

    with pytest.raises(self_update.UpdateError):
        self_update.prepare(self_update.APPIMAGE)

    assert leftovers() == []


def test_without_a_checksum_nothing_is_installed(github):
    github.release["assets"].pop()

    with pytest.raises(self_update.UpdateError, match="checksum"):
        self_update.prepare(self_update.APPIMAGE)


def test_the_github_digest_is_used_for_the_installer(github):
    name = "SSHPilot-1.1.0-windows-x86_64-setup.exe"
    url = "https://example.test/" + name
    github.files[url] = NEW
    github.release["assets"] = [{
        "name": name, "size": len(NEW), "browser_download_url": url,
        "digest": "sha256:" + NEW_SHA,
    }]

    update = self_update.prepare(self_update.WINDOWS_INSTALLER)

    assert os.path.basename(update.path) == name


@pytest.mark.parametrize("tag", ["v1.0.0", "v0.9.9", "v../../x", "", "v1.1.0/../x"])
def test_only_a_newer_plain_version_is_taken(github, tag):
    github.release["tag_name"] = tag

    with pytest.raises(self_update.UpdateError):
        self_update.prepare(self_update.APPIMAGE)


def test_plain_http_is_refused(github):
    github.release["assets"][0]["browser_download_url"] = "http://example.test/x"

    with pytest.raises(self_update.UpdateError, match="https"):
        self_update.prepare(self_update.APPIMAGE)


def test_cancel_leaves_no_partial_file(github):
    cancel = threading.Event()

    with pytest.raises(self_update.UpdateCancelled):
        self_update.prepare(self_update.APPIMAGE, lambda _p: cancel.set(), cancel)

    assert leftovers() == []


@pytest.fixture
def appimage(monkeypatch, tmp_path):
    folder = tmp_path / "apps"
    folder.mkdir()
    path = folder / "SSH Pilot.AppImage"
    path.write_bytes(b"old")
    path.chmod(0o755)
    monkeypatch.setattr(self_update, "is_windows", lambda: False)
    monkeypatch.setenv("APPDIR", str(tmp_path / "mount"))
    monkeypatch.setenv("SSHPILOT_APPIMAGE_VARS", "APPDIR APPIMAGE GI_TYPELIB_PATH")
    monkeypatch.setenv("GI_TYPELIB_PATH", "/bundled")
    monkeypatch.setenv("SSHPILOT_APPIMAGE_CWD", str(tmp_path))
    monkeypatch.setenv("APPIMAGE", str(path))
    return path


@pytest.mark.skipif(sys.platform == "win32", reason="AppImage")
def test_stage_swaps_the_appimage_in_place(github, appimage):
    assert self_update.install_kind() == self_update.APPIMAGE
    update = self_update.prepare(self_update.APPIMAGE)
    running = open(appimage, "rb")

    self_update.stage(update)
    self_update.stage(update)  # the user went back and clicked again

    assert appimage.read_bytes() == NEW
    assert running.read() == b"old"  # the running app keeps its own file
    assert os.access(appimage, os.X_OK)
    assert os.listdir(appimage.parent) == [appimage.name]


@pytest.mark.skipif(sys.platform == "win32", reason="AppImage")
def test_a_failed_swap_keeps_the_old_appimage(github, appimage):
    update = self_update.prepare(self_update.APPIMAGE)
    with open(update.path, "ab") as handle:
        handle.write(b"changed after the check")

    with pytest.raises(self_update.UpdateError):
        self_update.stage(update)

    assert appimage.read_bytes() == b"old"
    assert os.listdir(appimage.parent) == [appimage.name]


@pytest.mark.skipif(sys.platform == "win32", reason="AppImage")
def test_a_read_only_place_is_left_to_the_user(appimage, monkeypatch):
    monkeypatch.setattr(self_update.os, "access", lambda *_a: False)
    assert self_update.install_kind() is None


def test_other_packages_do_not_update_themselves(monkeypatch):
    monkeypatch.setattr(self_update, "is_windows", lambda: False)
    monkeypatch.delenv("SSHPILOT_APPIMAGE_VARS", raising=False)
    # A shell inside some other AppImage has APPIMAGE set.
    monkeypatch.setenv("APPIMAGE", __file__)
    assert self_update.install_kind() is None


def test_the_portable_windows_build_does_not_update(monkeypatch, tmp_path):
    installed = tmp_path / "installed"
    portable = tmp_path / "portable"
    installed.mkdir()
    portable.mkdir()

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setitem(sys.modules, "winreg", types.SimpleNamespace(
        HKEY_CURRENT_USER=object(), OpenKey=lambda *_a: Key(),
        QueryValueEx=lambda *_a: (str(installed), 1)))
    monkeypatch.setattr(self_update, "is_windows", lambda: True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    monkeypatch.setattr(sys, "executable", str(portable / "sshPilot.exe"))
    assert self_update.install_kind() is None
    monkeypatch.setattr(sys, "executable", str(installed / "sshPilot.exe"))
    assert self_update.install_kind() == self_update.WINDOWS_INSTALLER


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.setattr(
        self_update.subprocess, "Popen", lambda argv, **kw: calls.append((argv, kw)))
    return calls


def test_nothing_starts_without_a_request(spawned):
    self_update.launch_requested()
    assert spawned == []


@pytest.mark.skipif(sys.platform == "win32", reason="AppImage")
def test_the_new_appimage_starts_in_the_host_environment(
        appimage, spawned, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["sshpilot", "--isolated", "myhost"])
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    os.makedirs(self_update.download_dir())
    download = os.path.join(self_update.download_dir(), "new.AppImage")
    open(download, "w").close()
    self_update.request_restart(self_update.PreparedUpdate(
        "1.1.0", self_update.APPIMAGE, download, NEW_SHA))

    self_update.launch_requested()
    self_update.launch_requested()

    [(argv, options)] = spawned
    assert argv == [str(appimage), "--isolated"]
    assert leftovers() == []
    assert "GI_TYPELIB_PATH" not in options["env"]
    assert "APPIMAGE" not in options["env"]
    assert options["cwd"] == str(tmp_path)


def test_the_installer_starts_in_update_mode(spawned, monkeypatch, tmp_path):
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "old")
    setup = tmp_path / "setup.exe"
    self_update.request_restart(self_update.PreparedUpdate(
        "1.1.0", self_update.WINDOWS_INSTALLER, str(setup), NEW_SHA))

    self_update.launch_requested()

    [(argv, options)] = spawned
    assert argv == [str(setup), "/UPDATE"]
    assert "_PYI_ARCHIVE_FILE" not in options["env"]
    assert options["cwd"] == str(tmp_path)


def test_a_failed_start_does_not_break_the_exit(monkeypatch):
    def popen(*_args, **_kwargs):
        raise OSError("blocked")

    monkeypatch.setattr(subprocess, "Popen", popen)
    self_update.request_restart(self_update.PreparedUpdate(
        "1.1.0", self_update.WINDOWS_INSTALLER, "setup.exe", NEW_SHA))
    self_update.launch_requested()
