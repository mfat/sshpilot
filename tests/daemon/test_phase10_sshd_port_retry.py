"""Unit coverage for Phase 10 nested-Docker port-bind retries."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.daemon import phase10_sshd


@pytest.mark.parametrize(
    ("detail", "expected"),
    (
        ("Bind for 127.0.0.1:35245 failed: port is already allocated", True),
        ("Error: address already in use", True),
        ("listen tcp 127.0.0.1:22: bind: address already in use", True),
        ("Unable to find image 'alpine:3.20' locally", False),
        ("no space left on device", False),
    ),
)
def test_is_port_bind_conflict(detail: str, expected: bool) -> None:
    assert phase10_sshd._is_port_bind_conflict(detail) is expected


def test_run_published_sshd_retries_on_port_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    ports = iter((11111, 22222))
    monkeypatch.setattr(phase10_sshd, "_free_port", lambda: next(ports))

    calls: list[tuple[str, ...]] = []

    def fake_run(argv, **_kwargs):
        calls.append(tuple(argv))
        cmd = argv[1]
        if cmd == "run":
            # First publish attempt collides; second succeeds.
            if any("11111:22" in part for part in argv):
                return SimpleNamespace(
                    returncode=1,
                    stdout="",
                    stderr=(
                        "docker: Error response from daemon: "
                        "Bind for 127.0.0.1:11111 failed: port is already allocated"
                    ),
                )
            return SimpleNamespace(returncode=0, stdout="cid-ok\n", stderr="")
        if cmd == "rm":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected argv: {argv!r}")

    monkeypatch.setattr(phase10_sshd.subprocess, "run", fake_run)

    container_id, port, name = phase10_sshd._run_published_sshd(
        "docker",
        boot="true",
        image="docker.io/library/alpine:3.20",
        max_attempts=3,
    )

    assert container_id == "cid-ok"
    assert port == 22222
    assert name.startswith("sshpilot-p10-")
    run_calls = [c for c in calls if len(c) > 1 and c[1] == "run"]
    assert len(run_calls) == 2
    assert any(c[1] == "rm" for c in calls)


def test_run_published_sshd_does_not_retry_non_bind_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(phase10_sshd, "_free_port", lambda: 33333)

    def fake_run(argv, **_kwargs):
        if argv[1] == "run":
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="no space left on device",
            )
        if argv[1] == "rm":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected argv: {argv!r}")

    monkeypatch.setattr(phase10_sshd.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="no space left on device"):
        phase10_sshd._run_published_sshd("docker", boot="true", max_attempts=3)
