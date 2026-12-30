"""What Test Connection and the check of the server's login methods say."""
from __future__ import annotations

from gettext import gettext as _

from ..api.errors import ErrorCode
from ..api.models.broadcast import HostCommandFailureCode
from ..connection_dialog_auth import method_label
from ..i18n import N_
from ..ssh_login_check import LoginOutcome, LoginResult

_FAILURES = {
    LoginOutcome.DENIED: N_("The login was refused"),
    LoginOutcome.JUMP_HOST: N_("Could not log in to the jump host"),
    LoginOutcome.HOST_KEY: N_("The server's host key was not accepted"),
    LoginOutcome.NAME_NOT_FOUND: N_("No server was found under this address"),
    LoginOutcome.REFUSED: N_("The server refused the connection"),
    LoginOutcome.UNREACHABLE: N_("The server could not be reached"),
    LoginOutcome.NO_RESPONSE: N_("No response"),
    LoginOutcome.TIMED_OUT: N_("The connection timed out"),
}


_NOT_TRIED = {
    HostCommandFailureCode.PRE_CONNECT_FAILED: N_("The pre-connect step failed"),
    HostCommandFailureCode.LAUNCH_FAILED: N_("SSH could not be started"),
    ErrorCode.SESSION_STARTUP_FAILED: N_("SSH could not be started"),
    ErrorCode.DAEMON_UNAVAILABLE: N_("Daemon connection unavailable."),
    ErrorCode.DAEMON_SHUTTING_DOWN: N_("Daemon connection unavailable."),
    ErrorCode.TRANSPORT_CLOSED: N_("Daemon connection unavailable."),
    ErrorCode.TRANSPORT_TIMEOUT: N_("Daemon connection unavailable."),
}


def _failure_text(result: LoginResult) -> str:
    template = _FAILURES.get(result.outcome) or _NOT_TRIED.get(result.code)
    if template is not None:
        return _(template)
    if result.detail:
        # {detail} is the SSH program's own message, in English.
        return _("Could not connect: {detail}").format(detail=result.detail)
    return _("Could not connect")


def methods_text(methods) -> str:
    return ", ".join(method_label(method) for method in methods)


def test_result_text(result: LoginResult) -> str:
    if result.outcome is LoginOutcome.LOGGED_IN:
        if result.method and result.method != "none":
            return _("Connected using {method}").format(method=method_label(result.method))
        return _("Connected")
    if result.outcome is LoginOutcome.DENIED:
        if result.accepted:
            return _("The login was refused. The server accepts: {methods}").format(
                methods=methods_text(result.accepted))
    return _failure_text(result)


def accepted_methods_text(result: LoginResult) -> str:
    if result.outcome is LoginOutcome.DENIED and result.accepted:
        return methods_text(result.accepted)
    if result.outcome is LoginOutcome.LOGGED_IN:
        return _("The server lets this user in without a login")
    return _failure_text(result)
