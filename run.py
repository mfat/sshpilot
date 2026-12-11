#!/usr/bin/env python3
"""
Simple runner for the simplified sshpilot package under new/
"""

import sys
import os

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(CURRENT_DIR, "src")

# Ensure the package is importable before dispatching the daemon entrypoint.
# The daemon owns all production SSH askpass handling; this runner has no
# frontend askpass or local SSH fast path.
# Never the checkout's parent folder: it can be shared (/tmp, a common
# projects directory), and a module another user puts there would be
# imported first and run as this user.
sys.path.insert(0, CURRENT_DIR)
if os.path.isdir(SRC_DIR):
    sys.path.insert(0, SRC_DIR)

from sshpilot import startup_timing

startup_timing.mark("process_start")

# Windows: run the built-in OpenSSH (System32\OpenSSH) rather than an MSYS
# copy that Git for Windows may have put first on PATH. The daemon inherits
# this environment. See sshpilot/platform/windows/openssh.py.
if sys.platform == "win32":
    from sshpilot.platform.windows.environment import disable_dbus_autolaunch
    from sshpilot.platform.windows.openssh import prefer_builtin_openssh

    prefer_builtin_openssh()
    disable_dbus_autolaunch()

# Windows frozen build: OpenSSH starts sshpilot-cli.exe itself as SSH_ASKPASS
# (no .cmd, whose cmd.exe would parse the prompt), with no flag to say so.
if sys.platform == "win32" and getattr(sys, "frozen", False):
    from sshpilot.platform.windows import askpass_launcher

    _askpass_mode = askpass_launcher.frozen_askpass_mode(
        sys.argv, os.environ, sys.executable
    )
    if _askpass_mode == askpass_launcher.DAEMON_MODE:
        from sshpilot.daemon.askpass_helper import main as daemon_askpass_main

        sys.exit(daemon_askpass_main())
    if _askpass_mode == askpass_launcher.NATIVE_MODE:
        from sshpilot.askpass_utils import run_askpass_and_write

        sys.exit(run_askpass_and_write(sys.argv[1] if len(sys.argv) > 1 else ''))

if len(sys.argv) > 1 and sys.argv[1] == '--daemon':
    from sshpilot.daemon.cli import main as daemon_main

    sys.exit(daemon_main(sys.argv[2:]))

# In a frozen (PyInstaller) build, sys.executable is this application binary,
# not a Python interpreter, so subprocess spawns that expect to run a small
# helper script under sys.executable (the PTY exec helper, the askpass
# helpers) must instead re-invoke this same binary with one of the internal
# flags below. Keep these checks — and their imports — ahead of the GTK
# import below: they must stay cheap, since they sit on the connect path.
if len(sys.argv) > 1 and sys.argv[1] == '--internal-pty-child':
    from sshpilot.daemon._pty_child import main as pty_child_main

    # _pty_child.main() expects argv[0] to be an ignored "script name" slot
    # followed by <slave_fd> <status_fd> -- <ssh argv>; sys.argv[1:] (which
    # drops only the executable path, keeping this flag as that slot) already
    # has that shape.
    sys.exit(pty_child_main(sys.argv[1:]))

if len(sys.argv) > 1 and sys.argv[1] == '--internal-askpass':
    from sshpilot.daemon.askpass_helper import main as daemon_askpass_main

    # daemon.askpass_helper.main() reads the prompt from sys.argv[1]; drop
    # this flag so that index lines up with a direct script invocation.
    sys.argv = sys.argv[1:]
    sys.exit(daemon_askpass_main())

if len(sys.argv) > 2 and sys.argv[1] == '--internal-rbw-pinentry':
    import runpy

    # rbw-pinentry.cmd passes the helper script, then rbw-agent's arguments;
    # the script reads those from sys.argv[1:].
    sys.argv = sys.argv[2:]
    runpy.run_path(sys.argv[0], run_name='__main__')
    sys.exit(0)

if len(sys.argv) > 1 and sys.argv[1] == '--internal-native-askpass':
    from sshpilot.askpass_utils import run_askpass_and_write

    prompt = sys.argv[2] if len(sys.argv) > 2 else ''
    sys.exit(run_askpass_and_write(prompt))

# Locate or start the daemon on a background thread now, so it comes up
# while GTK and the window load instead of after them.
from sshpilot.daemon_prelaunch import start_from_argv

start_from_argv(sys.argv[1:])

from sshpilot.main import main

if __name__ == '__main__':
    raise SystemExit(main())
