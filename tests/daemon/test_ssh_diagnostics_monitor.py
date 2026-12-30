"""Tests for the SSH diagnostic file monitors (inotify and polling)."""

from __future__ import annotations

import os
import threading

import pytest

from sshpilot.daemon.ssh_diagnostics_monitor import (
    PollingDiagnosticsMonitor,
    SshDiagnosticsMonitor,
    inotify_available,
)
from tests.waiting import wait_until

not_on_windows = pytest.mark.skipif(
    os.name == "nt", reason="ssh does not share its log on Windows")
needs_inotify = pytest.mark.skipif(
    not inotify_available(),
    reason="inotify is unavailable on this platform",
)


@pytest.fixture(params=[
    pytest.param(SshDiagnosticsMonitor, marks=needs_inotify, id="inotify"),
    pytest.param(PollingDiagnosticsMonitor, id="polling", marks=not_on_windows),
])
def monitor(request):
    instance = request.param()
    yield instance
    instance.close()


@pytest.fixture()
def diagnostic_file(tmp_path):
    path = tmp_path / "session.log"
    path.write_bytes(b"")
    return str(path)


def _handled(monitor, tmp_path):
    """Return once the monitor's thread has done everything asked so far: it
    takes requests in order, and ``register`` waits for its own answer."""
    after = tmp_path / "after.log"
    after.write_bytes(b"")
    assert monitor.register("after", str(after), lambda _data: None)


def test_pre_existing_content_is_delivered_at_register(monitor, diagnostic_file):
    with open(diagnostic_file, "ab") as handle:
        handle.write(b'debug1: Authenticated to host ([::1]:22) using "publickey".\n')
    received = []
    monitor.register("session-a", diagnostic_file, received.append)
    assert wait_until(lambda: received != [])
    assert b"Authenticated to host" in received[0]


def test_appended_writes_are_delivered_incrementally(monitor, diagnostic_file):
    received = []
    monitor.register("session-a", diagnostic_file, received.append)
    with open(diagnostic_file, "ab") as handle:
        handle.write(b"debug1: Connecting to host port 22.\n")
    assert wait_until(lambda: len(received) == 1)
    with open(diagnostic_file, "ab") as handle:
        handle.write(b"debug1: Next authentication method: password\n")
    assert wait_until(lambda: len(received) == 2)
    assert received[1].startswith(b"debug1: Next authentication")


def test_coalesced_burst_writes_are_not_lost(monitor, diagnostic_file):
    received = []
    monitor.register("session-a", diagnostic_file, received.append)
    payload = b"".join(
        b"debug1: line %d\n" % index for index in range(200)
    )
    with open(diagnostic_file, "ab") as handle:
        handle.write(payload)
    assert wait_until(lambda: b"".join(received) == payload)


def test_catching_up_delivers_what_was_written_before(monitor, diagnostic_file):
    received, go_on = [], threading.Event()
    monitor.register("session-a", diagnostic_file,
                     lambda data: (go_on.wait(60), received.append(data)))
    with open(diagnostic_file, "ab", buffering=0) as handle:
        handle.write(b"one\n")
        threading.Timer(0.2, go_on.set).start()     # the reader is behind
        handle.write(b"two\n")
    monitor.catch_up("session-a")
    assert b"".join(received) == b"one\ntwo\n"
    monitor.catch_up("nobody")


def test_unregister_drains_pending_writes_to_eof(monitor, diagnostic_file):
    received = []
    monitor.register("session-a", diagnostic_file, received.append)
    with open(diagnostic_file, "ab") as handle:
        handle.write(b"ssh: connect to host x port 22: Connection refused\n")
    # Race the final write against unregister: the drain must deliver it.
    monitor.unregister("session-a")
    assert wait_until(lambda: b"".join(received).endswith(b"Connection refused\n"))


def test_unregister_unlinks_verified_regular_file(monitor, diagnostic_file):
    monitor.register("session-a", diagnostic_file, lambda _data: None)
    monitor.unregister("session-a", unlink_path=diagnostic_file)
    assert wait_until(lambda: not os.path.exists(diagnostic_file))


def test_unregister_refuses_to_unlink_a_swapped_symlink(
    monitor, diagnostic_file, tmp_path
):
    monitor.register("session-a", diagnostic_file, lambda _data: None)
    os.unlink(diagnostic_file)
    target = tmp_path / "target.log"
    target.write_text("precious data")
    os.symlink(str(target), diagnostic_file)
    monitor.unregister("session-a", unlink_path=diagnostic_file)
    _handled(monitor, tmp_path)
    assert os.path.islink(diagnostic_file)
    assert target.read_text() == "precious data"


def test_multiple_sessions_are_independent(monitor, diagnostic_file, tmp_path):
    second = tmp_path / "second.log"
    second.write_bytes(b"")
    first_chunks = []
    second_chunks = []
    monitor.register("session-a", diagnostic_file, first_chunks.append)
    monitor.register("session-b", str(second), second_chunks.append)
    with open(diagnostic_file, "ab") as handle:
        handle.write(b"A\n")
    with open(second, "ab") as handle:
        handle.write(b"B\n")
    assert wait_until(lambda: first_chunks == [b"A\n"] and second_chunks == [b"B\n"])
    monitor.unregister("session-a")
    with open(second, "ab") as handle:
        handle.write(b"B2\n")
    assert wait_until(lambda: second_chunks == [b"B\n", b"B2\n"])
    monitor.unregister("session-b")


def test_file_removed_externally_is_tolerated(monitor, diagnostic_file, tmp_path):
    received = []
    monitor.register("session-a", diagnostic_file, received.append)
    os.unlink(diagnostic_file)
    # Removing the file unregisters the watch; a later explicit unregister is
    # a safe no-op and must not raise.
    monitor.unregister("session-a", unlink_path=diagnostic_file)
    _handled(monitor, tmp_path)
    assert not os.path.exists(diagnostic_file)


def test_register_reports_armed_with_bool(monitor, diagnostic_file):
    assert monitor.register("session-ok", diagnostic_file, lambda _data: None) is True
    monitor.unregister("session-ok")


@pytest.mark.parametrize(
    "monitor", [pytest.param(SshDiagnosticsMonitor, marks=needs_inotify)], indirect=True)
def test_register_reports_failure_when_watch_cannot_be_added(
    monitor, diagnostic_file, monkeypatch
):
    class _BrokenLibc:
        def inotify_add_watch(self, *args):
            return -1

    monkeypatch.setattr(
        "sshpilot.daemon.ssh_diagnostics_monitor._INOTIFY_LIBC",
        _BrokenLibc(),
    )
    assert monitor.register("session-bad", diagnostic_file, lambda _data: None) is False


def test_register_reports_failure_when_command_submission_fails(
    monitor, diagnostic_file, monkeypatch
):
    def _boom(*args, **kwargs):
        raise RuntimeError("diagnostics monitor is closed")

    monkeypatch.setattr(monitor, "_submit", _boom)
    assert monitor.register("session-bad", diagnostic_file, lambda _data: None) is False


def test_session_log_is_emptied_past_its_cap(tmp_path, monkeypatch):
    # ANT-2026-CH0RSC0G: a server could fill XDG_RUNTIME_DIR through it.
    import os

    from sshpilot.daemon import ssh_diagnostics_monitor as mon

    monkeypatch.setattr(mon, "_MAX_LOG_BYTES", 1000)
    path = tmp_path / "session.log"
    writer = open(path, "ab")
    fd = os.open(path, os.O_RDONLY)
    seen = []
    state = mon._WatchState(str(path), fd, seen.append)
    try:
        writer.write(b"x" * 5000)
        writer.flush()
        state.drain()
        assert os.path.getsize(path) == 0
        writer.write(b"after\n")
        writer.flush()
        state.drain()
        assert b"".join(seen).endswith(b"after\n")
    finally:
        writer.close()
        os.close(fd)
