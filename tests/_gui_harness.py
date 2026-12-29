"""Reusable harness for real-GTK GUI tests.

These tests boot the *real* ``SshPilotApplication`` on a display and drive it
through its real ``Gio`` actions / widgets, then assert on observable state
(open dialogs, tab counts, …). They are opt-in and run only through the
launcher, which keeps them off your display, session bus and keyring:

    scripts/run-gui-tests.sh                    # all of them
    scripts/run-gui-tests.sh tests/test_gui_tab_close.py

Which files CI runs, and which stay local, is checked by
``tests/architecture/test_gui_test_assignment.py``.

``requires_gui()`` makes them *skip* (never error) whenever real PyGObject, a
display, or the opt-in env var is missing — which is exactly the case in the
headless CI image (where ``tests/conftest.py`` stubs ``gi``), so the unit suite
stays green. See the plan in the repo for the full rationale.

Good fit: action/dialog/state/preference flows. Not a fit: pixel-gesture bugs,
drag-and-drop, VTE output scraping, or anything needing live SSH — use unit
tests for those.
"""

import gc
import os
import sys
import threading

import pytest


def requires_gui():
    """Skip the calling module unless real GTK + a display + the opt-in are present.

    Returns ``(Gtk, Adw, Gio, GLib)`` when the GUI environment is usable.
    Call it at module top level (it uses ``allow_module_level=True``).
    """
    if os.environ.get('SSHPILOT_GUI_TESTS') != '1':
        pytest.skip(
            'GUI tests are opt-in: run scripts/run-gui-tests.sh',
            allow_module_level=True,
        )
    try:
        import gi

        gi.require_version('Gtk', '4.0')
        gi.require_version('Adw', '1')
        from gi.repository import Gtk, Adw, Gio, GLib
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f'PyGObject/GTK unavailable: {exc}', allow_module_level=True)

    # Reject the conftest stubs: real gi types live under the 'gi.repository'
    # module, the dynamic stub types do not. This is what keeps CI green even
    # though `import gi` there succeeds (against the stub).
    if not getattr(Gtk.ApplicationWindow, '__module__', '').startswith('gi.repository'):
        pytest.skip(
            'GTK is stubbed (headless/CI); real PyGObject not loaded',
            allow_module_level=True,
        )
    if not Gtk.init_check():
        pytest.skip('no display available for GTK', allow_module_level=True)

    return Gtk, Adw, Gio, GLib


class GuiApp:
    """Boots the real app once and exposes helpers to drive and observe it."""

    def __init__(self):
        from gi.repository import Gtk, Adw, Gio, GLib

        self.Gtk, self.Adw, self.Gio, self.GLib = Gtk, Adw, Gio, GLib
        self.app = None
        self.window = None
        self._saved_excepthook = None
        self._saved_threadhook = None
        self._saved_latest_version = None
        self._launched_selection = None

    # -- lifecycle ---------------------------------------------------------
    def boot(self, application_id: str | None = None):
        Gio = self.Gio
        # The app installs process-wide exception hooks; remember the originals
        # so teardown can restore them for the rest of the (non-GUI) suite.
        self._saved_excepthook = sys.excepthook
        self._saved_threadhook = getattr(threading, 'excepthook', None)

        from sshpilot import update_checker
        from sshpilot.main import SshPilotApplication

        # The startup check would ask GitHub on every boot, which refuses
        # (rate limit) when many tests run.
        self._saved_latest_version = update_checker.get_latest_version
        update_checker.get_latest_version = lambda: None

        if sys.platform == "win32":
            # As main() does: a wedged autolaunched gdbus.exe would block
            # register() below forever.
            from sshpilot.platform.windows.environment import disable_dbus_autolaunch

            disable_dbus_autolaunch()

        # Unique application_id must be set at construction — set_application_id
        # after Adw.Application.__init__ does not always rebind the D-Bus path.
        self.app = SshPilotApplication(
            isolated=True,
            application_id=application_id or 'io.github.mfat.sshpilot',
        )
        # NON_UNIQUE: don't hijack a running sshpilot over D-Bus and don't trip
        # single-instance behaviour inside the test process.
        self.app.set_flags(self.app.get_flags() | Gio.ApplicationFlags.NON_UNIQUE)
        # GLib makes the first application of the process the default and
        # keeps it until it is finalized, which an earlier test's app may
        # never be. Code that falls back to Gtk.Application.get_default()
        # (prompt parents) would then present on that test's dead window.
        self.app.set_default()
        self.app.register(None)
        self.app.activate()  # runs on_activate -> builds + presents MainWindow
        self.window = self.app.window
        assert self.window is not None, 'app.window not set after activate()'
        self.pump(300)
        # The daemon client is selected on a worker thread; a cold daemon
        # start can take longer than the settle above.
        for _ in range(100):
            if getattr(self.window, 'client', None) is not None:
                break
            if not getattr(self.window, '_api_client_selection_pending', True):
                break
            self.pump(100)
        assert getattr(self.window, 'client', None) is not None, (
            'the app did not connect to its daemon within ~10 s'
        )
        # The switch to the isolated SSH config is asked for in the background
        # once the client is there. A test that looked up the config before it
        # landed wrote its host into the file the daemon was about to leave.
        def mode_settled():
            requested = getattr(self.window, '_requested_operation_mode', None)
            confirmed = getattr(self.window, '_confirmed_operation_mode', None)
            return requested is None or confirmed is requested

        for _ in range(100):
            if mode_settled():
                break
            self.pump(100)
        assert mode_settled(), (
            'the daemon did not switch to the isolated config within ~10 s'
        )
        # The daemon process this app started, if it started one (a
        # DaemonProcessHandle is the launcher's proof it created that exact
        # child; a daemon that was already running has none). Harnesses swap
        # in a client of their own, so the app's quit then stops theirs and
        # not this one, which would live on as long as its app process, the
        # whole pytest run: about 70 MB per test.
        selection = getattr(self.app, '_api_client_selection', None)
        if getattr(selection, 'daemon_process', None) is not None:
            self._launched_selection = selection
        return self

    def shutdown(self):
        try:
            self.reset()
        except Exception:
            pass
        # Remove the app's 5s GC timer. Automatic collection stays off, as the
        # app has it, until nothing here runs GTK any more: it can start inside
        # a GTK callback or on a thread of the in-process daemon, and freeing a
        # widget there crashed the paste tests or made GTK report errors.
        try:
            tid = getattr(self.app, '_gc_timer_id', None)
            if tid:
                self.GLib.source_remove(tid)
                self.app._gc_timer_id = None
        except Exception:
            pass
        if self._saved_latest_version is not None:
            from sshpilot import update_checker

            update_checker.get_latest_version = self._saved_latest_version
        if self._saved_excepthook is not None:
            sys.excepthook = self._saved_excepthook
        if self._saved_threadhook is not None:
            threading.excepthook = self._saved_threadhook
        # Every window this app opened, taken before close and quit run.
        windows = []
        try:
            if self.app is not None:
                windows = list(self.app.get_windows())
            if self.window is not None and self.window not in windows:
                windows.append(self.window)
        except Exception:
            pass
        try:
            if self.window is not None:
                self.window.close()
            self.pump(200)
        except Exception:
            pass
        # Fully quit so D-Bus exports are released before a second instance boots.
        try:
            if self.app is not None:
                self.app.quit()
                self.pump(300)
        except Exception:
            pass
        # A refused close ("quit refused: the background service process is
        # still running") left the window on screen for the rest of the
        # process, as a real exit never does: every later test ran beside
        # all earlier tests' windows, and helpers that walk the toplevels
        # (answer_password_dialog) got slower with each.
        # Dialogs on those windows too: an Adw.MessageDialog is not an
        # application window, so one still open (or opened by a reply that
        # landed during close/quit) outlived its app and took the next test's
        # keyboard input. Taken now, after close and quit ran.
        try:
            toplevels = self.Gtk.Window.get_toplevels()
            for index in range(toplevels.get_n_items()):
                top = toplevels.get_item(index)
                if top not in windows and top.get_transient_for() in windows:
                    windows.insert(0, top)
        except Exception:
            pass
        for window in windows:
            try:
                window.destroy()
            except Exception:
                pass
        if windows:
            self.pump(200)
        self._stop_launched_daemon()
        try:
            if self.app is not None:
                # Hold a strong ref until unref; clear window first.
                self.window = None
                app = self.app
                self.app = None
                # Drop last Python refs; Gio releases the exported object.
                del app
                gc.collect()
                self.pump(200)
        except Exception:
            self.app = None
            self.window = None
        gc.enable()                     # later tests need it

    def _stop_launched_daemon(self):
        """Stop the daemon this app started, as the app's own quit does."""
        selection, self._launched_selection = self._launched_selection, None
        if selection is None:
            return
        process = selection.daemon_process.process
        if process.poll() is not None:
            return
        try:
            if self.app is not None:
                self.app._stop_daemon_for_quit(selection.client, selection)
        except Exception:
            pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except Exception:
                process.kill()
                process.wait(timeout=5)

    # -- main loop ---------------------------------------------------------
    def pump(self, ms=300):
        """Run the default main context for ~``ms`` so queued idle/timeout work fires."""
        ctx = self.GLib.MainContext.default()
        done = {'v': False}
        self.GLib.timeout_add(ms, lambda: done.__setitem__('v', True) or False)
        while not done['v']:
            ctx.iteration(True)

    # -- observation -------------------------------------------------------
    def message_dialogs(self):
        """Open confirmation dialogs: ``Adw.MessageDialog`` toplevels and the
        ``Adw.AlertDialog``s hosted inside the main or Settings window (the
        app moved its confirmations to the latter; they are not toplevels)."""
        Adw, Gtk = self.Adw, self.Gtk
        out = []
        tops = Gtk.Window.get_toplevels()
        for i in range(tops.get_n_items()):
            w = tops.get_item(i)
            if isinstance(w, Adw.MessageDialog):
                out.append(w)
        out.extend(
            w for w in self._hosted_widgets()
            if isinstance(w, Adw.AlertDialog) and w.get_mapped()
        )
        return out

    def all_pages(self):
        win = self.window
        return [win.tab_view.get_nth_page(i) for i in range(win.tab_view.get_n_pages())]

    def user_pages(self):
        """Pages excluding the pinned Start tab."""
        win = self.window
        return [p for p in self.all_pages() if not win._is_start_tab_page(p)]

    # -- driving -----------------------------------------------------------
    def open_local_tabs(self, n):
        for _ in range(n):
            self.window.terminal_manager.show_local_terminal()
        self.pump(400)

    def activate_action(self, name, target_page=None):
        """Activate a ``win.<name>`` action, optionally setting the tab-menu target first."""
        if target_page is not None:
            self.window._tab_menu_page = target_page
        self.window.lookup_action(name).activate(None)
        self.pump(300)

    def respond(self, response_id):
        """Send ``response_id`` to the (single) open message dialog."""
        dlgs = self.message_dialogs()
        assert dlgs, 'no message dialog present to respond to'
        dialog = dlgs[0]
        if isinstance(dialog, self.Adw.AlertDialog):
            # Press the real button: emitting "response" by hand while the
            # app's handler closes the dialog aborts in libadwaita
            # (adw-dialog-host.c dialog_closing_cb assertion).
            label = dialog.get_response_label(response_id)
            button = next(
                (
                    w for w in self._walk(dialog)
                    if isinstance(w, self.Gtk.Button) and w.get_label() == label
                ),
                None,
            )
            assert button is not None, f'no {response_id!r} button in the dialog'
            button.emit('clicked')
        else:
            dialog.response(response_id)
        self.pump(300)

    def reset(self):
        """Close all user tabs so each test starts from a clean window."""
        win = self.window
        # Dismiss omni-search so content is re-docked into the welcome home
        # bin; otherwise a prior test can leave home empty and flake later.
        try:
            omni = getattr(win, '_omni_search', None)
            if omni is not None:
                omni.dismiss(clear=True)
        except Exception:
            pass
        # Close Settings and hosted Adw dialogs so a prior test cannot leak an
        # open Settings window or an AlertDialog into the next one.
        try:
            if hasattr(win, 'is_preferences_visible') and win.is_preferences_visible():
                win.leave_preferences()
        except Exception:
            pass
        try:
            self._close_hosted_dialogs()
        except Exception:
            pass
        win._suppress_close_confirmation = True
        try:
            for p in list(win.tab_view.get_pages()):
                if not win._is_start_tab_page(p):
                    try:
                        win.tab_view.close_page(p)
                    except Exception:
                        pass
        finally:
            win._suppress_close_confirmation = False
        try:
            if hasattr(win, 'show_start_tab'):
                win.show_start_tab()
        except Exception:
            pass
        self.pump(300)

    @staticmethod
    def _walk(widget):
        yield widget
        child = widget.get_first_child()
        while child is not None:
            yield from GuiApp._walk(child)
            child = child.get_next_sibling()

    def _hosted_widgets(self):
        """Every widget under the main and Settings windows (where Adw dialogs live)."""
        if self.window is None:
            return []
        roots = [self.window, getattr(self.window, '_preferences_window', None)]
        return [w for root in roots if root is not None for w in self._walk(root)]

    def _close_hosted_dialogs(self):
        """Force-close any mapped ``Adw.Dialog`` hosted on the main or Settings window."""
        Adw = self.Adw
        if self.window is None:
            return
        for widget in self._hosted_widgets():
            if isinstance(widget, Adw.Dialog) and widget.get_mapped():
                try:
                    widget.force_close()
                except Exception:
                    try:
                        widget.close()
                    except Exception:
                        pass
        self.pump(100)


# The pytest fixtures (`gui`, `_gui_app_session`) live in tests/conftest.py, not
# here: a session-scoped fixture must be defined in one place (a conftest) so it
# is shared across every GUI test module. Importing it into each module would
# give each module its own FixtureDef and boot a second SshPilotApplication —
# which fails, since only one GApplication can register per process.


def require_model(view, model):
    """Skip unless the view really runs ``model`` (a missing library falls back)."""
    if view.model_name != model:
        pytest.skip(f"{model} emulator model unavailable (got {view.model_name})")
