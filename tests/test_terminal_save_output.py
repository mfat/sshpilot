"""Save Output writes the backend buffer, reports failures, never clobbers on error.

The unit suite runs against stubbed ``gi`` modules, so ``Gio.File.replace`` is
modelled by ``_ReplaceStream``: bytes land at the destination only on a close
that is not cancelled. That matches real Gio, where a cancelled close drops
the temporary file and leaves the original in place.
"""

from types import SimpleNamespace

import pytest

import sshpilot.terminal as terminal_mod
from sshpilot.terminal import TerminalWidget


class _GLibError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


class _Cancellable:
    def __init__(self):
        self.cancelled = False

    @classmethod
    def new(cls):
        return cls()

    def cancel(self):
        self.cancelled = True


class _ReplaceStream:
    def __init__(self, path):
        self.path = path
        self.buffer = b""

    def write_all(self, data, cancellable):
        self.buffer += data

    def close(self, cancellable):
        if cancellable is not None and cancellable.cancelled:
            raise _GLibError("Operation was cancelled")
        self.path.write_bytes(self.buffer)


class _File:
    def __init__(self, path):
        self.path = path

    def replace(self, etag, make_backup, flags, cancellable):
        return _ReplaceStream(self.path)


class _Backend:
    def __init__(self, text=b"hello\n", fail=None, supported=True):
        self.text = text
        self.fail = fail
        self.supported = supported

    def supports_feature(self, feature):
        return self.supported and feature == "save_output"

    def save_contents(self, stream):
        stream.write_all(self.text, None)
        if self.fail is not None:
            raise self.fail


class _Dialog:
    """Gtk.FileDialog stand-in that 'picks' ``target`` immediately."""

    target = None
    opened = 0

    @classmethod
    def new(cls):
        return cls()

    def set_title(self, title):
        pass

    def set_initial_name(self, name):
        type(self).initial_name = name

    def save(self, parent, cancellable, callback):
        type(self).opened += 1
        callback(self, None)

    def save_finish(self, result):
        return _File(type(self).target)


@pytest.fixture
def dialog(monkeypatch):
    _Dialog.target = None
    _Dialog.opened = 0
    _Dialog.initial_name = None
    monkeypatch.setattr(terminal_mod, "Gtk", SimpleNamespace(FileDialog=_Dialog))
    monkeypatch.setattr(terminal_mod, "GLib", SimpleNamespace(Error=_GLibError))
    monkeypatch.setattr(
        terminal_mod,
        "Gio",
        SimpleNamespace(
            Cancellable=_Cancellable,
            FileCreateFlags=SimpleNamespace(NONE=0),
        ),
    )
    return _Dialog


def _widget(backend, toasts):
    return SimpleNamespace(
        backend=backend,
        connection=SimpleNamespace(nickname="web 1"),
        get_root=lambda: None,
        _show_toast=lambda message, timeout=3: toasts.append(message),
    )


def test_save_output_writes_backend_text(dialog, tmp_path):
    dialog.target = tmp_path / "out.txt"
    toasts = []

    TerminalWidget._do_save_contents(_widget(_Backend(b"line one\n"), toasts))

    assert dialog.initial_name == "web_1.txt"
    assert dialog.target.read_bytes() == b"line one\n"
    assert toasts == []


def test_failed_write_is_reported_and_keeps_the_existing_file(dialog, tmp_path):
    dialog.target = tmp_path / "out.txt"
    dialog.target.write_text("ORIGINAL\n")
    toasts = []
    backend = _Backend(b"partial", fail=RuntimeError("disk full"))

    TerminalWidget._do_save_contents(_widget(backend, toasts))

    assert dialog.target.read_text() == "ORIGINAL\n"
    assert toasts == ["Failed to save file: disk full"]


def test_failed_close_is_reported(dialog, tmp_path, monkeypatch):
    dialog.target = tmp_path / "out.txt"
    toasts = []

    def _close_fails(self, cancellable):
        raise _GLibError("No space left on device")

    monkeypatch.setattr(_ReplaceStream, "close", _close_fails)

    TerminalWidget._do_save_contents(_widget(_Backend(), toasts))

    assert toasts == ["Failed to save file: No space left on device"]


def test_unsupported_backend_opens_no_dialog(dialog, tmp_path):
    dialog.target = tmp_path / "out.txt"
    toasts = []

    TerminalWidget._do_save_contents(_widget(_Backend(supported=False), toasts))

    assert dialog.opened == 0
    assert not dialog.target.exists()
