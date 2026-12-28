"""Evaluate an unsaved root SSH configuration with OpenSSH itself.

Advanced Configuration shows, for a target host, what OpenSSH would use if
the draft were saved. The answer has to be the one a launch would get from
the saved file, so the draft is read in the launch's own context:

* **System-wide configuration.** A launch from the user's ``~/.ssh/config``
  passes no ``-F``, and OpenSSH then reads ``/etc/ssh/ssh_config`` after it.
  A draft can only be handed over with ``-F``, which skips that file, so it
  is appended by hand, read last and unconditionally (``Match all`` +
  ``Include``), exactly as the port-forward launch does for its own
  rewritten copy. Any other root (Isolated Mode, ``SSHPILOT_SSH_DIR``) is
  launched with ``-F`` and never sees the system file; neither does its
  draft.
* **Include.** The draft is written unchanged, so its ``Include`` lines are
  OpenSSH's to read. With ``-F``, as with the default file, a relative
  ``Include`` is looked up in ``~/.ssh``: the draft's location does not
  matter.
* **Settings.** The options Settings ▸ SSH Options force are passed on the
  command line, ahead of the configuration, as a launch passes them.

Nothing here decides whether a block applies or which value wins: both come
from ``ssh -G``. Which blocks of the draft apply is asked with a second
query that plants a ``SendEnv`` marker in each block (OpenSSH collects
``SendEnv``, so every block that applies reports its marker). The walk that
names the line behind each value follows those answers.

``ssh -G`` runs ``Match exec`` commands. A draft that adds one is not
evaluated until the caller allows that very command: see
:func:`new_exec_commands`.

The queries can be slow (DNS canonicalization, a ``Match exec`` command), and
the window asks again on every edit. An evaluation therefore has one time
budget for all its queries and can be abandoned: *cancelled* is polled while
OpenSSH runs, and a superseded evaluation kills its ``ssh`` at once.
"""
from __future__ import annotations

import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from ..api.models.connections import (
    EvaluateSshConfigDraftRequest,
    SshConfigDraftError,
    SshConfigDraftEvaluation,
    SshConfigDraftInclude,
    SshConfigDraftLine,
    SshConfigDraftLineState,
    SshConfigDraftSource,
    SshConfigDraftValue,
)
from ..platform.paths import openssh_user_dir
from ..platform.process import hidden_console_kwargs
from ..ssh_config_blocks import GLOBAL, keyword_of, scan_blocks
from ..ssh_config_document import (
    _openssh_argv_split,
    _split_keyword,
    split_config_lines,
)
from .connections.auth_preferences import canonical_keyword
from .ssh_config_snapshot import ConfigSnapshot, SnapshotError, take_snapshot
from .ssh_config_effective import (
    ACCUMULATING_DIRECTIVES,
    _include_children,
    _safe_host_identifier,
    earlier_directives,
    launch_config_file,
    openssh_system_config,
    parse_openssh_config_errors,
    temporary_config,
    user_config_text,
)

#: Seconds one evaluation may spend in OpenSSH, all its queries together.
_EVALUATION_BUDGET = 10.0
_POLL_SECONDS = 0.05

#: Options that fill one slot: OpenSSH uses whichever it obtains first and
#: ignores the other from then on.
_SHARED_SLOTS = {"proxyjump": "proxy", "proxycommand": "proxy"}


class DraftEvaluationCancelled(Exception):
    """The evaluation was abandoned: a newer draft took its place."""


def _slot(setting: str, value: str = "") -> str:
    """The place a line of *setting* with *value* takes: the first line to
    take a place decides it.

    ProxyJump and ProxyCommand share one, except ``ProxyJump none``: it
    stops a later ProxyJump but not a later ProxyCommand (OpenSSH 10.2:
    ``ProxyJump none`` then ``ProxyCommand nc %h %p`` uses ``nc``)."""
    if setting == "proxyjump" and _unquote(value).strip().lower() == "none":
        return "proxyjump"
    return _SHARED_SLOTS.get(setting, setting)


def _winner(winners: Dict[str, "SshConfigDraftSource"], setting: str):
    """The line that already decided *setting*, if any."""
    found = winners.get(_SHARED_SLOTS.get(setting, setting))
    if found is None and setting == "proxyjump":
        found = winners.get("proxyjump")         # a ProxyJump none
    return found


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1]
    return value

# keyword (possibly quoted), then its argument
_CONFIG_LINE_RE = re.compile(r'^("[^"]*"|[^\s=]+)(?:\s*=\s*|\s+|$)(.*)$', re.DOTALL)


# -- Match exec ---------------------------------------------------------------

#: Match criteria that take no argument; every other one takes exactly one.
_MATCH_NO_ARGUMENT = frozenset({"all", "canonical", "final"})
_INCLUDE_DEPTH = 16


def _match_exec(remainder: str) -> List[str]:
    """The commands of the ``exec`` criteria on one ``Match`` line.

    The line is read criterion by criterion, as OpenSSH reads it, so that an
    argument which happens to be the word ``exec`` (``Match host exec``) is
    not mistaken for the criterion.
    """
    try:
        words = _openssh_argv_split(remainder)
    except ValueError:
        words = remainder.split()
    commands: List[str] = []
    index = 0
    while index < len(words):
        name, separator, attached = words[index].partition("=")
        name = name.lower().lstrip("!")
        index += 1
        if name in _MATCH_NO_ARGUMENT:
            continue
        if separator:
            argument = attached
        elif index < len(words):
            argument = words[index]
            index += 1
        else:
            break
        if name == "exec":
            commands.append(argument)
    return commands


def exec_commands(text: str, *, follow_includes: bool = False) -> Tuple[str, ...]:
    """The commands of every ``Match ... exec`` criterion in *text*.

    With *follow_includes*, also those in the files its ``Include`` lines
    read (and theirs): a draft that adds an Include brings that file's
    commands with it.
    """
    commands: List[str] = []
    seen: Set[str] = set()

    def scan(body: str, depth: int) -> None:
        for raw in split_config_lines(body or ""):
            keyword = keyword_of(raw)
            if not keyword:
                continue
            stripped = raw.strip()
            match = _CONFIG_LINE_RE.match(stripped)
            remainder = match.group(2) if match else ""
            if keyword == "match":
                commands.extend(_match_exec(remainder))
            elif keyword == "include" and follow_includes and depth < _INCLUDE_DEPTH:
                for path in _include_children(str(openssh_user_dir()), f"Include {remainder}"):
                    path = os.path.abspath(path)
                    if path in seen:
                        continue
                    seen.add(path)
                    try:
                        with open(path, encoding="utf-8", newline="") as handle:
                            scan(handle.read(), depth + 1)
                    except (OSError, UnicodeError):
                        continue

    scan(text, 0)
    return tuple(commands)


def new_exec_commands(
    draft_text: str, saved_text: str, allowed: Sequence[str] = (),
    snapshot: "Optional[ConfigSnapshot]" = None,
) -> Tuple[str, ...]:
    """``Match exec`` commands the draft has, the saved file has not, and
    the user has not agreed to.

    The saved configuration's commands already run on every connection;
    evaluating them is nothing new. A command that only the draft holds may
    be half typed, and must not run because a key was pressed. Agreement is
    to one command, word for word: a command edited afterwards, or another
    new one, is pending again.

    *snapshot*: the draft's files as OpenSSH will read them
    (:mod:`sshpilot.core.ssh_config_snapshot`). The draft's commands are
    then looked for in that text, the one OpenSSH runs: a file the draft
    includes that changes afterwards adds nothing unasked.
    """
    known = set(exec_commands(saved_text, follow_includes=True)) | set(allowed)
    found: List[str] = []
    draft_commands = (
        snapshot.draft_commands() if snapshot is not None
        else exec_commands(draft_text, follow_includes=True)
    )
    for command in draft_commands:
        if command not in known and command not in found:
            found.append(command)
    return tuple(found)


# -- the launch context -------------------------------------------------------

@dataclass(frozen=True)
class DraftContext:
    """How a launch would read the root configuration at *root_path*."""

    root_path: str
    isolated: bool = False
    #: Settings' forced options, as ``-o Keyword=value`` pairs.
    overrides: Tuple[str, ...] = ()
    #: The file the draft stands for, when it is not the root: one the root
    #: reads through ``Include``. The caller has checked that it is.
    target_path: Optional[str] = None

    @property
    def system_config(self) -> Optional[str]:
        """The system-wide file a launch reads after the root, if any.

        It is read only when the launch passes no ``-F``: the same test the
        launch itself makes (:func:`launch_config_file`).
        """
        if self.isolated:
            return None
        if launch_config_file(self.root_path) is not None:
            return None
        return openssh_system_config()

    def snapshot(self, text: str) -> ConfigSnapshot:
        """Every file OpenSSH would read for the draft *text*, read once.
        Raises :class:`SnapshotError` for one that cannot be copied as
        OpenSSH would read it."""
        return take_snapshot(text, self.root_path, self.target_path, self.system_config)


def _override_args(overrides: Sequence[str]) -> List[str]:
    from .settings.ssh_overrides import select_override_args

    return select_override_args(list(overrides), flags=False) if overrides else []


def _forced(overrides: Sequence[str]) -> Dict[str, str]:
    from .settings.ssh_overrides import forced_options

    return forced_options(list(overrides)) if overrides else {}


_ALIAS_HOST = "sshpilot-alias-probe"
#: Keywords that are structure, or that decide which blocks apply.
_NOT_PROBED = frozenset({"host", "match", "include", "ignoreunknown", "tag",
                         "hostname", "user"})
_probe_baseline: Optional[Dict[str, List[str]]] = None


def _learn_aliases(texts: Sequence[str], run: "_Run") -> None:
    """What the installed ssh reads each keyword of *texts* as, for a
    keyword ``ssh -G`` does not print under its own name (an old spelling,
    which one depends on the OpenSSH version and its distribution's
    patches: SetupTimeout, RSAMinSize...). Each is asked once a session,
    with the value a line of the configuration gives it."""
    global _probe_baseline
    from .connections.auth_preferences import learn, learned

    asked: Dict[str, str] = {}
    for text in texts:
        for raw in split_config_lines(text or ""):
            keyword, value = _split_keyword(raw.strip())
            if (keyword and value and keyword.isalnum() and keyword not in _NOT_PROBED
                    and not learned(keyword) and keyword not in asked):
                asked[keyword] = value
    if not asked:
        return
    if _probe_baseline is None:
        values, _pairs, error = _query(os.devnull, _ALIAS_HOST, run)
        if error:
            return
        _probe_baseline = values
    baseline = _probe_baseline
    asked = {k: v for k, v in asked.items() if k not in baseline}
    with tempfile.TemporaryDirectory(prefix="sshpilot-aliases-",
                                     ignore_cleanup_errors=True) as directory:
        for keyword, value in asked.items():
            path = os.path.join(directory, "probe")
            _write_private(path, f"{keyword} {value}\n")
            values, _pairs, failed = _query(path, _ALIAS_HOST, run)
            if not failed:
                learn(keyword, {key for key in set(values) | set(baseline)
                                if values.get(key) != baseline.get(key)})


def _write_private(path: str, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
        stream.write(text)


def write_draft_for_launch(
    text: str, context: DraftContext, directory: str,
    snapshot: Optional[ConfigSnapshot] = None,
) -> Optional[str]:
    """Write the draft into *directory* as a launch would read it, and
    return the file to pass with ``-F``.

    The same reading :func:`evaluate_draft` asks OpenSSH about, from the
    same *snapshot* when one is given (the one its commands were checked
    in): every file it reads copied once, each Include naming the copies,
    the system-wide file after the draft when a launch would read it, and
    for the draft of an included file, the root with the draft in its
    place. None when the root does not read that file. Raises
    :class:`SnapshotError` when the files cannot be copied faithfully.
    """
    snapshot = snapshot or context.snapshot(text)
    if not snapshot.reaches_target:
        return None
    return snapshot.write(directory).config


class _Run:
    """One evaluation's time budget and its way out."""

    def __init__(self, cancelled: Optional[Callable[[], bool]] = None) -> None:
        self.deadline = time.monotonic() + _EVALUATION_BUDGET
        self._cancelled = cancelled

    def check(self) -> None:
        if self._cancelled is not None and self._cancelled():
            raise DraftEvaluationCancelled()


def _stop(process: "subprocess.Popen") -> None:
    """End ``ssh`` and whatever a ``Match exec`` started under it."""
    try:
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            # Windows has no process groups to kill: ending ssh leaves what
            # a Match exec started running, holding the draft's folder.
            # taskkill /T ends the whole tree.
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5, check=False, **hidden_console_kwargs(),
            )
            process.kill()
    except (OSError, ProcessLookupError, subprocess.SubprocessError):
        pass
    try:
        process.communicate(timeout=2)
    except Exception:
        pass


def _query(
    config_file: str,
    host: str,
    run: Optional[_Run] = None,
    *,
    overrides: Sequence[str] = (),
    user: Optional[str] = None,
    port: Optional[int] = None,
) -> Tuple[Dict[str, List[str]], List[Tuple[str, str]], str]:
    """``ssh -G``: ``(values by keyword, ordered pairs, stderr on failure)``."""
    run = run or _Run()
    run.check()
    text = user_config_text(host, user, config_file, include=True) if user else None
    if text is not None:
        with temporary_config(text) as wrapper:
            return _query(wrapper, host, run, overrides=overrides, port=port)
    command = ["ssh", "-F", config_file, *_override_args(overrides)]
    if user:
        command.extend(["-l", user])
    if port is not None:
        command.extend(["-p", str(port)])
    command.extend(["-G", host])
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            start_new_session=os.name != "nt",
            **hidden_console_kwargs(),
        )
    except OSError as error:
        return {}, [], str(error)
    while True:
        try:
            stdout, stderr = process.communicate(timeout=_POLL_SECONDS)
            break
        except subprocess.TimeoutExpired:
            try:
                run.check()
            except DraftEvaluationCancelled:
                _stop(process)
                raise
            if time.monotonic() >= run.deadline:
                _stop(process)
                return {}, [], "ssh -G timed out"
    if process.returncode != 0:
        return {}, [], stderr.strip() or f"ssh -G exited {process.returncode}"
    values: Dict[str, List[str]] = {}
    pairs: List[Tuple[str, str]] = []
    for raw in stdout.splitlines():
        key, _separator, value = raw.strip().partition(" ")
        if not key:
            continue
        key = key.lower()
        value = value.strip()
        values.setdefault(key, []).append(value)
        pairs.append((key, value))
    return values, pairs, ""


# OpenSSH's built-in values for a host, by host name: they do not depend on
# any configuration, so one question per host is enough for a session.
_defaults_cache: "Dict[str, Dict[str, List[str]]]" = {}
_DEFAULTS_CACHE_LIMIT = 256


def _builtin_defaults(host: str, run: "_Run") -> Dict[str, List[str]]:
    cached = _defaults_cache.get(host)
    if cached is not None:
        return cached
    values, _pairs, error = _query(os.devnull, host, run)
    if error:
        return {}
    if len(_defaults_cache) >= _DEFAULTS_CACHE_LIMIT:
        _defaults_cache.clear()
    _defaults_cache[host] = values
    return values


def _errors(stderr: str, draft_file: str, context_files: Dict[str, str]) -> Tuple[SshConfigDraftError, ...]:
    """OpenSSH's complaints, with temporary paths mapped back."""
    found: List[SshConfigDraftError] = []
    for item in parse_openssh_config_errors(stderr):
        path = str(item.get("file") or "")
        if os.path.abspath(path) == os.path.abspath(draft_file):
            path = ""
        else:
            path = context_files.get(os.path.abspath(path), path)
        found.append(SshConfigDraftError(
            file=path,
            line=int(item.get("line") or 0),
            diagnostic=str(item.get("diagnostic") or ""),
        ))
    if not found:
        diagnostic = stderr.replace(draft_file, "").strip()
        found.append(SshConfigDraftError(file="", line=0, diagnostic=diagnostic))
    return tuple(found)


def _with_probes(draft_text: str, token: str) -> Tuple[str, Dict[str, int]]:
    """The draft with a ``SendEnv`` marker under every Host/Match header.

    Returns the text and ``marker -> header line``. OpenSSH collects
    ``SendEnv`` from every block that applies, so the markers it reports
    are the blocks that apply, whatever their patterns or criteria.
    """
    lines = split_config_lines(draft_text, keepends=True)
    markers: Dict[str, int] = {}
    newline = "\r\n" if "\r\n" in draft_text else "\n"
    for block in sorted(scan_blocks(draft_text), key=lambda b: -b.line):
        if block.kind == GLOBAL:
            continue
        marker = f"SSHPILOT_PROBE_{token}_{block.line}"
        markers[marker] = block.line
        header = lines[block.line - 1]
        if not header.endswith(("\n", "\r")):
            lines[block.line - 1] = header + newline
        lines.insert(block.line, f"SendEnv {marker}{newline}")
    return "".join(lines), markers


def _effective_map(values: Dict[str, List[str]]) -> Dict[str, object]:
    return {
        key: (entries[0] if len(entries) == 1 else list(entries))
        for key, entries in values.items()
    }


def evaluate_draft(
    request: EvaluateSshConfigDraftRequest,
    context: DraftContext,
    saved_text: str = "",
    cancelled: Optional[Callable[[], bool]] = None,
) -> SshConfigDraftEvaluation:
    """Resolve ``request.host`` from the draft as a launch would.

    The files are read once (:mod:`sshpilot.core.ssh_config_snapshot`):
    the draft's new ``Match exec`` commands are looked for in, and OpenSSH
    reads, the same text. A configuration that cannot be copied as OpenSSH
    reads it is not evaluated: the answer says why.

    Raises :class:`DraftEvaluationCancelled` when *cancelled* turns true
    while OpenSSH is being asked.
    """
    run = _Run(cancelled)
    system = context.system_config
    base = dict(system_config=system or "", isolated=bool(context.isolated))
    forced = _forced(context.overrides)
    forced_values = tuple(SshConfigDraftValue(key, value) for key, value in forced.items())
    host = _safe_host_identifier(request.host)
    if not host:
        return SshConfigDraftEvaluation(
            errors=(SshConfigDraftError("", 0, "invalid host name"),),
            forced=forced_values, **base,
        )
    try:
        snapshot = context.snapshot(request.text)
    except SnapshotError as error:
        return SshConfigDraftEvaluation(
            errors=(SshConfigDraftError("", 0, str(error)),),
            forced=forced_values, **base,
        )
    if not snapshot.reaches_target:
        return SshConfigDraftEvaluation(
            errors=(SshConfigDraftError("", 0, "the SSH configuration does not read this file"),),
            forced=forced_values, **base,
        )
    pending = new_exec_commands(request.text, saved_text, request.allowed_exec, snapshot)
    if pending:
        return SshConfigDraftEvaluation(
            pending_exec=pending, forced=forced_values, **base
        )
    _learn_aliases([snapshot.root_text, snapshot.target_text, snapshot.system_text,
                    *snapshot.files.values()], run)

    # A file still open on Windows (a Match exec command that outlived ssh)
    # must not turn a finished evaluation into an error.
    with tempfile.TemporaryDirectory(
        prefix="sshpilot-config-draft-", ignore_cleanup_errors=True
    ) as directory:
        if sys.platform == "win32":
            # Python 3.13+ gives the folder an OWNER RIGHTS entry that every
            # file in it inherits; OpenSSH for Windows then refuses the
            # draft and its included copies ("Bad permissions", exit 255).
            from ..platform.windows.acl import drop_owner_rights

            drop_owner_rights(directory)
        query_args = dict(overrides=context.overrides, user=request.user, port=request.port)
        token = secrets.token_hex(6).upper()
        probed_text, markers = _with_probes(request.text, token)

        # The draft of an included file: OpenSSH is asked about the root,
        # with the draft's copy in the file's place.
        target = context.target_path
        read_marker = ""
        if target is not None:
            # A marker above everything in the file: whether the root
            # reads it at all, for this host (an Include may stand under
            # a Host line).
            read_marker = f"SSHPILOT_PROBE_{token}_READ"
            markers[read_marker] = 0
            probed_text = f"SendEnv {read_marker}\n{probed_text}"
            plain = snapshot.write(os.path.join(directory, "plain"))
            probed = snapshot.write(
                os.path.join(directory, "probed"), target_text=probed_text,
                probe_token=token, root_path=context.root_path,
            )
        else:
            plain = snapshot.write(os.path.join(directory, "plain"))
            probed = snapshot.write(
                os.path.join(directory, "probed"), root_text=probed_text,
                probe_token=token,
            )
        # The other files' blocks are marked too: which of them apply is
        # OpenSSH's answer as well, not this app's reading of their headers.
        file_markers = probed.probes
        asks_probe = bool(markers or file_markers)
        draft_file, probe_file = plain.config, probed.config
        context_files = dict(plain.real_of)
        context_files.update(probed.real_of)
        answers_for = draft_file        # the file OpenSSH's complaints are about
        if target is not None:
            context_files[os.path.abspath(draft_file)] = context.root_path
            context_files[os.path.abspath(probe_file)] = context.root_path
            answers_for = plain.target_copy
            target_copy = plain.target_copy

        # The two questions about the draft do not depend on each other:
        # they are asked at the same time. (A Match exec command therefore
        # runs twice at once, as it runs once per connection anyway.)
        probe_answer: List[tuple] = []
        probe_thread = None
        if asks_probe:

            def ask_probe() -> None:
                try:
                    probe_answer.append(_query(probe_file, host, run, **query_args))
                except DraftEvaluationCancelled:
                    pass

            probe_thread = threading.Thread(
                target=ask_probe, name="sshpilot-draft-probe", daemon=True
            )
            probe_thread.start()
        try:
            values, pairs, stderr = _query(draft_file, host, run, **query_args)
        finally:
            if probe_thread is not None:
                probe_thread.join()
        if stderr:
            return SshConfigDraftEvaluation(
                errors=_errors(stderr, answers_for, context_files),
                forced=forced_values, **base,
            )
        run.check()
        if asks_probe and (not probe_answer or probe_answer[0][2]):
            # Without the second answer nothing says which blocks apply.
            # Reporting values with every block "skipped" would be a wrong
            # answer; no answer is the honest one.
            reason = probe_answer[0][2] if probe_answer else "ssh -G did not answer"
            return SshConfigDraftEvaluation(
                errors=(SshConfigDraftError("", 0, reason),),
                forced=forced_values, **base,
            )
        matched: Set[int] = set()
        read = target is None
        # Header lines of the other files' blocks that apply, by real file;
        # a file listed here with a line missing: that block does not apply.
        applied: Dict[str, Set[int]] = {}
        for real, _line in file_markers.values():
            applied.setdefault(os.path.abspath(real), set())
        if probe_answer:
            for entry in probe_answer[0][0].get("sendenv", ()):
                for name in entry.split():
                    if name == read_marker:
                        read = True
                    elif name in file_markers:
                        real, line = file_markers[name]
                        applied[os.path.abspath(real)].add(line)
                    elif name in markers:
                        matched.add(markers[name])

        defaults_values = _builtin_defaults(host, run)
        if target is None:
            lines, sources, includes = _walk(
                request.text, host, matched, forced, _effective_map(values), system,
                applied,
            )
        else:
            applied[os.path.abspath(target)] = set(matched) if read else set()
            lines, sources, includes = _walk_included(
                request.text, host, matched if read else None, forced,
                _effective_map(values), draft_file, target_copy, context_files,
                applied,
            )

    # ssh -l / -p (a "user@host" typed to check) beat every line of the
    # configuration: those values come from the command line, and the
    # lines that would have set them have no effect.
    command_line = tuple(key for key, given in (
        ("user", request.user), ("port", request.port),
    ) if given is not None and key not in forced)
    if command_line:
        lines, sources = _command_line_wins(request.text, lines, sources, command_line)
    defaults = tuple(sorted(
        key for key, entries in values.items()
        if key not in {source.key for source in sources}
        and key not in forced
        and key not in command_line
        and defaults_values.get(key) == entries
    ))
    return SshConfigDraftEvaluation(
        values=tuple(SshConfigDraftValue(key, value) for key, value in pairs),
        defaults=defaults,
        matched_blocks=tuple(sorted(matched)),
        lines=lines,
        sources=sources,
        includes=includes,
        forced=forced_values,
        command_line=command_line,
        **base,
    )


def _command_line_wins(
    text: str,
    lines: Tuple[SshConfigDraftLine, ...],
    sources: Tuple[SshConfigDraftSource, ...],
    keys: Sequence[str],
) -> Tuple[Tuple[SshConfigDraftLine, ...], Tuple[SshConfigDraftSource, ...]]:
    """*lines* and *sources* once the command line sets *keys*: no line is
    their source, and a line that would have supplied one has no effect
    (``SHADOWED``, decided by no line: ``decided_line`` 0)."""
    wanted = set(keys)
    keyword_at = {
        item.line: canonical_keyword(item.keyword)
        for block in scan_blocks(text) for item in block.lines
    }
    changed = tuple(
        SshConfigDraftLine(item.line, SshConfigDraftLineState.SHADOWED)
        if item.state is SshConfigDraftLineState.APPLIED
        and keyword_at.get(item.line) in wanted
        else item
        for item in lines
    )
    return changed, tuple(source for source in sources if source.key not in wanted)


def _walk_included(
    draft_text: str,
    host: str,
    matched: Optional[Set[int]],
    forced: Dict[str, str],
    effective: Dict[str, object],
    root_copy: str,
    target_copy: str,
    real_of: Dict[str, str],
    applied: Optional[Dict[str, Set[int]]] = None,
) -> Tuple[
    Tuple[SshConfigDraftLine, ...],
    Tuple[SshConfigDraftSource, ...],
    Tuple[SshConfigDraftInclude, ...],
]:
    """:func:`_walk` for the draft of an included file.

    What a line of such a file does depends on what OpenSSH read before
    reaching it, in other files. The line behind each option is therefore
    looked for across the whole configuration (the root copy, with the
    draft where the file stands), with the walk the rest of the app uses;
    a line of the draft is the one used when that walk names it. Which of
    the draft's blocks apply is OpenSSH's answer, as ever: *matched* is
    ``None`` when the root does not read the file for this host at all.
    """
    winners: Dict[str, SshConfigDraftSource] = {}
    forced_slots = {_slot(canonical_keyword(key)) for key in forced}
    own = os.path.abspath(target_copy)
    try:
        entries = earlier_directives(
            host, root_copy, effective, _whole=True, _applied=applied, _real_of=real_of,
        )
    except Exception:
        entries = []
    for entry in entries:
        setting = canonical_keyword(str(entry["key"]))
        if _winner(winners, setting) is not None or _slot(setting) in forced_slots:
            continue
        path = os.path.abspath(str(entry["file"]))
        winners[_slot(setting, str(entry["value"]))] = SshConfigDraftSource(
            key=setting,
            file="" if path == own else real_of.get(path, str(entry["file"])),
            line=int(entry["line"]),
            block=str(entry["block"]),
        )

    lines: List[SshConfigDraftLine] = []
    includes: List[SshConfigDraftInclude] = []
    include_base = str(openssh_user_dir())
    for block in scan_blocks(draft_text):
        applies = matched is not None and (block.kind == GLOBAL or block.line in matched)
        for item in block.lines:
            if not item.keyword.isalnum():
                continue
            if not applies:
                lines.append(SshConfigDraftLine(item.line, SshConfigDraftLineState.INACTIVE))
                continue
            if item.keyword == "include":
                files = tuple(_include_children(include_base, item.text))
                includes.append(SshConfigDraftInclude(item.line, files))
                lines.append(SshConfigDraftLine(item.line, SshConfigDraftLineState.INCLUDE))
                continue
            if item.keyword in ACCUMULATING_DIRECTIVES:
                lines.append(SshConfigDraftLine(item.line, SshConfigDraftLineState.ACCUMULATED))
                continue
            setting = canonical_keyword(item.keyword)
            if _slot(setting) in forced_slots:
                lines.append(SshConfigDraftLine(item.line, SshConfigDraftLineState.FORCED))
                continue
            winner = _winner(winners, setting)
            if winner is None or (not winner.file and winner.line == item.line):
                lines.append(SshConfigDraftLine(item.line, SshConfigDraftLineState.APPLIED))
            else:
                lines.append(SshConfigDraftLine(
                    item.line, SshConfigDraftLineState.SHADOWED,
                    decided_file=winner.file,
                    decided_line=winner.line,
                    decided_block=winner.block,
                ))
    return tuple(lines), tuple(winners.values()), tuple(includes)


def _walk(
    draft_text: str,
    host: str,
    matched: Set[int],
    forced: Dict[str, str],
    effective: Dict[str, object],
    system: Optional[str],
    applied: Optional[Dict[str, Set[int]]] = None,
) -> Tuple[
    Tuple[SshConfigDraftLine, ...],
    Tuple[SshConfigDraftSource, ...],
    Tuple[SshConfigDraftInclude, ...],
]:
    """Name the line behind each option, in the order OpenSSH reads.

    The blocks that apply are OpenSSH's answer (*matched*). Within them the
    first line of an option is the one used; a line inside a file an
    ``Include`` reads counts at the Include's place. Lines of files outside
    the draft are found with the walk the rest of the app uses for "an
    earlier block decides this".
    """
    # Keyed by slot: ProxyJump and ProxyCommand compete for one, so the
    # first of the two decides and the other is not used.
    winners: Dict[str, SshConfigDraftSource] = {}
    forced_slots = {_slot(canonical_keyword(key)) for key in forced}
    lines: List[SshConfigDraftLine] = []
    includes: List[SshConfigDraftInclude] = []
    include_base = str(openssh_user_dir())

    def take_file(path: str) -> None:
        try:
            entries = earlier_directives(host, path, effective, _whole=True, _applied=applied)
        except Exception:
            entries = []
        for entry in entries:
            setting = canonical_keyword(str(entry["key"]))
            if _winner(winners, setting) is not None or _slot(setting) in forced_slots:
                continue
            winners[_slot(setting, str(entry["value"]))] = SshConfigDraftSource(
                key=setting,
                file=str(entry["file"]),
                line=int(entry["line"]),
                block=str(entry["block"]),
            )

    for block in scan_blocks(draft_text):
        applies = block.kind == GLOBAL or block.line in matched
        header = "" if block.kind == GLOBAL else (
            ("Host " if block.kind == "host" else "Match ") + block.patterns
        )
        for item in block.lines:
            if not item.keyword.isalnum():
                continue
            if not applies:
                lines.append(SshConfigDraftLine(item.line, SshConfigDraftLineState.INACTIVE))
                continue
            if item.keyword == "include":
                files = tuple(_include_children(include_base, item.text))
                includes.append(SshConfigDraftInclude(item.line, files))
                lines.append(SshConfigDraftLine(item.line, SshConfigDraftLineState.INCLUDE))
                for path in files:
                    take_file(path)
                continue
            if item.keyword in ACCUMULATING_DIRECTIVES:
                lines.append(SshConfigDraftLine(item.line, SshConfigDraftLineState.ACCUMULATED))
                continue
            setting = canonical_keyword(item.keyword)
            if _slot(setting) in forced_slots:
                lines.append(SshConfigDraftLine(item.line, SshConfigDraftLineState.FORCED))
                continue
            winner = _winner(winners, setting)
            if winner is None:
                winners[_slot(setting, item.value)] = SshConfigDraftSource(
                    setting, "", item.line, header,
                )
                lines.append(SshConfigDraftLine(item.line, SshConfigDraftLineState.APPLIED))
            else:
                lines.append(SshConfigDraftLine(
                    item.line, SshConfigDraftLineState.SHADOWED,
                    decided_file=winner.file,
                    decided_line=winner.line,
                    decided_block=winner.block,
                ))
    if system:
        take_file(system)
    return tuple(lines), tuple(winners.values()), tuple(includes)


# -- the host's own lines in a rendered file ---------------------------------


def own_option_lines(text: str, host: str) -> Tuple[Tuple[int, str, str], ...]:
    """``(line, keyword, value)`` of every option line of *host*'s own
    ``Host`` blocks in *text*: the blocks whose ``Host`` line names it
    literally (a pattern that matches it is another block)."""
    from ..ssh_config_document import split_host_tokens

    found: List[Tuple[int, str, str]] = []
    for block in scan_blocks(text):
        if block.kind != "host":
            continue
        try:
            tokens = split_host_tokens(block.patterns)
        except Exception:
            tokens = block.patterns.split()
        if host not in tokens:
            continue
        found.extend((item.line, item.keyword, item.value) for item in block.lines)
    return tuple(found)


def without_own_lines(text: str, host: str, keywords) -> str:
    """*text* with *host*'s own lines for *keywords* left out: what the host
    inherits for those keywords. Either spelling of a renamed keyword is
    one setting."""
    wanted = {canonical_keyword(keyword) for keyword in keywords}
    dropped = {
        line for line, keyword, _value in own_option_lines(text, host)
        if canonical_keyword(keyword) in wanted
    }
    if not dropped:
        return text
    return "".join(
        raw for number, raw in enumerate(
            split_config_lines(text, keepends=True), start=1
        )
        if number not in dropped
    )
