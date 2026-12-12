"""Recursive small-file uploads pipeline control-plane RTTs.

Drives TransferRuntime against a real OpenSSH sftp-server and counts the round
trips: a serial per-file transfer needs hundreds, the pipelined one a handful
per directory level and file window.
"""

from __future__ import annotations

import os
import shutil

import pytest

from sshpilot.api.models.common import ClientId, ConnectionId
from sshpilot.api.models.transfers import (
    StartTransferRequest,
    TransferConflictPolicy,
    TransferDirection,
    TransferState,
)
from sshpilot.daemon.transfer_runtime import TransferRuntime
from tests.sftp_round_trips import RoundTripSession
from tests.daemon.test_transfer_runtime import (
    _make_ready_sftp_service,
    _wait_for_terminal_state,
)

_SFTP_SERVER = next(
    (
        path
        for path in (
            "/usr/lib/openssh/sftp-server",
            "/usr/libexec/openssh/sftp-server",
            "/usr/lib/ssh/sftp-server",
            "/usr/libexec/sftp-server",
        )
        if os.access(path, os.X_OK)
    ),
    shutil.which("sftp-server"),
)

pytestmark = pytest.mark.skipif(_SFTP_SERVER is None, reason="OpenSSH sftp-server not installed")

_OWNER = ClientId("client:owner")


def _run(monkeypatch, *, direction, remote_path, local_path,
         policy=TransferConflictPolicy.OVERWRITE):
    """Run a recursive transfer; ``(summary, round trips it took)``.

    Counted, not timed (see tests/sftp_round_trips.py): what is under test is
    that requests share round trips, which no machine's speed changes.
    """
    with RoundTripSession(_SFTP_SERVER, monkeypatch) as link:
        sftp_runtime, service_id, _ = _make_ready_sftp_service(_OWNER, link.client)
        runtime = TransferRuntime(sftp_runtime)
        prepared = runtime.prepare_start_transfer(
            StartTransferRequest(
                connection_id=ConnectionId("demo"),
                sftp_service_id=service_id,
                direction=direction,
                remote_path=str(remote_path),
                local_path=str(local_path),
                conflict_policy=policy,
                recursive=True,
            ),
            client_id=_OWNER,
        )
        runtime.run_transfer(prepared.id)
        summary = _wait_for_terminal_state(runtime, prepared.id, timeout=120.0)
        return summary, link.round_trips


def test_recursive_small_file_upload_pipelines_over_rtt(tmp_path, monkeypatch):
    local_root = tmp_path / "src"
    local_root.mkdir()
    sub = local_root / "sub"
    sub.mkdir()
    payloads = {}
    for index in range(40):
        path = sub / f"f{index:03d}.bin"
        data = os.urandom(256)
        path.write_bytes(data)
        payloads[path.name] = data
    remote_root = tmp_path / "dst"

    summary, round_trips = _run(
        monkeypatch,
        direction=TransferDirection.UPLOAD,
        remote_path=remote_root,
        local_path=local_root,
    )

    assert summary.state is TransferState.COMPLETED, summary
    for name, data in payloads.items():
        assert (remote_root / "sub" / name).read_bytes() == data
    # Serial: 40 files × ~6 round trips ≈ 240.
    assert round_trips < 20, f"recursive upload took {round_trips} round trips"


def _make_tree(root, *, dirs=10, files_per_dir=8):
    payloads = {}
    for d in range(dirs):
        sub = root / f"d{d:02d}" / "inner"
        sub.mkdir(parents=True)
        for f in range(files_per_dir):
            path = sub / f"f{f}.bin"
            data = os.urandom(100 + f)
            path.write_bytes(data)
            os.utime(path, (1_600_000_000, 1_600_000_000 + f))
            payloads[path.relative_to(root)] = data
    return payloads


def test_recursive_download_of_small_files_pipelines_over_rtt(tmp_path, monkeypatch):
    remote_root = tmp_path / "remote"
    payloads = _make_tree(remote_root)
    target = remote_root / "d00" / "inner" / "f0.bin"
    (remote_root / "link.bin").symlink_to(target)
    os.chmod(target, 0o640)
    local_root = tmp_path / "local"

    summary, round_trips = _run(
        monkeypatch,
        direction=TransferDirection.DOWNLOAD,
        remote_path=remote_root,
        local_path=local_root,
    )

    assert summary.state is TransferState.COMPLETED, summary
    for rel, data in payloads.items():
        local = local_root / rel
        assert local.read_bytes() == data
        assert int(local.stat().st_mtime) == int((remote_root / rel).stat().st_mtime)
    # A symlinked file is downloaded by content with its target's metadata.
    link = local_root / "link.bin"
    assert not link.is_symlink()
    assert link.read_bytes() == target.read_bytes()
    assert int(link.stat().st_mtime) == int(target.stat().st_mtime)
    assert not [p for p in local_root.rglob(".sshpilot-tmp-*")]
    # Serial: 21 dirs × 3 + 81 files × 5 ≈ 470 RTTs. Pipelined: a few per
    # directory level plus a few per file window.
    assert round_trips < 30, f"recursive download took {round_trips} round trips"


def test_recursive_upload_creates_directories_per_level(tmp_path, monkeypatch):
    local_root = tmp_path / "local"
    local_root.mkdir()
    for d in range(30):
        (local_root / f"d{d:02d}" / "a" / "b").mkdir(parents=True)
    (local_root / "d00" / "a" / "b" / "f").write_bytes(b"x")
    remote_root = tmp_path / "remote"

    summary, round_trips = _run(
        monkeypatch,
        direction=TransferDirection.UPLOAD,
        remote_path=remote_root,
        local_path=local_root,
    )

    assert summary.state is TransferState.COMPLETED, summary
    for d in range(30):
        assert (remote_root / f"d{d:02d}" / "a" / "b").is_dir()
    assert (remote_root / "d00" / "a" / "b" / "f").read_bytes() == b"x"
    # Serial: 91 dirs × 2 RTTs ≈ 180. Per level: 4 levels × 2 + one file.
    assert round_trips < 20, f"directory creation took {round_trips} round trips"


def test_recursive_upload_rejects_a_file_blocking_a_directory(tmp_path, monkeypatch):
    local_root = tmp_path / "local"
    (local_root / "sub").mkdir(parents=True)
    remote_root = tmp_path / "remote"
    remote_root.mkdir()
    (remote_root / "sub").write_bytes(b"not a dir")

    summary, _ = _run(
        monkeypatch,
        direction=TransferDirection.UPLOAD,
        remote_path=remote_root,
        local_path=local_root,
    )

    assert summary.state is TransferState.FAILED, summary
    assert (remote_root / "sub").read_bytes() == b"not a dir"


def test_recursive_download_rename_policy_keeps_every_file(tmp_path, monkeypatch):
    remote_root = tmp_path / "remote"
    remote_root.mkdir()
    (remote_root / "a.txt").write_bytes(b"remote a")
    (remote_root / "a (1).txt").write_bytes(b"remote a1")
    local_root = tmp_path / "local"
    local_root.mkdir()
    (local_root / "a.txt").write_bytes(b"local a")

    summary, _ = _run(
        monkeypatch,
        direction=TransferDirection.DOWNLOAD,
        remote_path=remote_root,
        local_path=local_root,
        policy=TransferConflictPolicy.RENAME,
    )

    assert summary.state is TransferState.COMPLETED, summary
    contents = sorted(p.read_bytes() for p in local_root.iterdir())
    assert contents == [b"local a", b"remote a", b"remote a1"]
