"""One full run of sshPilot, driven from inside, for test_session_restart.py.

    python _session_restart_child.py REPO WORK SCENARIO

The app is started by its own ``main()`` and ends by its own quit, so what one
run leaves for the next is what a user's run leaves. SCENARIO is a function
below; it gets a :class:`Run` and what it returns goes to ``WORK/result.json``.
"""

from __future__ import annotations

import faulthandler
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path

REPO, WORK, SCENARIO = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, str(REPO))
if os.environ.get("SSHPILOT_TEST_INSTALLED_APP") != "1":
    sys.path.insert(0, str(REPO / "src"))

# A run that hangs says where, before the test gives up on it.
faulthandler.dump_traceback_later(240, exit=True)

GATE = WORK / "daemon-may-start"
HOLD_DAEMON = SCENARIO.startswith("slow_")

if HOLD_DAEMON:
    # The background service starts for real, but only once GATE exists.
    _WAIT = (
        'while [ ! -e "$0" ]; do kill -0 "$1" 2>/dev/null || exit 1; sleep 0.1; done; '
        'shift; exec "$@"'
    )

    class _HeldPopen(subprocess.Popen):
        def __init__(self, args, *rest, **kwargs):
            if not isinstance(args, (str, bytes)) and "sshpilot.daemon" in map(str, args):
                args = ["sh", "-c", _WAIT, str(GATE), str(os.getpid()), *map(str, args)]
                (WORK / "daemon-held").touch()
            super().__init__(args, *rest, **kwargs)

    subprocess.Popen = _HeldPopen

import sshpilot.main  # noqa: E402
from gi.repository import Gio, GLib, Gtk  # noqa: E402
from sshpilot import update_checker  # noqa: E402
from sshpilot.daemon import launcher  # noqa: E402

from tests._gui_failure_evidence import GtkMessages  # noqa: E402
from tests._gui_harness import GuiApp  # noqa: E402
from tests.gui._phase14_harness import Phase14Harness  # noqa: E402
from tests.gui._tab_proof import (  # noqa: E402
    COMMAND,
    MARKER,
    prove_session_shell,
    type_into,
    wait_for,
    wait_for_prompt,
)

if SCENARIO == "late_mode_start_again":
    # The answer to "which mode?" comes long after the connections.
    from sshpilot.api import DaemonClient  # noqa: E402

    _get_operation_mode = DaemonClient.get_operation_mode

    def _late_operation_mode(self, *args, **kwargs):
        time.sleep(2)  # sleep: a slow answer
        return _get_operation_mode(self, *args, **kwargs)

    DaemonClient.get_operation_mode = _late_operation_mode

update_checker.get_latest_version = lambda: None  # would ask GitHub
if HOLD_DAEMON:
    launcher.DEFAULT_STARTUP_TIMEOUT = 300.0  # the hold is not a failed start


class Run(Phase14Harness):
    """The harness's helpers, on the app that ``main()`` runs."""

    @property
    def win(self):
        return self.gui.window

    def until(self, predicate, label, timeout=90.0):
        return self.pump_until(predicate, timeout=timeout, label=label)

    def attached(self):
        self.until(lambda: self.win.client is not None, "the background service")
        self.daemon_client = self.win.client
        self.until(
            lambda: self.win.connection_manager.find_connection_by_nickname("Alpha"),
            "the connections",
        )

    def connection(self, name):
        return self.win.connection_manager.find_connection_by_nickname(name)

    def tabs(self):
        return self.win.capture_session()["tabs"]

    def terminals(self):
        """Every terminal on screen, split panes included, in tab order."""
        from sshpilot.split_view import SplitViewTab
        from sshpilot.terminal import TerminalWidget

        found = []
        for page in self.gui.user_pages():
            child = page.get_child()
            if isinstance(child, SplitViewTab):
                found += [t for pane in child._panes for t in pane.get_terminals()]
            elif isinstance(child, TerminalWidget):
                found.append(child)
        return found

    def prove_tabs_work(self):
        """A live shell behind every terminal, files listed in the file manager."""
        proven = []
        for page in self.gui.user_pages():
            self.win.tab_view.set_selected_page(page)
            self.pump(200)
            child = page.get_child()
            for term in [t for t in self.terminals() if t.is_ancestor(child) or t is child]:
                local = self.win._is_local_shell_terminal(term)
                name = "local" if local else self.win.terminal_to_connection[term].nickname
                if local:
                    wait_for_prompt(self, term, timeout=60.0)
                    type_into(self, term, COMMAND)
                    wait_for(self, term, MARKER, timeout=60.0)
                else:
                    prove_session_shell(self, term, label=name)
                proven.append(name)
            if getattr(child, "_sshpilot_session_entry", None):
                self.until(
                    lambda: self.file_manager_evidence()["fm_connected"], "file manager connected"
                )
                proven.append("files")
        return proven

    def respond(self, response):
        """Press the button: response() alone leaves an Adw.MessageDialog open."""
        self.until(self.gui.message_dialogs, f"the dialog to answer {response!r}")
        dialog, = self.gui.message_dialogs()
        label = dialog.get_response_label(response)
        button = next(
            w for w in self.gui._walk(dialog)
            if isinstance(w, Gtk.Button) and w.get_label() == label
        )
        button.emit("clicked")
        self.pump(300)

    def quit(self):
        """Close the window, and confirm if the app asks."""
        self.win.close()
        if self.terminals() and self.win.client is not None:
            self.respond("terminate")


# -- scenarios ---------------------------------------------------------------


def _open_tabs(run):
    """One tab of each kind, opened as the menus open them."""
    win, manager = run.win, run.win.terminal_manager

    def opened(count, action):
        action()
        run.until(lambda: len(run.gui.user_pages()) == count, f"tab {count} open")
        return run.gui.user_pages()[-1]

    page = opened(1, lambda: manager.connect_to_host(run.connection("Alpha"), force_new=True))
    win._apply_tab_title(page, "My Alpha")
    opened(2, manager.show_local_terminal)

    from sshpilot.split_view import SplitViewTab

    split = SplitViewTab(win)
    split._tab_page = win.tab_view.append(split)
    split.set_layout_mode(SplitViewTab.VERTICAL)
    split._panes[0].add_connection(run.connection("Beta"))
    split._panes[1].add_local_terminal()
    opened(4, lambda: win._open_builtin_file_manager(run.connection("Beta")))
    opened(5, lambda: manager.connect_to_host(run.connection("Beta"), force_new=True))
    return {"tabs": run.tabs(), "proven": run.prove_tabs_work()}


def _choose_startup(run, session=None):
    """In the app's own Settings window: it keeps one, and a second would
    write its own choice over this one."""
    win = run.win
    win.show_preferences()
    prefs = win._preferences_window
    run.until(prefs.get_mapped, "the Settings window")
    for page_id in list(prefs._page_builders):
        prefs._ensure_page_built(page_id)
    if session is not None:
        # The list refreshes when the window gets the focus.
        run.until(lambda: session in prefs._startup_session_names, "the session in the list")
    prefs.startup_chooser._cards["restore"].set_active(True)
    run.until(prefs.startup_session_row.get_visible, "the session list")
    if session is not None:
        prefs.startup_session_row.set_selected(prefs._startup_session_names.index(session) + 1)
    run.pump(200)
    prefs.close()
    if session is not None:
        assert win.config.get_setting("app-startup-session-name") == session


def _save_session(run, name):
    run.win.lookup_action("save-session").activate(None)
    run.until(run.gui.message_dialogs, "the Save Session dialog")
    run.gui.message_dialogs()[0].get_extra_child().set_text(name)
    run.respond("save")


def open_and_restore_previous(run):
    run.attached()
    result = _open_tabs(run)
    _choose_startup(run)
    return result


def save_named_session(run):
    """Save two sessions, choose the second, then quit with other tabs open."""
    run.attached()
    run.win.terminal_manager.show_local_terminal()
    _save_session(run, "Another")
    run.win._close_all_tabs()
    run.until(lambda: not run.gui.user_pages(), "no tabs")
    result = _open_tabs(run)
    _save_session(run, "Work")
    _choose_startup(run, "Work")
    run.win.terminal_manager.show_local_terminal()
    run.until(lambda: len(run.tabs()) == len(result["tabs"]) + 1, "one more tab")
    return result


def _restored(run):
    want = json.loads((WORK / "expected.json").read_text())
    run.attached()
    try:
        run.until(lambda: run.tabs() == want, "the session's tabs, in order")
    except AssertionError as error:
        raise AssertionError(f"{error}\nwanted {want}\ngot    {run.tabs()}") from error
    run.pump(1000)  # nothing more may arrive
    titles = [page.get_title() for page in run.gui.user_pages()]
    return {"tabs": run.tabs(), "titles": titles, "proven": run.prove_tabs_work()}


def start_again(run):
    return _restored(run)


def late_mode_start_again(run):
    return _restored(run)


def slow_start_again(run):
    """The window is up and idle long before the background service is."""
    run.pump(1500)
    assert (WORK / "daemon-held").exists(), "the background service was not held back"
    assert run.win.client is None
    assert run.tabs() == []
    GATE.touch()
    return _restored(run)


def _says_tabs_are_opening(run):
    view = getattr(run.win, "_opening_tabs_view", None)
    return view is not None and view.get_mapped() and not run.win.welcome_view.get_mapped()


def _pins_in_front(run):
    """The first tab is shown and has the keyboard; the Start page is gone."""
    want = json.loads((WORK / "expected.json").read_text())
    run.until(lambda: run.tabs() == want, "the pinned tabs, in order")
    run.pump(1000)  # past the startup focus on the connection list
    first = run.gui.user_pages()[0]
    focus = run.win.get_focus()
    return {
        "tabs": run.tabs(),
        "first_shown": run.win.tab_view.get_selected_page() is first,
        "first_has_keyboard": focus is not None and focus.is_ancestor(first.get_child()),
        "opening": getattr(run.win, "_opening_tabs_view", None) is not None,
        "start_page": run.win.welcome_view.get_mapped(),
    }


def _record_shown_tabs(run):
    """The tabs drawn, in the order they were first in front, frame by frame."""
    seen = []

    def after_paint(_clock):
        page = run.win.tab_view.get_selected_page()
        if page in run.gui.user_pages() and (not seen or seen[-1] is not page):
            seen.append(page)

    run.win.get_frame_clock().connect("after-paint", after_paint)
    return seen


def slow_restored_pins(run):
    """What is on screen while a session is on its way, and what comes first."""
    from tests._gui_failure_evidence import save_screenshots

    run.pump(1500)
    assert run.win.client is None
    assert _says_tabs_are_opening(run)
    save_screenshots("opening_tabs")  # only where artifacts are kept
    seen = _record_shown_tabs(run)
    GATE.touch()
    run.attached()
    result = _pins_in_front(run)
    result["seen"] = [run.gui.user_pages().index(page) for page in seen]
    result["proven"] = run.prove_tabs_work()
    return result


def _start_page_with_pins(run):
    run.attached()
    button = run.win.welcome_view._pinned_tabs_button
    run.until(button.get_mapped, "the button for the pinned tabs")
    run.pump(1000)
    assert run.tabs() == [], "a pinned tab opened by itself"
    return button


def start_page_button(run):
    from tests._gui_failure_evidence import save_screenshots

    button = _start_page_with_pins(run)
    save_screenshots("start_page_pins")
    label = button.get_label()
    seen = _record_shown_tabs(run)
    button.emit("clicked")
    result = _pins_in_front(run)
    result["label"] = label
    result["seen"] = [run.gui.user_pages().index(page) for page in seen]
    result["proven"] = run.prove_tabs_work()
    run.win._close_all_tabs()
    run.until(run.win.welcome_view.get_mapped, "the Start page")
    assert not button.get_visible(), "the pins were opened already"
    return result


def start_page_then_tab(run):
    """Open a server that is not pinned: it stays in front, the pins follow."""
    _start_page_with_pins(run)
    seen = _record_shown_tabs(run)
    run.win.terminal_manager.connect_to_host(run.connection("Beta"))
    want = json.loads((WORK / "expected.json").read_text())
    run.until(lambda: run.tabs() == want, "the pinned tabs beside the new one")
    run.pump(1000)
    mine = run.gui.user_pages()[-1]
    focus = run.win.get_focus()
    return {
        "seen": [run.gui.user_pages().index(page) for page in seen],
        "mine_has_keyboard": focus is not None and focus.is_ancestor(mine.get_child()),
        "proven": run.prove_tabs_work(),
    }


def start_page_quit(run):
    _start_page_with_pins(run)
    return {"tabs": run.tabs()}


def slow_start_page(run):
    """The Start page is there at once."""
    run.pump(500)
    assert run.win.welcome_view.get_mapped()
    assert getattr(run.win, "_opening_tabs_view", None) is None
    GATE.touch()
    run.attached()
    run.pump(1000)
    assert run.win.welcome_view.get_mapped()
    return {"tabs": run.tabs(), "button": run.win.welcome_view._pinned_tabs_button.get_visible()}


def slow_quit_early(run):
    """Quit before the background service, and so before any tab, is there."""
    run.pump(1500)
    assert (WORK / "daemon-held").exists(), "the background service was not held back"
    assert run.win.client is None
    return {"tabs": run.tabs()}


# -- the run -----------------------------------------------------------------


def main() -> int:
    result = {}
    messages = GtkMessages()

    def drive():
        app = Gio.Application.get_default()
        window = getattr(app, "window", None)
        if window is None or not window.get_mapped():
            return True
        gui = GuiApp()
        gui.app, gui.window = app, window
        run = Run(home=WORK, gui=gui)
        try:
            result.update(globals()[SCENARIO](run) or {})
            run.quit()
        except BaseException:
            result["error"] = traceback.format_exc()
            (WORK / "result.json").write_text(json.dumps(result))
            from tests._gui_failure_evidence import save_screenshots

            try:
                save_screenshots(f"session_restart_{SCENARIO}")
            finally:
                os._exit(1)  # the background service ends with its app
        return False

    GLib.timeout_add(50, drive)
    with messages:
        sys.argv = ["sshpilot"]
        status = sshpilot.main.main()
    GATE.touch()  # after an early quit the hold would keep this process waiting
    result["status"] = status
    result["gtk_messages"] = messages.found
    (WORK / "result.json").write_text(json.dumps(result))
    return status or 0


if __name__ == "__main__":
    sys.exit(main())
