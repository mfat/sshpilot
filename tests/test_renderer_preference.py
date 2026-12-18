"""Settings > Advanced > Renderer: exporting GSK_RENDERER for GTK, and only GTK."""

import json

import pytest

from sshpilot import renderer_preference as rp
from sshpilot.daemon import launcher


@pytest.fixture
def clean(monkeypatch, tmp_path):
    for name in (rp.ENV, rp.MARKER_ENV, rp.DEBUG_ENV, rp.DEBUG_MARKER_ENV):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(rp, "_applied", None)
    monkeypatch.setattr(rp, "_full_redraw_applied", False)
    monkeypatch.setattr(rp, "_done", False)
    monkeypatch.setattr(rp, "_from_automatic", False)
    import sshpilot.i18n as i18n
    monkeypatch.setattr(i18n, "get_config_dir", lambda: str(tmp_path))
    return tmp_path


def _save(config_dir, renderer, **ui):
    (config_dir / "config.json").write_text(
        json.dumps({"ui": {"renderer": renderer, **ui}}))


def test_macos_offers_vulkan_only_in_the_moltenvk_build():
    assert rp.choices("darwin", macos_vulkan=False) == ["auto", "gl", "cairo"]
    assert rp.choices("darwin", macos_vulkan=True) == ["auto", "gl", "vulkan", "cairo"]


def test_moltenvk_build_is_recognised_by_its_manifest(tmp_path, monkeypatch):
    contents = tmp_path / "SSHPilot.app" / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    exe = contents / "MacOS" / "SSHPilot"
    exe.write_text("")
    monkeypatch.setattr(rp.sys, "platform", "darwin")
    monkeypatch.setattr(rp.sys, "frozen", True, raising=False)
    monkeypatch.setattr(rp.sys, "executable", str(exe))
    assert rp.vulkan_bundled() is False
    manifest = contents.joinpath(*rp.MOLTENVK_MANIFEST)
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}")
    assert rp.vulkan_bundled() is True
    assert "vulkan" in rp.choices()
    assert rp.choices("linux") == ["auto", "gl", "vulkan", "cairo"]
    assert rp.choices("win32") == ["auto", "gl", "vulkan", "cairo"]


def test_saved_choice_is_exported_with_its_marker(clean, monkeypatch):
    import os
    _save(clean, "cairo")
    assert rp.apply() == "cairo"
    assert os.environ[rp.ENV] == "cairo"
    assert os.environ[rp.MARKER_ENV] == "cairo"
    assert rp.environment_override() is None  # the app's own, not the user's
    # Idempotent: a second call (main after prelaunch) changes nothing.
    _save(clean, "gl", full_redraw=True)
    assert rp.apply() == "cairo"
    assert rp.DEBUG_ENV not in os.environ


def test_automatic_missing_or_unknown_exports_nothing(clean, monkeypatch):
    import os
    for saved in (None, "auto", "metal"):
        monkeypatch.setattr(rp, "_done", False)
        if saved:
            _save(clean, saved)
        assert rp.apply() is None
    assert rp.ENV not in os.environ


def test_full_redraw_is_exported_on_macos_only(clean, monkeypatch):
    import os
    _save(clean, "auto", full_redraw=True)
    monkeypatch.setattr(rp.sys, "platform", "linux")
    rp.apply()
    assert rp.DEBUG_ENV not in os.environ and not rp.full_redraw_applied()

    monkeypatch.setattr(rp, "_done", False)
    monkeypatch.setattr(rp.sys, "platform", "darwin")
    assert rp.apply() is None  # no renderer, but...
    assert os.environ[rp.DEBUG_ENV] == "full-redraw"
    assert os.environ[rp.DEBUG_MARKER_ENV] == "full-redraw"
    assert rp.full_redraw_applied()
    assert rp.debug_environment_override() is None


def test_user_set_gsk_debug_wins_over_full_redraw(clean, monkeypatch):
    import os
    monkeypatch.setattr(rp.sys, "platform", "darwin")
    monkeypatch.setenv(rp.DEBUG_ENV, "renderer")
    _save(clean, "auto", full_redraw=True)
    rp.apply()
    assert os.environ[rp.DEBUG_ENV] == "renderer"
    assert not rp.full_redraw_applied()
    assert rp.debug_environment_override() == "renderer"


def test_vulkan_is_ignored_on_macos_without_moltenvk(clean, monkeypatch):
    import os
    monkeypatch.setattr(rp.sys, "platform", "darwin")
    monkeypatch.setattr(rp, "vulkan_bundled", lambda: False)
    assert rp.apply("vulkan") is None
    assert rp.ENV not in os.environ


def test_user_set_variable_wins(clean, monkeypatch):
    import os
    monkeypatch.setenv(rp.ENV, "vulkan")
    _save(clean, "cairo")
    assert rp.apply() is None
    assert os.environ[rp.ENV] == "vulkan"
    assert rp.environment_override() == "vulkan"


def test_daemon_does_not_inherit_the_apps_choice():
    env = launcher._child_environment({rp.ENV: "cairo", rp.MARKER_ENV: "cairo", "PATH": "/bin"})
    assert rp.ENV not in env and rp.MARKER_ENV not in env


def test_daemon_does_not_inherit_full_redraw():
    env = launcher._child_environment(
        {rp.DEBUG_ENV: "full-redraw", rp.DEBUG_MARKER_ENV: "full-redraw"})
    assert rp.DEBUG_ENV not in env and rp.DEBUG_MARKER_ENV not in env
    # The launcher repeats renderer_preference's pairs; keep them in step.
    assert rp.EXPORTS == (("GSK_RENDERER", "SSHPILOT_SET_GSK_RENDERER"),
                          ("GSK_DEBUG", "SSHPILOT_SET_GSK_DEBUG"))


def test_daemon_keeps_a_user_set_variable():
    assert launcher._child_environment({rp.ENV: "vulkan"})[rp.ENV] == "vulkan"
    # The user changed it after the app exported its own: theirs passes.
    env = launcher._child_environment({rp.ENV: "vulkan", rp.MARKER_ENV: "cairo"})
    assert env[rp.ENV] == "vulkan" and rp.MARKER_ENV not in env


class _Window:
    def __init__(self, realized=False):
        self.realized = realized
        self.handlers = {}

    def get_realized(self):
        return self.realized

    def connect_after(self, name, fn):
        self.handlers[name] = fn
        return 7

    def disconnect(self, _handler):
        self.handlers.clear()


def test_unexported_once_the_first_window_realizes(clean):
    import os
    rp.apply("cairo")
    window = _Window()
    rp.forget_after_first_window(window)
    assert os.environ[rp.ENV] == "cairo"  # GTK has not read it yet
    window.handlers["realize"](window)
    assert rp.ENV not in os.environ and rp.MARKER_ENV not in os.environ
    assert rp.applied() == "cairo"  # still reported to diagnostics
    assert window.handlers == {}


def test_full_redraw_alone_is_unexported_after_the_first_window(clean, monkeypatch):
    import os
    monkeypatch.setattr(rp.sys, "platform", "darwin")
    rp.apply("auto", full_redraw=True)
    window = _Window()
    rp.forget_after_first_window(window)
    window.handlers["realize"](window)
    assert rp.DEBUG_ENV not in os.environ and rp.DEBUG_MARKER_ENV not in os.environ
    assert rp.full_redraw_applied()


def test_nothing_to_unexport_without_a_preference(clean, monkeypatch):
    import os
    monkeypatch.setenv(rp.ENV, "gl")  # the user's
    window = _Window()
    rp.forget_after_first_window(window)
    assert window.handlers == {}
    assert os.environ[rp.ENV] == "gl"


def test_automatic_means_vulkan_in_the_moltenvk_build(clean, monkeypatch):
    import os
    monkeypatch.setattr(rp.sys, "platform", "darwin")
    monkeypatch.setattr(rp, "vulkan_bundled", lambda: True)
    _save(clean, "auto")
    assert rp.apply() == "vulkan"
    assert os.environ[rp.ENV] == "vulkan"
    assert rp.applied_from_automatic()


def test_explicit_choice_still_wins_in_the_moltenvk_build(clean, monkeypatch):
    monkeypatch.setattr(rp.sys, "platform", "darwin")
    monkeypatch.setattr(rp, "vulkan_bundled", lambda: True)
    _save(clean, "gl")
    assert rp.apply() == "gl"
    assert not rp.applied_from_automatic()


def test_automatic_stays_gtks_choice_elsewhere(clean, monkeypatch):
    monkeypatch.setattr(rp.sys, "platform", "darwin")
    monkeypatch.setattr(rp, "vulkan_bundled", lambda: False)
    _save(clean, "auto")
    assert rp.apply() is None
    assert not rp.applied_from_automatic()


def test_user_set_variable_beats_automatic_vulkan(clean, monkeypatch):
    import os
    monkeypatch.setattr(rp.sys, "platform", "darwin")
    monkeypatch.setattr(rp, "vulkan_bundled", lambda: True)
    monkeypatch.setenv(rp.ENV, "cairo")
    _save(clean, "auto")
    assert rp.apply() is None
    assert os.environ[rp.ENV] == "cairo"
    assert not rp.applied_from_automatic()
