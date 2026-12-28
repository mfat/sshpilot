"""Phase 14 production GTK terminal integration (real VTE + TerminalManager).

These tests exercise the user path:
MainWindow → TerminalManager.connect_to_host → daemon route → TerminalWidget
→ VTE feed/input/resize. They must not use GI stubs or disable VTE.
"""

from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui

Gtk, Adw, Gio, GLib = requires_gui()

try:
    import gi

    gi.require_version("Vte", "3.91")
    from gi.repository import Vte  # noqa: F401
except Exception as error:  # pragma: no cover
    pytest.skip(f"VTE unavailable: {error}", allow_module_level=True)

from tests.gui._tab_proof import (
    assert_upload_arrives_whole,
    new_token,
    print_result,
    wait_for,
    wait_for_results,
)

pytestmark = pytest.mark.gui


def test_connect_via_terminal_manager_daemon_route(phase14_harness):
    h = phase14_harness
    conn = h.add_password_connection("P14Connect")
    term = h.connect_terminal(conn)
    evidence = h.terminal_evidence(term)
    assert evidence["gtk_connected"] is True, evidence
    assert evidence["terminal_widget_attached"] is True, evidence
    assert evidence["daemon_mode"] is True, evidence
    assert evidence["session_id"], evidence
    assert evidence["attachment_id"], evidence
    assert evidence["legacy_open_calls"] == [], evidence
    assert evidence["has_process_pid"] is False, evidence
    assert not evidence["critical_warnings"], evidence


def test_terminal_output_visible_in_vte(phase14_harness):
    h = phase14_harness
    term = h.connect_terminal(h.add_password_connection("P14Out"))
    token = new_token()
    h.emit_terminal_input(print_result("OUT", token), term)
    assert wait_for_results(h, term, token, last="OUT") == [("OUT", "")]
    evidence = h.terminal_evidence(term)
    assert evidence["gtk_connected"] is True, evidence


def test_terminal_input_verified(phase14_harness):
    h = phase14_harness
    term = h.connect_terminal(h.add_password_connection("P14In"))

    # UTF-8 in: the bytes the host received. Out: typed as octal, shown as text.
    token = new_token()
    h.emit_terminal_input(
        print_result("UTF8", token, "$(printf 'café-π' | od -An -tx1 | tr -d ' \\n')"), term)
    assert wait_for_results(h, term, token, last="UTF8") == [
        ("UTF8", "café-π".encode().hex())]
    h.emit_terminal_input(f"printf 'caf\\303\\251-\\317\\200-{token}\\n'\n", term)
    wait_for(h, term, f"café-π-{token}")

    # Typed without waiting: each runs once, in order.
    token = new_token()
    for tag in ("R0", "R1", "R2", "END"):
        h.emit_terminal_input(print_result(tag, token), term)
    assert [tag for tag, _value in wait_for_results(h, term, token, last="END")] == [
        "R0", "R1", "R2", "END"]

    # Every line differs, so a lost or repeated piece changes the digest.
    payload = "".join(f"{n:04d} {'abcdefghij' * 4} {n * 7919:08d}\n" for n in range(100))[:3999] + "\n"
    assert len(payload) == 4000
    assert_upload_arrives_whole(h, term, payload)
    evidence = h.terminal_evidence(term)
    assert evidence["gtk_connected"] is True, evidence


def test_each_tab_is_its_own_and_a_closed_host_has_none(phase14_harness):
    h = phase14_harness
    first_host = h.add_password_connection("P14TabA")
    other_host = h.add_password_connection("P14TabB")
    first = h.connect_terminal(first_host)
    second = h.connect_terminal(first_host)
    assert first is not second
    assert h.terminals_of(first_host) == [first, second]
    assert h.find_terminal_widget(other_host) is None


def test_terminal_resize_verified(phase14_harness):
    h = phase14_harness
    conn = h.add_password_connection("P14Resize")
    term = h.connect_terminal(conn)
    vte = h.find_vte_widget(term)
    assert vte is not None
    initial_rows = max(1, int(vte.get_row_count() or 24))
    initial_cols = max(1, int(vte.get_column_count() or 80))

    h.resize_terminal(40, 100, term)
    h.pump(200)
    text = h.verify_daemon_resize(40, 100, term)
    final_rows = max(1, int(vte.get_row_count() or 0))
    final_cols = max(1, int(vte.get_column_count() or 0))

    evidence = h.terminal_evidence(term)
    evidence["terminal_resize_verified"] = "40 100" in text
    evidence["initial_size"] = f"{initial_rows}x{initial_cols}"
    evidence["final_size"] = f"{final_rows}x{final_cols}"
    evidence["stty_size"] = "40 100"
    assert evidence["terminal_resize_verified"] is True, evidence
    assert evidence["gtk_connected"] is True, evidence
