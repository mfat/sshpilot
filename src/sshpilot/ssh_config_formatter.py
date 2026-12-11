"""Serialization of connection data to ssh_config text.

Pure functions — no filesystem, no GObject, no manager state. The daemon
repository owns reading/writing files (atomic writes, signals) and delegates
rendering here:

- ``format_ssh_config_entry(data)`` renders a complete Host block from a
  connection-data dict (managed directives + extra_ssh_config verbatim).
- ``merged_block_lines(old_block, data)`` renders a *surgical edit* of an
  existing block: managed directives are re-emitted from data while comments,
  blank lines, and unknown directives keep their authored form and position.
"""

import ipaddress
import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from .core.forwards.validation import check_forwarding_rule_values
from .ssh_config_document import (
    HostBlock,
    _openssh_argv_split,
    _split_config_option,
    _split_keyword,
    split_config_lines,
    strip_inline_comment,
)

logger = logging.getLogger(__name__)

SSH_UUID_MARKER = "# sshpilot:ConnectionUUID"

# Directives the app owns end-to-end: parsed into typed Connection fields and
# re-emitted from data by format_ssh_config_entry. Anything else in a Host
# block is "unknown" — surfaced through extra_ssh_config for editing and
# preserved verbatim (authored form) by the surgical block merge on save.
# (``__host_tokens``/``__pre_command``-style dunder keys are parse artifacts
# in the data dict, not directives.)
MANAGED_HOST_OPTIONS = frozenset({
    'host', 'hostname', 'aliases', 'port', 'user', 'identityfile', 'certificatefile',
    'forwardx11', 'localforward', 'remoteforward', 'dynamicforward',
    'proxycommand', 'proxyjump', 'forwardagent', 'localcommand', 'remotecommand', 'requesttty',
    'identitiesonly', 'permitlocalcommand',
    'identityagent', 'addkeystoagent', 'pkcs11provider', 'securitykeyprovider',
})


def _authored_directives(data: Dict[str, Any]) -> frozenset:
    """Lowercased directives the Host block itself authored.

    Populated by the config loader as ``__authored_directives``. An empty set
    means "unknown" (a record that did not come from a parsed Host block), so
    callers must treat absence as "no evidence", never as "authored nothing".
    """
    raw = data.get('__authored_directives') or ()
    if not isinstance(raw, (tuple, list, set, frozenset)):
        return frozenset()
    return frozenset(
        str(name).strip().lower() for name in raw if str(name).strip()
    )


# Keys this formatter writes, each onto a single ssh_config line. A line break
# in one of them would start a directive of the caller's choosing (a
# ProxyCommand runs locally), so they are refused here as well as at the API
# boundary. ``extra_ssh_config`` is written one line per entry on purpose.
_SINGLE_LINE_KEYS = (
    'nickname', 'host', 'hostname', 'username', 'port', 'keyfile',
    'certificate', 'identity_files', 'certificate_files', 'identity_agent',
    'add_keys_to_agent', 'pkcs11_provider', 'security_key_provider',
    'proxy_command', 'proxy_jump', 'local_command', 'remote_command',
    'request_tty', 'forward_agent_target', 'forwarding_rules',
)


def _refuse_line_breaks(data: Dict[str, Any]) -> None:
    from .api.models.common import has_control_characters

    def _check(key: str, value: Any, allow_newlines: bool = False) -> None:
        if isinstance(value, str):
            if has_control_characters(value, allow_newlines=allow_newlines):
                raise ValueError(
                    f"{key} must not contain line breaks or control characters"
                )
        elif isinstance(value, (list, tuple)):
            for item in value:
                _check(key, item, allow_newlines)
        elif isinstance(value, dict):
            for item in value.values():
                _check(key, item, allow_newlines)

    for key in _SINGLE_LINE_KEYS:
        _check(key, data.get(key))
    _check('extra_ssh_config', data.get('extra_ssh_config'), allow_newlines=True)


def hostname_config_value(host: str) -> str:
    """Spell *host* for a ``HostName`` line.

    HostName expands ``%`` tokens, so an IPv6 zone delimiter must be written
    ``%%`` (``fe80::1%eth0`` otherwise fails as "unknown key %e"). Only a
    literal scoped IPv6 address is escaped; ``%h`` templates stay as typed.
    Brackets are an entry-field spelling OpenSSH does not take here:
    ``HostName [::1]`` fails as "Could not resolve hostname".
    """
    if host.startswith('[') and host.endswith(']'):
        try:
            ipaddress.ip_address(host[1:-1])
        except ValueError:
            pass
        else:
            host = host[1:-1]
    if '%' in host:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return host
        if address.version == 6:
            return host.replace('%', '%%')
    return host


def ssh_config_token(value: str) -> str:
    """Encode *value* as one ssh_config argument OpenSSH reads back unchanged.

    OpenSSH's argv_split() splits on whitespace, strips quotes, treats a
    backslash before another backslash, a quote or (unquoted) a space as an
    escape, and keeps any other backslash; a leading ``#`` is a comment and
    a leading ``=`` the keyword separator. A value none of that changes is
    written as is, so ``C:\\Users\\me\\key`` and ``DOMAIN\\user`` keep
    their spelling. Anything else is double-quoted with backslashes and
    double quotes escaped.
    """
    if (
        value
        and value[0] not in '#='
        and not any(c.isspace() or c in '"\'' for c in value)
        and '\\\\' not in value
    ):
        return value
    escaped = value.replace('\\', '\\\\').replace('"', '\\"')
    return f'"{escaped}"'


def decode_ssh_config_token(val: Any) -> Any:
    """Read the first ssh_config argument the way OpenSSH's argv_split() does.

    Quotes delimit, ``\\\\``, ``\\"`` and ``\\'`` (and, outside quotes,
    an escaped space) are escapes, and any other backslash is literal.
    Unquoted whitespace ends the argument, and an unquoted ``#`` that starts
    one begins a comment: ``User alice # owner`` is ``alice``, while
    ``a#b`` and ``"a # b"`` keep their ``#``.
    The inverse of :func:`ssh_config_token`. Stripping only the outer
    quotes would show an escaped value with its escapes (``C:\\\\Users``)
    and let the next save escape it again.
    """
    if not isinstance(val, str):
        return val
    out = []
    quote = ""
    started = False
    i = 0
    while i < len(val):
        c = val[i]
        nxt = val[i + 1] if i + 1 < len(val) else ""
        if not quote and c in " \t":
            if started:
                break
            i += 1
            continue
        if not quote and not started and c == "#":
            break
        started = True
        if c == "\\" and (nxt in ("'", '"', "\\") or (not quote and nxt == " ")):
            out.append(nxt)
            i += 2
            continue
        if not quote and c in ('"', "'"):
            quote = c
        elif quote and c == quote:
            quote = ""
        else:
            out.append(c)
        i += 1
    return "".join(out)


def format_ssh_config_entry(data: Dict[str, Any]) -> str:
    """Format connection data as SSH config entry"""
    _refuse_line_breaks(data)
    def _quote_token(token: str) -> str:
        if not token:
            return '""'
        # Unquoted, "Host #db" is a comment and "Host =db" names alias "db";
        # quoted, OpenSSH matches the literal name.
        if any(c.isspace() for c in token) or token[0] in '#=':
            return f'"{token}"'
        return token

    def _format_forward_host(host: str) -> str:
        host = (host or '').strip()
        if not host:
            return host
        if ':' in host and not (host.startswith('[') and host.endswith(']')):
            return f"[{host}]"
        return host

    host = data.get('hostname')
    if host is None:
        host = data.get('host', '')
    nickname = data.get('nickname') or host
    primary_token = _quote_token(nickname)
    lines = [f"Host {primary_token}"]

    # Add basic connection info
    if host != '' and host != nickname:
        # One OpenSSH token: a space or quote in a value (an import can carry
        # one) otherwise made OpenSSH reject the whole config file.
        lines.append(f"    HostName {ssh_config_token(hostname_config_value(host))}")
    # Omit User when empty: a bare "User" line is a fatal ssh_config parse
    # error that makes ssh reject the ENTIRE file. An empty value here means
    # the block never authored a User, so OpenSSH resolves it (possibly from a
    # global block) — writing one would silently change which account is used.
    username = str(data.get('username', '') or '').strip()
    if username:
        lines.append(f"    User {ssh_config_token(username)}")

    # Port 22 is written only when the block actually authored it; otherwise it
    # is this module's default and emitting it would override an inherited Port.
    authored = _authored_directives(data)
    port = data.get('port')
    if port and (port != 22 or 'port' in authored):
        lines.append(f"    Port {port}")

    # Proxy settings. ProxyJump and ProxyCommand may coexist in one block;
    # OpenSSH applies the first line and ignores the second, so the dialog
    # shows both and saves are never refused. New blocks render Jump-then-
    # Command; edits keep the old block's proxy order (see
    # _order_proxy_lines_like_block) so a save cannot flip the route.
    proxy_jump = data.get('proxy_jump') or []
    if isinstance(proxy_jump, str):
        proxy_jump = [h.strip() for h in re.split(r'[\s,]+', proxy_jump) if h.strip()]
    if proxy_jump:
        lines.append(f"    ProxyJump {ssh_config_token(','.join(proxy_jump))}")
    proxy_command = (data.get('proxy_command') or '').strip()
    if proxy_command:
        lines.append(f"    ProxyCommand {proxy_command}")
    if data.get('forward_agent'):
        # ForwardAgent also accepts a socket path / $ENV per ssh_config(5).
        forward_target = str(data.get('forward_agent_target') or '').strip()
        lines.append(f"    ForwardAgent {forward_target or 'yes'}")
    elif data.get('forward_agent_explicit_no'):
        lines.append("    ForwardAgent no")

    # IdentityFile/IdentitiesOnly per the key selection
    keyfile = data.get('keyfile') or data.get('private_key')
    key_select_mode = int(data.get('key_select_mode', 0) or 0)
    dedicated_key = key_select_mode in (1, 2)

    def _clean_list(values, placeholder_prefix):
        cleaned = []
        for value in values:
            if not isinstance(value, str):
                continue
            stripped = value.strip()
            if not stripped or stripped.lower().startswith(placeholder_prefix):
                continue
            if stripped not in cleaned:
                cleaned.append(stripped)
        return cleaned

    # Which keys, certificates and agents to use is independent of the login
    # order: a password-first host can still need its own key or
    # certificate, so these lines are written in both modes.
    # ssh_config(5) allows multiple IdentityFile/CertificateFile entries;
    # write the full list when present, falling back to the primary key.
    identity_files = _clean_list(
        data.get('identity_files') or ([keyfile] if keyfile else []),
        'select key file',
    )
    # Only write IdentityFile when using a dedicated key mode
    if dedicated_key and identity_files:
        key_lines = [f"    IdentityFile {ssh_config_token(kf)}" for kf in identity_files]
        # A block may write "none" beside real keys. OpenSSH skips it, but
        # it is the user's line: it goes back where the block had it.
        none_index = data.get('__identity_none_index')
        if data.get('identity_file_none') and type(none_index) is int:
            key_lines.insert(
                max(0, min(none_index, len(key_lines))), "    IdentityFile none"
            )
        lines.extend(key_lines)
    elif data.get('identity_file_none'):
        lines.append("    IdentityFile none")

    # IdentitiesOnly is its own setting: a block may set it without naming a
    # key (the identities then come from other blocks or the agent).
    if key_select_mode == 1:
        lines.append("    IdentitiesOnly yes")
    elif data.get('identities_only_explicit_no'):
        lines.append("    IdentitiesOnly no")

    # Add certificate(s) if specified (exclude placeholder text)
    certificate_files = _clean_list(
        data.get('certificate_files') or ([data.get('certificate')] if data.get('certificate') else []),
        'select certificate',
    )
    for cert in certificate_files:
        lines.append(f"    CertificateFile {ssh_config_token(cert)}")

    # Agent / hardware key sources (the key may come from an agent socket, a
    # PKCS#11 smartcard, or a FIDO security key rather than a file).
    ident_agent = (data.get('identity_agent') or '').strip()
    if ident_agent:
        lines.append(f"    IdentityAgent {ssh_config_token(ident_agent)}")
    add_keys = (data.get('add_keys_to_agent') or '').strip()
    if add_keys:
        lines.append(f"    AddKeysToAgent {add_keys}")
    pkcs11 = (data.get('pkcs11_provider') or '').strip()
    if pkcs11:
        lines.append(f"    PKCS11Provider {ssh_config_token(pkcs11)}")
    sk_provider = (data.get('security_key_provider') or '').strip()
    if sk_provider:
        lines.append(f"    SecurityKeyProvider {ssh_config_token(sk_provider)}")

    # The login order and the per-method switches (PreferredAuthentications,
    # PubkeyAuthentication, ...) are not generated here: they are ordinary
    # lines of the block, carried in ``extra_ssh_config`` exactly as written
    # (see core/connections/auth_preferences.py).

    # Add X11 forwarding if enabled
    if data.get('x11_forwarding', False):
        lines.append("    ForwardX11 yes")
    elif data.get('x11_forwarding_explicit_no'):
        lines.append("    ForwardX11 no")

    # The pre-connection command is deliberately *not* written here any more.
    # It lived as a ``# sshpilot:PreCommand`` comment inside the Host block,
    # which reads like a directive OpenSSH honours and is not one. It is an
    # SSH Pilot action that happens before connecting, so it belongs with
    # Wake-on-LAN in connections.json metadata. The loader still parses the
    # old comment (see ssh_config_loader), so an existing one keeps working
    # until the block is next written -- at which point it disappears, which
    # is the migration.

    # Add LocalCommand if specified, ensure PermitLocalCommand (write exactly as provided)
    local_cmd = (data.get('local_command') or '').strip()
    if local_cmd:
        lines.append("    PermitLocalCommand yes")
        lines.append(f"    LocalCommand {local_cmd}")

    # Preserve an authored RequestTTY token (yes/no/force/auto have distinct
    # ssh semantics); legacy bool True from older stored data degrades to yes.
    tty_token = data.get('request_tty')
    if isinstance(tty_token, str) and tty_token.strip().lower() in ('yes', 'no', 'force', 'auto'):
        tty_token = tty_token.strip().lower()
    elif tty_token:
        tty_token = 'yes'
    else:
        tty_token = ''

    # Preserve RemoteCommand without inventing TTY policy. RequestTTY changes
    # command semantics and is emitted only when the user authored it.
    remote_cmd = (data.get('remote_command') or '').strip()
    if remote_cmd:
        lines.append(f"    RemoteCommand {remote_cmd}")
        if tty_token:
            lines.append(f"    RequestTTY {tty_token}")
    elif tty_token:
        lines.append(f"    RequestTTY {tty_token}")

    # Add port forwarding rules if any (ensure sane defaults)
    for rule in data.get('forwarding_rules', []):
        start = len(lines)
        try:
            check_forwarding_rule_values(rule)
        except ValueError as exc:
            # Imports reach this writer without the API's checks.
            logger.warning("Not writing forwarding rule: %s", exc)
            continue
        listen_addr = (rule.get('listen_addr') or '').strip()
        listen_port = rule.get('listen_port', '')
        if not listen_port:
            continue
        # An empty bind address is written without a host prefix (omitted), so
        # ssh/GatewayPorts decides the bind, for every forward type.
        listen_host = _format_forward_host(listen_addr)
        listen_spec = f"{listen_host}:{listen_port}" if listen_host else f"{listen_port}"

        if rule.get('type') == 'local':
            dest_host = rule.get('remote_host', '')
            dest_spec = f"{_format_forward_host(dest_host) or dest_host}:{rule.get('remote_port', '')}"
            lines.append(f"    LocalForward {listen_spec} {dest_spec}")
        elif rule.get('type') == 'remote':
            # Single-argument (SOCKS) form has no destination. A destination
            # needs both a host and a port; if either is missing fall back to
            # the SOCKS form rather than emitting a malformed "host:" spec.
            dest_host = rule.get('local_host') or rule.get('remote_host', '')
            dest_port = rule.get('local_port') or rule.get('remote_port')
            if rule.get('socks') or not dest_host or not dest_port:
                lines.append(f"    RemoteForward {listen_spec}")
            else:
                # For RemoteForward we forward remote listen -> local destination
                dest_spec = f"{_format_forward_host(dest_host) or dest_host}:{dest_port}"
                lines.append(f"    RemoteForward {listen_spec} {dest_spec}")
        elif rule.get('type') == 'dynamic':
            lines.append(f"    DynamicForward {listen_spec}")

        if not rule.get('enabled', True) and len(lines) > start:
            lines[-1] = "    # sshpilot:DisabledForward " + lines[-1].strip()

    # Add extra SSH config parameters if provided
    extra_config = data.get('extra_ssh_config', '').strip()
    if extra_config:
        # Split by lines and add each line as a separate config option
        for line in extra_config.split('\n'):
            line = line.strip()
            if line and not line.startswith('#'):  # Skip empty lines and comments
                # Ensure proper indentation
                if not line.startswith('    '):
                    line = f"    {line}"
                lines.append(line)

    return '\n'.join(lines)


def _order_proxy_lines_like_block(managed_body: List[str], old_lines) -> None:
    """Reorder ProxyJump/ProxyCommand lines in *managed_body* in place.

    When the old block authored ProxyCommand before ProxyJump, move the
    re-emitted ProxyCommand line ahead of the ProxyJump line so an edit
    preserves the order OpenSSH resolves (first line wins). Otherwise —
    including new blocks — the formatter's Jump-then-Command order stands.
    """
    jump_idx = command_idx = None
    for index, raw in enumerate(managed_body):
        key = _split_keyword(raw.strip())[0]
        if key == 'proxyjump' and jump_idx is None:
            jump_idx = index
        elif key == 'proxycommand' and command_idx is None:
            command_idx = index
    if jump_idx is None or command_idx is None or command_idx < jump_idx:
        return
    first_old = None
    for raw in (old_lines or [])[1:]:
        stripped = raw.strip()
        if not stripped or stripped.startswith('#'):
            continue
        key = _split_keyword(stripped)[0]
        if key in ('proxyjump', 'proxycommand'):
            first_old = key
            break
    if first_old == 'proxycommand':
        managed_body[jump_idx], managed_body[command_idx] = (
            managed_body[command_idx], managed_body[jump_idx],
        )


_PATH_SPELLING_KEYS = ('identityfile', 'certificatefile')
# One-argument directives compared by their decoded value: an unchanged
# value keeps its authored line, inline comment and quoting included.
_TOKEN_SPELLING_KEYS = (
    'user', 'hostname', 'identityagent', 'pkcs11provider', 'securitykeyprovider',
)


# Directives that may appear several times, in an order that matters (keys
# are tried, forwards opened, in file order).
_ACCUMULATING_MANAGED_KEYS = (
    'identityfile', 'certificatefile', 'localforward', 'remoteforward',
    'dynamicforward',
)
_FORWARD_KEYS = ('localforward', 'remoteforward', 'dynamicforward')


def _directive_reading(key: str, value: Any) -> str:
    """What a directive's value means to the loader, for comparing spellings.

    Without an inline comment; one-argument values decoded, and key and
    certificate paths then expanded (%-tokens, $VAR, ~); other values as
    written. Whitespace is not collapsed: inside quotes it is part of the
    value (``ProxyCommand "/tmp/proxy  helper"``).
    """
    from .core.ssh_config_effective import expand_ssh_tokens

    text = strip_inline_comment(key, str(value)) or ''
    if key in _FORWARD_KEYS and text.startswith(':'):
        # ":8080" and "*:8080" both listen on every interface; the loader
        # reads the first as the second, and the authored one stays.
        return '*' + text
    if key not in _PATH_SPELLING_KEYS + _TOKEN_SPELLING_KEYS:
        return text
    text = decode_ssh_config_token(text)
    if key not in _PATH_SPELLING_KEYS:
        return text
    return os.path.expanduser(os.path.expandvars(expand_ssh_tokens(text)))


def _line_reading(raw: str) -> Optional[Tuple[str, str]]:
    key, value = _split_config_option(raw.strip())
    if key is None or not value:
        return None
    return key.lower(), _directive_reading(key.lower(), value)


def _unchanged_managed_lines(old_lines, managed_body: List[str]):
    """Pair authored managed lines with emitted lines that read the same.

    Returns ``(old indexes, emitted indexes)`` of the unchanged pairs. A
    one-value directive pairs with the first emitted line of equal reading;
    an accumulating one only when its whole ordered list is unchanged, so a
    reordered key list counts as an edit.
    """
    old = [
        (index, _line_reading(raw)) for index, raw in enumerate(old_lines)
        if index and raw.strip() and not raw.strip().startswith('#')
        and _split_keyword(raw.strip())[0] in MANAGED_HOST_OPTIONS
    ]
    # Forwards the editor does not show as rules (Unix-domain sockets, port
    # 0, ...) are outside its ownership. Preserve their authored lines even
    # when the editable rules are replaced.
    from .core.connections.ssh_config_loader import forward_spec_is_editable

    unsupported = {
        i for i, reading in old
        if reading is not None and reading[0] in _FORWARD_KEYS
        and not forward_spec_is_editable(*reading)
    }
    old = [(i, r) for i, r in old if i not in unsupported]
    new = [(index, _line_reading(raw)) for index, raw in enumerate(managed_body)]
    old = [(i, r) for i, r in old if r is not None]
    new = [(i, r) for i, r in new if r is not None]
    kept_old, kept_new = set(unsupported), set()
    for key in _ACCUMULATING_MANAGED_KEYS:
        old_seq = [(i, r) for i, r in old if r[0] == key]
        new_seq = [(i, r) for i, r in new if r[0] == key]
        if [r for _i, r in old_seq] == [r for _i, r in new_seq]:
            kept_old.update(i for i, _r in old_seq)
            kept_new.update(i for i, _r in new_seq)
    seen = set()
    for old_index, reading in old:
        if reading[0] in _ACCUMULATING_MANAGED_KEYS:
            continue
        # Only the first line of a one-value directive is the one ssh uses.
        # A repeat further down is ignored by OpenSSH and never pairs with
        # the edited value: "ProxyJump b1 / ProxyCommand / ProxyJump b2"
        # edited to b2 would otherwise keep the repeat, drop the first line
        # and leave ProxyCommand deciding the route.
        if reading[0] in seen:
            continue
        seen.add(reading[0])
        match = next(
            (i for i, r in new if r == reading and i not in kept_new), None
        )
        if match is not None:
            kept_old.add(old_index)
            kept_new.add(match)
    return kept_old, kept_new


def _keep_authored_path_spellings(managed_body: List[str], old_lines) -> None:
    """Write unchanged directives the way the block already spells them.

    An emitted line whose value reads the same as an authored line of the
    same directive keeps the authored text, inline comment included
    (``Port 2222 # alternate``).

    The loader expands ``~``, ``$VAR`` and ``%d`` so the app can open the
    files, and that expanded path is what comes back on save. Re-emitting it
    would turn ``IdentityFile ~/.ssh/id`` into ``/home/alice/.ssh/id`` on any
    edit that touches the key directives, which breaks a config shared across
    machines or users. A re-emitted path that names the same file as an
    authored one keeps the authored text.
    """
    expand = _directive_reading
    authored: Dict[Tuple[str, str], str] = {}
    for raw in (old_lines or [])[1:]:
        stripped = raw.strip()
        if not stripped or stripped.startswith('#'):
            continue
        key, value = _split_config_option(stripped)
        if key is None or not value:
            continue
        authored.setdefault((key.lower(), expand(key.lower(), value)), value)

    for index, raw in enumerate(managed_body):
        key, value = _split_config_option(raw.strip())
        if key is None or not value:
            continue
        original = authored.get((key.lower(), expand(key.lower(), value)))
        if original is not None and original != value:
            indent = raw[:len(raw) - len(raw.lstrip())]
            managed_body[index] = f"{indent}{key} {original}\n"


def merged_block_lines(old_block: Optional[HostBlock],
                       new_data: Dict[str, Any]) -> List[str]:
    """Render the edited Host block surgically instead of wholesale.

    Managed directives (MANAGED_HOST_OPTIONS) are re-emitted from *new_data*.
    An authored managed line that reads the same as an emitted one stays
    as written and where it is (spelling, separator, comment); the changed
    and new lines take the place of the first authored line they replace,
    else follow the last managed line. A save that changes nothing leaves
    the block byte for byte. Comments,
    blank lines, and unknown directives keep their authored form and
    position. Unknown directives are reconciled against the payload's
    ``extra_ssh_config``: an entry still present there keeps its authored
    line; an entry the user removed in the editor is dropped; entries the
    user added are appended. A payload with no ``extra_ssh_config`` key
    (programmatic callers) preserves every authored unknown line.
    """
    if old_block is None:
        # New block: the full formatter already handles extras (verbatim,
        # indented) and its auth-directive cleanup pass.
        formatted = format_ssh_config_entry(new_data).split('\n')
        return [ln + '\n' for ln in formatted]

    managed_only = dict(new_data)
    managed_only['extra_ssh_config'] = ''
    formatted = format_ssh_config_entry(managed_only).split('\n')
    header, managed_body = formatted[0] + '\n', [ln + '\n' for ln in formatted[1:]]

    # ProxyJump and ProxyCommand are both allowed in one block: OpenSSH
    # applies the first line in the file and ignores the second. The
    # formatter emits Jump-then-Command for new blocks, but an edit must not
    # reorder a Command-first block into Jump-first — that would silently
    # flip which route OpenSSH takes. Match the old block's proxy order.
    _order_proxy_lines_like_block(managed_body, old_block.lines)
    _keep_authored_path_spellings(managed_body, old_block.lines)
    keep_permit = _keeps_authored_permit_local_command(old_block.lines)
    command_kept = bool(str(new_data.get('local_command') or '').strip())
    if keep_permit:
        managed_body = [
            line for line in managed_body
            if _split_keyword(line.strip())[0] != 'permitlocalcommand'
        ]

    has_extra_key = 'extra_ssh_config' in new_data
    remaining_extras: List[Tuple[Tuple[str, str], str]] = []
    for line in split_config_lines(str(new_data.get('extra_ssh_config') or '')):
        stripped_extra = line.strip()
        key, value = _split_config_option(stripped_extra)
        if key is not None:
            remaining_extras.append(
                ((key.lower(), strip_inline_comment(key, value)), stripped_extra)
            )

    # Each extra by its reading, first unclaimed one first: a search and a
    # list.remove per authored line made a large block's rewrite quadratic.
    extras_by_entry: Dict[Tuple[str, str], List[int]] = {}
    for position, (entry_key, _authored) in enumerate(remaining_extras):
        extras_by_entry.setdefault(entry_key, []).append(position)
    for positions in extras_by_entry.values():
        positions.reverse()
    claimed_extras: set = set()

    kept_old, kept_new = _unchanged_managed_lines(old_block.lines, managed_body)
    # Changed and new lines, per directive, in emitted order. Each takes the
    # place of the authored line of its own directive: two edits in one save
    # must not move one ahead of an untouched line (User and ProxyJump
    # gathered at the User line would put the jump before ProxyCommand and
    # change the route OpenSSH takes).
    changed_by_key: Dict[str, List[str]] = {}
    for index, line in enumerate(managed_body):
        if index in kept_new:
            continue
        key = _split_keyword(line.strip())[0]
        changed_by_key.setdefault(key, []).append(line)

    out_body: List[str] = []
    written_keys = set()
    after_last_managed: Optional[int] = None
    pre_command_slot: Optional[int] = None

    for old_index, raw in enumerate(old_block.lines):
        if old_index == 0:
            continue
        if raw and not raw.endswith('\n'):
            raw += '\n'
        stripped = raw.strip()
        if not stripped:
            out_body.append(raw)
            continue
        if stripped.startswith('#'):
            if stripped.startswith('# sshpilot:DisabledForward ') and 'forwarding_rules' in new_data:
                disabled_key, _sep, disabled_value = (
                    stripped[len('# sshpilot:DisabledForward '):].strip().partition(' ')
                )
                from .core.connections.ssh_config_loader import forward_spec_is_editable

                if forward_spec_is_editable(disabled_key, disabled_value.strip()):
                    # Re-emitted from the authoritative rule list below, in
                    # this place: after a kept marker above it, not before.
                    after_last_managed = len(out_body)
                    continue
                # A disabled forward the rule list cannot hold stays as written.
                out_body.append(raw)
                continue
            if stripped.startswith('# sshpilot:PreCommand '):
                # Dropped, not re-emitted: the managed block no longer
                # writes this and the value now lives in metadata. An
                # existing comment therefore disappears the first time
                # its Host block is edited.
                if pre_command_slot is None:
                    pre_command_slot = len(out_body)
            elif stripped.startswith(SSH_UUID_MARKER):
                # Ignore legacy ConnectionUUID comments safely on edit (do not re-emit)
                continue
            else:
                out_body.append(raw)
            continue
        key = _split_keyword(stripped)[0]
        if key == 'permitlocalcommand' and keep_permit:
            if not command_kept and _directive_reading(
                key, _split_config_option(stripped)[1] or ''
            ).strip().lower() == 'yes':
                # The command field was cleared, and the line that let
                # it run goes with it. A "no" stays: dropping it could
                # let a LocalCommand from another block run.
                continue
            out_body.append(raw)
            after_last_managed = len(out_body)
            continue
        if key in MANAGED_HOST_OPTIONS:
            replacements = changed_by_key.get(key)
            if old_index in kept_old:
                out_body.append(raw)
                written_keys.add(key)
            elif replacements:
                if key in _ACCUMULATING_MANAGED_KEYS:
                    out_body.extend(replacements)
                    replacements.clear()
                else:
                    out_body.append(replacements.pop(0))
                written_keys.add(key)
            elif key in written_keys and key not in _ACCUMULATING_MANAGED_KEYS:
                # A repeat of a one-value directive this block already
                # sets: OpenSSH ignores it, and the save leaves it as
                # written. (Clearing the field drops the first line, and
                # with it every repeat: none of them is kept to take over.)
                out_body.append(raw)
            after_last_managed = len(out_body)
            continue
        if not has_extra_key:
            out_body.append(raw)
            continue
        parsed_key, parsed_value = _split_config_option(stripped)
        # Compared without inline comments: the loader reads
        # "ServerAliveInterval 30 # keepalive" as 30, as OpenSSH does, and
        # the authored line (comment included) is what stays.
        entry = (
            (parsed_key.lower(), strip_inline_comment(parsed_key, parsed_value))
            if parsed_key else None
        )
        positions = extras_by_entry.get(entry) if entry is not None else None
        if positions:
            claimed_extras.add(positions.pop())
            out_body.append(raw)

    # Directives the block did not set yet follow its last managed line
    # (else take the dropped PreCommand comment's place, else go last).
    added = [line for lines in changed_by_key.values() for line in lines]
    added.sort(key=managed_body.index)
    slot = after_last_managed if after_last_managed is not None else pre_command_slot
    if slot is not None:
        out_body[slot:slot] = added
        added = []

    # Appended lines go before the block's trailing blank lines: those
    # separate this block from the next one and must stay last.
    trailing_blank: List[str] = []
    while out_body and not out_body[-1].strip():
        trailing_blank.insert(0, out_body.pop())
    out_body.extend(added)
    out_body.extend(
        f"    {authored}\n"
        for position, (_entry, authored) in enumerate(remaining_extras)
        if position not in claimed_extras
    )
    out_body.extend(trailing_blank)
    merged = [_authored_header(old_block.lines[0], header)] + out_body
    # The file's last block may end without a newline. While its authored
    # last line is still last, the save leaves it so (a no-op save is byte
    # for byte); a line added after it ends with one.
    last = old_block.lines[-1]
    if not last.endswith('\n') and len(old_block.lines) > 1 and merged[-1] == last + '\n':
        merged[-1] = last
    return merged


def _keeps_authored_permit_local_command(old_lines) -> bool:
    """Whether a save leaves the block's ``PermitLocalCommand`` as authored.

    The formatter writes ``PermitLocalCommand yes`` next to a local command
    so a command typed into the editor runs. That is right for a command
    the block did not have yet, and wrong for one it already has: an
    authored ``PermitLocalCommand no`` -- or none, which OpenSSH reads as
    no unless another block allows it -- would be turned into yes by an
    unrelated save, and the command would start running on this machine.
    So once the block authors either directive, its PermitLocalCommand
    lines stay as written and none is added. Clearing the command removes
    a ``PermitLocalCommand yes`` with it (the field wrote both) and keeps a
    ``no``.
    """
    for raw in (old_lines or [])[1:]:
        stripped = raw.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if _split_keyword(stripped)[0] in ('permitlocalcommand', 'localcommand'):
            return True
    return False


def _header_tokens(line: str) -> Optional[List[str]]:
    """The names a ``Host`` line declares, read as OpenSSH reads them."""
    key, value = _split_config_option(line.strip())
    if key is None or key.lower() != 'host':
        return None
    try:
        return _openssh_argv_split(value or '', comments=True)
    except ValueError:
        return None


def _authored_header(old_header: str, header: str) -> str:
    """The old ``Host`` line while it still declares the same names.

    ``host<TAB>t # prod`` stays as written when the alias is unchanged;
    a header OpenSSH reads differently (``Host #db`` declares nothing)
    is rewritten.
    """
    old_tokens = _header_tokens(old_header)
    if old_tokens and old_tokens == _header_tokens(header):
        return old_header if old_header.endswith('\n') else old_header + '\n'
    return header
