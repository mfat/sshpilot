"""Test Connection, and which login methods the server accepts.

Both connect with what the form says, saved or not. The daemon renders the
edit (``connections.evaluate_connection_edit``), registers a target that reads
that text (``connections.open_draft_test``) and runs one command on it with
``BroadcastExecutionPolicy.login_check``, so the login takes the app's
ordinary launch path, prompts included. Nothing is written.

A result is about the form it was asked for: an edit clears it.
"""
from __future__ import annotations

import logging
import threading
import time
from gettext import gettext as _

try:
    from gi.repository import Adw, GLib, Gtk
except Exception:  # pragma: no cover - GTK-less import (headless tests)
    Adw = GLib = Gtk = None

from .api.errors import SshPilotError
from .api.models.broadcast import HostCommandFailureCode, LoginCheck
from .ssh_login_check import LoginOutcome, LoginResult, read_login

logger = logging.getLogger(__name__)

#: Seconds one check may take, typing a password or a code included.
_TIME_LIMIT = 120
_FINISHED = {"succeeded", "failed", "cancelled"}


def run_login_check(client, evaluation, kind, *, bind, stopped,
                    use_saved_password=True, settings=None, poll=0.1):
    """Log in as *evaluation* (an evaluated edit) would; ``None`` if stopped.

    Blocking. ``bind(operation_id)`` is called once the prompts have a scope.
    """
    from .api.models.broadcast import BroadcastCommandRequest, BroadcastExecutionPolicy
    from .api.models.connections import EvaluateSshConfigDraftRequest

    if evaluation is None or evaluation.refusal is not None:
        return LoginResult(LoginOutcome.FAILED)
    answer = evaluation.evaluation
    if answer is not None and answer.errors:
        return LoginResult(LoginOutcome.FAILED, detail=str(answer.errors[0].message))
    details = client.open_draft_test_connection(EvaluateSshConfigDraftRequest(
        text=evaluation.text, host=evaluation.host, file=evaluation.file,
        test_settings=settings,
    ))
    summary = client.start_broadcast_command(BroadcastCommandRequest(
        (details.id,), "true",
        BroadcastExecutionPolicy(
            concurrency_limit=1, timeout_seconds=float(_TIME_LIMIT), login_check=kind,
            use_saved_password=use_saved_password,
        ),
    ))
    operation_id = summary.operation.operation_id
    bind(operation_id)
    deadline = time.monotonic() + _TIME_LIMIT + 15
    while summary.operation.state.value not in _FINISHED:
        if stopped() or time.monotonic() >= deadline:
            client.cancel_broadcast_command(operation_id)
            return None if stopped() else LoginResult(LoginOutcome.TIMED_OUT)
        time.sleep(poll)
        summary = client.get_broadcast_command(operation_id)
    target = summary.targets[0]
    failure = target.failure
    if failure is not None and target.exit_code is None:
        logger.debug("The login was not tried: %s", failure.message)
        return LoginResult(LoginOutcome.FAILED, code=failure.code)
    return read_login(
        target.exit_code, target.login_log, target.stderr,
        timed_out=failure is not None and failure.code == HostCommandFailureCode.TIMED_OUT.value,
    )


def _prompts(client, bridge, dialog):
    """The check's prompts, over the dialog. The password typed in the form
    answers the first time this connection's own password is asked for."""
    from .api.models.interactions import PasswordPrompt
    from .daemon_interaction_dialogs import DaemonInteractionDialogs

    class _LoginCheckPrompts(DaemonInteractionDialogs):
        typed = ""

        def _present(self, summary):
            # The daemon raises a PasswordPrompt for this connection's own
            # account only; a jump host's question is a ChallengePrompt.
            if self.typed and isinstance(summary.prompt, PasswordPrompt):
                secret, self.typed = bytearray(self.typed.encode("utf-8")), ""
                self._submit_secret(summary, secret)
                return
            super()._present(summary)

    prompts = _LoginCheckPrompts(client, bridge, dialog)
    prompts.typed = dialog._login_check_password()[0]
    return prompts


class ConnectionDialogLoginCheckMixin:
    """The two rows and the one check that can run at a time."""

    def _setup_login_check(self) -> None:
        self._login_check_serial = 0
        self._login_check_running = None
        self._login_check_request = None
        self._login_check_settings = None
        self._login_check_prompts = None
        self.test_connection_button.connect(
            "activated", lambda *_a: self._start_login_check(LoginCheck.LOGIN))
        self.password_row.connect("changed", lambda *_a: self._clear_login_check())
        self.pre_command_view.get_buffer().connect(
            "changed", self._login_check_settings_changed)
        for name, signal in (
            ("pre_command_knock_row", "changed"),
            ("pre_command_knock_radio", "toggled"),
            ("pre_command_timeout_row", "notify::value"),
            ("pre_command_abort_row", "notify::active"),
            ("wol_mac_row", "changed"),
            ("wol_broadcast_row", "changed"),
            ("wol_port_row", "changed"),
            ("wol_on_connect_row", "notify::active"),
            ("login_profile_row", "notify::selected"),
        ):
            getattr(self, name).connect(signal, self._login_check_settings_changed)
        self.connect("close-request", self._on_login_check_close)

    def _build_accepted_methods_row(self):
        row = Adw.ActionRow(title=_("Supported authentication methods"))
        row.set_subtitle_selectable(True)
        button = Gtk.Button(label=_("Check"))
        button.set_valign(Gtk.Align.CENTER)
        button.connect("clicked", lambda *_a: self._start_login_check(LoginCheck.METHODS))
        row.add_suffix(button)
        row.set_activatable_widget(button)
        self.accepted_methods_row = row
        self.accepted_methods_button = button
        return row

    # -- running -----------------------------------------------------------

    def _login_check_row(self, kind):
        return self.test_connection_button if kind is LoginCheck.LOGIN \
            else self.accepted_methods_row

    def _login_check_password(self):
        """``(password, use the saved one)`` as the form has it.

        The field decides: what it holds is used, and one that was emptied is
        gone, as after a save. Empty without that, it was never loaded, or
        there is none. A login profile's own password turns the field off.
        """
        if not self.password_row.get_sensitive():
            return "", True
        typed = self.password_row.get_text()
        return typed, not typed and not getattr(self, "_orig_password", None)

    def _login_check_form_settings(self, request):
        """What the form says that is not in the SSH configuration."""
        from .api.models.connections import DraftTestSettings
        from .api.models.pre_command import PreCommandSettings

        profile = self._selected_login_profile()
        return DraftTestSettings(
            connection_id=request.connection_id or "",
            pre_connect=PreCommandSettings.from_metadata(self._collect_connection_meta()),
            login_profile_id=(
                profile.id if profile is not None and profile.has_password else ""),
        )

    def _start_login_check(self, kind) -> None:
        """Start a check; the same control again cancels it."""
        if self._login_check_running is not None:
            if kind is self._login_check_running:
                self._end_login_check()
                self._show_login_check(kind, None)
            return
        invalid = self._validate_all_required_for_save()
        request = None if invalid is not None else self._edit_evaluation_request()
        if request is None:
            if invalid is not None:
                self._focus_row(invalid)
            return
        parent = self.parent_window
        client = getattr(parent, "client", None)
        bridge = getattr(parent, "client_bridge", None)
        if bridge is None or not callable(getattr(client, "open_draft_test_connection", None)):
            self._show_login_check(kind, LoginResult(LoginOutcome.FAILED))
            return
        self._login_check_serial = serial = self._login_check_serial + 1
        self._login_check_running = kind
        self._login_check_request = request
        self._login_check_settings = settings = self._login_check_form_settings(request)
        self._login_check_prompts = prompts = _prompts(client, bridge, self)
        self._set_login_check_text(
            self._login_check_row(kind),
            _("Testing…") if kind is LoginCheck.LOGIN else _("Checking…"))
        self._sync_login_check()

        use_saved = self._login_check_password()[1]

        def stopped() -> bool:
            return serial != self._login_check_serial

        def bind(operation_id) -> None:
            from .api.models.common import SessionId

            def _bind():
                if not stopped():
                    prompts.set_session(SessionId(str(operation_id)))
                return False

            GLib.idle_add(_bind)

        def work():
            result = LoginResult(LoginOutcome.FAILED)
            try:
                evaluation = self._ask_edit(client, request, lambda: not stopped())
                result = None if stopped() else run_login_check(
                    client, evaluation, kind, bind=bind, stopped=stopped,
                    use_saved_password=use_saved, settings=settings)
            except SshPilotError as error:
                logger.debug("Login check failed", exc_info=True)
                result = LoginResult(LoginOutcome.FAILED, code=error.code.value)
            except Exception:
                logger.debug("Login check failed", exc_info=True)
            GLib.idle_add(done, result)

        def done(result):
            if not stopped():
                cancelled = prompts.cancelled
                self._end_login_check()
                self._show_login_check(kind, None if cancelled else result)
            return False

        threading.Thread(target=work, daemon=True, name="sshpilot-login-check").start()

    def _end_login_check(self) -> None:
        """Forget the running check; its worker cancels the command."""
        self._login_check_serial += 1
        self._login_check_running = None
        prompts, self._login_check_prompts = self._login_check_prompts, None
        if prompts is not None:
            prompts.close()
        self._sync_login_check()

    def _on_login_check_close(self, *_args) -> bool:
        if self._login_check_running is not None:
            self._end_login_check()
        return False

    # -- showing -----------------------------------------------------------

    def _show_login_check(self, kind, result) -> None:
        from .gtk import login_check_messages as messages

        text = "" if result is None else (
            messages.test_result_text(result) if kind is LoginCheck.LOGIN
            else messages.accepted_methods_text(result)
        )
        if result is None:
            style = ""
        elif result.outcome is LoginOutcome.LOGGED_IN:
            style = "login-check-ok" if kind is LoginCheck.LOGIN else ""
        elif kind is LoginCheck.METHODS and result.accepted:
            style = ""                  # the answer that was asked for
        else:
            style = "login-check-failed"
        self._set_login_check_text(self._login_check_row(kind), text, style)

    @staticmethod
    def _set_login_check_text(row, text: str, style: str = "") -> None:
        for name in ("login-check-ok", "login-check-failed"):
            if name == style:
                row.add_css_class(name)
            else:
                row.remove_css_class(name)
        row.set_use_markup(False)       # it can quote the SSH program
        row.set_subtitle_lines(1)       # the rest is in the tooltip
        row.set_subtitle(text)
        row.set_tooltip_text(text or None)

    def _sync_login_check(self) -> None:
        running = self._login_check_running
        testing, checking = running is LoginCheck.LOGIN, running is LoginCheck.METHODS
        self.test_connection_button.set_sensitive(not checking)
        self.test_connection_icon.set_from_icon_name(
            "media-playback-stop-symbolic" if testing else "media-playback-start-symbolic")
        if testing:
            self.test_connection_button.set_tooltip_text(_("Cancel"))
        self.accepted_methods_button.set_sensitive(not testing)
        self.accepted_methods_button.set_label(_("Cancel") if checking else _("Check"))

    def _login_check_form_changed(self, request) -> None:
        """*request*: the form as it is now. What was found out about another
        form is not shown any more."""
        if request != self._login_check_request:
            self._clear_login_check()

    def _login_check_settings_changed(self, *_args) -> None:
        request = self._login_check_request
        if request is not None and (
            self._login_check_form_settings(request) != self._login_check_settings
        ):
            self._clear_login_check()

    def _clear_login_check(self) -> None:
        if self._login_check_request is None:
            return
        self._login_check_request = None
        if self._login_check_running is not None:
            self._end_login_check()
        self._set_login_check_text(self.test_connection_button, "")
        self._set_login_check_text(self.accepted_methods_row, "")
