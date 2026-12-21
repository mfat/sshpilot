"""The split view's bottom strip: Broadcast reaches this tab's panes only, and
Snippets work from the strip and inside the command field.

Opt-in: scripts/run-gui-tests.sh tests/gui/test_split_broadcast_bar.py
"""

from __future__ import annotations

import pytest

from tests._gui_harness import requires_gui
from tests.gui._tab_proof import terminal_text, wait_for

Gtk, Adw, Gio, GLib = requires_gui()

pytestmark = pytest.mark.gui


def _panes_ready(h, svt, count):
    from sshpilot.split_broadcast_bar import broadcast_targets

    h.start_auth_helper(submit_password=h.openssh.password)
    h.pump_until(
        lambda: len(broadcast_targets(svt.get_all_terminals())) == count,
        timeout=60.0, label=f"{count} panes connected",
    )
    for terminal in svt.get_all_terminals():
        h.ensure_input_ready(terminal)


def test_broadcast_reaches_only_the_panes_of_its_tab(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    connection = h.add_password_connection("SplitCast")
    other_tab = h.connect_terminal(connection)

    svt = win._create_split_view_tab()
    h.pump_until(svt._add_pane_strip.get_revealed, timeout=5.0, label="strip shown")
    # Nothing to send to, and no terminal to run a snippet in.
    assert not svt._broadcast_btn.get_sensitive()
    assert not svt._snippets_btn.get_sensitive()

    svt.populate([connection, connection])
    _panes_ready(h, svt, 2)
    h.pump_until(svt._broadcast_btn.get_sensitive, timeout=5.0, label="Broadcast enabled")
    assert svt._snippets_btn.get_sensitive()

    svt._broadcast_btn.emit("clicked")
    bar = svt._broadcast_bar
    h.pump_until(bar.entry.get_mapped, timeout=5.0, label="command field shown")
    assert not svt._add_pane_strip.get_visible()
    focus = win.get_focus()
    assert focus is not None and (focus is bar.entry or focus.is_ancestor(bar.entry))
    assert bar._send_label.get_text() == "Send to 2 terminals"
    assert not bar.send_button.get_sensitive(), "nothing typed yet"

    # A snippet only fills the field; its use counts once it is sent.
    store = win._ensure_command_block_store()
    snippet = store.add_command("cast", "printf 'CAST_%s_OK\\n' $((6*7))\nprintf 'LINE_%s\\n' $((1+1))")
    bar.snippet_button.popup()
    h.pump_until(bar.snippet_button.list.get_mapped, timeout=5.0, label="snippets shown")
    bar.snippet_button.search.set_text("cast")
    bar.snippet_button.search.emit("activate")
    h.pump(200)
    assert bar.entry.get_text() == snippet["command"], "both lines kept"
    used = {c["id"]: c["use_count"] for c in store.get_commands()}
    assert used[snippet["id"]] == 0

    bar.entry.emit("activate")
    for terminal in svt.get_all_terminals():
        wait_for(h, terminal, "CAST_42_OK")
        wait_for(h, terminal, "LINE_2")
    h.pump_until(lambda: not bar.entry.get_text(), timeout=5.0, label="field emptied")
    assert bar.get_visible(), "the field stays open for the next command"
    used = {c["id"]: c["use_count"] for c in store.get_commands()}
    assert used[snippet["id"]] == 1
    # Had the other tab been sent it too, it would have arrived by now: ask
    # its shell for something later and look at everything before that.
    h.emit_terminal_input("printf 'LATER_%s\\n' $((5+5))\n", other_tab)
    wait_for(h, other_tab, "LATER_10")
    assert "CAST_" not in terminal_text(h, other_tab)

    svt.hide_broadcast_bar()
    h.pump(100)
    assert svt._add_pane_strip.get_visible() and not bar.get_visible()

    # A pane that went away neither counts nor blocks the ones that stay.
    svt._panes[1].close_pane()
    h.pump(200)
    svt.show_broadcast_bar()
    assert bar._send_label.get_text() == "Send to 1 terminal"


def test_snippets_open_with_the_header_button_switched_off(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    svt = win._create_split_view_tab()
    svt._panes[0].add_local_terminal()
    h.pump_until(svt._add_pane_strip.get_revealed, timeout=5.0, label="strip shown")
    assert not win._cmd_blocks_toggle_btn.get_visible()
    assert svt._snippets_btn.get_sensitive()
    # A local terminal is not something Broadcast reaches.
    assert not svt._broadcast_btn.get_sensitive()

    svt._snippets_btn.emit("clicked")
    h.pump_until(
        lambda: win._command_popup is not None and win._command_popup.visible,
        timeout=5.0, label="snippets panel shown",
    )


def test_both_bars_fit_the_narrowest_strip(phase14_harness):
    """#1423: neither bar may need more than the strip's narrow layout has."""
    h = phase14_harness
    win = h.gui.window
    svt = win._create_split_view_tab()
    h.pump_until(svt._add_pane_strip.get_revealed, timeout=5.0, label="strip shown")

    def minimum(widget):
        return widget.measure(Gtk.Orientation.HORIZONTAL, -1)[0]

    # Squeeze the strip itself; the test window keeps whatever size it has.
    spare = svt._add_strip.get_width() - svt.STRIP_MIN_WIDTH
    svt._add_strip.set_margin_end(spare)
    h.pump(500)
    assert svt._add_strip.get_width() == svt.STRIP_MIN_WIDTH
    assert not svt._add_pane_btn.get_visible()
    assert minimum(svt._add_pane_strip) <= svt.STRIP_MIN_WIDTH
    svt.show_broadcast_bar()
    h.pump(200)
    assert minimum(svt._broadcast_bar) <= svt.STRIP_MIN_WIDTH


def test_middle_width_keeps_the_other_labels(phase14_harness):
    """Broadcast and Snippets give up their labels before the others do."""
    h = phase14_harness
    win = h.gui.window
    win._apply_sidebar_visible(False)
    svt = win._create_split_view_tab()
    h.pump_until(svt._add_pane_strip.get_revealed, timeout=5.0, label="strip shown")
    full = svt._add_strip.get_width()

    def text_shown(button):
        return button.get_child().get_last_child().get_visible()

    svt._add_strip.set_margin_end(full - 800)
    h.pump(500)
    assert svt._add_strip.get_width() == 800
    assert svt._add_pane_btn.get_visible()
    assert not text_shown(svt._broadcast_btn)
    needed = svt._add_pane_strip.measure(Gtk.Orientation.HORIZONTAL, -1)[0]
    assert needed <= 800


def test_banner_skips_a_disconnected_tab(phase14_harness):
    """One dead tab used to make Broadcast Command silently do nothing."""
    h = phase14_harness
    win = h.gui.window
    connection = h.add_password_connection("BannerCast")
    dead = h.connect_terminal(connection)
    alive = [t for t in (h.connect_terminal(connection),) if t is not dead]
    if not alive:  # the helper returns the first match; take the newer tab
        alive = [t for t in win.terminal_manager.iter_ssh_terminals() if t is not dead]
    [alive] = alive

    win.show_broadcast_banner()
    win.broadcast_entry.set_text("printf 'BANNER_%s\\n' $((6*7))")
    button = win.broadcast_send_button
    h.pump_until(
        lambda: button.get_label() == "Send to 2 terminals", timeout=30.0, label="both counted"
    )
    # Not a clean "exit", which closes the tab: the connection breaks.
    h.emit_terminal_input("kill -9 $PPID\n", dead)
    h.pump_until(
        lambda: button.get_label() == "Send to 1 terminal", timeout=20.0, label="dead tab dropped"
    )
    assert len(list(win.terminal_manager.iter_ssh_terminals())) == 2, "its tab is still open"
    h.ensure_input_ready(alive)
    # The dead session is what the daemon refuses a whole broadcast for.
    refused = []
    win.terminal_manager.broadcast_command(
        "true", on_success=lambda _r: refused.append(None), on_error=refused.append
    )
    h.pump_until(lambda: refused, timeout=10.0, label="answer to an unfiltered broadcast")
    assert refused[0] is not None

    button.emit("clicked")
    wait_for(h, alive, "BANNER_42")
    win.hide_broadcast_banner()


def test_banner_list_groups_by_tab_and_leaves_terminals_out(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    connection = h.add_password_connection("ListCast")
    tab = h.connect_terminal(connection)
    svt = win._create_split_view_tab()
    svt.populate([connection, connection])
    _panes_ready(h, svt, 2)
    first, second = svt.get_all_terminals()

    win.show_broadcast_banner()
    button, targets = win.broadcast_send_button, win.broadcast_target_list
    assert button.get_label() == "Send to 3 terminals"
    win.broadcast_targets_button.popup()
    h.pump_until(targets.get_mapped, timeout=5.0, label="list shown")
    assert set(targets.checks) == {tab, first, second}
    [everything, split] = targets.group_checks
    assert everything[1].get_text() == "3 of 3" and split[1].get_text() == "2 of 2"

    # One pane out: its groups show a partial choice.
    targets.checks[second].set_active(False)
    assert button.get_label() == "Send to 2 terminals"
    assert split[0].get_inconsistent() and everything[0].get_inconsistent()
    # The split's own row takes the rest of it, then all of it out.
    split[0].emit("activate")
    h.pump(50)
    assert targets.checks[second].get_active() and not split[0].get_inconsistent()
    split[0].emit("activate")
    h.pump(50)
    assert button.get_label() == "Send to 1 terminal"
    targets.checks[first].set_active(True)
    # The regular recount keeps the choice.
    h.pump(1300)
    assert button.get_label() == "Send to 2 terminals"
    assert not targets.checks[second].get_active()
    targets.popdown()

    win.broadcast_entry.set_text("printf 'LIST_%s\\n' $((6*7))")
    button.emit("clicked")
    wait_for(h, tab, "LIST_42")
    wait_for(h, first, "LIST_42")
    h.emit_terminal_input("printf 'LATER_%s\\n' $((5+5))\n", second)
    wait_for(h, second, "LATER_10")
    assert "LIST_" not in terminal_text(h, second)

    # The next broadcast starts with everything again.
    win.hide_broadcast_banner()
    win.show_broadcast_banner()
    assert button.get_label() == "Send to 3 terminals"


def test_header_button_and_snippets_in_the_banner(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    button = win._broadcast_toggle_btn
    action = win.lookup_action("headerbar-broadcast")
    assert action.get_state().get_boolean(), "on by default"
    assert not button.get_visible(), "no SSH terminal is open yet"

    # An SSH pane in a split shows it, as does an SSH tab.
    connection = h.add_password_connection("HeaderCast")
    svt = win._create_split_view_tab()
    svt._panes[0].add_connection(connection)
    _panes_ready(h, svt, 1)
    h.pump_until(button.get_visible, timeout=5.0, label="button shown")
    [terminal] = svt.get_all_terminals()

    button.emit("clicked")
    assert button.get_active() and win.broadcast_banner.get_visible()
    store = win._ensure_command_block_store()
    snippet = store.add_command("hdr", "printf 'HDR_%s\\n' $((6*7))")
    picker = win.broadcast_snippet_button
    picker.popup()
    h.pump_until(picker.list.get_mapped, timeout=5.0, label="snippets shown")
    picker.search.set_text("hdr")
    picker.search.emit("activate")
    h.pump(200)
    assert win.broadcast_entry.get_text() == snippet["command"]

    win.broadcast_send_button.emit("clicked")
    wait_for(h, terminal, "HDR_42")
    [stored] = [c for c in store.get_commands() if c["id"] == snippet["id"]]
    assert stored["use_count"] == 1

    # Closed another way, the button lets go too.
    win.hide_broadcast_banner()
    assert not button.get_active()
    action.activate(None)  # the View menu's toggle
    h.pump(100)
    assert not button.get_visible()
    assert win.config.get_setting("ui.headerbar_show_broadcast", True) is False


def test_snippets_panel_broadcast_fills_the_banner(phase14_harness):
    """It used to run hidden and only say "Command queued for 1 connections"."""
    h = phase14_harness
    win = h.gui.window
    terminal = h.connect_terminal(h.add_password_connection("PanelCast"))
    panel = win._ensure_command_blocks_panel()
    snippet = panel.store.add_command("pc", "printf 'PANEL_%s\\n' $((6*7))")
    panel.refresh()
    win._toggle_command_blocks_panel(True, from_tab=True)
    h.pump(300)

    panel._broadcast_command(snippet)  # its right-click menu's item
    h.pump(500)
    assert not win._command_popup.visible
    assert win.broadcast_banner.get_visible()
    assert win.broadcast_entry.get_text() == snippet["command"]
    focus = win.get_focus()
    assert focus is not None and focus.is_ancestor(win.broadcast_entry)
    assert "PANEL_42" not in terminal_text(h, terminal), "nothing runs before Send"

    win.broadcast_send_button.emit("clicked")
    wait_for(h, terminal, "PANEL_42")


def test_broadcast_now_sends_a_snippet_at_once(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    panel = win._ensure_command_blocks_panel()
    toasts = []
    real_add = win.toast_overlay.add_toast
    win.toast_overlay.add_toast = lambda toast: (toasts.append(toast.get_title()), real_add(toast))
    snippet = panel.store.add_command("now", "printf 'NOW_%s\\n' $((6*7))")
    panel._broadcast_now(snippet)
    h.pump(200)
    assert toasts and toasts[-1].startswith("No SSH terminals open")

    svt = win._create_split_view_tab()
    connection = h.add_password_connection("NowCast")
    svt.populate([connection, connection])
    _panes_ready(h, svt, 2)
    panel._broadcast_now(snippet)
    for terminal in svt.get_all_terminals():
        wait_for(h, terminal, "NOW_42")
    assert not win.broadcast_banner.get_visible()
    h.pump_until(lambda: toasts[-1] == "Command sent to 2 terminals", timeout=5.0, label="toast")
    [stored] = [c for c in panel.store.get_commands() if c["id"] == snippet["id"]]
    assert stored["use_count"] == 1


def test_snippet_shows_broadcast_on_hover(phase14_harness):
    h = phase14_harness
    win = h.gui.window
    panel = win._ensure_command_blocks_panel()
    panel.store.add_command("hoverme", "true")
    panel.refresh()
    win._command_popup.show()
    h.pump(500)

    def find(widget, out):
        if widget.has_css_class("snippet-hover-action") and widget.get_mapped():
            out.append(widget)
        child = widget.get_first_child()
        while child is not None:
            find(child, out)
            child = child.get_next_sibling()
        return out

    button = find(panel, [])[0]
    row = button.get_ancestor(Gtk.ListBoxRow)
    called = []
    panel._broadcast_command = called.append

    def shade():  # the drawn opacity: CSS, not the widget's property
        paintable = Gtk.WidgetPaintable.new(button)
        snapshot = Gtk.Snapshot()
        paintable.snapshot(snapshot, button.get_width(), button.get_height())
        return snapshot.to_node() is not None

    assert not shade()
    row.set_state_flags(Gtk.StateFlags.PRELIGHT, False)
    h.pump(400)
    assert shade()
    button.emit("clicked")
    assert called == [row._cmd_data]
