"""Prove a terminal tab in the real window runs a live shell.

Shared by the protocol, SSH and local-terminal GUI tests. The marker only
appears once a shell has evaluated ``$((6*7))``, so typed text echoed back by a
dead target cannot pass, and the screen is read through the tab's own backend,
so the proof holds for every terminal backend, not only VTE.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path

COMMAND = "printf 'SHELL_%s_OK\\n' $((6*7))\n"
MARKER = "SHELL_42_OK"
UNKNOWN_TERM = "sshpilot-unknown-term"

#: Control sequences (CSI, OSC, two-byte escapes): xterm.js reports the raw
#: stream it was fed, where a prompt can end in a cursor query.
_CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")


def new_token() -> str:
    """Different for every command, so older output cannot answer for it."""
    return secrets.token_hex(4)


def print_result(tag: str, token: str, value: str = "") -> str:
    """A command that prints ``tag``'s result line on a line of its own.

    The typed command never contains the line: the shell works out the 42.
    ``value`` is shell text, for example ``$(wc -c < file)``.
    """
    return f"printf '\\n{tag}_%s_{token}=%s\\n' $((6*7)) \"{value}\"\n"


def results(text: str, token: str) -> list[tuple[str, str]]:
    """``(tag, value)`` of every result line printed for ``token``, in order."""
    return re.findall(rf"^(\w+)_42_{token}=(.*?)[ \r]*$", text, flags=re.M)


def wait_for_results(h, term, token: str, *, last: str, timeout: float = 30.0):
    """All results for ``token`` once the one tagged ``last`` is there."""
    from tests.gui._phase14_harness import Phase14EvidenceError

    found: list[tuple[str, str]] = []

    def _done():
        found[:] = results(_CONTROL.sub("", terminal_text(h, term)), token)
        return any(tag == last for tag, _value in found)

    try:
        h.pump_until(_done, timeout=timeout, label=f"result {last!r}")
    except Phase14EvidenceError as error:
        raise AssertionError(f"{error}; found {found}; {evidence(h, term)}") from error
    return list(found)


def assert_upload_arrives_whole(h, term, payload: str) -> None:
    """Send ``payload`` to a program on the host; compare what it received."""
    data = payload.encode("utf-8")
    token = new_token()
    type_into(h, term, "stty -echo; f=$(mktemp); "
              + print_result("READY", token).rstrip("\n") + '; cat > "$f"\n')
    wait_for_results(h, term, token, last="READY")
    type_into(h, term, payload)
    type_into(h, term, "\x04")
    type_into(h, term, "stty echo\n" + print_result(
        "GOT", token, "$(wc -c < $f | tr -d ' ') $(sha256sum < $f | cut -c1-64)"))
    type_into(h, term, 'rm -f "$f"\n')
    got = dict(wait_for_results(h, term, token, last="GOT"))["GOT"]
    assert got == f"{len(data)} {hashlib.sha256(data).hexdigest()}", (
        f"sent {len(data)} bytes, the host received {got!r}"
    )


def terminal_text(h, term) -> str:
    return h.read_visible_terminal_text(term) or ""


def child_processes() -> str:
    """This test's descendant processes, to show where a launch hangs."""
    parents: dict[int, int] = {}
    commands: dict[int, str] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text()
            cmdline = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        parents[int(entry.name)] = int(stat.rsplit(")", 1)[1].split()[1])
        commands[int(entry.name)] = cmdline.strip()
    found, todo = [], [os.getpid()]
    while todo:
        pid = todo.pop()
        children = [child for child, parent in parents.items() if parent == pid]
        found += children
        todo += children
    return "; ".join(f"{pid}: {commands[pid][:200]}" for pid in sorted(found)) or "none"


def ssh_logs(*, files: int = 2, lines: int = 25) -> str:
    """The end of the newest ssh debug logs (``-E``) the daemon kept.

    They live under the test's runtime folder, which CI throws away: without
    them a session that connects and then shows nothing says nothing.
    """
    root = Path(os.environ.get("XDG_RUNTIME_DIR") or "/nonexistent") / "sshpilot" / "diagnostics"
    try:
        found = sorted(
            (path for path in root.rglob("*") if path.is_file()),
            key=lambda path: path.stat().st_mtime,
        )[-files:]
    except OSError:
        return "none"
    parts = []
    for path in found:
        try:
            tail = path.read_text(errors="replace").splitlines()[-lines:]
        except OSError as exc:
            tail = [f"unreadable: {exc}"]
        parts.append(f"[{path.name}] " + " | ".join(tail))
    return "; ".join(parts) or "none"


def session_state(h, term) -> str:
    """The tab's view of its session next to the daemon's.

    ``expected`` is the output the tab has taken in; ``live`` is what the
    daemon holds. Output the daemon has and the tab never took points at the
    window; no output at all points at the session itself. The first output
    bytes follow, control codes visible: a session that shows nothing may
    still have said something.
    """
    ctrl = getattr(term, "_daemon_controller", None)
    tab = getattr(ctrl, "tab_state", None) if ctrl else None
    if tab is None:
        return "no tab state"
    found = (
        f"tab state={getattr(tab, 'state', None)} running={tab.session_running} "
        f"input_owner={tab.input_owner} attachment={tab.attachment_id} "
        f"expected={tab.expected_sequence}"
    )
    socket = getattr(h, "daemon_socket", None)
    if tab.session_id is None or socket is None:
        return found
    # A viewer of its own: a replay to the test's client would also land in
    # the tab under test. A replay sends the bytes as terminal frames, not
    # in its answer.
    import secrets
    import threading
    import time

    from sshpilot.api import DaemonClient
    from sshpilot.api.models.sessions import AttachSessionRequest, DetachSessionRequest

    received: list[bytes] = []
    lock = threading.Lock()

    def _take(output) -> None:
        with lock:
            received.append(output.data)

    viewer = None
    try:
        # Inside the guard: the constructor connects at once, and a daemon
        # that has exited must not replace the failure being explained.
        viewer = DaemonClient(
            socket_path=socket,
            client_id=f"client:phase14-evidence-{secrets.token_hex(2)}",
            timeout=10,
        )
        subscription = viewer.subscribe_terminal(tab.session_id, _take)
        attached = viewer.attach_session(
            AttachSessionRequest(session_id=tab.session_id, request_input=False, from_sequence=0)
        )
        from sshpilot.api.models.terminal import ReplayRequest

        replayed = viewer.replay_terminal(
            ReplayRequest(
                session_id=tab.session_id,
                attachment_id=attached.attachment.id,
                after_sequence=attached.available_start,
                max_bytes=4096,
            )
        )
        # What this replay sends, not the whole retained range.
        wanted = replayed.next_sequence - replayed.first_sequence
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            with lock:
                if sum(map(len, received)) >= wanted:
                    break
            time.sleep(0.05)
        with lock:
            data = b"".join(received)
        found += (
            f"; daemon session={attached.session.state} live={attached.live_sequence} "
            f"available_start={attached.available_start} eof={attached.eof}"
            f"; output bytes {data[:300]!r}"
        )
        subscription.close()
        viewer.detach_session(
            DetachSessionRequest(session_id=tab.session_id, attachment_id=attached.attachment.id)
        )
    except Exception as exc:
        found += f"; daemon view failed: {exc!r}"
    finally:
        if viewer is not None:
            try:
                viewer.close()
            except Exception:
                pass
    return found


def evidence(h, term) -> str:
    backend = getattr(term, "get_backend_name", lambda: "?")()
    session = (
        f"daemon_mode={getattr(term, '_daemon_mode', None)} "
        f"connected={getattr(term, 'is_connected', None)} "
        f"overlay={getattr(term, '_overlay_mode', None)}"
    )
    return (
        f"backend {backend}; tab {session}; {session_state(h, term)}; "
        f"terminal shows {terminal_text(h, term)[-400:]!r}; "
        f"ssh log: {ssh_logs()}; "
        f"processes: {child_processes()}"
    )


def wait_for(h, term, marker: str, *, timeout: float = 30.0) -> str:
    from tests.gui._phase14_harness import Phase14EvidenceError

    try:
        return h.wait_for_marker(marker, terminal=term, timeout=timeout)
    except Phase14EvidenceError as error:
        raise AssertionError(f"{error}; {evidence(h, term)}") from error


def type_into(h, term, text: str) -> None:
    """Type ``text`` as the keyboard would: through the tab, to its session."""
    if getattr(term, "_daemon_mode", False):
        h.emit_terminal_input(text, term)
    else:
        term.feed_child_data(text.encode("utf-8"))


def wait_for_prompt(h, term, *, timeout: float) -> None:
    """Type only once the shell shows a prompt, as a person would.

    Clients such as ``docker exec -it`` switch their terminal to raw mode
    with a flush once attached, which discards anything typed before.
    """

    def _prompt():
        text = _CONTROL.sub("", terminal_text(h, term))
        lines = [line.rstrip() for line in text.splitlines() if line.strip()]
        return bool(lines) and lines[-1][-1:] in ("$", "#", ">", "%")

    try:
        try:
            h.pump_until(_prompt, timeout=10.0, label="shell prompt")
        except AssertionError:
            # A serial console prints nothing until it is poked: its first
            # prompt went out before the client opened the line.
            type_into(h, term, "\n")
            h.pump_until(_prompt, timeout=timeout, label="shell prompt after Enter")
    except AssertionError as error:
        raise AssertionError(f"{error}; {evidence(h, term)}") from error


def assert_veil_lifted(h, term) -> None:
    """Nothing may still cover a terminal whose session answers (#1432)."""
    h.pump_until(
        lambda: getattr(term, "_overlay_mode", None) == "none",
        timeout=10.0,
        label=f"Connecting veil lifted (mode={getattr(term, '_overlay_mode', None)!r})",
    )
    assert not term.connecting_bg.get_visible()
    assert not term.connecting_box.get_visible()


def open_tab(h, connection):
    """Open ``connection`` from the window, as a double-click does."""
    return h.open_terminal(connection)


def prove_session_shell(h, term, *, label: str, timeout: float = 60.0) -> str:
    """Wait for the tab's daemon session, then run the marker command in it."""
    h.pump_until(
        lambda: bool(getattr(term, "is_connected", False)),
        timeout=timeout,
        label=f"{label} tab connected",
    )
    try:
        h.ensure_input_ready(term, timeout=20.0)
    except AssertionError as error:
        raise AssertionError(f"{error}; {evidence(h, term)}") from error
    wait_for_prompt(h, term, timeout=timeout)
    type_into(h, term, COMMAND)
    text = wait_for(h, term, MARKER, timeout=timeout)
    assert MARKER in text
    assert_veil_lifted(h, term)
    return text


def open_and_prove_shell(h, connection, *, monkeypatch, timeout: float = 60.0):
    """Open the tab from the window and prove a live shell sits behind it.

    The daemon spawns clients with its own environment, so the test starts
    with a ``TERM`` no terminfo database knows: Mosh refuses to start with
    one (#1432), and the far side must see the terminal sshPilot provides.
    """
    monkeypatch.setenv("TERM", UNKNOWN_TERM)
    term = open_tab(h, connection)
    prove_session_shell(
        h, term, label=str(getattr(connection, "protocol", "ssh")), timeout=timeout
    )
    return term
