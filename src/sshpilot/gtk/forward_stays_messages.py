"""What the connection editor says of forwards that stay on after a change.

A shared connection keeps the forwards it opened until it ends, whatever the
rules say by then; this only tells.
"""

from __future__ import annotations

from gettext import gettext as _
from gettext import ngettext
from typing import Collection, List

from ..api.models.operations import SharedLogin
from ..shared_login_users import DASHBOARD, DOCKER_CONSOLE, STATUS_BAR


def _until(lingers) -> str:
    if lingers is None:
        return _("Connection sharing is on. Forwards you turn off, change or delete "
                 "stay on until the shared connection ends.")
    if not lingers:
        return _("Connection sharing is on. Forwards you turn off, change or delete "
                 "stay on until everything using this host is closed.")
    if lingers % 60 == 0:
        count = lingers // 60
        return ngettext(
            "Connection sharing is on. Forwards you turn off, change or delete "
            "stay on until {count} minute after everything using this host is closed.",
            "Connection sharing is on. Forwards you turn off, change or delete "
            "stay on until {count} minutes after everything using this host is closed.",
            count).format(count=count)
    return ngettext(
        "Connection sharing is on. Forwards you turn off, change or delete "
        "stay on until {count} second after everything using this host is closed.",
        "Connection sharing is on. Forwards you turn off, change or delete "
        "stay on until {count} seconds after everything using this host is closed.",
        lingers).format(count=lingers)


def _users(login: SharedLogin, features: Collection[str]) -> List[str]:
    found = []
    if count := len(login.terminals):
        found.append(ngettext("{count} terminal", "{count} terminals", count).format(count=count))
    if login.file_managers == 1:
        found.append(_("file manager"))
    elif count := login.file_managers:
        found.append(ngettext(
            "{count} file manager", "{count} file managers", count).format(count=count))
    if DASHBOARD in features:
        found.append(_("dashboard"))
    if STATUS_BAR in features:
        found.append(_("status bar"))
    if DOCKER_CONSOLE in features:
        found.append(_("Docker Console"))
    # Those three ask the host by running commands: do not name them twice.
    if (count := login.commands) and not features:
        found.append(ngettext(
            "{count} running command", "{count} running commands", count).format(count=count))
    if count := login.outside:
        found.append(ngettext(
            "{count} other SSH session", "{count} other SSH sessions", count).format(count=count))
    return found


def forwards_stay_text(login: SharedLogin, features: Collection[str]) -> str:
    """When such forwards end, and what is open now where all of it is known."""

    text = _until(login.lingers_seconds)
    users = _users(login, features) if login.complete else []
    if users:
        # Translators: {list} is for example "2 terminals, file manager".
        text += "\n" + _("Open now: {list}.").format(
            # Translators: between the items of that list.
            list=_(", ").join(users))
    return text
