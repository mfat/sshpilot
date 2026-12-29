# Running tests

## Unit and headless tests

Run the specific test files for the change, not the whole suite:

```bash
python3 -m pytest -p no:hypothesispytest -q tests/test_secret_storage.py
```

`-p no:hypothesispytest` avoids a collection crash in the hypothesis plugin
on some installs. The repo's default `addopts` run the files in parallel
(`-n 12`); add `-o addopts=""` to run them serially.

### No test may depend on speed

A test that runs in CI must give the same answer on a slow, busy runner.
Only a test whose subject *is* time (a timeout, a deadline, a pause between
steps) may measure it. Elsewhere check the thing itself:

- **Requests are pipelined:** count round trips with `RoundTripSession`
  (`tests/sftp_round_trips.py`); do not time a delayed link.
- **A call does not wait for something:** keep that thing blocked on an event
  and check it is still blocked when the call returns.
- **A command does not hang:** give it a long timeout and check the result is
  not "timed out".

Wait with the helpers in `tests/waiting.py`, not with a sleep or a loop of
your own. When they fail, they quote the condition:

| Situation | Use |
| --- | --- |
| Something should happen on another thread or process | `wait_until(lambda: ...)` |
| The same, in a GTK test | `pump_until(lambda: ...)`, which keeps the main loop running |
| Something must *not* happen | `assert_never(lambda: ..., seconds=0.2)`; in a GTK test `pump_for(0.2)`, then check |
| An event you can wait on | `assert event.wait(60)` |

The limit is only there to end a hung test, so it is 60 s; it costs nothing
when the test passes. A fake that blocks until the test releases it must wait
longer than that (120 s). Otherwise it lets go by itself, and a call that is
stuck behind it passes.

`tests/architecture/test_no_fixed_waits.py` refuses a sleep outside a polling
loop and an `assert event.wait(n)` under 30 s. Where time itself is meant, such
as a fake server that is slow, end the line with `# sleep: <why>`.

To check a test, run it on one loaded core (`taskset -c 0`, with busy loops
beside it). Tests that time real work are marked `performance` and are not part
of the ordinary run: `pytest -m performance -n 0`.

## The forward checker against real forwards

`tests/integration/test_forward_checker_truth.py` runs the app's daemon and the
real `ssh`, and compares every answer of the checker with traffic through the
forward and with what the server granted. It ends with random sequences; one
that fails prints its seed and steps. To run some again, or others:

```bash
SSHPILOT_FORWARD_SEEDS=7,8 python3 -m pytest -p no:hypothesispytest \
  -o addopts="" -m integration tests/integration/test_forward_checker_truth.py
```

## Security tests may not skip in CI

The tests that log in to a real OpenSSH server skip where a tool is missing
or `sshd` cannot start. That suits a developer's machine, but pytest reports
a run with skipped tests as a success, so the integration job
(`.github/workflows/test-environment.yml`) also asks `tests/ci_complete.py`:

- `--before`: the tools are installed, the user the tests run as has a login
  name, and every listed test is collected;
- `--after results.xml`: every listed test ran and passed.

The list is in that file. A test added to one of the listed files must be
added to the list too (or to `NOT_ON_LINUX`, with the reason); `--before`
fails until it is. In a new real-login test, use `skip_or_fail` and
`current_username` from `tests/daemon/integration_environment.py` instead of
`pytest.skip` and `$USER`: a container started with `--user` has no `USER`.

## GUI tests: always through the launcher

```bash
scripts/run-gui-tests.sh tests/gui/test_protocol_tabs.py
scripts/run-gui-tests.sh --keyring=locked tests/gui/test_basic_app_functions.py
scripts/run-gui-tests.sh -- -k password tests/gui
```

Tests marked `gui` boot the real app on a display. Do not run them with bare
`pytest`, `xvfb-run` or `dbus-run-session`, and do not copy the commands in
`.github/workflows/`. Each of those has reached the developer's own session:

| Shortcut | What it did on a developer machine |
| --- | --- |
| `xvfb-run` alone | GTK preferred the inherited `WAYLAND_DISPLAY`; windows and password dialogs opened on the desktop |
| bare `pytest -m gui` | the app used the real session bus, so the real keyring |
| `dbus-run-session` | a Secret Service lookup *activated* `gnome-keyring-daemon`, which found the running desktop keyring; `gsettings` wrote the real dconf |
| CI's `gnome-keyring-daemon --unlock --replace` | replaced the desktop keyring daemon, prompted on the desktop and re-keyed the login keyring to the CI password |

`tests/conftest.py` therefore refuses GUI tests unless `SSHPILOT_GUI_ISOLATED=1`
says the environment is isolated. The launcher sets it, and so do the CI jobs,
whose machines are thrown away. On Windows and macOS, where the launcher does
not run, set it only in a VM or an account without your own data.

Name a new GUI test file `test_gui_*.py` or put it in `tests/gui/`: no other
file is collected. Then add it to a CI job, or to `tests/gui_local_only.txt`
with the reason. `tests/architecture/test_gui_test_assignment.py` checks both, test by test.

`.github/workflows/gui-tests.yml` is the place for a new file: add it to the
group with the least to do.

To run many files, or all of them, use the parallel runner. It gives each file
its own launcher, four at a time (the whole suite takes about 12 minutes), and
keeps each file's log, report and failure screenshots in one folder:

```bash
scripts/run-gui-files.sh tests/gui/test_*.py tests/test_gui_*.py
scripts/run-gui-files.sh -j 2 -o /tmp/results --no-skips tests/test_gui_smoke.py
```

A GUI test also fails when GTK, GLib or libadwaita reports an error while it
runs (a widget misused, a bad style rule), even if its own checks pass: see
`tests/_gui_failure_evidence.py`. Fix the cause. Only a message that is not
ours goes in its `KNOWN` list, with the reason.

GUI files with parameters, and all files run by
`.github/workflows/gui-contracts.yml`, have every case listed in
`tests/gui_ci_cases.txt`, so a parameter that is lost, skipped or filtered out
is noticed. Where jobs share a file's cases (terminal backends that need
different libraries), `tests/gui_ci_split_cases.txt` has them per job, checked
and recorded with `--job NAME`. After adding or removing a test there, record it:

```bash
scripts/run-gui-tests.sh --junitxml=/tmp/report.xml tests/test_gui_x.py
python3 scripts/check_gui_report.py --record /tmp/report.xml
```

The launcher sets everything up before any bus or keyring starts:

- a throwaway `HOME`, `XDG_*` dirs and `XDG_RUNTIME_DIR` under
  `/tmp/sshpilot-gui.*`, and a distinct `SSHPILOT_APP_ID`;
- a clean `env -i` environment: no `DBUS_SESSION_BUS_ADDRESS`,
  `WAYLAND_DISPLAY`, `DISPLAY`, `GNOME_KEYRING_CONTROL` or `SSH_AUTH_SOCK`.
  Test settings are passed through when set: `CI`, `VIRTUAL_ENV`,
  `SSHPILOT_EXPECT_BACKENDS`, `SSHPILOT_TEST_INSTALLED_APP`, and
  `GI_TYPELIB_PATH`/`LD_LIBRARY_PATH` to test against an uninstalled widget
  build (for gtkghostty: its `_build/src` plus the libghostty-vt lib dir),
  `SSHPILOT_LIBVTERM` for a libvterm build and `PYTHONPATH` for a pyte
  installed with `pip install --target`, so every terminal backend can run
  locally.
  Add new ones to the list in the script;
- a private session bus with **no service directories**, so nothing can be
  D-Bus-activated on it;
- a display of its own (below), and `GSETTINGS_BACKEND=memory`;
- a throwaway keyring (below);
- a probe through the app's libsecret backend before pytest starts. It
  leaves the keyring empty, and with `--keyring=locked` it only reads, so the
  collection is still locked when the tests start;
- a check that the desktop's `gnome-keyring-daemon` has the same PID
  afterwards. If it changed, the run fails with a warning.

It stops only the processes it started, by their recorded PIDs. On failure
(or with `--keep`) it keeps the work directory and prints its path; the bus,
keyring and probe logs are in its `log/` folder.

Default pytest flags: `-ra -o addopts= -n0 -p no:hypothesispytest -p no:xvfb -m gui`
(`-p no:xvfb`: the pytest-xvfb plugin, where installed, would start its own
800x600 Xvfb and point `DISPLAY` at it).
Your arguments follow, so a later `-m` replaces the marker. The interpreter is
`$PYTHON` or `python3`. For example, use a venv made with
`--system-site-packages` so the distro's PyGObject stays visible.

### Keyring modes

| `--keyring=` | The app sees |
| --- | --- |
| `mock` (default) | libsecret's mock Secret Service: an empty, unlocked default collection |
| `locked` | the mock, with the default collection locked; unlocking goes through a prompt the mock completes at once |
| `none` | no Secret Service at all |
| `real` | a real `gnome-keyring-daemon` on the private bus. **CI only**: refused unless `CI` is set |

The mock is vendored unchanged from libsecret in
`tests/secret_service/mock/` (licences in its README). It runs the app's
real libsecret and `keyring` code over D-Bus; there is no test-only backend
in the app. It refuses the desktop bus and will not queue behind a Secret
Service that already exists. What it does not cover: a real unlock dialog
(its prompts never ask), the Flatpak Secret portal, macOS and Windows keyrings.

### Display modes

| `--display=` | The app runs on |
| --- | --- |
| `x11` (default) | Xvfb, `GDK_BACKEND=x11` |
| `wayland` | a headless Mutter (GNOME's compositor) with one virtual 1400x900 monitor, `GDK_BACKEND=wayland`, no Xwayland |

Mutter's socket is created in the throwaway `XDG_RUNTIME_DIR` and it runs on
the private bus, so it cannot reach the desktop session, and no window
appears there. The launcher sets `SSHPILOT_GUI_DISPLAY` to the mode. Tests
that drive real X input with `xdotool` skip on `wayland`. On failure Mutter's
log is in the work directory's `log/mutter.log`.

`wayland` needs the `mutter` binary (Debian/Ubuntu package `mutter`), which
a GNOME desktop does not always install.

## Keyring tests without a display

`tests/test_mock_secret_service.py` runs the libsecret and `keyring`
backends against the mock (store, lookup, replace, delete, locked, no
keyring), and `tests/test_e2e_sandbox_isolation.py` pins the e2e sandbox's
private bus. Both are ordinary unit tests: run them directly.

## The Dogtail end-to-end suite

`tests/e2e/` drives the app over AT-SPI on a real graphical session; see
`tests/e2e/README.md`. Its sandbox gives the app a private session bus too,
and `Sandbox.create(..., secret_service="normal"|"locked")` adds the mock
keyring.
