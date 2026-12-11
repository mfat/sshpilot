"""Shared askpass log path used by classic helper and daemon broker."""

from __future__ import annotations

from sshpilot import askpass_utils


def test_append_askpass_log_writes_shared_file(tmp_path, monkeypatch):
    monkeypatch.setenv("SSHPILOT_ASKPASS_LOG_DIR", str(tmp_path))
    askpass_utils._ASKPASS_LOG_PATH = None

    askpass_utils.append_askpass_log("ASKPASS: unit-test line")

    path = askpass_utils.get_askpass_log_path()
    assert path == str(tmp_path / "sshpilot-askpass.log")
    assert "ASKPASS: unit-test line" in (tmp_path / "sshpilot-askpass.log").read_text(
        encoding="utf-8"
    )


def test_append_askpass_log_swallows_io_errors(monkeypatch):
    monkeypatch.setattr(
        askpass_utils,
        "get_askpass_log_path",
        lambda: "/no/such/dir/sshpilot-askpass.log",
    )
    askpass_utils.append_askpass_log("ASKPASS: should not raise")


def test_a_fifo_at_the_log_path_never_blocks(tmp_path, monkeypatch):
    # ANT-2026-X5VRYSWR: another user's FIFO at the shared log name hung
    # every launch that wrote to it.
    import os

    from sshpilot import askpass_utils

    if not hasattr(os, "mkfifo"):
        return
    fifo = tmp_path / "sshpilot-askpass.log"
    os.mkfifo(fifo)
    monkeypatch.setattr(askpass_utils, "_ASKPASS_LOG_PATH", str(fifo))
    askpass_utils.append_askpass_log("hello")          # returns, no hang
    assert askpass_utils.read_new_askpass_log_lines(include_existing=True) == []
