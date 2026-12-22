"""Server file names that would leave the chosen folder are not downloaded."""

import pathlib
from types import SimpleNamespace

import pytest

from sshpilot.platform import fs

_ESCAPES = ["..\\..\\evil.bat", "C:\\x", "\\\\srv\\share\\x", "D:x", "a:stream"]


@pytest.mark.parametrize("name", _ESCAPES)
def test_windows_refuses_names_that_leave_the_folder(monkeypatch, name):
    monkeypatch.setattr(fs.sys, "platform", "win32")
    assert not fs.is_safe_local_name(name)
    assert fs.is_safe_local_name("notes (1).txt")


def test_backslash_and_colon_are_ordinary_elsewhere(monkeypatch):
    monkeypatch.setattr(fs.sys, "platform", "linux")
    assert all(fs.is_safe_local_name(name) for name in _ESCAPES)
    assert not any(fs.is_safe_local_name(name) for name in ("", ".", "..", "a/b", "a\0"))


def _refuse(monkeypatch, module):
    monkeypatch.setattr(module, "is_safe_local_name", lambda name: "\\" not in name)


def test_download_and_paste_leave_unsafe_names_out(load_file_manager_window, monkeypatch, tmp_path):
    module = load_file_manager_window()
    _refuse(monkeypatch, module)
    checked, toasts = [], []
    window = SimpleNamespace(
        _is_local_pane=lambda pane: False,
        _local_pane=lambda: None,
        _check_file_conflicts=lambda files, *a, **k: checked.append(files),
    )
    pane = SimpleNamespace(show_toast=lambda text, *a, **k: toasts.append(text))
    entries = [module.FileEntry(n, False, 0, 0) for n in ("ok.txt", "..\\evil")]

    def download(chosen):
        module.FileManagerWindow._op_download(
            window, pane,
            {"entries": chosen, "directory": "/r", "destination": pathlib.Path(tmp_path)},
            None,
        )

    download(entries)
    assert checked == [[("/r/ok.txt", str(tmp_path / "ok.txt"))]]
    assert len(toasts) == 1
    download(entries[1:])
    assert len(checked) == 1 and len(toasts) == 2


def test_drag_download_leaves_unsafe_names_out(load_file_manager_window, monkeypatch, tmp_path):
    module = load_file_manager_window()
    from sshpilot.file_manager import pane as pane_module

    _refuse(monkeypatch, pane_module)
    window_class = type("Window", (), {})
    monkeypatch.setattr(module, "FileManagerWindow", window_class)
    checked, toasts = [], []
    window = window_class()
    window._check_file_conflicts = lambda files, *a, **k: checked.append(files)
    target = module.FilePane.__new__(module.FilePane)
    target._current_path = str(tmp_path)
    target._get_file_manager_window = lambda: window
    target.show_toast = lambda text, *a, **k: toasts.append(text)
    items = [
        (f"/r/{n}", module.FileEntry(n, False, 0, 0)) for n in ("ok.txt", "..\\evil")
    ]
    target._handle_download_from_drag(items)
    assert checked == [[("/r/ok.txt", str(tmp_path / "ok.txt"))]]
    assert len(toasts) == 1
