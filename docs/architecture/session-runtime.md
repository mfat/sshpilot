# Daemon session runtime

Phase 6 introduced daemon-owned session control, and API 0.7 moved blocking
runner work off the selector. Phase 7/API 0.8 adds the concrete PTY runner and
binary terminal data plane described in
[terminal streaming](terminal-streaming.md).
Phase 8/API 0.9 adds daemon-owned typed authentication/trust interactions
without changing session identity or persistence.
Phase 9 implements multi-attachment support with exclusive input ownership.
`SessionManager` remains the GTK saved-layout store and is unrelated to live
runtime records.

## Phase 9: Multi-Attachment Support

Phase 9 extends session runtime to support multiple GTK attachments per session:

- **Multiple attachments**: Each session can have multiple active attachments from different GTK instances
- **Input ownership**: Exactly one attachment owns input and resize authority per session
- **Ownership tracking**: Session records track which attachment currently owns input
- **Claim/release API**: Attachments can explicitly claim or release input ownership
- **Interactive broadcast integration**: `terminal.broadcast_input` targets
  existing session IDs and writes through their input-owning PTYs. It is
  distinct from `broadcast.*`, which runs one-shot commands against saved
  connection IDs.

## Ownership

```text
DaemonServer
    owns SessionRuntime
        owns SessionRecord
            may own one PTY-backed SessionProcessHandle
```

`RequestDispatcher` delegates the six explicit `sessions.*` methods to this
runtime. It never stores session state itself. Public snapshots contain no
process handle, PID, command, environment, PTY path, persistence object,
secret, or GTK/GObject value.

## Identity and lifetime

Each open allocates a monotonic counter ID and exposes it as
`session-<n>`. Parsing is strict, bounded, and rejects wrong prefixes.
IDs are stable only for one daemon process; sessions are intentionally not
persisted or restored after restart.

Records remain visible in creation order after closure. Retention is bounded
to the newest 100 closed records. Active records are never evicted.

Builtin non-SSH launch preparation has one narrow public exception to generic
failure presentation: `PluginSessionFailure` carries a stable code, strict
technical parameters, and an optional opaque diagnostic under the
`plugin_launch` wire discriminator. GTK translates that code at display time.
Ordinary SSH startup, authentication, readiness, runtime, and termination
failures use `SessionFailure(code, error_code, parameters, diagnostic)`.
The code selects frontend gettext presentation; OpenSSH and PTY lines stay in
the opaque diagnostic. The `ssh_exited` code carries its exit status as a
validated integer parameter. The plugin failure contract remains separate.

## State machine

The enforced states are `created`, `starting`, `running`, `closing`, `exited`,
`failed`, and `closed`. The normative transition table is in
[the API state reference](../api/state-machines.md). `closed` is final.
Repeated close is idempotent, and no state can return to `running` after exit,
failure, or closure.

Every accepted transition records an internal UTC update timestamp. Creation,
start, exit, and close timestamps are stored separately. Process exit data and
safe startup/termination failure data are distinct.

## Process runner boundary

The runner is the only launch boundary. There are two contracts in
`daemon/session_runtime.py`:

- `SessionProcessRunner.start(SessionLaunchSpec, on_exit)` for a runner with
  no terminal stream.
- `TerminalSessionProcessRunner.start(SessionLaunchSpec, on_exit, on_output,
  on_eof)` for a runner that declares `terminal_capable = True` (the PTY and
  ConPTY runners). Its handle, `TerminalSessionProcessHandle`, adds `write`,
  `input_status` and `resize`. The runtime tells the two apart with
  `runner_is_terminal_capable()`.

Terminal callback contract, as the production runners behave today:

- every output byte is delivered before `on_eof`;
- `on_exit` and `on_eof` are independent and may arrive in either order (a
  handle reports exit as soon as its process is reaped); the runtime publishes
  the final exit events only after both;
- `on_exit` and `on_eof` are each delivered at most once per handle;
- any callback may fire before `start()` returns, from a runner thread.

There is deliberately no "output drained before `on_exit`" rule; no runner
guarantees one. `tests/daemon/test_terminal_runner_contract.py` pins the
runners' shape to these protocols.

`SessionLaunchSpec` is built from authoritative secret-free
`ConnectionDetails`; frontends cannot provide argv, executable paths, shell
fragments, or environment values.

The production runner owns a real Unix PTY and launches only the canonical
native SSH command. Control-only operation retains the non-interactive failure
policy; an interaction-capable peer enables the brokered askpass and exact
host-key pin described in [interaction broker](interaction-broker.md):

- `shell=False` and an argument list are mandatory;
- stdin/stdout/stderr use the exact owned PTY slave;
- the child environment is allow-listed rather than inherited wholesale;
- one shared reaper observes every owned child;
- terminate/kill target only the exact stored process group;
- runner shutdown kills and reaps only resources it created.

No command or environment is logged or exposed.

## Session readiness

`RUNNING` means the SSH session has authenticated, not merely that a process
was spawned or a PTY attached. The daemon gates the `starting -> running`
transition on authoritative local evidence so clients and frontends never
observe a usable session before login:

- **OpenSSH diagnostics (primary).** The daemon instruments its owned SSH
  terminal launches with a private `-o LogLevel=DEBUG1 -E <file>` pair (not
  `-v`, which OpenSSH copies into the implicit ProxyJump command without `-E`,
  leaking the jump host's debug output into the terminal); the verbose stream is
  written to a per-session diagnostic file and never shown in the user
  terminal. A dedicated monitor observes the file (inotify, or a look five
  times a second on macOS and FreeBSD) and feeds appended
  bytes to `SshDiagnosticParser`, which emits a decisive verdict:
  `AUTHENTICATED` (`Authenticated to <target> ... using "<method>".`) or
  `MUX_SESSION_OPENED` (ControlMaster `master session id: <int>`), or a
  `FAILED` detail. Files live under
  `diagnostics/<instance>/` beside the daemon's socket (0700 directories, 0600
  files, no symlinks).
- **PTY connection evidence (fallback).** The existing connection-evidence
  classifier remains the fallback when diagnostics are unavailable, or when
  `ssh` has written nothing to its log by the readiness grace deadline. A log
  that is written to is waited for however long the login takes: a password
  dialog may stay open for minutes (#1496). The classifier accepts only what a
  login brings (ssh's own line, `Last login:`, a shell prompt), never a
  server's banner or a jump host's login. Protocols without diagnostics
  (telnet, serial) count any output.

`SshReadinessManager` owns leases and capability: `prepare_launch` creates the
diagnostic file before OpenSSH execs and installs the watch,
`subscribe`/`is_engaged` wire the runtime to verdicts, `finish` releases the
lease idempotently, and `close` tears the monitor down. A cached per-executable
capability probe (`ssh -G -F /dev/null -E <probe> localhost` — no network,
invalidated by `ssh -V`) decides whether instrumentation is safe for the
resolved executable. Launch eligibility skips user-visible verbosity (`-v`),
user-supplied `-E` (never overwritten), and non-terminal operations such as
SCP/SFTP. Diagnostics apply only to daemon-owned terminal sessions launched
through `server._prepare_session_launch`.

Any unavailable prerequisite — no usable runtime directory, a failed probe, or
Windows, whose `ssh` lets nobody else read its log while it runs — disables diagnostics for
that launch and the PTY-evidence path is used instead. This is a daemon-owned
degradation, never a silent return to a frontend or legacy path.

The runtime records `readiness_engaged`, `diagnostic_primary`/`pty_fallback`,
`authenticated`, `diagnostic_failure_detail`, and `diagnostic_result` per
session. While a diagnostic-primary session waits for `RUNNING`, live output
is deferred (`deferred_live_output`) and flushed once the session reaches
`RUNNING`, so the banner is delivered only after login. On readiness grace
expiry the runtime sets `pty_fallback`, which counts only while `ssh` has not
written to its log; a diagnostic failure moves
the session to `FAILED` with the detail surfaced. The readiness manager is
closed on daemon shutdown. Nothing here touches the public API, and the
diagnostic stream carries OpenSSH debug logging only — never secrets.

## Attachments

Attachments are logical set membership, not byte streams. The authoritative
client ID comes from the completed handshake. Repeated attach returns the same
attachment, repeated detach when absent is safe, and one client cannot detach
another client's attachment. Socket closure removes that peer from every
session. Detach never terminates a session, and attachment count does not
control process lifetime.

`input_owner` is false and session terminal capabilities are empty because
Phase 6 has no input/output channel.

## Concurrency

The daemon selector thread owns socket reads/writes, envelope validation,
immediate bounded handlers, deferred-request reservation for close, immediate
open acknowledgement on executor admission, and final response queueing. It
never calls `SessionProcessRunner.start()`, `terminate()`, `kill()`, or
`wait()`.

One daemon-scoped keyed executor owns four daemon worker threads and accepts at
most 64 outstanding session commands, including running commands. Submission
never waits for capacity. Equal session IDs form one serial lane; commands for
different sessions may use different workers. A close accepted while startup
is blocked therefore runs only after that startup step reconciles its handle.
Open commands use their newly allocated session ID as the lane key and report
completion through session state rather than a deferred RPC response.

Worker completions for deferred close enter a bounded thread-safe completion
queue and wake the selector. Only the selector validates the immutable peer
token and pending request ID, constructs a response envelope, updates selector
interest, and writes the frame. A worker never touches a socket or selector
registration. The monotonically allocated peer token is independent of the file
descriptor, so a late completion cannot reach a new peer after descriptor reuse.

`SessionRuntime` uses one re-entrant lock to serialize record transitions and
attachment membership. It does not hold that lock while starting, terminating,
killing, waiting, joining, or publishing callbacks. A runner reaper callback
re-enters the same transition path; duplicate exit/close races are ignored
after the first final transition.

Session events use the existing `EventPublisher`, daemon-global sequence,
encoded-once frame, bounded peer queues, and `DaemonClient` event handoff. A
slow subscriber cannot block socket response correlation.

## Open and close

Open is split into bounded record preparation and worker-owned startup. The
selector creates a `starting` record and accepts its created/starting events,
then submits exactly one start command. The response is completed only when
that worker step returns, but it deliberately contains the immutable
`starting` snapshot captured at acceptance. Later `running` or `failed` state
is learned through events or `sessions.get/list`; it may be observed before
the response because events and deferred responses share the peer output
stream. The production runner therefore yields a real failed record rather
than a fake running SSH session.

Close first enters `closing` on the selector and then runs terminate/wait/kill
on the same session's worker lane. Its response means bounded termination
finished, not merely that it was accepted. Exit emits `session.exited` followed
by final `session.closed`. A lost open/close response is
`mutation_ambiguous`; clients refresh `sessions.list` and do not automatically
retry. If termination cannot be confirmed, the record remains `failed` with
the exact handle retained; a later explicit close retries it.

If the 64-command bound is full, the request receives retryable `server_busy`.
An already-created open record is transitioned to visible `failed` state so it
cannot become an unreachable orphan. A rejected close becomes a safe failed
record and can be retried explicitly after a fresh snapshot.

## Shutdown

Daemon shutdown stops new protocol requests and executor submissions, cancels
commands that have not started, and runs required runtime cleanup on a separate
shutdown thread. Running commands and cleanup share one global monotonic
deadline; the runner's `close()` releases or kills exact owned resources.
Workers are then drained within the remaining bound, late response completions
are discarded, attachments and subscriptions close, peers close, the
connection core closes, and the owned socket is unlinked. Shutdown is
idempotent and bounded. Disconnecting a requesting peer discards its response
but does not cancel an already accepted open or close operation.

## GTK scope

Normal VTE/PyXtermJS rendering remains frontend-local. Remote session launch
remains daemon-owned. Experimental
daemon composition has a development/test diagnostic hook that submits
`open_session` through the application-scoped `GtkClientBridge`, records
session events after `GLib.idle_add`, and suppresses callbacks after window
shutdown. It does not create or attach a terminal widget.

## Explicitly deferred

- PTY allocation, resize, terminal input/output and binary framing;
- replay buffers, reconnect and cross-restart session restoration;
- askpass, prompts, secret lookup, authentication interaction;
- SFTP, forwarding, plugins and remote access;
- migration of normal GTK terminal launch to daemon sessions.

## Connection reload interaction

Session records keep their stable launch-time connection ID. An external edit
does not mutate an owned process, and deleting the saved connection does not
close an active session. A later `sessions.open` resolves the latest committed
daemon snapshot. Configuration reload uses a distinct executor key and never
runs on the selector thread.
