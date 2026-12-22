# Contributing

We welcome and appreciate contributions.

To contribute, please open an issue first, then make a pull request that links
to it.

## Architecture

Before changing how the app connects, authenticates or transfers files, read
[docs/architecture.md](docs/architecture.md). There is exactly **one** connection
path and **one** auth resolver, and PRs that add a second of either will be sent
back.

## Running from source

sshPilot is developed in a Python **virtual environment (venv) + pip** on top of
the GTK stack. Two setups are supported — a **hybrid** one (system PyGObject +
`--system-site-packages` venv; recommended) and a **pure venv** one (pip-built
PyGObject). Both are covered step by step, with system prerequisites and
troubleshooting, in
[docs/running-from-source.md](docs/running-from-source.md).

In short, for the recommended hybrid setup once the system prerequisites are
installed:

```bash
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 run.py
```

Supported/tested Python versions are 3.12 and 3.13 on Linux and macOS (CI
matrix). Windows development uses Python 3.14; the setup, including how to
activate the virtual environment, is in
[docs/running-on-windows.md](docs/running-on-windows.md). The commands above
are the Linux and macOS setup.

## Building and installing with Meson

Meson is the build system for every distro package — the Flatpak, the `.deb`
(`debian/rules` runs `dh --buildsystem=meson`) and the `.rpm`
(`packaging/fedora/rpm.spec` uses the `%meson` macros). The setuptools build is
kept in parallel for the wheel-based paths (PyPI, PyInstaller). Meson is what
compiles the Blueprint `.blp` sources into
the bundled GResource, merges the translations, and installs the app the way a
distro would:

```bash
meson setup builddir --prefix=/usr
meson compile -C builddir
meson test -C builddir      # validates the .desktop and AppStream metainfo
sudo meson install -C builddir
```

Build dependencies beyond the runtime GTK stack: `meson`, `ninja`,
`blueprint-compiler`, the glib tools (`glib-compile-resources`), `gettext`, and —
for the validation tests — `desktop-file-utils` and `appstream`.

Installing this way generates `sshpilot/build_config.py`, which points the app at
the GResource and translations under the install prefix. Running from source has
no such file and falls back to the in-tree paths, so both work side by side.

Use `--prefix` pointed at a scratch directory to inspect an install without
touching the system. `meson dist -C builddir` produces the release tarball.
The `Meson build` CI workflow runs all of the above on every PR.

## Running the tests

Install the development/test dependencies in the same venv, then run the suite
the way CI does:

```bash
pip install -r requirements-dev.txt
pytest -ra -m "not integration and not gui"
```

`integration`-marked tests run real tool binaries and are exercised separately
in CI. `tests/conftest.py` has a mechanism (`_KNOWN_FAILING_NODEIDS`) for
tracking pre-existing environment-specific failures as non-strict `xfail`; it's
currently empty — prefer an explicit `skipif` inside the test itself over
adding to it, so CI skips cleanly instead of relying on a non-strict XPASS.

## Coding-agent MCP setup

SSH Pilot includes a checkout-confined developer MCP server that exposes API
tracing, architecture checks, change validation, and allowlisted focused test
runs. Follow the [MCP quickstart](docs/mcp/README.md) to connect Codex or any
stdio-capable MCP client. Configure `sshpilot-mcp-dev` by default; the
privileged runtime server is opt-in and documented separately.

### Running GUI tests (real GTK)


The default `pytest` suite stubs `gi` and never opens a window, so it stays
headless/CI-safe. Real-GTK GUI tests (marker `gui`) boot the actual
`SshPilotApplication` on a display and drive its `Gio` actions/widgets — useful
for action/dialog/state/preference flows. They are **opt-in** and excluded from
the default run (`addopts = -m "not gui"` in `pytest.ini`):

```bash
scripts/run-gui-tests.sh                              # all of them
scripts/run-gui-tests.sh tests/test_gui_tab_close.py  # one file
```

The launcher gives them a display, session bus and keyring of their own. A
direct `pytest` run would use yours, so it is refused; see
[`docs/development/testing.md`](docs/development/testing.md). Write them with the harness in
`tests/_gui_harness.py`: **name the file `test_gui_*.py`** (in GUI mode the
conftest collects only `test_gui_*` modules — importing the stub-assuming
modules under real GTK can segfault during collection), call `requires_gui()` at
module top, mark the module `pytest.mark.gui`, and use the `gui` fixture
(`open_local_tabs`, `user_pages`, `message_dialogs`, `activate_action`,
`respond`). See `tests/test_gui_tab_close.py` for examples. They are NOT for pixel-gesture,
drag-and-drop, VTE-scraping, or live-SSH bugs — use unit tests there.

### Running accessibility/UI automation tests (Dogtail, marker `e2e`)

`tests/e2e/` launches the **real** app as a subprocess and drives it through
the AT-SPI accessibility bus — no imports of SSH Pilot's Python, no GTK
callbacks, no screen coordinates. Also opt-in, also excluded from the default
run:

```bash
SSHPILOT_E2E_TESTS=1 pytest tests/e2e -m e2e -p no:cacheprovider -o addopts=""
```

`-o addopts=""` drops the repo default `-n 12`: each test opens a window and
they must not run in parallel. Needs a graphical session with an accessibility
bus plus `python3-dogtail` / `python3-pyatspi` — see
`requirements-gui-tests.txt` and `tests/e2e/README.md`. Artifacts for failures
(accessible tree, app stdout/stderr, app logs, action log, screenshot when one
can be taken) land in `build/e2e-artifacts/`.

Accessible names, roles and states are a contract: read
[docs/accessibility-automation.md](docs/accessibility-automation.md) before
changing them, and keep new icon-only controls out of trouble by using
`sshpilot.accessibility.label_icon_button()` rather than relying on GTK's
tooltip fallback (which drags the keyboard shortcut into the accessible name).
`tests/test_accessibility_metadata.py` enforces that part without a display.

## Frontend-neutral API changes

Before changing `sshpilot.api`, the client/core ownership boundary, or behaviour
that GTK and future clients must share, read:

- [API reference](docs/api/README.md)
- [API maintenance workflow](docs/api/maintenance.md)
- [Compatibility policy](docs/api/compatibility.md)
- [API changelog](docs/api/CHANGELOG.md)

Public API changes require matching contract tests, documentation, changelog,
and a deliberate review of the generated surface snapshot. Schema existence
does not justify advertising a capability. After review, regenerate artifacts
with:

```bash
python3 scripts/generate_api_artifacts.py
python3 scripts/generate_api_artifacts.py --check
pytest -q tests/api
```

Frontend-only changes may mark the API checklist in the pull-request template
not applicable.

## Architecture and API documentation

For API or ownership changes, update the current architecture references in
`docs/architecture.md`, the relevant subsystem document, and
`docs/api/README.md`/`docs/api/CHANGELOG.md`. Regenerate API methods/schema when
the contract changes, and record any approved compatibility debt and native
OpenSSH reuse. Historical migration evidence belongs under
`docs/history/frontend-neutral-migration/`; it is not an active phase tracker.

This checklist applies to API and ownership changes. It does not require
narrative documentation updates for trivial bug fixes.

## Code style

- Follow [PEP 8](https://peps.python.org/pep-0008/); use type hints where appropriate.
- Prefer GTK4/libadwaita widgets over custom ones, and follow the GNOME HIG.
  Prefer modern Adwaita elements; avoid deprecated GTK3 APIs.
- Widget layout lives in Blueprint (`.blp`) templates compiled into the
  GResource; behaviour lives in Python.
- Add or update tests when you change behaviour. Prefer unit and controller
  tests — add a GUI test only when the bug is genuinely about widget
  interaction, focus, drag-and-drop, rendering or event delivery.

## Linting

CI runs [Ruff](https://docs.astral.sh/ruff/). Match it locally before pushing:

```bash
ruff check src/ tests/
```

## Plugins

sshPilot is extensible via plugins (new protocols and UI pages). Start with the
[plugin developer guide](docs/plugins/writing-plugins.md) and the
[template](docs/plugins/template/).

**Where should a plugin live?**

- **In your own repo (default).** Provider/vendor integrations and anything
  niche, opinionated, or with third-party dependencies belong in an external
  repo, installed into the user plugin dir (or via Preferences ▸ Plugins ▸
  Install plugin…). Open a PR to add it to
  [docs/plugins/community.md](docs/plugins/community.md) so users can find it.
- **In sshPilot core (a built-in PR).** Reserved for plugins that are broadly
  useful, have minimal/no third-party dependencies, come with tests, and that
  the maintainers are willing to support and version with the app (e.g. the
  protocol backends). Open an issue first to discuss; expect a security review,
  since plugins run in-process with full privileges.

Built-ins live under `src/sshpilot/plugins/builtin/<id>/`; remember to add their
`plugin.json` to `[tool.setuptools.package-data]` in `pyproject.toml` (a test
enforces this).

## Packaging

**Meson is the build system for every Linux package.** It compiles the Blueprint
`.blp` sources into the bundled GResource and installs the launcher, the Python
package, the desktop entry, the AppStream metainfo, the icon and
icon and `sshpilot-agent` / `sshpilot-daemon`. Never re-implement any of that by hand in a packaging file —
that is exactly how the packaging silently desynced from the tree when the
sources moved under `src/`.

| Target | Entry point | Builds with |
| --- | --- | --- |
| Flatpak | `flatpak/io.github.mfat.sshpilot.yaml`, a copy of the Flathub manifest that releases publish (`.github/workflows/flathub.yml`); `scripts/flatpak-dev-manifest.py` derives the local-test manifest from it | `buildsystem: meson` |
| Debian / PPA | `debian/rules` | `dh --buildsystem=meson` |
| Fedora / COPR | `packaging/fedora/rpm.spec` | `%meson` macros |
| Arch | `packaging/ArchLinux/PKGBUILD` | `arch-meson` |
| Linux AppImage | `packaging/appimage/build-appimage.sh` | `meson install` into an AppDir, then the GTK stack and CPython bundled around it |
| macOS DMG | `packaging/pyinstaller/` | PyInstaller (not Meson); `packaging/macos/` only holds the `.icns` |

- The setuptools build (`pyproject.toml`) is kept in parallel for the
  wheel-based paths only: PyPI, Homebrew and PyInstaller.
- `meson test` runs the desktop-entry and AppStream validators; the packaging
  wires it into `%check` / `dh_auto_test`.
- macOS DMG naming takes its version from `__init__.py`.
- `packaging/pyinstaller/pyinstaller.sh` runs `dylib_closure.py` over the
  finished `.app` before signing it: every bundled Mach-O file must have all
  its non-system dependencies inside `Contents/Frameworks/`. PyInstaller
  silently ships a bundle whose unresolved dependencies it rewrote to
  `@rpath/…` anyway (GH #1266: a missing `libappstream.5.dylib` stopped
  libadwaita loading, so the app died at launch), so the check copies in what
  Homebrew has and fails the build when it cannot.
- Both macOS workflows install from a frozen `homebrew-core` commit
  (`HOMEBREW_CORE_SNAPSHOT`, with `HOMEBREW_NO_INSTALL_FROM_API=1`), so a
  release ships the toolkit we chose rather than whatever Homebrew published
  that day — GTK 4.24.0 drops every Fn-flagged macOS key event, which is the
  arrow keys, Home/End, PgUp/PgDn and the F-keys (GH #1266). Both
  architectures use the same commit. To move it: bump the commit in both
  workflows, build, and check the keyboard on a real Mac. A manual arm64 run
  can override it with the `homebrew_core_snapshot` input, and each build
  records what it used in `build-env.txt` next to the DMG.
- The AppImage is built by `Build AppImage` (`.github/workflows/build-appimage.yml`)
  on every `v*` tag, and the same script builds it locally on Ubuntu 24.04 — the
  oldest release carrying libadwaita 1.5. It also bundles that glibc, which
  AppRun uses only on hosts with an older one (AppImageHub tests on 22.04), by
  running the interpreter and WebKit helpers through the bundled loader;
  `SSHPILOT_APPIMAGE_LIBC=host|bundled` forces the choice. It rewrites the Meson-installed launcher and `build_config.py` to
  resolve their prefix relatively, and gives every bundled library an `$ORIGIN`
  RPATH so no library or Python path leaks into the terminal's shell, `ssh` or
  anything else the app spawns. WebKitGTK is bundled with its out-of-process
  helpers, which AppRun points at through `WEBKIT_EXEC_PATH` — the PyXterm.js
  backend and the Host Info tab are WebKit-only, so an AppImage without it
  would have fewer features than the `.deb`. Read the header of the script
  before changing it.
- `scripts/bump-version.sh` is the single writer of the version and changelog
  across `__init__.py`, `meson.build`, the RPM spec, the metainfo and
  `debian/changelog`. Both `scripts/release.sh` and the Release workflow call
  it; never bump a version by hand.

## Releases

- Tags follow `vX.Y.Z` (e.g. `v2.7.1`).
- `scripts/release.sh` (interactive) and the **Release** workflow (manual
  dispatch) both drive `scripts/bump-version.sh`; never bump a version by hand.
- Both ask whether this is a **release** or **pre-release**. Pre-releases are
  marked on GitHub (so they are not "Latest") and skip APT / Homebrew / Flathub
  updates; package assets are still built and attached.

## Generated artifacts

The GResource bundle (`src/sshpilot/resources/sshpilot.gresource`) and the `.ui`
files inside it are **committed**, because a source-tree run loads them directly.
Rebuild with `scripts/build_gresource.sh` after changing anything under
`src/sshpilot/resources/` — including the Blueprint `.blp` sources. `lint.yml`
fails the PR if the committed artifacts drift from their sources. The Meson build
compiles its own copy and never reads the committed one.
