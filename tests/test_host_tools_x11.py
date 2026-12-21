"""host_tools: an X client on the host gets the host's display and authority."""

from tests.fixtures import host_tools


def test_display_and_authority_always_reach_the_host(monkeypatch):
    monkeypatch.setattr(host_tools, "IN_FLATPAK", True)
    monkeypatch.setattr(host_tools.shutil, "which", lambda _name: None)
    # Inside the sandbox DISPLAY already reads the same as the host's.
    monkeypatch.setenv("DISPLAY", ":99")
    monkeypatch.setenv("XAUTHORITY", "/run/flatpak/Xauthority")
    monkeypatch.setenv("SSHPILOT_HOST_DISPLAY", ":99")
    monkeypatch.setenv("SSHPILOT_HOST_XAUTHORITY", "/tmp/xvfb-run.abc/Xauthority")

    argv = host_tools.command(["xdotool", "key", "95"], env=host_tools.x11_env(":99"))

    assert argv[:3] == ["flatpak-spawn", "--host", "--watch-bus"]
    assert "--env=DISPLAY=:99" in argv
    assert "--env=XAUTHORITY=/tmp/xvfb-run.abc/Xauthority" in argv
    assert argv[-3:] == ["xdotool", "key", "95"]


def test_outside_the_flatpak_it_is_the_tests_display(monkeypatch):
    monkeypatch.setattr(host_tools, "IN_FLATPAK", False)
    monkeypatch.setenv("SSHPILOT_HOST_DISPLAY", ":5")
    env = host_tools.x11_env(":77")
    assert env["DISPLAY"] == ":77"
    assert host_tools.command(["xdotool", "key", "95"], env=env) == ["xdotool", "key", "95"]
