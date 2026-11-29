"""How OpenSSH for Windows starts sshPilot's askpass helpers.

``SSH_ASKPASS`` must name a real executable on Windows, never a ``.cmd``.
Win32-OpenSSH starts a batch file as ``cmd.exe /c ""askpass.cmd" "<prompt>""``
and escapes a ``"`` inside the prompt as ``\\"``, which cmd.exe does not
understand: a prompt such as ``Code"&calc&"`` ends the quoting and cmd.exe
runs ``calc``. Prompt text is not trusted, since OpenSSH hands a server's
keyboard-interactive prompts to askpass as the server sent them. cmd.exe also
expands ``%VAR%`` in the prompt and stops reading it at the first line feed.

Two executables are used instead:

* A frozen build points ``SSH_ASKPASS`` at its console ``sshpilot-cli.exe``.
  OpenSSH passes no flags, so ``run.py`` recognises askpass use from
  :data:`ASKPASS_MODE_VARIABLE` plus ``SSH_ASKPASS`` naming that same exe
  (:func:`frozen_askpass_mode`).
* A source checkout gets a small ``askpass.exe`` made from pip's console
  script launcher (distlib), which runs the helper under the current Python.

Keep this module cheap to import: ``run.py`` uses it on the connect path,
before GTK loads.
"""

from __future__ import annotations

import io
import os
import sys
import zipfile
from typing import Mapping, Optional, Sequence

#: Set beside ``SSH_ASKPASS`` when it names the frozen console exe: which
#: askpass helper that exe should run.
ASKPASS_MODE_VARIABLE = "SSHPILOT_ASKPASS_MODE"
DAEMON_MODE = "daemon"
NATIVE_MODE = "native"
_MODES = frozenset({DAEMON_MODE, NATIVE_MODE})


def frozen_askpass_mode(
    argv: Sequence[str],
    environ: Mapping[str, str],
    executable: str,
) -> Optional[str]:
    """The askpass helper a frozen exe was started as, or ``None``.

    True only when ``SSH_ASKPASS`` names this very executable, the mode
    variable is set, and OpenSSH's single prompt argument (or none) is all
    there is. A child of ssh (a ProxyCommand) inherits the environment, so
    a flag-led command line is never treated as askpass.
    """

    mode = environ.get(ASKPASS_MODE_VARIABLE, "")
    if mode not in _MODES:
        return None
    if len(argv) > 2 or (len(argv) == 2 and argv[1].startswith("-")):
        return None
    target = environ.get("SSH_ASKPASS", "")
    if not target or not executable:
        return None
    if os.path.normcase(os.path.abspath(target)) != os.path.normcase(
        os.path.abspath(executable)
    ):
        return None
    return mode


def frozen_console_executable(executable: Optional[str] = None) -> Optional[str]:
    """``sshpilot-cli.exe`` beside a frozen Windows build's executable."""

    from sshpilot.platform.process import FROZEN_WINDOWS_CONSOLE_EXE

    executable = executable or sys.executable
    if os.path.basename(executable).lower() == FROZEN_WINDOWS_CONSOLE_EXE:
        return executable
    candidate = os.path.join(os.path.dirname(executable), FROZEN_WINDOWS_CONSOLE_EXE)
    return candidate if os.path.isfile(candidate) else None


def _console_launcher_stub() -> Optional[bytes]:
    """pip's distlib console launcher for this machine, if pip is present."""

    try:
        from pip._vendor.distlib.scripts import ScriptMaker
    except ImportError:
        return None
    try:
        # pylint: disable=protected-access
        return ScriptMaker(None, None)._get_launcher("t")
    except Exception:  # noqa: BLE001 - missing or unreadable stub
        return None


def write_python_launcher_exe(
    path: str,
    main_source: str,
    *,
    python: Optional[str] = None,
    isolated: bool = True,
) -> bool:
    """Write an ``.exe`` at *path* that runs *main_source* under *python*.

    The distlib launcher reads the shebang appended to it and starts
    ``"<python>" [-I] "<this exe>" <its own arguments>``, copying the
    arguments verbatim; Python then runs the zip appended to the exe
    (``__main__.py``). No cmd.exe is involved. Returns ``False`` when pip's
    launcher is unavailable; nothing is written then.
    """

    stub = _console_launcher_stub()
    if stub is None:
        return False
    python = python or sys.executable
    shebang = f'#!"{python}"' + (" -I" if isolated else "") + "\r\n"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("__main__.py", main_source)
    with open(path, "xb") as handle:
        handle.write(stub + shebang.encode("utf-8") + archive.getvalue())
    return True
