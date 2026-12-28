"""The terminal GUI tests' own checks fail when a terminal does not work.

A fake terminal stands in for the real one and breaks in one way at a time.
"""
import hashlib
import re
from types import SimpleNamespace

import pytest

from tests.gui import _tab_proof as proof
from tests.gui._phase14_harness import Phase14EvidenceError, Phase14Harness


class _Host(Phase14Harness):
    """A harness whose terminal answers through ``reply(typed)``."""

    def __init__(self, reply):
        super().__init__(home=None)
        self.text = ""
        self.reply = reply

    def pump(self, ms=50):
        pass

    def read_visible_terminal_text(self, terminal=None):
        return self.text

    def emit_terminal_input(self, text, terminal=None):
        self.text += "$ " + text + self.reply(text)


@pytest.fixture(autouse=True)
def _short(monkeypatch):
    monkeypatch.setattr(proof, "evidence", lambda _h, _term: "")
    monkeypatch.setattr(
        proof, "wait_for_results",
        lambda *args, _wait=proof.wait_for_results, **kw: _wait(*args, **{**kw, "timeout": 0.01}),
    )


TERM = SimpleNamespace(_daemon_mode=True)


def _run(typed):
    """What a working shell prints for the result commands in ``typed``."""
    return "".join(
        f"\n{tag}_42_{token}=\n"
        for tag, token in re.findall(r"printf '\\n(\w+)_%s_(\w+)=", typed)
    )


def _tags(reply, tags=("R0", "R1", "R2", "END")):
    h, token = _Host(reply), proof.new_token()
    for tag in tags:
        h.emit_terminal_input(proof.print_result(tag, token), TERM)
    return [tag for tag, _v in proof.wait_for_results(h, TERM, token, last="END")]


def test_a_working_shell_is_accepted():
    assert _tags(_run) == ["R0", "R1", "R2", "END"]


def test_typed_text_shown_back_is_not_output():
    with pytest.raises(AssertionError, match="result 'END'"):
        _tags(lambda typed: "")


def test_output_of_an_earlier_command_does_not_count():
    h = _Host(_run)
    h.emit_terminal_input(proof.print_result("END", proof.new_token()), TERM)
    with pytest.raises(AssertionError, match="result 'END'"):
        proof.wait_for_results(h, TERM, proof.new_token(), last="END")


def test_a_lost_or_repeated_command_shows():
    assert _tags(lambda t: "" if "R1_" in t else _run(t)) == ["R0", "R2", "END"]
    assert _tags(lambda t: _run(t) * (2 if "R1_" in t else 1)) == ["R0", "R1", "R1", "R2", "END"]


@pytest.mark.parametrize("damage, whole", [
    (lambda data: data, True),
    (lambda data: data[:-1], False),
    (lambda data: data[:32], False),
    (lambda data: data[:9] + b"?" + data[10:], False),
])
def test_an_upload_must_arrive_whole(damage, whole):
    payload = "".join(f"line {n}\n" for n in range(500))

    def reply(typed):
        if "GOT_%s" not in typed:
            return _run(typed)
        [token] = re.findall(r"GOT_%s_(\w+)=", typed)
        got = damage(payload.encode())
        return f"\nGOT_42_{token}={len(got)} {hashlib.sha256(got).hexdigest()}\n"

    h = _Host(reply)
    if whole:
        proof.assert_upload_arrives_whole(h, TERM, payload)
    else:
        with pytest.raises(AssertionError, match="the host received"):
            proof.assert_upload_arrives_whole(h, TERM, payload)


class _Window:
    """A window that opens (or fails to open) a tab per ``connect_to_host``."""

    def __init__(self, open_terminal):
        self.active_terminals, self.connection_to_terminals = {}, {}
        self.attempts = 0
        self.tab_view = SimpleNamespace(get_page=lambda term: term)
        self.terminal_manager = SimpleNamespace(connect_to_host=self._connect)
        self._open = open_terminal

    def _connect(self, connection, force_new=False):
        self.attempts += 1
        term = self._open()
        if term is not None:
            self.connection_to_terminals.setdefault(connection, []).append(term)
            self.active_terminals[connection] = term


def _harness(window):
    h = _Host(lambda _t: "")
    h.gui = SimpleNamespace(window=window)
    h.openssh = SimpleNamespace(password="x")
    h.start_auth_helper = lambda **_kw: None
    return h


def test_another_hosts_terminal_is_never_returned():
    window = _Window(lambda: None)
    window.connection_to_terminals["A"] = [SimpleNamespace(_daemon_mode=True)]
    h = _harness(window)
    assert h.find_terminal_widget("B") is None
    with pytest.raises(Phase14EvidenceError, match="new terminal for the connection"):
        h.open_terminal("B", timeout=0.01)
    with pytest.raises(Phase14EvidenceError, match="new terminal for the connection"):
        h.open_terminal("A", timeout=0.01)  # the one already open is not new


def test_a_failed_login_is_reported_after_one_attempt():
    from sshpilot.terminal_session_controller import TerminalSessionState

    failed = SimpleNamespace(
        _daemon_mode=True,
        _daemon_controller=SimpleNamespace(
            state=TerminalSessionState.FAILED, tab_state=SimpleNamespace(session_id="s1")),
    )
    window = _Window(lambda: failed)
    with pytest.raises(Phase14EvidenceError, match="session ended.*s1"):
        _harness(window).connect_terminal("A")
    assert window.attempts == 1


def test_an_error_while_waiting_is_raised_at_once():
    with pytest.raises(ZeroDivisionError):
        _harness(None).pump_until(lambda: 1 / 0, timeout=60)
