"""Frontend-owned presentation of login profiles, previews and errors.

The daemon sends stable identifiers only: ``LoginProfileField`` plus raw
values in assignment previews, and a ``LoginProfileErrorReason`` in rejected
request details. Everything a person reads is worded and translated here.
SSH directive names stay untranslated; unexpected daemon or backend detail is
appended as an opaque diagnostic.
"""

from __future__ import annotations

from gettext import gettext as _, ngettext
from typing import Iterable, List

from ..api.errors import ErrorCode, SshPilotError
from ..api.models.login_profiles import (
    LOGIN_PROFILE_ERROR_CONNECTIONS_DETAIL,
    LOGIN_PROFILE_ERROR_KEYWORD_DETAIL,
    LOGIN_PROFILE_ERROR_REASON_DETAIL,
    LoginProfileAssignmentPreview,
    LoginProfileErrorReason,
    LoginProfileField,
    LoginProfileFieldChange,
    LoginProfileSummary,
)
from ..i18n import N_
from .login_profile_controller import KeyPassphraseStorageError, LoginProfileSecretError


# SSH directive names are technical identifiers and stay as they are.
_FIELD_LABELS = {
    LoginProfileField.USERNAME: N_("Username"),
    LoginProfileField.AUTH_METHOD: N_("Authentication"),
    LoginProfileField.KEY_SELECT_MODE: N_("Key selection"),
    LoginProfileField.IDENTITIES_ONLY: N_("Only offer listed identities"),
    LoginProfileField.IDENTITY_FILES: N_("Identity files"),
    LoginProfileField.CERTIFICATE_FILES: N_("Certificates"),
    LoginProfileField.ADD_KEYS_TO_AGENT: N_("Add keys to agent"),
    LoginProfileField.PKCS11_PROVIDER: N_("PKCS#11 provider"),
    LoginProfileField.SECURITY_KEY_PROVIDER: N_("FIDO security key provider"),
    LoginProfileField.PUBKEY_AUTH_NO: N_("Disable public key authentication"),
    LoginProfileField.FORWARD_AGENT: N_("Forward agent"),
    LoginProfileField.FORWARD_AGENT_TARGET: N_("Agent socket to forward"),
    LoginProfileField.PROXY_COMMAND: N_("Proxy command"),
    LoginProfileField.EXTRA: N_("Extra SSH options"),
}
_UNTRANSLATED_FIELD_LABELS = {
    LoginProfileField.IDENTITY_AGENT: "IdentityAgent",
}

_AUTH_METHOD_VALUES = {"0": N_("Key-based"), "1": N_("Password")}
_KEY_SELECT_MODE_VALUES = {
    "0": N_("Automatic"),
    "1": N_("Specific keys only"),
    "2": N_("Specific keys and agent"),
}
_BOOL_VALUES = {"true": N_("Yes"), "false": N_("No")}
_IDENTITIES_ONLY_VALUES = {"yes": N_("Yes"), "no": N_("No")}
_ADD_KEYS_VALUES = {
    "yes": N_("Yes"),
    "no": N_("No"),
    "ask": N_("Ask"),
    "confirm": N_("Confirm"),
}
_VALUE_TABLES = {
    LoginProfileField.AUTH_METHOD: _AUTH_METHOD_VALUES,
    LoginProfileField.KEY_SELECT_MODE: _KEY_SELECT_MODE_VALUES,
    LoginProfileField.IDENTITIES_ONLY: _IDENTITIES_ONLY_VALUES,
    LoginProfileField.PUBKEY_AUTH_NO: _BOOL_VALUES,
    LoginProfileField.FORWARD_AGENT: _BOOL_VALUES,
    LoginProfileField.ADD_KEYS_TO_AGENT: _ADD_KEYS_VALUES,
}
_EMPTY_VALUE = "—"

_REASON_TEMPLATES = {
    LoginProfileErrorReason.PROFILE_NOT_FOUND: N_("The login profile no longer exists."),
    LoginProfileErrorReason.NAME_EXISTS: N_(
        "A login profile with this name already exists."
    ),
    LoginProfileErrorReason.NAME_EMPTY: N_("Enter a name for the login profile."),
    LoginProfileErrorReason.NAME_TOO_LONG: N_("The login profile name is too long."),
    LoginProfileErrorReason.USERNAME_WHITESPACE: N_(
        "The username must not contain spaces."
    ),
    LoginProfileErrorReason.EXTRA_FORBIDDEN_BLOCK: N_(
        "Extra SSH options cannot contain Host, Match or Include lines."
    ),
    LoginProfileErrorReason.EXTRA_MANAGED_OPTION: N_(
        "{keyword} has its own setting and cannot be used in Extra SSH options."
    ),
    LoginProfileErrorReason.OPTION_REJECTED: N_(
        "OpenSSH does not accept {keyword} as set in this profile."
    ),
    LoginProfileErrorReason.SHARED_HOST: N_(
        "A login profile cannot be applied to connections that share a Host "
        "line or are listed more than once in the SSH config: {connections}"
    ),
    LoginProfileErrorReason.NOT_SSH_CONNECTION: N_(
        "Login profiles apply to SSH connections."
    ),
    LoginProfileErrorReason.GROUP_NOT_FOUND: N_("The group no longer exists."),
    LoginProfileErrorReason.REPLACEMENT_INVALID: N_(
        "The replacement login profile is no longer available."
    ),
    LoginProfileErrorReason.BACKUP_INVALID: N_("The login profile backup is invalid."),
    LoginProfileErrorReason.PROFILES_UNAVAILABLE: N_(
        "Login profiles are unavailable: their file could not be read."
    ),
    LoginProfileErrorReason.SECRET_STORAGE_UNAVAILABLE: N_(
        "Secure storage is not available for login profile passwords."
    ),
}

# The error detail each of these templates names, as its placeholder.
_REASON_PARAMETERS = {
    LoginProfileErrorReason.EXTRA_MANAGED_OPTION: LOGIN_PROFILE_ERROR_KEYWORD_DETAIL,
    LoginProfileErrorReason.OPTION_REJECTED: LOGIN_PROFILE_ERROR_KEYWORD_DETAIL,
    LoginProfileErrorReason.SHARED_HOST: LOGIN_PROFILE_ERROR_CONNECTIONS_DETAIL,
}

_ERROR_CODE_TEMPLATES = {
    ErrorCode.STALE_EDITOR: N_(
        "The login profile was changed elsewhere. Reopen it and try again."
    ),
    ErrorCode.CONNECTION_NOT_FOUND: N_("The connection no longer exists."),
    ErrorCode.SECRET_STORAGE_FAILED: N_(
        "The password could not be stored in secure storage."
    ),
    ErrorCode.DAEMON_UNAVAILABLE: N_("Daemon connection unavailable."),
    ErrorCode.TRANSPORT_CLOSED: N_("Daemon connection unavailable."),
    ErrorCode.UNSUPPORTED_CAPABILITY: N_(
        "The SSH Pilot daemon does not support login profiles."
    ),
}


# ---------------------------------------------------------------------------
# Profiles and assignment previews
# ---------------------------------------------------------------------------

def field_label(field: LoginProfileField) -> str:
    """The label of one profile-owned setting."""
    if field in _UNTRANSLATED_FIELD_LABELS:
        return _UNTRANSLATED_FIELD_LABELS[field]
    return _(_FIELD_LABELS[field])


def format_field_value(field: LoginProfileField, raw: str) -> str:
    """One raw preview value as display text (lists joined on one line)."""
    if not raw:
        return _EMPTY_VALUE
    table = _VALUE_TABLES.get(field)
    if table is not None and raw in table:
        return _(table[raw])
    return ", ".join(line for line in raw.splitlines() if line) or _EMPTY_VALUE


def format_field_change(change: LoginProfileFieldChange) -> str:
    """``Label: before → after`` for one changed setting."""
    return _("{label}: {before} → {after}").format(
        label=field_label(change.field),
        before=format_field_value(change.field, change.before),
        after=format_field_value(change.field, change.after),
    )


def format_preview(previews: Iterable[LoginProfileAssignmentPreview]) -> str:
    """Plain-text diff for a confirmation dialog (empty when nothing changes)."""
    lines: List[str] = []
    for preview in previews:
        if not preview.changes:
            continue
        lines.append(f"{preview.connection_id}:")
        lines.extend(f"  {format_field_change(change)}" for change in preview.changes)
    return "\n".join(lines)


def format_update_replacement(preview) -> str:
    """The confirmation for a profile edit that takes over user-set values.

    Empty when the edit replaces none (no confirmation needed).
    """
    replaced = tuple(getattr(preview, "replaced", ()) or ())
    if not replaced:
        return ""
    fields = []
    for item in replaced:
        for change in item.changes:
            if change.field not in fields:
                fields.append(change.field)
    total = int(getattr(preview, "linked_count", 0) or len(replaced))
    return ngettext(
        "This replaces the following user-set values on {count} of {total} "
        "linked connection: {fields}.",
        "This replaces the following user-set values on {count} of {total} "
        "linked connections: {fields}.",
        total,
    ).format(
        count=len(replaced),
        total=total,
        fields=", ".join(field_label(field) for field in fields),
    )


def format_changes_inline(changes: Iterable[LoginProfileFieldChange]) -> str:
    """The changes for one connection on a single line (row subtitles)."""
    return "; ".join(format_field_change(change) for change in changes)


def profile_summary_line(profile: LoginProfileSummary) -> str:
    """Short one-line description for rows and subtitles."""
    settings = profile.settings
    parts = []
    if settings.username:
        parts.append(settings.username)
    from ..connection_dialog_auth import AuthPolicy, split_policy_lines
    from ..core.connections.auth_preferences import password_comes_first

    # As the profile's authentication section reads its lines: the order,
    # without the methods the profile itself disables.
    policy = AuthPolicy.from_lines(split_policy_lines(settings.extra_ssh_config)[0])
    methods = [
        method for method in (policy.order or ())
        if policy.own_switch(method) is not False
    ]
    if settings.auth_method == 1 or password_comes_first(methods):
        parts.append(_("password"))
    elif settings.identity_files:
        parts.append(", ".join(path.rsplit("/", 1)[-1] for path in settings.identity_files))
    return " · ".join(parts)


def extra_option_has_own_setting(extra_text: str) -> str:
    """The message for an Extra SSH options text that sets an option the
    editor's authentication section owns; empty when it sets none.

    A line typed there would stand above the section's own and decide the
    setting without the section showing it.
    """
    import re

    from ..connection_dialog_auth import is_policy_line

    for line in (extra_text or "").splitlines():
        if is_policy_line(line):
            # The keyword as typed.
            return _(
                _REASON_TEMPLATES[LoginProfileErrorReason.EXTRA_MANAGED_OPTION]
            ).format(keyword=re.split(r"[\s=]", line.strip(), maxsplit=1)[0])
    return ""


def format_detached_connections(count: int) -> str:
    """Counted notice for connections detached after an SSH config edit."""
    return ngettext(
        "{count} connection was detached from its login profile because "
        "its SSH config was edited.",
        "{count} connections were detached from their login profile because "
        "their SSH config was edited.",
        count,
    ).format(count=count)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

def format_login_profile_error(error: BaseException) -> str:
    """Translate a login profile failure; keep unexpected detail opaque."""
    if isinstance(error, LoginProfileSecretError):
        return (
            _("The profile was saved, but a password or passphrase could not be stored.")
            + "\n\n"
            + format_login_profile_error(error.error)
        )
    if isinstance(error, KeyPassphraseStorageError):
        return _("The key passphrase could not be stored.")
    if isinstance(error, SshPilotError):
        message = _reason_message(error)
        if message is not None:
            return message
        template = _ERROR_CODE_TEMPLATES.get(error.code)
        if template is not None:
            return _(template)
    message = _("The login profile operation failed.")
    diagnostic = str(getattr(error, "message", None) or error).strip()
    return f"{message}\n\n{diagnostic}" if diagnostic else message


def _reason_message(error: SshPilotError):
    details = error.details
    try:
        reason = LoginProfileErrorReason(details.get(LOGIN_PROFILE_ERROR_REASON_DETAIL))
    except ValueError:
        return None  # no reason, or one from a newer daemon
    template = _REASON_TEMPLATES.get(reason)
    if template is None:
        return None  # INVALID_VALUE: the generic message plus the diagnostic
    parameter = _REASON_PARAMETERS.get(reason)
    if parameter is not None:
        value = details.get(parameter)
        if type(value) is not str or not value:
            return None
        return _(template).format(**{parameter: value})
    return _(template)
