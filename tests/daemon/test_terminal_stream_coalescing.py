"""Many tiny PTY reads do not become many replay chunks."""

from sshpilot.daemon.terminal_stream import TerminalReplayBuffer


def test_byte_at_a_time_output_is_kept_in_few_chunks():
    # ANT-2026-ZZLF11VV: two million one-byte chunks fitted the byte limit.
    buffer = TerminalReplayBuffer(max_bytes=2 * 1024 * 1024)
    for _ in range(200_000):
        buffer.append(b"x")
    assert len(buffer._chunks) <= 200_000 // 4096 + 2
    replay = buffer.replay(0, 10_000_000)
    assert b"".join(chunk for _seq, chunk in replay.chunks) == b"x" * 200_000


def test_visible_text_drops_control_characters():
    # ANT-2026-0F0P47RP: a NUL in a failure line killed the PTY reaper.
    from sshpilot.core.connection_evidence import visible_terminal_text

    assert visible_terminal_text("fatal:\x00 x\x1b y\tz\r\n") == "fatal: x y\tz\n"


def test_pty_write_refuses_another_handles_state():
    # ANT-2026-M1YMAZDK: a reused master fd number routed input to the
    # session that got it next.
    from types import SimpleNamespace

    from sshpilot.daemon.pty_runner import PtyIoManager, _PtyState

    manager = PtyIoManager.__new__(PtyIoManager)
    import threading

    manager._state_lock = threading.Lock()
    manager._input_limit = 1 << 20
    live = SimpleNamespace(master_fd=7, _master_closed=False)
    ended = SimpleNamespace(master_fd=7, _master_closed=True)
    manager._states = {7: _PtyState(live)}
    assert manager.write(ended, b"rm -rf ~\n") is False
