# Session logging (design, not implemented)

Status: draft for review, 2026-11-29. Nothing here exists in the code yet.

Session logging writes a terminal session's output to a file **as it arrives**,
so the record does not depend on the terminal backend, its scrollback limit,
screen clears or what the window happened to display. It complements Save
Output, which stays as it is: a one-off export of what the terminal still
retains, in rendered plain text.

| | Save Output | Session logging |
|---|---|---|
| When | on demand, after the fact | continuously, while enabled |
| Source | the backend's retained buffer | the daemon's output stream |
| Limit | scrollback (VTE default 10,000 lines) | none (disk) |
| Content | rendered text | raw bytes, or a derived format |
| Backends | all except PyXterm.js | all, because it is below them |

## Where output is captured

```mermaid
flowchart LR
    PTY["PTY master<br/>(pty_runner / conpty_runner)"] --> RT["SessionRuntime._terminal_output<br/>replay.append → absolute sequence"]
    RT -->|"(session, seq, bytes)<br/>enqueue only"| LOG["SessionLogWriter<br/>(own thread)"]
    LOG --> FILE[("log file")]
    RT --> RING["2 MiB replay ring"]
    RT --> ATT["attachments<br/>(binary frames)"]
    ATT --> GTK["GTK TerminalWidget<br/>feed backend"]
    RING -.->|"replay on attach / gap recovery"| ATT
```

The tap goes in `SessionRuntime._terminal_output`, directly after
`record.replay.append(data)`, which hands back the chunk's absolute byte
offset. That point is the only place where:

* every output byte of every daemon session passes **exactly once**. Output
  held back while a session is STARTING (`deferred_live_output`) was already
  appended there, and is only *delivered* later;
* nothing is repeated. Replays to a re-attaching window, gap recovery after
  flow control, and several tabs viewing one session all read from the ring
  and never pass through this point again. A logger in GTK would log every
  replay a second time;
* the bytes are independent of any window: a tab that is closed, detached or
  slow still gets a complete log.

The absolute sequence lets the writer check its own continuity: the next
chunk must start where the previous one ended. A mismatch can only be a bug,
and is written to the log as a gap marker rather than hidden.

### What this does not cover: local shell tabs

Local shells are spawned by the GTK backend (`_setup_local_shell_direct`),
and VTE reads their PTY itself, so no sshPilot code sees their output. They
are out of scope until local shells are daemon-owned or the PTY handoff
(`terminal-pty-handoff-plan.md`) gives us the master. The UI must not offer
logging on a local tab until then; there is no honest partial version.

Non-SSH protocols that run as daemon sessions (telnet, serial, kubectl and
the other built-in protocol plugins) come through the same runtime and are
covered for free. The Windows ConPTY runner uses the same `on_output`
contract as the Unix PTY runner, so Windows sessions reach the same point;
it still needs an end-to-end check on the Windows rig before release.

## Writer: never slow the session down

`_terminal_output` runs under the runtime lock on the shared PTY I/O thread.
The tap may only **enqueue**. One `SessionLogWriter` thread serves all
sessions (the same model as the single PTY I/O thread) and does all file I/O.

* The queue is bounded per session (proposal: 4 MiB). When it is full, chunks
  are dropped, counted, and a marker is written once the queue drains:
  `[sshPilot: 1,234,567 bytes of output were not logged]`.
* Logging never takes part in flow control. Pausing the PTY because a disk is
  slow would freeze the user's session for the sake of a log; the
  `#1426` flow control exists to protect the display, and stays that way.
* A write error (disk full, file removed, permission) stops logging for that
  session, closes the file, and raises a lifecycle event. It never ends the
  session.
* EOF and process exit flush and close the file. Daemon shutdown flushes all
  open logs with a short deadline; the app exiting ends the daemon
  (`app-watch`), so this is the normal path, not an edge case.

## File format

Phase 1 ships two formats. A third is a later option.

1. **Raw** (default). The exact bytes, like `script(1)`. `cat log` or
   `less -R log` replays it faithfully, colours included; an editor shows
   escape sequences. Lossless, cheapest, and the only format that is never
   wrong.
2. **Plain text**. Raw output with escape sequences removed (CSI, OSC, DCS,
   charset selections), `\r\n` folded to `\n`, and bare carriage returns that
   redraw a line (progress bars) collapsed to the final version of that line.
   Good for command output, builds and logs. Full-screen programs (vim, top,
   htop) are unreadable in this format and that is documented, not fixed:
   making them readable means running a terminal emulator, which is what
   Save Output already does.
3. **Later: asciicast v2** (asciinema). JSON lines with timestamps and resize
   events; replays with timing in `asciinema play` and in browsers. It needs
   incremental UTF-8 decoding with replacement and the window size, which
   the runtime has (`last_dimensions`).

Each file starts with a short header (connection name, host, start time,
format) except asciicast, which has its own header. Raw logs get the header
as a single plain line so `cat` stays clean.

## Files and privacy

* Default directory: `get_data_dir() / "session-logs"`, created `0700`.
  Inside the Flatpak this is in the app's sandbox; a user-chosen directory
  needs a filesystem permission, because the daemon cannot hold a portal
  grant. See the open questions below.
* File name: `{nickname}_{YYYY-MM-DD_HH-MM-SS}.{log|txt|cast}`, the nickname
  sanitised like Save Output's. Created with `O_EXCL` and mode `0600`; a
  name clash adds a counter. A log is never overwritten or appended to.
* Output only. Typed input is never logged. Passwords normally do not appear
  because the remote does not echo them, but **output can contain secrets**
  (`cat .env`, tokens printed by tools). That is why logging is off by
  default and Preferences says so.
* No automatic deletion in phase 1. Retention by age or total size can come
  later.

## Turning it on

* **Preferences → Terminal**: "Log sessions" (off), format, directory.
* **Connection editor**: per connection, Default / Always / Never, so that
  one sensitive host can opt out while the rest log, or the reverse.
* **Terminal menu**: "Start Logging" and "Stop Logging" for the running
  session, and "Open Log Folder". "Start Logging" offers to include what the
  replay ring still holds, which also covers the moment you notice too late.
  It is only shown for daemon sessions and only when the daemon advertises
  the capability.
* A small indicator on the tab while a session is logging. Logging that the
  user cannot see is how logs with secrets get forgotten.

## Daemon API

* Capability `terminal.logging`, advertised only when the runtime supports it.
* `OpenSessionRequest` gains an optional `logging` block (format,
  directory), omitted when off so older daemons are unaffected. The GUI
  resolves preference + connection override into this block.
* RPCs `session.logging.start` (with `include_retained: bool`),
  `session.logging.stop` and `session.logging.status` (path, format, bytes
  written, bytes dropped).
* Lifecycle events `SessionLoggingStarted`, `SessionLoggingStopped` with a
  reason code (`STOPPED`, `SESSION_ENDED`, `WRITE_FAILED`,
  `DIRECTORY_UNAVAILABLE`) and `SessionLoggingDropped` (byte count).
* New codes and RPCs bump the API version. Following the localization rule,
  the daemon sends codes and parameters only; a new
  `gtk/session_logging_messages.py` owns the wording, and a
  `tests/architecture/test_session_logging_i18n_boundary.py` pins the split.
  All new UI text ships in every `po/LINGUAS` catalogue.

## Tests

* Writer: bounded queue overflow writes one gap marker with the right count;
  a write error stops the log and the session keeps running; files are
  `0600`, the directory `0700`, a name clash never overwrites.
* Runtime tap: a session that starts, defers output while STARTING, becomes
  RUNNING and is detached, re-attached and replayed produces a log equal to
  the PTY bytes, each byte once. A paused (flow-controlled) session still
  logs every byte once it resumes.
* Plain-text filter: table tests for CSI/OSC/DCS removal, CRLF, progress-bar
  redraws, split escape sequences across chunk boundaries.
* Headless daemon rig (`headless-daemon-auth-matrix`) end-to-end against a
  throwaway sshd: `seq 1 200000` with logging on equals the remote output,
  well past any scrollback limit.

## Phases

1. Daemon: tap, writer, raw and plain-text formats, RPCs, events, API bump,
   tests. GUI: preference, per-connection override, menu items, tab
   indicator, presenter and translations.
2. Asciicast format; retention settings; a custom directory in the Flatpak.
3. Local shell tabs, once their output passes through sshPilot.

## Open questions

* **Reconnects.** A reconnect creates a new daemon session. One file per
  session (simple, current proposal), or continue the tab's file with a
  "reconnected" marker (what users probably expect)?
* **Custom directory in the Flatpak.** Ship a `--filesystem=xdg-documents`
  permission, or keep logs in the sandbox and make "Open Log Folder" the way
  to reach them?
* **Drop policy.** Is "drop and mark" right, or should a user be able to
  choose lossless logging that may slow the session down?
