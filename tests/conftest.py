import argparse
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import types

import pytest

# Run the suite in English regardless of the developer's locale. A compiled
# catalogue ships inside the package (src/sshpilot/locale, for runs that never
# see Meson), so gettext translates happily at test time, and every assertion
# here that compares user-visible text assumes English.
#
# Set at conftest import, not from a fixture: modules are imported during
# collection, and several bake their labels at import time
# (shortcut_editor.ACTION_LABELS, connection_sort.CONNECTION_SORT_PRESETS,
# authorized_keys_window._RESTRICT_OPT_INS). A session fixture runs after that
# and would leave those constants frozen in the developer's language.
os.environ["LANGUAGE"] = "en"


# Keep the suite out of the developer's real files. A test that saves a
# Config() without isolating it otherwise writes into the real config.json:
# patching GLib.get_user_config_dir is not enough, because platform/paths
# ignores GLib on Windows and reads XDG_* first, then %APPDATA% /
# %LOCALAPPDATA%, then the home directory. So all of those, home included, point
# into a per-process sandbox before anything resolves a path. Moving home also
# covers ~/.ssh and every expanduser("~/...") in the code, and keeps a test that
# deletes an XDG_* variable inside the sandbox when it falls back to home.
#
# Set at conftest import for the same reason as LANGUAGE: modules imported
# during collection may resolve paths at import time, and real GLib caches its
# user directories on first use. Tests that set their own values with
# monkeypatch still win; their teardown restores the sandbox, not the real dirs.
_USER_DIR_VARS = (
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
)
_WINDOWS_USER_DIR_VARS = ("APPDATA", "LOCALAPPDATA")
# Path.home() reads USERPROFILE on Windows and HOME elsewhere; GLib reads HOME
# on both.
_HOME_VARS = ("HOME", "USERPROFILE") if sys.platform == "win32" else ("HOME",)


def _real_user_dirs():
    """Where sshPilot and OpenSSH keep the developer's files outside of tests."""
    home = os.path.expanduser("~")
    bases = [
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"),
        os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"),
        os.environ.get("XDG_STATE_HOME") or os.path.join(home, ".local", "state"),
        os.environ.get("XDG_CACHE_HOME") or os.path.join(home, ".cache"),
        os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming"),
        os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local"),
    ]
    dirs = [os.path.join(base, "sshpilot") for base in bases]
    dirs.append(os.environ.get("SSHPILOT_SSH_DIR") or os.path.join(home, ".ssh"))
    return tuple(dirs)


REAL_USER_DIRS = _real_user_dirs()
USER_DIRS_SANDBOX = tempfile.mkdtemp(prefix="sshpilot-test-user-dirs-")
_SANDBOX_HOME = os.path.join(USER_DIRS_SANDBOX, "home")
os.makedirs(_SANDBOX_HOME)
for _var in _HOME_VARS:
    os.environ[_var] = _SANDBOX_HOME
for _var in _USER_DIR_VARS + (_WINDOWS_USER_DIR_VARS if sys.platform == "win32" else ()):
    _dir = os.path.join(USER_DIRS_SANDBOX, _var.lower())
    os.makedirs(_dir, exist_ok=True)
    os.environ[_var] = _dir
# An inherited override would keep pointing at the developer's own keys.
os.environ.pop("SSHPILOT_SSH_DIR", None)


def pytest_unconfigure(config):
    shutil.rmtree(USER_DIRS_SANDBOX, ignore_errors=True)


@pytest.fixture(autouse=True)
def _restore_app_process_state():
    """Starting the real application sets a level on the ``sshpilot`` loggers
    and ``SSHPILOT_DAEMON_VERBOSE``/``_QUIET`` for the daemon it may start.

    Left behind, the level drops the debug records a later test in the same
    worker looks for, and the variables decide for a launcher under test, so
    which test failed depended on how xdist dealt them out. (``delenv`` of a
    variable that is not set registers nothing to undo.)
    """
    loggers = [logging.getLogger(name) for name in ("sshpilot", "sshpilot.main")]
    levels = [item.level for item in loggers]
    names = (
        "SSHPILOT_DAEMON_VERBOSE",
        "SSHPILOT_DAEMON_QUIET",
        # Set by the secret service from its settings.
        "SSHPILOT_SECRET_SESSION_TIMEOUT",
    )
    values = {name: os.environ.get(name) for name in names}
    yield
    for item, level in zip(loggers, levels):
        item.setLevel(level)
    for name, value in values.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


@pytest.fixture
def user_dirs_sandbox():
    """The sandbox root and the real directories it stands in for."""
    return types.SimpleNamespace(root=USER_DIRS_SANDBOX, real_dirs=REAL_USER_DIRS)


@pytest.fixture
def short_runtime_dir(monkeypatch):
    """An ``XDG_RUNTIME_DIR`` short enough to hold control sockets.

    A ControlPath may take 90 bytes once ``%C`` is expanded, which pytest's
    ``tmp_path`` alone can exceed; the app then injects no multiplexing.
    """
    base = "/tmp" if os.path.isdir("/tmp") else None
    path = tempfile.mkdtemp(prefix="sp-", dir=base)
    monkeypatch.setenv("XDG_RUNTIME_DIR", path)
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("--race-repeats must be >= 1")
    return parsed


def pytest_addoption(parser):
    parser.addoption(
        "--race-repeats",
        type=_positive_int,
        default=1,
        help=(
            "Number of repetitions for concurrency/race tests. The ordinary "
            "suite runs each race scenario once; opt into heavier repetition "
            "for nightly/stress runs (e.g. --race-repeats=20)."
        ),
    )


def pytest_generate_tests(metafunc):
    """Parametrize the ``_repeat`` fixture from ``--race-repeats``.

    Race-sensitive daemon tests previously hard-coded repeated parametrize
    decorators (``@pytest.mark.parametrize("_repeat", range(5))``). Those are
    removed from the normal suite; the fixture is generated here instead so
    repetition is configurable and the development loop stays fast. Tests that
    keep their own ``_repeat`` parametrization (e.g. GUI smoke tests) are left
    alone via the marker guard below.
    """
    if "_repeat" not in metafunc.fixturenames:
        return
    for marker in metafunc.definition.iter_markers("parametrize"):
        argnames = getattr(marker, "args", ()) or ()
        if argnames and any(
            part.strip() == "_repeat" for part in str(argnames[0]).split(",")
        ):
            return
    repeats = metafunc.config.getoption("--race-repeats")
    metafunc.parametrize("_repeat", range(repeats))


# Pre-existing environment gaps used to be tracked as non-strict xfails in #987.
# Those entries XPASS on developer machines (ssh-keygen / system python present).
# Prefer explicit skipif inside the tests themselves so CI skips cleanly and a
# local pass is a normal PASS — not an XPASS.
_KNOWN_FAILING_NODEIDS: set[str] = set()


from windows_exceptions import load_windows_posix_only  # noqa: E402

_WINDOWS_POSIX_ONLY, _WINDOWS_POSIX_ONLY_MODULES = (
    load_windows_posix_only() if sys.platform == "win32" else ({}, {})
)


def _can_symlink():
    """Windows needs a privilege for it, which CI has and most accounts do not."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            os.symlink("target", os.path.join(folder, "link"))
        except OSError:
            return False
    return True


def pytest_ignore_collect(collection_path, config):
    """In GUI mode, collect only GUI test modules.

    ``SSHPILOT_GUI_TESTS=1`` makes the env-gate below load the *real* PyGObject.
    The rest of the suite is written against the stubbed ``gi`` and imports
    ``sshpilot.main`` / ``sshpilot.window`` at module level; importing those under
    real GTK during bare collection (no display init yet) can segfault
    (``main.py`` loads a GResource bundle at import). So when GUI mode is on, skip
    every ``test_*`` module that is not a GUI test. CI never sets the env var, so
    this is a no-op there.

    Collected when GUI mode is on:
    * ``test_gui_*.py`` anywhere under ``tests/``
    * any ``test_*.py`` under ``tests/gui/`` (Phase 14 production GTK gates)

    A GUI test in any other file is silently never collected, so
    ``tests/architecture/test_gui_test_assignment.py`` rejects one.
    """
    if _WINDOWS_POSIX_ONLY_MODULES:
        norm_path = str(collection_path).replace('\\', '/')
        if any(norm_path.endswith('/' + module) for module in _WINDOWS_POSIX_ONLY_MODULES):
            return True
    if os.environ.get('SSHPILOT_GUI_TESTS') != '1':
        return False
    path_str = str(collection_path)
    # Normalize separators for ``tests/gui`` package membership.
    norm = path_str.replace('\\', '/')
    if '/tests/gui/' in norm or norm.rstrip('/').endswith('/tests/gui'):
        return False
    name = os.path.basename(path_str)
    if name.startswith('test_') and not name.startswith('test_gui'):
        return True
    return False


def pytest_collection_modifyitems(config, items):
    xfail_marker = pytest.mark.xfail(
        reason="Environment-specific pre-existing failure tracked in #987; see tests/conftest.py.",
        strict=False,
    )
    can_symlink = None
    for item in items:
        if item.nodeid in _KNOWN_FAILING_NODEIDS:
            item.add_marker(xfail_marker)
        kind, why = _WINDOWS_POSIX_ONLY.get(item.nodeid, (None, ""))
        if kind == "symlink":
            if can_symlink is None:
                can_symlink = _can_symlink()
            if not can_symlink:
                item.add_marker(pytest.mark.skip(reason="cannot create symbolic links"))
        elif kind is not None:
            item.add_marker(pytest.mark.xfail(
                reason=f"POSIX-only on Windows ({why}); tests/windows_posix_only.txt",
                strict=kind != "maybe",
            ))


def pytest_configure(config):
    """Give this invocation its own container owner id.

    Always a new one: an outer run's id may be inherited, and sweeping by it
    would take that run's containers. xdist workers keep the controller's.
    """
    if _is_xdist_worker(config) or sys.platform == "win32":
        return
    from tests.fixtures.container_owner import OWNER_ENV, new_owner

    os.environ[OWNER_ENV] = new_owner()


_deselected_nodeids: list = []


def pytest_deselected(items):
    _deselected_nodeids.extend(item.nodeid for item in items)


def _write_deselected(config):
    """Next to a JUnit report, what ``-k``, ``-m`` or ``--deselect`` left out:
    the report itself does not say (scripts/check_gui_report.py)."""
    report = getattr(config.option, "xmlpath", None)
    if not report:
        return
    path = Path(os.path.expanduser(os.path.expandvars(report)) + ".deselected")
    if _deselected_nodeids:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{nodeid}\n" for nodeid in _deselected_nodeids), encoding="utf-8")
    else:
        path.unlink(missing_ok=True)


def _cleanup_integration_containers(label, *, owned):
    """Sweep what this run started, or what runs that are gone left behind.

    Never by name alone: another run may be using its containers right now.
    """
    try:
        from tests.fixtures import temporary_openssh as fixture

        sweep = (fixture.cleanup_owned_temporary_openssh if owned
                 else fixture.cleanup_orphaned_temporary_openssh)
        removed = sweep()
        if removed:
            print(f"[fixtures] {label} removed OpenSSH containers: {removed}")
    except Exception as exc:
        print(f"[fixtures] {label} OpenSSH cleanup skipped: {exc!r}")


def _is_xdist_worker(config):
    return hasattr(config, "workerinput")


def pytest_collection_finish(session):
    """Clean leftovers before a run that will actually exercise integration.

    Only the controlling process sweeps: every xdist worker also collects and
    finishes a session, and a worker's sweep removes the sshd containers other
    workers are still using ("No such container" mid-test).

    Under xdist the controller collects nothing, so it cannot tell here; each
    worker reports whether it selected integration tests (workeroutput) and
    the controller sweeps once they are all done (pytest_testnodedown, then
    pytest_sessionfinish). Only the pre-run sweep is lost there: it cannot
    run safely once workers may already be starting containers.
    """
    selected = any(
        item.get_closest_marker("integration") is not None
        for item in session.items
    )
    integration_run = selected and not session.config.option.collectonly
    if _is_xdist_worker(session.config):
        if integration_run:
            session.config.workeroutput["sshpilot_integration_selected"] = True
        return
    session.config._sshpilot_integration_selected = integration_run
    if integration_run:
        _cleanup_integration_containers("pre-run", owned=False)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    """An xdist worker finished: remember whether it ran integration tests."""
    output = getattr(node, "workeroutput", None) or {}
    if output.get("sshpilot_integration_selected"):
        node.config._sshpilot_integration_selected = True


def pytest_sessionfinish(session, exitstatus):
    """Sweep fixtures only if this invocation selected integration tests
    (in the controller only: workers never set the flag)."""
    if _is_xdist_worker(session.config):
        return
    _write_deselected(session.config)
    if getattr(session.config, "_sshpilot_integration_selected", False):
        _cleanup_integration_containers("session-end", owned=True)


# Ensure project root is on sys.path
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

SRC = os.path.join(ROOT, 'src')
# SSHPILOT_TEST_INSTALLED_APP=1 tests the installed app instead of this
# checkout's src/ (scripts/run-flatpak-gui-tests.sh: the Flatpak's /app). A
# module the package lost must fail there, not be found here.
INSTALLED_APP = os.environ.get('SSHPILOT_TEST_INSTALLED_APP') == '1'
if INSTALLED_APP:
    import importlib.util

    _spec = importlib.util.find_spec('sshpilot')
    _origin = os.path.realpath(getattr(_spec, 'origin', None) or '') if _spec else ''
    if not _origin or _origin.startswith(os.path.realpath(ROOT) + os.sep):
        raise pytest.UsageError(
            f"SSHPILOT_TEST_INSTALLED_APP=1 but sshpilot resolves to {_origin or 'nothing'}, "
            "not an installed copy"
        )
elif os.path.isdir(SRC) and SRC not in sys.path:
    sys.path.insert(0, SRC)


class _DummyGITypeMeta(type):
    def __getattr__(cls, name):
        value = _DummyGITypeMeta(name, (object,), {})
        setattr(cls, name, value)
        return value

    def __call__(cls, *args, **kwargs):
        return object()


def _make_dummy_gi_type(name: str):
    return _DummyGITypeMeta(name, (object,), {})


class _DummyGIModule(types.ModuleType):
    def __getattr__(self, name):
        # Module/introspection tooling probes attributes such as ``__file__``.
        # Pretending those are GI types breaks inspect (and therefore coverage)
        # because it expects the metadata attributes to have standard values.
        if name.startswith('__'):
            raise AttributeError(name)
        value = _make_dummy_gi_type(name)
        setattr(self, name, value)
        return value


def _build_secret_stub():
    # A module, not a SimpleNamespace: it goes into sys.modules, and
    # Hypothesis (6.151, Debian/Ubuntu's) hashes every value there while
    # generating examples. A SimpleNamespace is unhashable and failed every
    # property test with "cannot use 'types.SimpleNamespace' as a set element".
    module = types.ModuleType('gi.repository.Secret')
    module.Schema = types.SimpleNamespace(new=lambda *a, **k: object())
    module.SchemaFlags = types.SimpleNamespace(NONE=0)
    module.SchemaAttributeType = types.SimpleNamespace(STRING=0)
    module.password_store_sync = lambda *a, **k: True
    module.password_lookup_sync = lambda *a, **k: None
    module.password_clear_sync = lambda *a, **k: None
    module.COLLECTION_DEFAULT = None
    return module


# GUI tests (``-m gui``, see tests/_gui_harness.py) need the REAL PyGObject, not
# the stubs below. When opted in via SSHPILOT_GUI_TESTS=1, import the real gi
# first so the ``'gi' not in sys.modules`` guard then leaves it untouched. If the
# real import fails (no PyGObject), fall through to the stubs so the normal suite
# still collects. Default behaviour (no env var) is unchanged.
#
# The Dogtail suite (``-m e2e``, see tests/e2e/) needs the same thing for a
# different reason: it never imports sshpilot, but pyatspi/Atspi are PyGObject
# bindings and cannot load against the stub.
#
# The GUI suite boots the real app, which reaches whatever display, session bus
# and keyring it is given. Only an environment that says it is isolated may run
# it: scripts/run-gui-tests.sh, and the CI jobs on throwaway machines.
if (os.environ.get('SSHPILOT_GUI_TESTS') == '1'
        and os.environ.get('SSHPILOT_GUI_ISOLATED') != '1'):
    pytest.exit(
        'GUI tests must not run in your own session: they would use its display, '
        'session bus and keyring.\n'
        'Run them with scripts/run-gui-tests.sh (docs/development/testing.md).',
        returncode=4,
    )
_E2E_TESTS = os.environ.get('SSHPILOT_E2E_TESTS') == '1'
_USE_REAL_GTK = os.environ.get('SSHPILOT_GUI_TESTS') == '1' or _E2E_TESTS
_real_gtk_available = False
if _USE_REAL_GTK:
    try:
        import gi  # real PyGObject; populates sys.modules['gi'] + repository

        # Only the in-process GUI suite pins GTK 4 here. Dogtail hard-requires
        # GTK 3 (for its X11 rawinput module), and a namespace can only be
        # loaded at one version per process — so the out-of-process e2e suite,
        # which drives GTK 4 in the *app* and never renders anything itself,
        # must leave the version unpinned.
        if not _E2E_TESTS:
            gi.require_version('Gtk', '4.0')
            gi.require_version('Adw', '1')
            from gi.repository import Gtk, Adw, Gio, GLib  # noqa: F401

        _real_gtk_available = True
    except Exception:
        _USE_REAL_GTK = False


# When real GTK is available (either opt-in GUI tests or a full test run that
# already has `gi` in sys.modules), preload the GResource bundle so that any
# module with ``@Gtk.Template(resource_path=...)`` can find its .ui files.
# Without this, transitive imports of template-decorated widgets fail with
# "resource does not exist" in subprocess environments (e.g. the smoke harness).
def _preload_gresource():
    if 'gi' not in sys.modules or INSTALLED_APP:
        # The installed app registers its own bundle; the checkout's would
        # hide a resource the package is missing.
        return
    try:
        from gi.repository import Gio as _Gio
    except Exception:
        return
    for _res_path in [
        os.path.join(ROOT, 'src', 'sshpilot', 'resources', 'sshpilot.gresource'),
        os.path.join(ROOT, 'src', 'sshpilot', 'resources', 'io.github.mfat.sshpilot.gresource'),
        '/usr/share/io.github.mfat.sshpilot/io.github.mfat.sshpilot.gresource',
    ]:
        if os.path.exists(_res_path):
            try:
                _res = _Gio.Resource.load(_res_path)
                _Gio.resources_register(_res)
            except Exception:
                pass
            break


_preload_gresource()


if not _USE_REAL_GTK and 'gi' not in sys.modules:
    gi = types.ModuleType('gi')
    gi.require_version = lambda *args, **kwargs: None
    repository = _DummyGIModule('gi.repository')

    gi.repository = repository
    sys.modules['gi'] = gi
    sys.modules['gi.repository'] = repository

    # Provide concrete stubs for modules referenced in tests
    gobject_module = _DummyGIModule('gi.repository.GObject')
    # GObject.Object must be a real, subclassable base with a *normal* metaclass:
    # app classes like Config/ConnectionManager subclass it and get instantiated
    # in tests. The auto-stub metaclass (_DummyGITypeMeta) returns a bare
    # object() from __call__, so a subclass built on it yields object() (with no
    # methods) when instantiated. Several test modules used to work around this
    # by rebinding GObject.Object at import time, which leaked across the shared
    # stub and made the suite order-dependent (see #985). Fixing it once here
    # makes every GObject subclass instantiate normally regardless of import
    # order. Other gi types (Gtk/Adw/…) keep the dummy metaclass.
    setattr(gobject_module, 'Object', type('Object', (object,), {}))
    setattr(
        gobject_module,
        'SignalFlags',
        types.SimpleNamespace(RUN_FIRST=None, RUN_LAST=None),
    )
    setattr(repository, 'GObject', gobject_module)
    sys.modules['gi.repository.GObject'] = gobject_module

    glib_module = _DummyGIModule('gi.repository.GLib')
    setattr(glib_module, 'idle_add', lambda *a, **k: None)
    setattr(repository, 'GLib', glib_module)
    sys.modules['gi.repository.GLib'] = glib_module

    secret_module = _build_secret_stub()
    setattr(repository, 'Secret', secret_module)
    sys.modules['gi.repository.Secret'] = secret_module

    for name in ['Gtk', 'Adw', 'Gio', 'Gdk', 'GdkPixbuf', 'Pango', 'PangoFT2', 'Vte', 'GtkSource']:
        submodule = _DummyGIModule(f'gi.repository.{name}')
        setattr(repository, name, submodule)
        sys.modules[f'gi.repository.{name}'] = submodule

    # Blueprint-migrated widgets need a no-op ``Gtk.Template`` under the stubbed
    # gi so the classes still import (shared with the tests that build their own
    # gi stub — see tests/gtk_template_stub.py).
    from gtk_template_stub import install_template_stub
    install_template_stub(sys.modules['gi.repository.Gtk'])


# ``terminal_manager.py`` does a hard top-level ``import cairo``; the slim/no-GTK
# CI image ships ``gi`` (or the stub above) but not the ``cairo`` package, so any
# test importing ``sshpilot.window`` / ``sshpilot.main`` would die at collection.
# Provide a dummy so the import resolves (cairo's API is only touched inside
# runtime drawing callbacks, never at module import time). Guarded so a real
# cairo (local dev) is never shadowed.
if 'cairo' not in sys.modules:
    sys.modules['cairo'] = _DummyGIModule('cairo')


def _restore_module_registry(saved):
    """Put sys.modules back to ``saved`` and undo what fresh imports rebound.

    Restoring the registry alone is not enough: importing ``a.b`` also binds
    ``b`` on package ``a``, and ``import a.b as c`` reads that attribute. So
    every submodule the test replaced or added is unbound from, or rebound on,
    its parent too.
    """
    changed = {
        name: module for name, module in sys.modules.items()
        if saved.get(name) is not module
    }
    for name in set(sys.modules) - set(saved):
        del sys.modules[name]
    sys.modules.update(saved)
    for name, module in changed.items():
        parent_name, _, child = name.rpartition('.')
        parent = saved.get(parent_name)
        if parent is None or getattr(parent, child, None) is not module:
            continue
        if name in saved:
            setattr(parent, child, saved[name])
        else:
            delattr(parent, child)


@pytest.fixture
def restored_modules(monkeypatch):
    """Undo the test's own imports, for one that re-imports app modules against
    a fake GTK: a later test would get two copies of the module."""
    saved = dict(sys.modules)
    yield
    _restore_module_registry(saved)


@pytest.fixture
def load_file_manager_window(monkeypatch):
    """Import sshpilot.file_manager_window against the file pane's own gi stub.

    The stub (tests/file_pane_gi_stub.py) replaces conftest's gi, and the
    file_manager chain is dropped so FilePane re-imports against it; a cached
    pane module would stay bound to whatever gi a sibling test installed. Both
    changes, and every module imported meanwhile, are undone after the test.
    """
    import importlib

    from file_pane_gi_stub import install_file_pane_stubs

    saved = dict(sys.modules)

    def load():
        install_file_pane_stubs(monkeypatch)
        for mod in ('sshpilot.file_manager_window',
                    'sshpilot.file_manager.pane',
                    'sshpilot.file_manager'):
            sys.modules.pop(mod, None)
        return importlib.import_module('sshpilot.file_manager_window')

    yield load
    _restore_module_registry(saved)


# --- Real-GTK GUI test fixtures (opt-in, marker ``gui``) -------------------
# Defined here (not in tests/_gui_harness.py) so the session-scoped app boots
# exactly once and is shared across every GUI test module. They are lazy: the
# real-GTK imports happen inside the fixture body, so they never affect the
# normal stubbed suite. See tests/_gui_harness.py for the helpers.

@pytest.fixture(scope='session')
def _gui_app_session():
    """Boot the real app once per session in a hermetic temp HOME/XDG/runtime.

    Isolates the GUI suite from the developer's user daemon socket by giving
    every session its own ``XDG_RUNTIME_DIR``. The production application
    starts or connects to the daemon on that isolated runtime path. Individual
    tests that need a specifically owned daemon start an owned ``DaemonServer``
    on a unique temp socket and inject it via ``_apply_client_selection``.
    """
    from tests._gui_harness import GuiApp, requires_gui

    requires_gui()
    # Not ``tmp_path_factory``: its path leaves ``~/.ssh/sockets/%C`` longer
    # than a socket may be, and the editor refuses to save such a path.
    from pathlib import Path

    cfg = Path(tempfile.mkdtemp(
        prefix='sp-gui-', dir='/tmp' if os.path.isdir('/tmp') else None))
    runtime = cfg / 'runtime'
    runtime.mkdir(mode=0o700)
    keys = (
        'HOME',
        'XDG_CONFIG_HOME',
        'XDG_DATA_HOME',
        'XDG_STATE_HOME',
        'XDG_CACHE_HOME',
        'XDG_RUNTIME_DIR',
    )
    saved = {k: os.environ.get(k) for k in keys}
    os.environ['HOME'] = str(cfg)
    os.environ['XDG_CONFIG_HOME'] = str(cfg / 'config')
    os.environ['XDG_DATA_HOME'] = str(cfg / 'data')
    os.environ['XDG_STATE_HOME'] = str(cfg / 'state')
    os.environ['XDG_CACHE_HOME'] = str(cfg / 'cache')
    os.environ['XDG_RUNTIME_DIR'] = str(runtime)
    # GLib keeps the folders of the first app booted in this process: after a
    # phase 14 test this one wrote its settings there, and its daemon here.
    from tests.gui._phase14_harness import follow_user_dirs_env

    user_dirs = pytest.MonkeyPatch()
    follow_user_dirs_env(user_dirs)
    app = GuiApp()
    app.boot()
    # Sanity: the session app must use the daemon on the isolated runtime path.
    from sshpilot.api.daemon_client import DaemonClient

    assert isinstance(getattr(app.window, 'client', None), DaemonClient), (
        "GUI harness did not connect the mandatory daemon on its isolated runtime"
    )
    try:
        yield app
    finally:
        try:
            bridge = getattr(app.app, '_api_client_bridge', None)
            if bridge is not None:
                bridge.shutdown()
            client = getattr(app.window, 'client', None)
            if client is not None and hasattr(client, 'close'):
                client.close()
        except Exception:
            pass
        app.shutdown()
        user_dirs.undo()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(cfg, ignore_errors=True)


_gtk_messages = pytest.StashKey()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item):
    """Include session fixture startup and shutdown in the GTK guard."""
    if os.environ.get('SSHPILOT_GUI_TESTS') != '1' or not item.get_closest_marker('gui'):
        yield
        return
    from tests._gui_failure_evidence import GtkMessages

    with GtkMessages() as messages:
        item.stash[_gtk_messages] = messages
        try:
            yield
        finally:
            del item.stash[_gtk_messages]


@pytest.fixture
def _no_gtk_errors(request):
    """Expose the active guard to tests that deliberately trigger GTK errors."""
    return request.node.stash[_gtk_messages]


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item):
    """Send a crash's stack to the test output.

    The app points faulthandler at its own crash.log when it starts, in a home
    that is gone after the run: a crash left only "Segmentation fault". From
    here on, teardown included, it goes where pytest had it.
    """
    if not item.get_closest_marker('gui'):
        return
    try:
        from _pytest.faulthandler import fault_handler_stderr_fd_key
    except ImportError:
        return
    terminal = item.config.stash.get(fault_handler_stderr_fd_key, None)
    if terminal is not None:
        import faulthandler

        faulthandler.enable(file=terminal, all_threads=True)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Save the windows of a failed GUI test while they are still open."""
    outcome = yield
    report = outcome.get_result()
    # Report each message in its own phase, before fixture cleanup closes
    # windows. Preserve the original traceback if the test already failed.
    messages = item.stash.get(_gtk_messages, None)
    if messages is not None and messages.found:
        found, messages.found = messages.found, []
        detail = '\n'.join(dict.fromkeys(found))
        if report.failed:
            report.sections.append(('GTK reported', detail))
        else:
            report.outcome = 'failed'
            report.longrepr = 'GTK reported:\n' + detail

    if (report.failed and report.when != 'teardown'
            and os.environ.get('SSHPILOT_GUI_ARTIFACTS') and item.get_closest_marker('gui')):
        from tests._gui_failure_evidence import save_screenshots

        try:
            saved = save_screenshots(item.name)
        except Exception as exc:  # never hide the test's own failure
            report.sections.append(('screenshots', f'not saved: {exc!r}'))
        else:
            report.sections.append(('screenshots', '\n'.join(map(str, saved))))


@pytest.fixture
def gui(_gui_app_session):
    """Per-test handle: a clean window (all user tabs closed) backed by the session app."""
    _gui_app_session.reset()
    return _gui_app_session


def _encodable(value):
    """*value* with what UTF-8 cannot hold written out as ``\\udcff``."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        return {key: _encodable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_encodable(item) for item in value)
    return value


@pytest.hookimpl(wrapper=True)
def pytest_report_to_serializable():
    """Tests of file names that are not UTF-8 log and quote them. xdist cannot
    send such text from a worker: the whole run ended there."""
    return _encodable((yield))
