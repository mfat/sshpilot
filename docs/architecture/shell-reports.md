# What the shell reports: folder and commands

Shells with integration scripts announce their folder (OSC 7) and where commands
start and end (OSC 133, or VTE's OSC 666). `terminal_shell_reports.py` reads them:

- **Daemon sessions** (all SSH tabs, every backend): `TerminalWidget.scan_shell_reports`
  scans the raw output bytes. Do not use the emulator's events here. VTE 0.84 has no
  event for OSC 133 and none for a folder reported twice, and its events arrive later
  than the bytes, so mixing the two leaves a finished command marked as running.
- **Local tabs the emulator runs itself**: the emulator's events, through
  `_on_termprops_changed`. VTE merges several changes into one event without their
  order; `events_from_termprops` restores it.

`ShellTracker` holds the state of one session.

## Folder

A drop on the terminal uploads to the reported folder. Show File Pane opens there too, and
Go to This Folder in File Pane moves an open pane there; when the folder is unknown a
toast says so and a new pane opens at home. The pane does not send that folder back as a
`cd` (Follow Folder Navigation). A shell that sends no OSC 7 is read by its window title,
but only one like `user@host: /path` or a bare path: `vim /etc/hosts` names a file.

The folder counts only while
the login shell reports it: after `ssh other` typed in the tab, the reports name another
host, and `folder` is None until the first host is back. The first host reported is
taken as the login host; it is not compared with the connection's host name, because
servers rarely call themselves what the configuration calls them. A shell that reports
nothing after `ssh other` cannot be told apart.

## Commands

- `is_command_running()` adds a warning to the dialogs that close tabs. It is False when
  the shell reports nothing, so the dialogs never claim that nothing is running.
- A command that ran 10 s or more and ends out of sight marks its tab and shows a toast,
  or a desktop notification when the window is not active
  (`WindowTabsMixin.notify_command_finished`). Replayed output announces nothing.
- Jumping between prompts needs the `prompt_navigation` backend feature (gtkghostty).

## Bell and notifications

In daemon sessions the scanner also finds the bell and the notifications programs ask
for (OSC 9 and 777). A bell marks a tab that is not in front. A notification is shown
like the one for a finished command, at most once in 5 s per terminal. Its text can come
from any program, or from a file printed with `cat`: it is cut to one line of plain text
and always led by the tab's name.

SSH connection state does not come from here: the daemon reads OpenSSH's own
diagnostics for that (`core/ssh_diagnostics.py`).
