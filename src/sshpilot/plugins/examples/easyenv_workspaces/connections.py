"""EasyEnv machines as sshPilot SSH connections.

Every machine is reached through EasyEnv's ssh gateway, the same way the
dashboard tells people to reach one from a terminal:

    ssh -J easyenv@ssh.easyenv.io easyenv@AbC123.box.easyenv.io

The gateway is a jump host. It checks the SSH key registered on the person's
EasyEnv profile, and then carries a second, complete ssh session to the
machine's own sshd, which accepts the same key. So sshPilot's terminal, file
manager, SFTP and port forwarding all work, with nothing to install and no
token handed to ssh.

Version 2.0 ran a Python websocket client as the ProxyCommand instead. It
worked in a test profile and not on a real desktop, where the connection
never reached the machine at all; the gateway is what the terminal command
people already use goes through, so the plugin now goes through it too.
"""

from __future__ import annotations

import logging
import re
import shlex
from collections import Counter

logger = logging.getLogger(__name__)

#: The jump host, as the dashboard prints it.
GATEWAY = "easyenv@ssh.easyenv.io"

#: The name every machine is written under. The gateway reads it from the
#: forwarding request; it is never looked up on this computer.
HOST_SUFFIX = ".box.easyenv.io"

#: Always sshd inside the machine. A box's ``ssh_port`` is a NAT port for the
#: old direct path and means nothing through the gateway.
SSH_PORT = 22

#: How the machine is reached. A ProxyCommand running ``ssh -W`` is what
#: ``ProxyJump`` expands to, spelled out so the options reach the hop as well:
#: with ProxyJump the inner ssh reads only the gateway's own Host block, and a
#: first connection would stop at a host-key question inside sshPilot's
#: terminal. ``%h`` is the machine's name, which ssh fills in.
#: LogLevel=ERROR on the hop too: the gateway sends every client a banner
#: before checking its key ("EasyEnv. Add your public key in account
#: settings to connect."), which the hop's ssh printed into the terminal
#: on every connection, even when the key was then accepted.
PROXY_COMMAND = (f"ssh -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR "
                 f"-o ExitOnForwardFailure=yes -W %h:%p {GATEWAY}")

#: accept-new and a throwaway known_hosts because machines are rebuilt under
#: the same name, and a remembered key would turn every rebuild into a "REMOTE
#: HOST IDENTIFICATION HAS CHANGED" wall. LogLevel ERROR keeps the "Permanently
#: added" line that produces out of the terminal.
SSH_OPTIONS = (
    f"ProxyCommand {PROXY_COMMAND}",
    "StrictHostKeyChecking accept-new",
    "UserKnownHostsFile /dev/null",
    "LogLevel ERROR",
)


#: The sidebar group every EasyEnv machine is saved in.
GROUP = "EasyEnv"

#: Which machines are in sshPilot's connection list (the plugin setting
#: ``machines_in_connections``): every running machine, until its workspace
#: ends, or none, the machines being opened without saving them
#: (``ctx.open_unsaved_connection``, plugin API 1.17). An sshPilot without
#: that saves a machine opened from here and lists it while it runs.
ALL_RUNNING = "running"
NONE = "none"
MODES = (ALL_RUNNING, NONE)
DEFAULT_MODE = ALL_RUNNING
SETTING = "machines_in_connections"

#: The version of what connection_data writes; saved connections of an
#: older one are rewritten once. 2: LogLevel=ERROR on the gateway hop.
FORMAT = 2
FORMAT_SETTING = "connection_format"

#: RUNNING and STARTING: this module imports nothing of its
#: siblings, so it can be loaded on its own.
RUNNING = "running"
STARTING = "starting"


class SaveError(RuntimeError):
    pass


def host(box_uuid):
    return f"{box_uuid}{HOST_SUFFIX}"


def ssh_command_line(box_uuid, username):
    """What a person can paste into a terminal: the dashboard's own line."""
    return f"ssh -J {GATEWAY} {shlex.quote(username)}@{host(box_uuid)}"


def alias(text):
    """``text`` as something ssh accepts as a destination.

    The nickname is the connection's ``Host`` and what ssh is run with, and
    OpenSSH refuses a destination with a space in it ("hostname contains
    invalid characters"), so a workspace called "My lab" could be saved but
    never opened.
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text)).strip("-.")
    return cleaned or "easyenv"


def nicknames(workspace_title, machines):
    """A readable, stable nickname for each machine, keyed by machine id.

    The workspace's title alone for a workspace with one machine, which is
    what someone looks for in the sidebar. ``title-machine`` otherwise, with
    a number for machines that share a name, counted in id order so the
    numbers do not move between refreshes.
    """
    machines = [m for m in machines if m.get("uuid")]
    base = alias(workspace_title)
    if len(machines) == 1:
        return {machines[0]["uuid"]: base}
    counts = Counter(alias(m["title"]) for m in machines)
    seen = Counter()
    out = {}
    for m in sorted(machines, key=lambda m: m["uuid"]):
        label = alias(m["title"])
        if counts[label] > 1:
            seen[label] += 1
            label = f"{label}-{seen[label]}"
        out[m["uuid"]] = label if label.startswith(base) else f"{base}-{label}"
    return out


def connection_data(nickname, machine):
    """One machine (a ``model.machine_view``) as sshPilot connection data.

    Key authentication, always: the gateway accepts nothing else, and the
    machine accepts the same key. The machine's password is not written. As
    a password connection, sshPilot turned public keys off, which the
    gateway needs, and fed the password to a hop that never asks for one.

    The ProxyCommand travels as an extra config line (bundled with the other
    hop options in ``SSH_OPTIONS``); it could equally be the connection's
    ``proxy_command`` field, which the daemon accepts and the dialog shows.
    If a jump host were also set, OpenSSH would apply whichever line comes
    first in the file.
    """
    box = machine["uuid"]
    return {
        "protocol": "ssh",
        "nickname": nickname,
        "hostname": host(box),
        "host": host(box),
        "username": machine.get("user") or "easyenv",
        "port": SSH_PORT,
        "password": "",
        "auth_method": 0,
        "extra_ssh_config": "\n".join(SSH_OPTIONS),
    }


def upsert(ctx, data):
    """Create the connection, or refresh the one already there.

    Refreshed, so a connection written by an earlier version (with the old
    proxy and a password) is brought up to date the next time it is opened.
    Decided by looking first rather than by catching what ``add_connection``
    raises: the SDK documents ValueError for a duplicate, but sshPilot's
    daemon raises its own SshPilotError.
    """
    nickname = data["nickname"]
    existing = {info.nickname for info in ctx.list_connections()}
    if nickname in existing:
        if not ctx.update_connection(nickname, data):
            raise SaveError(f"could not update the connection {nickname!r}")
        return
    try:
        ctx.add_connection(data)
    except Exception:
        # Made meanwhile by something the snapshot had not seen yet.
        if not ctx.update_connection(nickname, data):
            raise


def save_workspace(ctx, view, only=None):
    """Write a workspace's machines as connections; return {machine uuid: nickname}.

    They go into the one EasyEnv group, where the other running machines
    are. ``only`` limits the writing to one machine, the one about to be
    opened; the nicknames are still worked out from all of them so they do
    not change with which button was pressed.
    """
    names = nicknames(view["title"], view["machines"])
    try:
        group = ctx.create_group(GROUP)
    except Exception:
        group = None
    for m in view["machines"]:
        nick = names.get(m["uuid"])
        if not nick or (only and m["uuid"] != only):
            continue
        upsert(ctx, connection_data(nick, m))
        if group:
            ctx.add_connection_to_group(nick, group)
    return names


def is_easyenv(info):
    """Whether a saved connection is an EasyEnv machine: its host is one of
    the gateway's names, which nothing else uses."""
    return str(getattr(info, "host", "") or "").endswith(HOST_SUFFIX)


def plan_sync(views, existing, mode, unsaved=True):
    """What the connection list needs: ``(add, delete)``.

    ``add`` is ``[(nickname, data)]``: the running machines not in the list
    yet, with ``mode`` ALL_RUNNING only. ``delete`` is the nicknames of
    EasyEnv connections whose workspace is no longer running or starting
    (ended, failed, deleted, or not in this account), and with ``mode`` NONE
    every EasyEnv connection, since machines then open unsaved. Without
    ``unsaved`` (an sshPilot that cannot open a host unsaved) NONE keeps
    the machines opened from here while they run. Only EasyEnv connections
    are ever touched, and a nickname someone else took is left to them.
    """
    alive = set()       # hosts of the machines of a running or starting workspace
    running = {}        # host -> (nickname, machine), for machines up now
    for v in views:
        if v["state"] not in (RUNNING, STARTING):
            continue
        names = nicknames(v["title"], v["machines"])
        for m in v["machines"]:
            if not m.get("uuid"):
                continue
            alive.add(host(m["uuid"]))
            if (v["state"] == RUNNING and m["state"] == RUNNING
                    and m["uuid"] in names):
                running[host(m["uuid"])] = (names[m["uuid"]], m)
    ours = [i for i in existing if is_easyenv(i)]
    if mode == NONE and unsaved:
        return [], [i.nickname for i in ours]
    delete = [i.nickname for i in ours if i.host not in alive]
    add = []
    if mode == ALL_RUNNING:
        listed = {i.host for i in ours}
        taken = {i.nickname for i in existing}
        for h, (nick, m) in running.items():
            if h not in listed and nick not in taken:
                add.append((nick, connection_data(nick, m)))
    return add, delete


def sync(ctx, views, mode, rewrite=False):
    """Bring the connection list in line with the workspaces; return the
    nicknames added, for the caller to put in the EasyEnv group (that needs
    the UI thread). A failure on one connection is logged and the rest go
    on. sshPilot before plugin API 1.17 cannot delete: ended machines then
    stay listed, as before.

    ``rewrite`` brings every EasyEnv connection still listed up to the
    current FORMAT (connection_data as it is now), once after an update."""
    unsaved = callable(getattr(ctx, "open_unsaved_connection", None))
    existing = ctx.list_connections()
    add, delete = plan_sync(views, existing, mode, unsaved)
    remove = getattr(ctx, "delete_connection", None)
    for nick in delete if callable(remove) else ():
        try:
            remove(nick)
        except Exception:  # noqa: BLE001 - sshPilot's daemon has its own reasons
            logger.warning("easyenv: could not remove the connection %s", nick, exc_info=True)
    if rewrite:
        machines = {}
        for v in views:
            for m in v["machines"]:
                if m.get("uuid"):
                    machines[host(m["uuid"])] = m
        gone = set(delete)
        for info in existing:
            m = machines.get(getattr(info, "host", ""))
            if m is None or not is_easyenv(info) or info.nickname in gone:
                continue
            try:
                upsert(ctx, connection_data(info.nickname, m))
            except Exception:  # noqa: BLE001
                logger.warning("easyenv: could not rewrite the connection %s",
                               info.nickname, exc_info=True)
    added = []
    for nick, data in add:
        try:
            upsert(ctx, data)
            added.append(nick)
        except Exception:  # noqa: BLE001
            logger.warning("easyenv: could not save the connection %s", nick, exc_info=True)
    return added
