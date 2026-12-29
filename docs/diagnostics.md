# Diagnostics & logging

## Where the logs are

sshPilot writes rotating logs under the state directory
(`~/.local/state/sshpilot/`, or the Flatpak equivalent under
`~/.var/app/io.github.mfat.sshpilot/.local/state/sshpilot/`):

| File | Contents |
| --- | --- |
| `sshpilot.log` | All messages (rotating, 10 MB × 5) |
| `app.log` | Frontend application subset |
| `ssh.log` | Frontend SSH / connection / terminal subset |
| `daemon.log` | Daemon process messages; never shared for rotation with frontend files |
| `sshpilot-askpass.log` | GTK-free helper/broker trace, sanitized before append |
| `crash.log` | Fatal-signal tracebacks, captured automatically. The previous run's crash is kept as `crash.log.previous` and offered on next launch and via **Help ▸ Report a Problem**. |

The askpass trace uses synchronized append semantics because the helper and
daemon broker can write it concurrently. It does not use Python's ordinary
rotating handler; safe bounded rotation for this special multi-process file is
remaining retention debt. Redaction is applied before every append and before
any forwarding or export.

## From the app

GTK warnings and uncaught exceptions are routed through the logging system, so they show
up in **Help ▸ View Logs** (filter by *Warning*/*Error*, or pick the **Crash** category to
read the last crash report). From there you can **Copy** a bug-report bundle (logs + crash
report) or **Export Diagnostics…**.

**Help ▸ Export Diagnostics…** saves a single ZIP (sanitized log text + system
info + a *redacted* `config.json`) that you can attach to a bug report. The
bundle includes frontend, daemon, askpass, and crash logs when present, while
saved connections, SSH config, known_hosts, terminal buffers, and key material
are excluded. Local raw logs may still contain hostnames, usernames, and paths;
review them before sharing.

### GTK and graphics problems

Drawing bugs (a window that shows what is behind it, ghosting, blank
terminals) depend on how GTK draws, so the bundle's `gtk.json` describes it
(`gtk_diagnostics.py`):

| Field | Contents |
| --- | --- |
| `display` | Windowing backend (`GdkWaylandDisplay`, `GdkX11Display`, `GdkMacosDisplay`, `GdkWin32Display`), compositing and RGBA support |
| `windows` | Per window: the GSK renderer it realized (`GskGLRenderer`, `GskVulkanRenderer`, `GskCairoRenderer`, …), size, surface scale, maximized/fullscreen state, monitor |
| `gl` | GL context version, GL/GLES, and the driver's vendor/renderer/version strings (`llvmpipe` = software rendering). Probed only when a window already draws with GL, so the export never brings up a driver the session avoided |
| `monitors` | Model, connector, geometry, integer and fractional scale, refresh rate |
| `settings` | GTK theme/icon/font settings and libadwaita's colour scheme |
| `environment` | Variables that change GTK's backend, renderer or theme (`GSK_RENDERER`, `GDK_BACKEND`, `GDK_DEBUG`, `GTK_THEME`, `LIBGL_ALWAYS_SOFTWARE`, …) |
| `messages` | Every GTK/GLib warning, critical and error of the session, grouped by message with a count and first/last time, using GLib's level names |

The snapshot is taken on the main thread; a worker (the ZIP is written off
the main thread) waits up to 5 s for it. **Report a Problem** carries the same
document, and the log viewer's **Copy** header gains a `Graphics:` line
(backend · renderer · GL driver · `GSK_RENDERER` override) and a count of the
session's GTK warnings/criticals/errors. `renderer_preference` in `gtk.json`
records **Settings ▸ Advanced ▸ Renderer** and whether it took effect.

To test a renderer suspicion, pick another renderer in **Settings ▸ Advanced ▸
Renderer** (Automatic, OpenGL, Vulkan — not on macOS — or Software) and
restart, or start the app once with `GSK_RENDERER=cairo` (`gl`, `vulkan`). The
variable, when set, wins over the setting. GTK reads it once, at the first
window, so the app exports the setting before GTK starts
(`renderer_preference.py`) and removes it again once the main window has its
renderer; the daemon launcher drops it too, so shells and programs the app
starts never inherit the app's choice (a user-set value passes through).

### macOS: a window that shows what is behind it

GTK 4.22 on macOS can leave parts of a window unpainted, so it shows the
windows behind it (gaphor/gaphor#4245, GTK work item 8214). Gaphor saw it with
both the GL and the cairo renderer, so **Software** is not a reliable fix.
Settings ▸ Advanced ▸ Graphics has two macOS-only workarounds:

- **Rounded Window Corners** (`ui.macos_rounded_corners`, on by default,
  applied live by `window_corners.py`): maximized, full screen and tiled
  windows keep a 1px corner radius. libadwaita squares those states, and a
  square window loses the rounded clip at the top of its render tree, which
  is the shape Gaphor found to glitch; their fix was the same 1px radius
  (gaphor/gaphor#4330).
- **Full Redraw** (`ui.full_redraw`, off by default, after a restart): exports
  `GSK_DEBUG=full-redraw` the way the renderer is exported, so GTK repaints
  the whole window each frame. Costs speed and power. A `GSK_DEBUG` the user
  set wins.

`gtk.json` records both under `renderer_preference`.

**Vulkan DMG.** Each release also has `sshPilot-macOS-<version>-aarch64-vulkan.dmg`.
Its GTK (the same 4.22.4, built in CI with `-Dvulkan=enabled`; Homebrew only
disables Vulkan to keep its Linux build free of it, homebrew-core#165935)
ships MoltenVK with its manifest in `Contents/Resources/vulkan/icd.d`, which
the Vulkan loader searches before anything else. Only that build offers
**Vulkan** as a Renderer on macOS (`renderer_preference.vulkan_bundled()`);
GTK never picks
Vulkan by itself there, so **Automatic** is OpenGL: Vulkan crashed within
seconds of every launch on a real Mac (GH #1491, a GPU fault in GTK's first
frames with MoltenVK 1.4.2; hosted runners never showed it, and turning Metal
argument buffers off did not help). If a saved Vulkan choice crashes the app,
start it once with `GSK_RENDERER=gl` and pick another renderer. It was
added as something to try for the glitch above: OpenGL and cairo both hand GTK's frames to macOS as 128px tiles split
into opaque and transparent regions (`gdk/macos/GdkMacosLayer.c`), while
Vulkan draws into one `CAMetalLayer` (`gdkmacosvulkancontext.c`). If GTK's
Vulkan renderer cannot start, GTK falls back to OpenGL. The CI run logs which
renderer GTK chose on the runner (`GSK_DEBUG=renderer`).

The frontend master log is `sshpilot.log`; it is not a chronological merge of
the independent frontend and daemon processes. In explicit `--verbose` mode,
new daemon records are also forwarded into the frontend console/master stream
using a `daemon.forwarded.*` logger namespace, while the Log Viewer continues
to read `daemon.log` directly.

## Tracing an empty or read-only connection list

The daemon reads and writes `~/.ssh/config`, so `daemon.log` says why the list
is empty or view-only. Each state is logged once when it changes, not on every
reload, under `sshpilot.core.connections.ssh_config_store`:

| Log line contains | Meaning |
| --- | --- |
| `does not exist; no connections are loaded from it` | No config file yet (INFO). Adding a connection creates it. |
| `(a link to …) points to a file that does not exist or is not visible here` | A dangling link (WARNING). Inside the Flatpak this is a link out of `~/.ssh` (a NixOS Home Manager link into `/nix/store`, a dotfiles repo); the line ends with the `flatpak override … --filesystem=…:ro` command that shares it. |
| `cannot be opened: permission denied on the folder …` | A folder on the way (usually `~/.ssh`) refuses access: another owner (often after `sudo`), mode 000, or AppArmor/SELinux (WARNING). Without this check it looked like a missing config. |
| `is not visible because the Flatpak sandbox has no access to …` | The Flatpak's `~/.ssh` permission was removed, so the folder looks missing inside the sandbox; the line ends with the command that restores it (WARNING). |
| `exists but cannot be read (permission denied)` | Unreadable config (WARNING). `ssh_config_loader` also names any unreadable `Include`d file and the OS reason. |
| `SSH config could not be loaded at startup` | An included file could not be read or the config could not be parsed (ERROR). The daemon starts anyway instead of failing. |
| `is read-only because …; its connections are view-only` | The file (or the one a link names) cannot be written: read-only filesystem, directory not writable, or file mode. The GUI offers those connections view-only (INFO). |
| `Not saving the SSH config:` | A save was refused, with the same reason (WARNING). |
| `Refusing a connection change: the SSH config cannot be read` | A change was refused while the config could not be read (WARNING). |

In every "cannot be read" case above (dangling link, refused folder or file,
unshared folder, unreadable include, parse error) the window shows a notice
with the reason and, where one is safe, a command that fixes it. The daemon
then shows no SSH connections and refuses every change. It does not treat
the unseen config as empty, which used to retire every saved connection's
identity and empty its groups.

Links are followed like OpenSSH follows them: a save edits the file the link
names, in place, and the link survives.

## Tracing a pre-connection command

A connection's **port knock sequence** and **Pre-Connection Command** (a VPN
dial-up, an `fwknop` SPA) are run by the daemon before every launch, so their
trace is in `daemon.log` — and, under `--verbose`/`--diagnostics`, inline in
the frontend master stream as
`daemon.forwarded.*`. Every line carries `[connection=… session=…]`, so one
connect reads as a sequence:

```
pre-connection command starting kind=terminal timeout_s=30 coalesce_s=5 [connection=… session=…]
pre-connection command finished exit=0 duration_ms=412 stdout_bytes=0 stderr_bytes=0 kind=terminal
```

A connection uses a knock *or* a command, never both, so exactly one of these
traces appears per launch. A knock has no exit status of its own, because it
runs no process:

```
port knock starting kind=terminal ports=3 [connection=… session=…]
port knock finished ports=3 duration_ms=412 kind=terminal
```

- `kind=` is the launch it belongs to: `terminal`, `sftp`, `forward`, `scp`,
  `remote_command` or `copy_id`.
- `reused age_ms=… window_s=…` means a recent run was coalesced rather than
  repeated — opening three tabs at once knocks once.
- `lock wait ms=…` means another launch to the same host was running it.
- A non-zero exit, a timeout or a shell that could not start logs a WARNING
  and raises a toast; the connection continues either way, so OpenSSH's own
  error is still the primary signal.
- `port knock incomplete sent=… failed=…` means packets did not reach the
  network at all — a down VPN or no route, not a closed port. A *refused* or
  *dropped* knock is the normal case and is reported as success: a knocked
  port is meant to be silent, so there is nothing to acknowledge it.
- **The knock ports, the command text and its output are DEBUG-only** (a knock
  sequence is a door code, and the command line may carry a token or a
  password), so reproduce with `--diagnostics` when the failure is in the
  command itself. A timeout kills the shell but not any
  descendants it left running; the WARNING says so.

## Tracing connection sharing (ControlMaster)

When a host shares one connection (`ControlMaster` with a `ControlPath`, in
its Host block or through **Settings ▸ SSH Options**), every terminal tab and
file browser opened to it logs what it did with that connection in
`daemon.log`, tagged with the connection and the session or SFTP service:

```
connection sharing opened kind=terminal control_path=…/%C-hash: opened the shared connection (ssh: channel 0: new mux listener [...]) [connection=… session=…]
connection sharing joined kind=sftp control_path=…: joined the shared connection (ssh: mux_client_request_session: master session id: 2) [connection=… sftp_service=…]
```

| Outcome | Meaning |
| --- | --- |
| `opened` | This launch opened the shared connection; later ones can join it (INFO). |
| `joined` | It joined a shared connection already open, with no new login (INFO). |
| `refused` | A shared connection was open but it logged in on its own: `ControlMaster yes` only ever opens one, `auto` joins it (WARNING, and a toast). |
| `unavailable` | No shared connection was open and the host is not set to open one (`ControlMaster no`), so it logged in on its own (INFO). |
| `failed` | Its socket could not be created (a missing directory, a path too long); ssh exits and the launch fails (WARNING, and a toast). |

The `(ssh: …)` part is OpenSSH's own line. A host that does not share logs
nothing here. Terminal tabs read this from their private `-E` diagnostics, so
a tab launched with `-v`, or a system without inotify, logs nothing either.
Forwards, SCP transfers and one-shot commands are not traced.

## Tracing a failed RDP, telnet or serial client

A non-SSH connection's client (FreeRDP, telnet, a serial console) reports its
errors only in its session tab. When it exits with a non-zero status, the daemon
logs a WARNING in `daemon.log`:

```
rdp client exited status=131 output_lines=18 [connection=… session=…]
```

and, at DEBUG, the last 40 non-empty lines the tab showed (escape sequences
stripped), each prefixed `  | `. The output may be the remote screen, so it is
DEBUG-only: reproduce with `--diagnostics` to capture it. A clean exit, a tab
closed by the user (the client is killed by a signal) and SSH sessions log
neither line; SSH has its own `-E` diagnostics.

## Command-line flags

By default the logs already capture **GTK/GLib warnings & criticals** (the
`Gtk-CRITICAL` / `Gtk-WARNING` lines that name the exact bad widget/render operation) and
**uncaught Python exceptions** (main thread, worker threads, and GLib callbacks) — no flag
needed. Extra flags for deeper diagnostics:

```bash
sshpilot --diagnostics        # shorthand for --verbose --log-gtk-warnings
sshpilot --log-gtk-warnings   # also capture lower-severity GTK/GLib info & debug
sshpilot --fatal-warnings     # abort at the first GTK/GLib warning with a backtrace
```

Running from a source checkout, use `python3 run.py` in place of `sshpilot`. Under Flatpak,
prefix with `flatpak run io.github.mfat.sshpilot`.

- `--log-gtk-warnings` additionally records lower-severity GTK/GLib info & debug messages
  (deep GTK/widget tracing). Warnings & criticals are captured without it.
- `--fatal-warnings` turns the first GTK/GLib warning/critical into a fatal abort with a
  full backtrace (written to `crash.log` and the terminal), pinpointing the offending
  operation. It is aggressive and will also abort on benign warnings, so use it in a
  focused repro session.
- `--diagnostics` is the recommended one-stop flag when reporting a bug.

`--verbose` and `--quiet` override the configured log level. Run
`sshpilot --help` for the full list.
