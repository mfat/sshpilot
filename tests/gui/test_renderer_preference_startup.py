"""Settings > Advanced > Renderer, measured in a fresh app process.

GTK reads GSK_RENDERER once per process, at the first renderer, so the check
runs in a child process that imports ``sshpilot.main`` like a real start: the
saved choice must decide the window's renderer, and neither the daemon nor
this process's environment may keep the app's export afterwards.
"""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest

from tests._gui_harness import requires_gui

requires_gui()

pytestmark = pytest.mark.gui

REPO = Path(__file__).resolve().parents[2]

CHILD = textwrap.dedent(r"""
    import json, os, sys, time
    sys.path.insert(0, os.path.join(sys.argv[1], "src"))
    sys.path.insert(0, sys.argv[1])
    import sshpilot.main  # applies the preference, as at a real start
    from sshpilot import renderer_preference as rp
    exported_before_gtk = os.environ.get("GSK_RENDERER")
    from tests._gui_harness import GuiApp
    gui = GuiApp().boot(application_id=os.environ["CHILD_APP_ID"])
    win = gui.window
    renderer = win.get_renderer().__gtype__.name

    def daemon_environ():
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or int(pid) == os.getpid():
                continue
            try:
                cmd = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
                env = open(f"/proc/{pid}/environ", "rb").read().split(b"\0")
            except OSError:
                continue
            envd = dict(e.decode(errors="replace").split("=", 1) for e in env if b"=" in e)
            if (b"sshpilot.daemon" in b" ".join(cmd) or b"--daemon" in cmd) and \
                    envd.get("XDG_RUNTIME_DIR") == os.environ["XDG_RUNTIME_DIR"]:
                return int(pid), envd
        return None, {}

    pid, denv = daemon_environ()
    print("RESULT " + json.dumps({
        "exported_before_gtk": exported_before_gtk,
        "renderer": renderer,
        "env_after": os.environ.get("GSK_RENDERER"),
        "marker_after": os.environ.get(rp.MARKER_ENV),
        "applied": rp.applied(),
        "daemon_pid": pid,
        "daemon_env": denv.get("GSK_RENDERER"),
        "daemon_marker": denv.get(rp.MARKER_ENV),
    }), flush=True)
    gui.app.quit()
    os._exit(0)
""")


def _run_child(renderer, extra_env=None):
    with tempfile.TemporaryDirectory(prefix="rp") as work:
        work = Path(work)
        for sub in ("config/sshpilot", "data", "state", "cache", "run", "ssh"):
            (work / sub).mkdir(parents=True)
        os.chmod(work / "run", 0o700)
        from sshpilot.core.settings.defaults import CONFIG_VERSION
        (work / "config/sshpilot/config.json").write_text(json.dumps(
            {"config_version": CONFIG_VERSION, "ui": {"renderer": renderer}}))
        env = dict(os.environ)
        env.pop("GSK_RENDERER", None)
        env.update({
            "XDG_CONFIG_HOME": str(work / "config"),
            "XDG_DATA_HOME": str(work / "data"),
            "XDG_STATE_HOME": str(work / "state"),
            "XDG_CACHE_HOME": str(work / "cache"),
            "XDG_RUNTIME_DIR": str(work / "run"),
            "SSHPILOT_SSH_DIR": str(work / "ssh"),
            "CHILD_APP_ID": "io.github.mfat.sshpilot.rendererprobe",
            "SSHPILOT_APP_ID": "io.github.mfat.sshpilot.rendererprobe",
        })
        env.update(extra_env or {})
        script = work / "child.py"
        script.write_text(CHILD)
        proc = subprocess.run([sys.executable, str(script), str(REPO)], env=env,
                              capture_output=True, text=True, timeout=120)
        lines = [l for l in proc.stdout.splitlines() if l.startswith("RESULT ")]
        assert lines, proc.stdout[-3000:] + proc.stderr[-3000:]
        result = json.loads(lines[-1][len("RESULT "):])
        pid = result.get("daemon_pid")
        if pid:  # never leave this run's daemon behind
            try:
                os.kill(pid, 15)
            except OSError:
                pass
        return result


def test_saved_software_renderer_draws_the_window_and_stays_out_of_children():
    result = _run_child("cairo")
    assert result["exported_before_gtk"] == "cairo"
    assert result["renderer"] == "GskCairoRenderer"
    assert result["applied"] == "cairo"
    assert result["env_after"] is None and result["marker_after"] is None
    assert result["daemon_pid"], "the run's daemon was not found"
    assert result["daemon_env"] is None and result["daemon_marker"] is None


def test_automatic_leaves_gtk_alone():
    result = _run_child("auto")
    assert result["exported_before_gtk"] is None
    assert result["renderer"] != "GskCairoRenderer"
    assert result["applied"] is None


def test_a_user_set_variable_beats_the_setting_and_reaches_the_daemon():
    result = _run_child("gl", {"GSK_RENDERER": "cairo"})
    assert result["renderer"] == "GskCairoRenderer"
    assert result["applied"] is None
    assert result["env_after"] == "cairo"
    assert result["daemon_env"] == "cairo"


def test_settings_offers_the_renderer_row(gui):
    from sshpilot.preferences import PreferencesWindow

    prefs = PreferencesWindow(gui.window, gui.window.config)
    prefs._ensure_page_built(prefs._page_id("Advanced"))
    try:
        model = prefs.renderer_row.get_model()
        labels = [model.get_string(i) for i in range(model.get_n_items())]
        from sshpilot import renderer_preference
        expected = ["Automatic", "OpenGL", "Vulkan", "Software"]
        if "vulkan" not in renderer_preference.choices():  # macOS without MoltenVK
            expected.remove("Vulkan")
        assert labels == expected
        prefs._prompt_restart_required = lambda body: None
        prefs.renderer_row.set_selected(labels.index("Software"))
        assert gui.window.config.get_setting("ui.renderer") == "cairo"
        prefs.renderer_row.set_selected(0)
        assert gui.window.config.get_setting("ui.renderer") == "auto"
    finally:
        prefs.close()


def test_macos_glitch_fixes_only_on_macos_and_they_take_effect(gui, monkeypatch):
    from sshpilot import renderer_preference, window_corners
    from sshpilot.preferences import PreferencesWindow

    prefs = PreferencesWindow(gui.window, gui.window.config)
    prefs._ensure_page_built(prefs._page_id("Advanced"))
    try:
        if sys.platform != "darwin":
            assert not hasattr(prefs, "rounded_corners_row")
            assert not hasattr(prefs, "full_redraw_row")
    finally:
        prefs.close()

    # The macOS rows, built here by claiming macOS for the two checks.
    monkeypatch.setattr(window_corners, "supported", lambda platform=None: True)
    monkeypatch.setattr(renderer_preference, "full_redraw_supported", lambda platform=None: True)
    config = gui.window.config
    saved = {key: config.get_setting(key) for key in
             (window_corners.CONFIG_KEY, renderer_preference.FULL_REDRAW_CONFIG_KEY)}
    prefs = PreferencesWindow(gui.window, config)
    prefs._ensure_page_built(prefs._page_id("Advanced"))
    prompts = []
    prefs._prompt_restart_required = prompts.append
    try:
        window_corners.set_enabled(True)
        assert prefs.rounded_corners_row.get_active() is True  # default on
        prefs.rounded_corners_row.set_active(False)
        assert config.get_setting(window_corners.CONFIG_KEY) is False
        assert not window_corners.is_installed()  # live, no restart
        prefs.rounded_corners_row.set_active(True)
        assert window_corners.is_installed()

        assert prefs.full_redraw_row.get_active() is False  # default off
        prefs.full_redraw_row.set_active(True)
        assert config.get_setting(renderer_preference.FULL_REDRAW_CONFIG_KEY) is True
        assert len(prompts) == 1  # needs a restart
    finally:
        prefs.close()
        window_corners.set_enabled(False)
        for key, value in saved.items():
            config.set_setting(key, True if value is None and key == window_corners.CONFIG_KEY
                               else bool(value))
