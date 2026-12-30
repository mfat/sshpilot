"""Tests for the built-in Docker Console plugin.

Fully offline: ``DockerClient`` is pure logic over an injected ``run_command``,
so we drive it with a fake (no Docker, no SSH, no GTK). ``page.py`` is not
imported here — it pulls in GTK and is only built lazily in the real app.
"""

import json
import os
import shlex
import subprocess
import sys
import types

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from sshpilot.plugins import registry as registry_mod
from sshpilot.plugins.loader import load_plugins
from sshpilot.plugins.builtin.docker_manager import Plugin
from sshpilot.plugins.builtin.docker_manager import client as client_mod
from sshpilot.plugins.builtin.docker_manager.client import (
    DockerClient, DockerError, parse_published_ports)


class FakeConfig:
    def get_setting(self, key, default=None):
        return default


class FakeResult:
    def __init__(self, exit_code=0, stdout="", stderr=""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


@pytest.fixture(autouse=True)
def fresh_registry(monkeypatch, tmp_path):
    monkeypatch.setattr(registry_mod, "_registry", None)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))


def _recording_client(responder, *, runtime="docker"):
    """Build a DockerClient whose run_command records calls and returns the
    FakeResult that ``responder(command)`` yields (or empty success)."""
    calls = []

    def run_command(nickname, command, *, timeout=None, **_kwargs):
        calls.append(command)
        result = responder(command) if responder else None
        return result if result is not None else FakeResult()

    return DockerClient(run_command, "srv", runtime), calls


# --- discovery / activation -------------------------------------------------

def test_loader_discovers_docker_manager():
    loaded = load_plugins(app_config=FakeConfig(), connection_manager=None)
    assert any(p.plugin_id == "docker-manager" and p.builtin for p in loaded)


class _FakeUI:
    def __init__(self):
        self.pages = []    # (page_id, title, icon, factory, kwargs)
        self.actions = []  # (action_id, label, icon, callback)
        self.opened = []   # page_ids passed to open_page
        self.toasts = []

    def register_page(self, page_id, title, icon, factory, **kwargs):
        self.pages.append((page_id, title, icon, factory, kwargs))

    def register_connection_action(self, action_id, label, icon, callback):
        self.actions.append((action_id, label, icon, callback))

    def open_page(self, page_id):
        self.opened.append(page_id)

    def notify(self, message, *a, **k):
        self.toasts.append(message)


def _fake_ctx(last_host=None, connections=()):
    ui = _FakeUI()
    return types.SimpleNamespace(
        ui=ui,
        settings=types.SimpleNamespace(get=lambda k, d=None: last_host if k == "last_host" else d,
                                       set=lambda k, v: None),
        list_connections=lambda: list(connections),
    )


def test_activate_registers_tools_menu_and_connection_action():
    ctx = _fake_ctx()
    Plugin().activate(ctx)
    # Tools-menu "Docker Console" entry opens via an on_activate callback (not a
    # fixed page) so it can target the last-used host.
    manager = [p for p in ctx.ui.pages if p[0] == "manager"]
    assert manager and manager[0][1] == "Docker Console"
    assert callable(manager[0][4].get("on_activate"))
    # Connection right-click action.
    assert ctx.ui.actions and ctx.ui.actions[0][1] == "Docker Console"


def test_connection_action_opens_per_host_tab_and_reuses_it():
    ctx = _fake_ctx()
    plugin = Plugin()
    plugin.activate(ctx)
    open_cb = ctx.ui.actions[0][3]

    open_cb("web")
    host_pages = [p for p in ctx.ui.pages if p[0] == "host-web"]
    assert host_pages, "expected a per-host page id 'host-web'"
    assert host_pages[0][1] == "Docker — web"
    assert host_pages[0][4].get("add_menu_item") is False  # no Tools-menu clutter
    assert ctx.ui.opened == ["host-web"]

    # Reopening the same host registers once but opens (focuses) again.
    open_cb("web")
    assert sum(1 for p in ctx.ui.pages if p[0] == "host-web") == 1
    assert ctx.ui.opened == ["host-web", "host-web"]

    # A different host gets its own tab.
    open_cb("db")
    assert any(p[0] == "host-db" for p in ctx.ui.pages)
    assert ctx.ui.opened[-1] == "host-db"


def test_tools_menu_opens_local_when_no_host_selected():
    # last_host must not win over an empty sidebar selection.
    connection = types.SimpleNamespace(nickname="beta", protocol="ssh")
    ctx = _fake_ctx(last_host="beta", connections=(connection,))
    plugin = Plugin()
    plugin.activate(ctx)
    on_activate = next(p[4]["on_activate"] for p in ctx.ui.pages if p[0] == "manager")
    on_activate()
    assert ctx.ui.opened == ["host-__local__"]


def test_tools_menu_opens_sidebar_selection():
    connection = types.SimpleNamespace(nickname="beta", protocol="ssh")
    ctx = _fake_ctx(last_host="other", connections=(connection,))
    ctx._host = types.SimpleNamespace(
        _window=types.SimpleNamespace(
            connection_list=types.SimpleNamespace(
                get_selected_row=lambda: types.SimpleNamespace(connection=connection),
            ),
        ),
    )
    plugin = Plugin()
    plugin.activate(ctx)
    on_activate = next(p[4]["on_activate"] for p in ctx.ui.pages if p[0] == "manager")
    on_activate()
    assert ctx.ui.opened == ["host-beta"]


def test_tools_menu_no_connections_opens_local_console():
    ctx = _fake_ctx(last_host=None, connections=())
    plugin = Plugin()
    plugin.activate(ctx)
    on_activate = next(p[4]["on_activate"] for p in ctx.ui.pages if p[0] == "manager")
    on_activate()
    assert ctx.ui.opened == ["host-__local__"]
    local = next(p for p in ctx.ui.pages if p[0] == "host-__local__")
    assert local[1] == "Docker — Local"


def test_activate_without_register_connection_action_is_safe():
    # Older cores (API < 1.7) lack register_connection_action; activate must not
    # crash — it just skips the context-menu item.
    class _UI:
        def register_page(self, *a, **k):
            pass

    class _Ctx:
        ui = _UI()

    Plugin().activate(_Ctx())  # no exception


# --- DockerClient: queries + parsing ---------------------------------------

def test_ps_builds_command_and_parses_ndjson():
    line = '{"ID":"abc","Names":"web","Image":"nginx","Status":"Up 2h","State":"running","Ports":"80/tcp"}'
    client, calls = _recording_client(lambda c: FakeResult(stdout=line + "\n"))
    rows = client.ps()
    assert calls[-1] == (
        "docker ps -a --format " + shlex.quote(client_mod._PS_FORMAT))
    assert rows == [{"ID": "abc", "Names": "web", "Image": "nginx",
                     "Status": "Up 2h", "State": "running", "Ports": "80/tcp"}]


def test_ps_running_only_omits_all_flag():
    client, calls = _recording_client(lambda c: FakeResult(stdout=""))
    client.ps(all=False)
    assert calls[-1] == (
        "docker ps --format " + shlex.quote(client_mod._PS_FORMAT))


def test_stats_and_images_commands():
    client, calls = _recording_client(lambda c: FakeResult(stdout="{}"))
    client.stats()
    assert calls[-1] == ("docker stats --no-stream --format "
                         + shlex.quote(client_mod._STATS_FORMAT))
    client.images()
    assert calls[-1] == "docker images --format " + shlex.quote(client_mod._IMAGES_FORMAT)


def test_ndjson_skips_blank_and_invalid_lines():
    out = '{"ID":"1"}\n\nnot-json\n{"ID":"2"}\n'
    client, _ = _recording_client(lambda c: FakeResult(stdout=out))
    assert client.ps() == [{"ID": "1"}, {"ID": "2"}]


def test_parses_json_array_for_podman():
    out = '[{"Id":"1"},{"Id":"2"}]'
    client, _ = _recording_client(lambda c: FakeResult(stdout=out), runtime="podman")
    rows = client.ps()
    assert rows == [{"Id": "1"}, {"Id": "2"}]


def test_nonzero_exit_raises_docker_error():
    client, _ = _recording_client(
        lambda c: FakeResult(exit_code=1, stderr="Cannot connect to the Docker daemon")
    )
    with pytest.raises(DockerError, match="Cannot connect"):
        client.ps()


# --- DockerClient: actions / arg building ----------------------------------

@pytest.mark.parametrize("action", ["start", "stop", "restart", "kill"])
def test_lifecycle_simple_actions(action):
    client, calls = _recording_client(None)
    client.lifecycle(action, "c1")
    assert calls[-1] == f"docker {action} c1"


def test_rm_force_and_plain():
    client, calls = _recording_client(None)
    client.lifecycle("rm", "c1")
    assert calls[-1] == "docker rm c1"
    client.lifecycle("rm", "c1", force=True)
    assert calls[-1] == "docker rm -f c1"


def test_lifecycle_rejects_unknown_action():
    client, _ = _recording_client(None)
    with pytest.raises(ValueError):
        client.lifecycle("nuke", "c1")


def test_remove_image_and_prune():
    client, calls = _recording_client(None)
    client.remove_image("img1")
    assert calls[-1] == "docker rmi img1"
    client.remove_image("img1", force=True)
    assert calls[-1] == "docker rmi -f img1"
    client.system_prune()
    assert calls[-1] == "docker system prune -f"
    client.volume_prune()
    assert calls[-1] == "docker volume prune -f"


def test_container_id_is_shell_quoted():
    client, calls = _recording_client(None)
    client.lifecycle("stop", "weird; rm -rf /")
    assert calls[-1] == "docker stop 'weird; rm -rf /'"


# --- DockerClient: logs snapshot + streamed command strings ----------------

def test_logs_snapshot_combines_streams_and_flags():
    client, calls = _recording_client(lambda c: FakeResult(stdout="out\n", stderr="err\n"))
    text = client.logs_snapshot("c1", tail=200, timestamps=True)
    assert calls[-1] == "docker logs -t --tail 200 c1"
    assert "out" in text and "err" in text


def test_logs_follow_command_string():
    client, _ = _recording_client(None)
    assert client.logs_follow_command("c1", tail=50, timestamps=True) == \
        "docker logs -f -t --tail 50 c1"
    assert client.logs_follow_command("c1", tail=100, timestamps=False) == \
        "docker logs -f --tail 100 c1"


def test_exec_shell_command_prefers_bash_with_sh_fallback():
    client, _ = _recording_client(None)
    cmd = client.exec_shell_command("c1")
    # PATH-resolved (no hard-coded /bin), single exec, bash preferred.
    assert cmd == (
        "docker exec -it c1 sh -c "
        "'command -v bash >/dev/null 2>&1 && exec bash || exec sh'"
    )
    with_opts = client.exec_shell_command("c1", user="root", workdir="/app")
    assert "-u root" in with_opts and "-w /app" in with_opts


def test_runtime_podman_is_used_in_commands():
    client, calls = _recording_client(lambda c: FakeResult(stdout="{}"), runtime="podman")
    client.stats()
    assert calls[-1] == ("podman stats --no-stream --format "
                         + shlex.quote(client_mod._STATS_FORMAT))
    assert client.stats_stream_command() == "podman stats"


def test_stats_one_quotes_container_id():
    client, calls = _recording_client(lambda c: FakeResult(
        stdout='{"Name":"web","CPUPerc":"1.2%","MemUsage":"10MiB / 1GiB"}\n'))
    row = client.stats_one("weird;id")
    assert calls[-1] == ("docker stats --no-stream --format "
                         + shlex.quote(client_mod._STATS_FORMAT) + " 'weird;id'")
    assert row["Name"] == "web" and row["CPUPerc"] == "1.2%"


def test_events_command_string():
    client, _ = _recording_client(None)
    assert client.events_command() == (
        "docker events --filter type=container --format '{{json .}}'"
    )
    sudo_client, _ = _recording_client(None)
    sudo_client.use_sudo = True
    assert sudo_client.events_command() == (
        "sudo -n docker events --filter type=container --format '{{json .}}'"
    )


def test_logs_follow_stream_command_uses_captured_runtime():
    client, _ = _recording_client(None)
    assert client.logs_follow_stream_command("c1", tail=50) == \
        "docker logs -f --tail 50 c1"
    client.use_sudo = True
    client.sudo_password = "x"
    assert client.logs_follow_stream_command("c1", tail=10).startswith(
        "sudo -S -p '' docker logs -f")


# --- DockerClient: details / images / compose / create ----------------------

def test_inspect_returns_first_object():
    obj = '{"Id":"abc","Name":"/web","Config":{"Image":"nginx"}}'
    client, calls = _recording_client(lambda c: FakeResult(stdout=obj))
    data = client.inspect("abc")
    assert calls[-1] == "docker inspect abc --format '{{json .}}'"
    assert data["Name"] == "/web" and data["Config"]["Image"] == "nginx"


def test_inspect_empty_on_no_output():
    client, _ = _recording_client(lambda c: FakeResult(stdout=""))
    assert client.inspect("abc") == {}


def test_image_history_command_and_parse():
    out = '{"CreatedBy":"RUN apk add","Size":"5MB"}\n{"CreatedBy":"CMD","Size":"0B"}'
    client, calls = _recording_client(lambda c: FakeResult(stdout=out))
    rows = client.image_history("nginx:latest")
    assert calls[-1] == ("docker history --no-trunc --format "
                         + shlex.quote(client_mod._HISTORY_FORMAT) + " nginx:latest")
    assert rows[0]["Size"] == "5MB" and len(rows) == 2


def test_image_prune_command():
    client, calls = _recording_client(None)
    client.image_prune()
    assert calls[-1] == "docker image prune -f"


def test_pull_command_string():
    client, _ = _recording_client(None)
    assert client.pull_command("nginx:latest") == "docker pull nginx:latest"
    assert client.pull_command("weird;rm") == "docker pull 'weird;rm'"


def test_compose_ls_command_and_parse():
    out = '[{"Name":"stack1","Status":"running(2)","ConfigFiles":"/srv/dc.yml"}]'
    client, calls = _recording_client(lambda c: FakeResult(stdout=out))
    rows = client.compose_ls()
    assert calls[-1] == "docker compose ls --all --format json"
    assert rows == [{"Name": "stack1", "Status": "running(2)", "ConfigFiles": "/srv/dc.yml"}]


def test_compose_ls_adds_the_folder_docker_compose_v1_leaves_out():
    ls = ('[{"Name":"opt","ConfigFiles":"net23_utilities.yml"},'
          '{"Name":"web","ConfigFiles":"/srv/web/compose.yml"}]')
    ps = ('{"Names":"a","Project":"opt","ComposeFiles":"net23_utilities.yml",'
          '"ComposeDir":"/opt"}')
    client, calls = _recording_client(
        lambda c: FakeResult(stdout=ls if "compose ls" in c else ps))
    assert [r["ConfigFiles"] for r in client.compose_ls()] == [
        "/opt/net23_utilities.yml", "/srv/web/compose.yml"]
    assert len(calls) == 2


def test_compose_ls_survives_a_failed_folder_lookup():
    ls = '[{"Name":"opt","ConfigFiles":"a.yml"}]'
    client, _ = _recording_client(
        lambda c: FakeResult(stdout=ls) if "compose ls" in c
        else FakeResult(exit_code=1, stderr="boom"))
    assert client.compose_ls() == [{"Name": "opt", "ConfigFiles": "a.yml"}]


@pytest.mark.parametrize("files, folder, expected", [
    ("a.yml,b.yml", "/opt", ["/opt/a.yml", "/opt/b.yml"]),
    ("app/a.yml,b.yml", "/srv/app", ["/srv/app/a.yml", "/srv/b.yml"]),
    ("../a.yml", "/srv", ["/srv/a.yml"]),
    ("a.yml", "/", ["/a.yml"]),
    ("/x/a.yml,b.yml", "/x", ["/x/a.yml", "/x/b.yml"]),
    (r"C:\\x\\a.yml", r"C:\\x", [r"C:\\x\\a.yml"]),
    ("a.yml", "", ["a.yml"]),
    ("-", "/opt", ["-"]),
])
def test_project_config_files_are_absolute(files, folder, expected):
    assert DockerClient.project_config_files(
        [{"ComposeFiles": files, "ComposeDir": folder}]) == expected


def test_stack_action_uses_the_files_of_every_container():
    """Two files in one folder make one stack; no container knows both (#1488)."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [
        {"ID": str(i), "Names": n, "Status": "Up 1 minute", "Project": "opt",
         "ComposeFiles": f, "ComposeDir": "/opt"}
        for i, (n, f) in enumerate([("main", "/opt/docker-compose.yml"),
                                    ("main2", "/opt/docker-compose.yml"),
                                    ("util", "net23_utilities.yml")])]
    assert page._project_files("opt") == [
        "/opt/docker-compose.yml", "/opt/net23_utilities.yml"]


def test_compose_ls_falls_back_without_all_flag():
    out = '[{"Name":"stack1","Status":"running"}]'

    def responder(cmd):
        if "--all" in cmd:
            return FakeResult(exit_code=1, stderr="unknown flag: --all")
        return FakeResult(stdout=out)

    client, calls = _recording_client(responder)
    rows = client.compose_ls()
    assert calls[-2] == "docker compose ls --all --format json"
    assert calls[-1] == "docker compose ls --format json"  # retried without --all
    assert rows == [{"Name": "stack1", "Status": "running"}]


def test_compose_ls_falls_back_to_table_when_no_format_flag():
    table = ("NAME       STATUS              CONFIG FILES\n"
             "stack1     running(2)          /srv/dc.yml\n"
             "stack2     exited(1)           /opt/app/compose.yml\n")

    def responder(cmd):
        if "--format" in cmd:
            return FakeResult(exit_code=1, stderr="unknown flag: --format")
        if "--all" in cmd:
            return FakeResult(exit_code=1, stderr="unknown flag: --all")
        return FakeResult(stdout=table)

    client, calls = _recording_client(responder)
    rows = client.compose_ls()
    assert calls[-1] == "docker compose ls"  # degraded all the way to plain table
    assert rows == [
        {"Name": "stack1", "Status": "running(2)", "ConfigFiles": "/srv/dc.yml"},
        {"Name": "stack2", "Status": "exited(1)", "ConfigFiles": "/opt/app/compose.yml"},
    ]


def test_compose_ls_raises_on_real_error():
    client, _ = _recording_client(
        lambda c: FakeResult(exit_code=1, stderr="Cannot connect to the Docker daemon"))
    with pytest.raises(DockerError, match="Cannot connect"):
        client.compose_ls()


@pytest.mark.parametrize("action", ["start", "stop", "restart"])
def test_compose_action_commands(action):
    client, calls = _recording_client(None)
    client.compose("my proj", action)
    assert calls[-1] == f"docker compose -p 'my proj' {action}"


def test_compose_rejects_unknown_action():
    client, _ = _recording_client(None)
    with pytest.raises(ValueError):
        client.compose("p", "up")


def test_compose_up_and_down_command_strings():
    client, _ = _recording_client(None)
    assert client.compose_up_command("/srv/dc.yml") == \
        "docker compose -f /srv/dc.yml up -d"
    assert client.compose_down_command("stack1") == \
        "docker compose -p stack1 down"


def test_compose_up_uses_every_config_file_and_the_project_name():
    """#1456: only the base file dropped the overrides, so Compose saw a changed
    config and recreated the services they touch."""
    client, _ = _recording_client(None)
    files = "/srv/app/compose.yaml, /srv/app/compose.override.yaml"
    assert client.compose_up_command(files, "my app") == (
        "docker compose -p 'my app' -f /srv/app/compose.yaml "
        "-f /srv/app/compose.override.yaml up -d")
    assert client.compose_up_command(
        ["/srv/app/compose.yaml", "/srv/app/compose.override.yaml"], "my app"
    ) == client.compose_up_command(files, "my app")


def test_compose_up_with_options_quotes_every_argument():
    """#1457: Force recreate and free-text options such as --scale."""
    client, _ = _recording_client(None)
    assert client.compose_up_command(
        "/a/compose.yaml", "p", force_recreate=True,
        extra_args=["--scale", "web=2", "x; rm -rf /"],
    ) == ("docker compose -p p -f /a/compose.yaml up -d --force-recreate "
          "--scale web=2 'x; rm -rf /'")


def test_compose_up_dialog_parses_options():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import ComposeUpDialog

    got = []
    dlg = ComposeUpDialog(None, "stack",
                          lambda force, argv, pull: got.append((force, argv, pull)))
    dlg._options_row.set_text('--scale web=2 "my svc"')
    dlg._force_switch.set_active(True)
    dlg._on_up_clicked()
    assert got == [(True, ["--scale", "web=2", "my svc"], False)]

    pulled = ComposeUpDialog(None, "stack", lambda *a: got.append(a), pull=True)
    assert pulled._pull_switch.get_active()
    pulled._on_up_clicked()
    assert got[-1] == (False, [], True)
    got.pop()

    dlg2 = ComposeUpDialog(None, "stack", lambda *a: got.append(a))
    dlg2._options_row.set_text('--scale "web=2')  # unbalanced quote
    dlg2._on_up_clicked()
    assert len(got) == 1 and dlg2._options_row.has_css_class("error")
    dlg2.close()


def test_compose_action_passes_files_and_waits_for_grace_period():
    timeouts = []

    def run_command(_nick, command, *, timeout=None, **_kw):
        timeouts.append((command, timeout))
        return FakeResult()

    client = DockerClient(run_command, "srv")
    client.compose("p", "stop", "/a/compose.yaml,/a/override.yaml")
    command, timeout = timeouts[-1]
    assert command == "docker compose -p p -f /a/compose.yaml -f /a/override.yaml stop"
    # A stop_grace_period of minutes must not be cut off by the 30 s default.
    assert timeout >= 600
    client.lifecycle("stop", "c1")
    assert timeouts[-1][1] >= 600
    client.lifecycle("pause", "c1")
    assert timeouts[-1][1] == client.timeout


def test_compose_action_falls_back_when_the_files_are_gone():
    def responder(command):
        if " -f " in command:
            return FakeResult(1, stderr="open /a/compose.yaml: no such file or directory")
        return None

    client, calls = _recording_client(responder)
    res = client.compose("p", "start", ["/a/compose.yaml"])
    assert res.exit_code == 0
    assert calls[-1] == "docker compose -p p start"


def test_compose_action_does_not_retry_real_errors():
    client, calls = _recording_client(
        lambda c: FakeResult(1, stderr="service \"db\" has no container to start"))
    res = client.compose("p", "start", ["/a/compose.yaml"])
    assert res.exit_code == 1
    assert len(calls) == 1


def test_read_file_is_raw_cat_not_runtime_prefixed():
    client, calls = _recording_client(lambda c: FakeResult(stdout="services: {}\n"))
    text = client.read_file("/srv/dc.yml")
    assert calls[-1] == "cat /srv/dc.yml"  # no 'docker' prefix
    assert text == "services: {}\n"


def test_read_file_raises_on_error():
    client, _ = _recording_client(lambda c: FakeResult(exit_code=1, stderr="No such file"))
    with pytest.raises(DockerError, match="No such file"):
        client.read_file("/nope")


def test_create_run_args_quotes_all_fields():
    client, _ = _recording_client(None)
    args = client.create_run_args(
        "nginx:latest", name="my web", ports=[("8080", "80")],
        volumes=[("/host data", "/var/www")], envs=[("TZ", "Europe/Berlin")],
        restart="always", command="nginx -g 'daemon off;'")
    assert args == (
        "run -d --name 'my web' -p 8080:80 -v '/host data:/var/www' "
        "-e TZ=Europe/Berlin --restart always nginx:latest nginx -g 'daemon off;'")


def test_create_run_args_minimal_and_restart_no_omitted():
    client, _ = _recording_client(None)
    assert client.create_run_args("alpine", restart="no") == "run -d alpine"
    assert client.create_run_args("alpine") == "run -d alpine"


def test_create_container_runs_via_exec():
    client, calls = _recording_client(None)
    client.create_container("nginx", name="web", ports=[("8080", "80")])
    assert calls[-1] == "docker run -d --name web -p 8080:80 nginx"


def test_create_container_with_sudo():
    client, calls = _recording_client(None)
    client.use_sudo = True
    client.create_container("nginx")
    assert calls[-1] == "sudo -n docker run -d nginx"


def test_networks_command_and_parse():
    out = '{"Name":"bridge","Driver":"bridge"}\n{"Name":"mynet","Driver":"bridge"}'
    client, calls = _recording_client(lambda c: FakeResult(stdout=out))
    rows = client.networks()
    assert calls[-1] == "docker network ls --format '{{json .}}'"
    assert [n["Name"] for n in rows] == ["bridge", "mynet"]


def test_create_run_args_interactive_tty():
    client, _ = _recording_client(None)
    assert client.create_run_args("alpine", interactive=True, tty=True) == \
        "run -d -i -t alpine"


def test_create_run_args_network_skips_default_bridge():
    client, _ = _recording_client(None)
    # The default bridge network is omitted (kept minimal)…
    assert client.create_run_args("nginx", network="bridge") == "run -d nginx"
    # …but host/none/custom are passed through.
    assert client.create_run_args("nginx", network="host") == \
        "run -d --network host nginx"


def test_create_run_args_user_memory_cpus_quoted():
    client, _ = _recording_client(None)
    assert client.create_run_args(
        "nginx", user="1000:1000", memory="512m", cpus="1.5") == \
        "run -d --user 1000:1000 --memory 512m --cpus 1.5 nginx"


def test_create_run_args_advanced_flag_order():
    client, _ = _recording_client(None)
    args = client.create_run_args(
        "nginx:latest", name="web", network="mynet", interactive=True, tty=True,
        user="app", memory="1g", cpus="2", ports=[("8080", "80")],
        volumes=[("/data", "/var/www")], envs=[("TZ", "UTC")], restart="always",
        command="nginx -g 'daemon off;'")
    assert args == (
        "run -d -i -t --name web --network mynet --user app --memory 1g --cpus 2 "
        "-p 8080:80 -v /data:/var/www -e TZ=UTC --restart always nginx:latest "
        "nginx -g 'daemon off;'")


def test_create_container_passes_advanced_kwargs():
    client, calls = _recording_client(None)
    client.create_container("alpine", interactive=True, tty=True, memory="256m")
    assert calls[-1] == "docker run -d -i -t --memory 256m alpine"


def test_create_run_args_command_is_not_shell_injectable():
    client, _ = _recording_client(None)
    # A malicious one-liner must not break out of its argument: every token is
    # shell-quoted, so the ';' and 'rm' become inert literal args.
    args = client.create_run_args("alpine", command="; rm -rf /")
    assert args == "run -d alpine ';' rm -rf /"
    # An argv list is quoted token-by-token too.
    assert client.create_run_args("alpine", command=["sh", "-c", "echo hi; rm x"]) == \
        "run -d alpine sh -c 'echo hi; rm x'"


def test_create_run_args_command_unbalanced_quotes_raises():
    client, _ = _recording_client(None)
    with pytest.raises(ValueError):
        client.create_run_args("alpine", command="sh -c 'unbalanced")


# --- DockerClient: volumes / networks / compose ps -------------------------

def test_volume_and_network_commands():
    client, calls = _recording_client(lambda c: FakeResult(stdout='{"Name":"v1"}'))
    client.remove_volume("v1")
    assert calls[-1] == "docker volume rm v1"
    client.remove_volume("v1", force=True)
    assert calls[-1] == "docker volume rm -f v1"
    assert client.volume_inspect("v1") == {"Name": "v1"}
    assert calls[-1] == "docker volume inspect v1 --format '{{json .}}'"
    client.remove_network("n1")
    assert calls[-1] == "docker network rm n1"
    client.network_inspect("n1")
    assert calls[-1] == "docker network inspect n1 --format '{{json .}}'"


def test_compose_ps_command_and_table_fallback():
    rows = '[{"Service":"web","State":"running"}]'
    client, calls = _recording_client(lambda c: FakeResult(stdout=rows))
    assert client.compose_ps("proj") == [{"Service": "web", "State": "running"}]
    assert calls[-1] == "docker compose -p proj ps -a --format json"

    table = ("NAME      STATUS\nweb       running\n")

    def responder(cmd):
        if "--format" in cmd:
            return FakeResult(exit_code=1, stderr="unknown flag: --format")
        return FakeResult(stdout=table)

    client2, calls2 = _recording_client(responder)
    out = client2.compose_ps("proj")
    assert calls2[-1] == "docker compose -p proj ps -a"
    assert out and out[0]["Name"] == "web"


def test_parse_ndjson_logs_skipped_lines(caplog):
    import logging
    client, _ = _recording_client(lambda c: FakeResult(stdout='{"ID":"1"}\nbroken\n'))
    with caplog.at_level(logging.DEBUG,
                         logger="sshpilot.plugins.builtin.docker_manager.client"):
        assert client.ps() == [{"ID": "1"}]
    assert any("failed to parse" in r.message or "unparseable" in r.message
               for r in caplog.records)


def test_client_logs_commands_and_results(caplog):
    """``--verbose`` should surface each docker CLI call and its exit status."""
    import logging

    def responder(command):
        if "ps" in command:
            return FakeResult(exit_code=1, stderr="permission denied")
        return FakeResult(stdout='{"ID":"abc"}\n')

    client, _ = _recording_client(responder)
    with caplog.at_level(logging.DEBUG,
                         logger="sshpilot.plugins.builtin.docker_manager.client"):
        client.images()
        client.ping()
    messages = [r.getMessage() for r in caplog.records]
    assert any("run: docker images" in m for m in messages)
    assert any("exit=0" in m for m in messages)
    assert any("parsed 1 JSON" in m for m in messages)
    assert any("run: docker ps -q" in m for m in messages)
    assert any("exit=1" in m for m in messages)
    assert any("permission denied" in m for m in messages)


def test_detect_runtime_logs_result(caplog):
    import logging
    client, _ = _recording_client(lambda c: FakeResult(stdout="podman\n"))
    with caplog.at_level(logging.DEBUG,
                         logger="sshpilot.plugins.builtin.docker_manager.client"):
        assert client.detect_runtime() == "podman"
    assert any("detected runtime: podman" in r.getMessage()
               for r in caplog.records)


def test_detect_runtime_uses_non_login_shell():
    """Login shells (``sh -lc``) source profiles that hang on non-interactive SSH
    and burn the full 30s timeout before the container list can load."""
    client, calls = _recording_client(lambda c: FakeResult(stdout="docker\n"))
    assert client.detect_runtime() == "docker"
    assert len(calls) == 1
    assert calls[0].startswith("sh -c ")
    assert "sh -lc" not in calls[0]


# --- DockerClient: runtime detection ---------------------------------------

@pytest.mark.parametrize("stdout,expected", [
    ("docker", "docker"),
    ("podman", "podman"),
    ("", None),
])
def test_detect_runtime(stdout, expected):
    client, _ = _recording_client(lambda c: FakeResult(stdout=stdout))
    assert client.detect_runtime() == expected


# --- sudo support -----------------------------------------------------------

def test_sudo_prefixes_captured_commands_with_sudo_n():
    calls = []

    def run_command(nickname, command, *, timeout=None):
        calls.append(command)
        return FakeResult(stdout="")

    client = DockerClient(run_command, "srv", "docker", use_sudo=True)
    client.ps()
    assert calls[-1] == (
        "sudo -n docker ps -a --format " + shlex.quote(client_mod._PS_FORMAT))
    client.ping()
    assert calls[-1] == "sudo -n docker ps -q"


def test_sudo_uses_plain_sudo_for_interactive_commands():
    client, _ = _recording_client(None, runtime="docker")
    client.use_sudo = True
    assert client.logs_follow_command("c1", tail=10) == "sudo docker logs -f --tail 10 c1"
    assert client.stats_stream_command() == "sudo docker stats"
    assert client.exec_shell_command("c1") == (
        "sudo docker exec -it c1 sh -c "
        "'command -v bash >/dev/null 2>&1 && exec bash || exec sh'"
    )


def test_no_sudo_when_disabled():
    client, calls = _recording_client(None)
    assert client.use_sudo is False
    client.ping()
    assert calls[-1] == "docker ps -q"


def test_sudo_password_mode_feeds_password_to_captured_sudo_s():
    """Password-required sudo: captured commands use ``sudo -S`` and the password
    is fed over stdin (never on the command line)."""
    calls = []

    def run_command(nickname, command, *, timeout=None, input=None):
        calls.append((command, input))
        return FakeResult(stdout="")

    client = DockerClient(run_command, "srv", "docker",
                          use_sudo=True, sudo_password="s3cret")
    client.ping()
    command, stdin = calls[-1]
    assert command == "sudo -S -p '' docker ps -q"
    assert stdin == "s3cret\n"
    # The password must not leak onto the command line.
    assert "s3cret" not in command


def test_sudo_password_mode_read_file_uses_sudo_s():
    calls = []

    def run_command(nickname, command, *, timeout=None, input=None):
        calls.append((command, input))
        return FakeResult(stdout="data")

    client = DockerClient(run_command, "srv", "docker",
                          use_sudo=True, sudo_password="pw")
    assert client.read_file("/etc/x.yml") == "data"
    command, stdin = calls[-1]
    assert command == "sudo -S -p '' cat /etc/x.yml"
    assert stdin == "pw\n"


def test_sudo_password_mode_interactive_uses_dash_p_sentinel():
    """Interactive commands use ``sudo -p <sentinel>`` so the terminal can detect
    the prompt and auto-type the password — the password is NOT in the string."""
    client = DockerClient(lambda *a, **k: FakeResult(), "srv", "docker",
                          use_sudo=True, sudo_password="pw")
    sentinel = DockerClient.SUDO_PROMPT
    assert client.exec_shell_command("c1") == (
        f"sudo -p '{sentinel}' docker exec -it c1 sh -c "
        "'command -v bash >/dev/null 2>&1 && exec bash || exec sh'"
    )
    assert client.logs_follow_command("c1", tail=5) == (
        f"sudo -p '{sentinel}' docker logs -f --tail 5 c1"
    )
    assert client.stats_stream_command() == f"sudo -p '{sentinel}' docker stats"
    assert "pw" not in client.exec_shell_command("c1")


def test_passwordless_sudo_still_uses_sudo_n_without_stdin():
    """use_sudo without a password keeps the existing ``sudo -n`` path and feeds
    no stdin (so run_command implementations without ``input`` keep working)."""
    calls = []

    def run_command(nickname, command, *, timeout=None):  # no ``input`` kwarg
        calls.append(command)
        return FakeResult(stdout="")

    client = DockerClient(run_command, "srv", "docker", use_sudo=True)
    client.ping()  # would raise TypeError if input= were passed
    assert calls[-1] == "sudo -n docker ps -q"


@pytest.mark.parametrize("text,expected", [
    ("Got permission denied while trying to connect to the Docker daemon socket", True),
    ("dial unix /var/run/docker.sock: connect: permission denied", True),
    ("Cannot connect to the Docker daemon", False),
    ("", False),
])
def test_is_permission_error(text, expected):
    assert DockerClient.is_permission_error(text) is expected


# --- real-GTK page + dialogs (skipped if GTK can't init headless) -----------

def _gtk_or_skip():
    try:
        import gi
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Gtk, Adw
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"GTK unavailable: {exc}")
    # tests/conftest.py stubs `gi` with dummy modules when real GTK isn't present
    # (CI's slim image). Detect that — a real binding exposes MAJOR_VERSION as an
    # int — and skip rather than construct dummy widgets that lack methods.
    if not isinstance(getattr(Gtk, "MAJOR_VERSION", None), int):
        pytest.skip("gi is stubbed in this environment (no real GTK)")
    if not Gtk.init_check():
        pytest.skip("GTK cannot initialise (no display)")
    Adw.init()  # register Adw widget types (the app does this via Adw.Application)


def _gtk_ctx():
    class Conn:
        def __init__(self, n):
            self.nickname = n
            self.protocol = "ssh"

    return types.SimpleNamespace(
        run_command=lambda *a, **k: FakeResult(),
        run_local_command=lambda *a, **k: FakeResult(),
        run_command_stream=lambda *a, **k: _fake_stream_handle(),
        run_local_command_stream=lambda *a, **k: _fake_stream_handle(),
        run_on_ui_thread=lambda fn, *a: fn(*a),
        settings=types.SimpleNamespace(get=lambda k, d=None: d, set=lambda k, v: None),
        list_connections=lambda: [Conn("web"), Conn("db")],
        open_command_terminal=lambda *a, **k: True,
        open_local_command_terminal=lambda *a, **k: True,
        ui=types.SimpleNamespace(notify=lambda *a, **k: None),
    )


def _fake_stream_handle():
    class _H:
        def stop(self):
            pass

        @property
        def running(self):
            return False

    return _H()


def test_page_builds_all_tabs():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    names = []
    child = page._stack.get_first_child()
    while child is not None:
        names.append(page._stack.get_page(child).get_name())
        child = child.get_next_sibling()
    # Stats is no longer a tab: CPU / memory show on the container rows.
    assert names == ["containers", "compose", "images", "volumes", "networks"]


def test_page_hardening_widgets_and_helpers():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    # Pause toggle defaults off; toggling sets the paused flag.
    assert page._pause_btn.get_active() is False
    page._pause_btn.set_active(True)
    assert page._paused is True
    # Host picker is the first control of the top bar; runtime and sudo moved
    # into its options popover.
    from gi.repository import Gtk
    assert page._host_opts_btn.get_popover() is not None
    assert page._runtime_drop.get_ancestor(Gtk.Popover) is not None
    # Default refresh interval is the safer 10s (not the old 3s).
    assert page._refresh_interval() == 10
    # Runtime override dropdown present, defaults to Auto.
    assert page._RUNTIME_MODES[page._runtime_drop.get_selected()] == "Auto"
    # Health parsing from the ps Status string.
    assert page._health_of("Up 2 hours (healthy)") == "healthy"
    assert page._health_of("Up (unhealthy)") == "unhealthy"
    assert page._health_of("Up 3 hours") is None
    # Container search filters the cached list (non-matching rows stay hidden).
    page._containers = [{"Names": "web", "Image": "nginx", "ID": "a1",
                         "Status": "Up", "State": "running"},
                        {"Names": "db", "Image": "postgres", "ID": "b2",
                         "Status": "Up", "State": "running"}]
    page._container_query = "postgres"
    page._render_containers()
    n = 0
    ch = page._containers_list.get_first_child()
    while ch is not None:
        if ch.get_visible():
            n += 1
        ch = ch.get_next_sibling()
    assert n == 1


def test_dismiss_active_confirm_bumps_generation():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    gen0 = page._confirm_gen
    page._active_confirm_dialog = object()
    page._dismiss_active_confirm()
    assert page._confirm_gen == gen0 + 1
    assert page._active_confirm_dialog is None


def test_confirm_handler_ignored_after_dismiss():
    """Generation guard used by ``_confirm`` — no GTK needed."""
    confirm_gen = 1
    gen = 1
    called = []

    def on_response(_d, response):
        nonlocal confirm_gen
        if gen != confirm_gen:
            return
        if response == "ok":
            called.append(True)

    on_response(None, "ok")
    assert called == [True]
    confirm_gen += 1  # simulates _dismiss_active_confirm / host switch
    on_response(None, "ok")
    assert called == [True]


def test_settings_dialog_exposes_refresh_interval():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import DockerConsoleSettingsDialog

    seen = {}
    dlg = DockerConsoleSettingsDialog(
        None, refresh_interval=12,
        on_refresh_interval_changed=lambda n: seen.__setitem__("n", n))
    assert dlg._interval_row.get_value() == 12
    dlg._interval_row.set_value(20)
    assert seen == {"n": 20}


def test_create_dialog_rejects_unbalanced_command():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import CreateContainerDialog

    called = []
    dlg = CreateContainerDialog(None, ["nginx"], ["bridge"], lambda s: called.append(s))
    dlg._image_row.set_text("nginx")
    dlg._command_row.set_text("sh -c 'unbalanced")
    dlg._on_create_clicked(None)
    assert not called  # dialog stays open, on_create not invoked
    assert dlg._command_row.has_css_class("error")


def test_page_host_button_shows_initial_host():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    class Conn:
        def __init__(self, n):
            self.nickname = n
            self.protocol = "ssh"

    ctx = types.SimpleNamespace(
        run_command=lambda *a, **k: FakeResult(),
        run_on_ui_thread=lambda fn, *a: fn(*a),
        settings=types.SimpleNamespace(get=lambda k, d=None: d, set=lambda k, v: None),
        list_connections=lambda: [Conn("alpha"), Conn("beta")],
        open_command_terminal=lambda *a, **k: True,
        ui=types.SimpleNamespace(notify=lambda *a, **k: None),
    )
    page = DockerConsolePage(ctx, initial_host="beta")
    assert page._selected_nick == "beta"
    assert page._host_label.get_label() == "beta"


def test_details_dialog_renders_inspect_data():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import ContainerDetailsDialog

    data = {
        "Name": "/web", "Id": "abc123def456",
        "Config": {"Image": "nginx", "Env": ["TZ=UTC"], "Labels": {"role": "web"}},
        "State": {"Status": "running"},
        "HostConfig": {"RestartPolicy": {"Name": "always"},
                       "PortBindings": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}]}},
        "NetworkSettings": {"Networks": {"bridge": {}}},
        "Mounts": [{"Source": "/data", "Destination": "/var/www"}],
    }
    groups = ContainerDetailsDialog._build_overview_groups(data)
    titles = [g.get_title() for g in groups]
    assert titles == ["General", "State", "Ports", "Networks",
                      "Mounts / volumes", "Labels"]
    assert ContainerDetailsDialog._env_pairs(data) == [("TZ", "UTC")]


def test_create_and_textview_dialogs_construct():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import (
        CreateContainerDialog, TextViewDialog)

    captured = {}
    dlg = CreateContainerDialog(None, ["nginx:latest"], ["bridge", "host", "mynet"],
                                lambda spec: captured.update(spec))
    # The image row is prefilled from the supplied image list.
    assert dlg._image_row.get_text() == "nginx:latest"
    # The advanced Network picker is populated and defaults to bridge.
    assert dlg._networks == ["bridge", "host", "mynet"]
    assert dlg._network_row.get_selected() == 0
    TextViewDialog(None, "title", "body text")  # constructs without error


def _sudo_ctx(settings_store):
    """A page ctx whose settings are backed by a real dict (so ``sudo:<nick>``
    sticks) — used to exercise the sudo probe routing."""
    class Conn:
        def __init__(self, n):
            self.nickname = n
            self.protocol = "ssh"

    return types.SimpleNamespace(
        run_command=lambda *a, **k: FakeResult(),
        run_on_ui_thread=lambda fn, *a: fn(*a),
        settings=types.SimpleNamespace(
            get=lambda k, d=None: settings_store.get(k, d),
            set=lambda k, v: settings_store.__setitem__(k, v)),
        list_connections=lambda: [Conn("web"), Conn("db")],
        open_command_terminal=lambda *a, **k: True,
        ui=types.SimpleNamespace(notify=lambda *a, **k: None),
    )


def test_resolve_sudo_prompts_when_password_required():
    """The probe must ask for a password whenever `sudo -n` is denied — even on
    a host where plain docker works — instead of silently running `sudo -n`."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_sudo_ctx({}), initial_host="web")

    def rc(nick, command, *, timeout=None, input=None, **_kw):
        if command.startswith("sudo -n"):
            return FakeResult(exit_code=1, stderr="sudo: a password is required")
        if command.startswith("sudo -S"):
            return FakeResult() if input == "secret\n" else FakeResult(exit_code=1)
        return FakeResult()

    # No cached/stored password yet -> prompt the user.
    assert page._resolve_sudo(rc, "web", "docker") == (True, "needs_password", None)
    # A cached password that verifies via `sudo -S` is reported back for caching.
    page._sudo_passwords["web"] = "secret"
    assert page._resolve_sudo(
        rc, "web", "docker", session_pw="secret") == (True, "password", "secret")


def test_probe_pending_blocks_auto_refresh_until_sudo_ready(monkeypatch):
    """Map-time timer must not list containers with ``sudo -n`` before the
    host probe has resolved a required sudo password (first-load race)."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    settings = {"sudo:web": True}
    page = DockerConsolePage(_sudo_ctx(settings), initial_host="web")
    refreshes = []
    monkeypatch.setattr(
        page, "_refresh_containers", lambda: refreshes.append("containers"))

    # Probe in flight (as after map → _on_host_changed): ticks must no-op.
    page._probe_pending = True
    assert page._tick() is True
    page._refresh_visible()
    assert refreshes == []

    # After the probe caches the password and clears the gate, listing runs
    # with ``sudo -S`` (via _client reading _sudo_passwords).
    page._sudo_passwords["web"] = "secret"
    page._finish_probe_and_refresh()
    assert page._probe_pending is False
    assert refreshes == ["containers"]
    client = page._client()
    assert client is not None
    assert client.use_sudo is True
    assert client.sudo_password == "secret"


def test_resolve_sudo_passwordless():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_sudo_ctx({}), initial_host="web")
    # `sudo -n` succeeds -> passwordless, no prompt, no cached password.
    rc = lambda *a, **k: FakeResult()
    assert page._resolve_sudo(rc, "web", "docker") == (True, None, None)


def test_resolve_sudo_not_sudoers():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_sudo_ctx({}), initial_host="web")

    def rc(nick, command, *, timeout=None, input=None, **_kw):
        if command.startswith("sudo -n"):
            return FakeResult(
                exit_code=1,
                stderr="webuser is not in the sudoers file.  This incident will be reported.",
            )
        return FakeResult()

    assert page._resolve_sudo(rc, "web", "docker") == (True, "not_sudoers", None)


def test_resolve_sudo_does_not_use_a_frontend_secret_store():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_sudo_ctx({}), initial_host="web")
    def rc(nick, command, *, timeout=None, input=None, **_kw):
        if command.startswith("sudo -n"):
            return FakeResult(exit_code=1, stderr="sudo: a password is required")
        if command.startswith("sudo -S"):
            return FakeResult(exit_code=1, stderr="Sorry, try again.")
        return FakeResult()

    assert page._resolve_sudo(rc, "web", "docker") == (True, "needs_password", None)


@pytest.mark.parametrize("text,expected", [
    ("user is not in the sudoers file", True),
    ("is not allowed to execute", True),
    ("sudo: a password is required", False),
    ("Sorry, try again.", False),
])
def test_is_sudo_denied_error(text, expected):
    assert DockerClient.is_sudo_denied_error(text) is expected


def test_check_sudo():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    def rc_ok(nick, command, *, timeout=None, input=None):
        return FakeResult()

    def rc_wrong(nick, command, *, timeout=None, input=None):
        return FakeResult(exit_code=1, stderr="Sorry, try again.")

    def rc_denied(nick, command, *, timeout=None, input=None):
        return FakeResult(exit_code=1, stderr="user is not in the sudoers file")

    assert DockerConsolePage._check_sudo(
        rc_ok, "web", "docker", "good") == (True, None)
    assert DockerConsolePage._check_sudo(
        rc_wrong, "web", "docker", "bad") == (False, "wrong_password")
    assert DockerConsolePage._check_sudo(
        rc_denied, "web", "docker", "bad") == (False, "not_sudoers")


# --- ANSI stripping (Logs tab TextView cannot render escapes) --------------

def test_strip_ansi_removes_color_codes():
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    raw = (
        "\x1b[36mwebpack_version=\x1b[0m5.105.0\n"
        "\x1b[90m2026/07/17 02:13PM\x1b[0m \x1b[32mINF\x1b[0m "
        "\x1b[1mgithub.com/portainer/portainer/api/http/server.go:371\x1b[0m"
        "\x1b[36m >\x1b[0m starting HTTPS server | "
        "\x1b[36mbind_address=\x1b[0m:9443"
    )
    clean = w.strip_ansi(raw)
    assert "\x1b" not in clean
    assert "webpack_version=5.105.0" in clean
    assert "starting HTTPS server" in clean
    assert "bind_address=:9443" in clean
    assert "INF" in clean


def test_strip_ansi_empty_and_plain():
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    assert w.strip_ansi("") == ""
    assert w.strip_ansi(None) == ""  # type: ignore[arg-type]
    assert w.strip_ansi("plain log line") == "plain log line"


# --- failure placeholder / toast truncation --------------------------------

def test_truncate_message_keeps_short_text():
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    display, truncated = w.truncate_message("permission denied", 480)
    assert display == "permission denied"
    assert truncated is False


def test_truncate_message_clips_long_log():
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    log = "\n".join(f"error line {i}: boom" for i in range(80))
    display, truncated = w.truncate_message(log, 480)
    assert truncated is True
    assert display.endswith("…")
    assert len(display) < len(log)


def test_truncate_toast_collapses_newlines():
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    toast = w.truncate_toast("failed:\n" + ("x" * 400))
    assert "\n" not in toast
    assert toast.endswith("…")


def test_placeholder_error_shows_human_summary():
    """Failures show a parsed human summary (plain selectable label, no framed
    log box); the raw output expands inline via the "Show detailed log" toggle."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    ph = page._containers_placeholder
    assert ph.has_css_class("docker-console-placeholder")
    assert ph.get_halign().value_nick == "fill"
    assert ph.get_valign().value_nick == "fill"

    raw = ("debug1: OpenSSH_10.2p1 Ubuntu\n"
           "debug1: Reading configuration data /home/u/.ssh/config\n"
           "ash: docker: not found")
    page._set_placeholder_idle(ph, raw, error=True)
    assert ph.get_visible()
    assert ph.get_title() == "Docker isn't installed on this host"
    assert ph.has_css_class("docker-error")
    assert ph._full_text == raw          # raw log behind the toggle
    assert ph._details_btn.get_visible()
    assert ph._details_btn.get_label() == "Show detailed log"
    assert ph.get_can_target() is True

    # Toggling expands the raw log inline (no separate window, no framed
    # box — a plain selectable label like the status feed).
    assert not ph._detail_frame.get_visible()
    ph._details_btn.set_active(True)
    assert ph._detail_frame.get_visible()
    assert ph._details_btn.get_label() == "Hide detailed log"
    assert "ash: docker: not found" in ph._detail_lbl.get_text()
    assert ph._detail_lbl.get_selectable() is True

    # Auto-refresh repainting the SAME failure is a no-op: the expanded log
    # must stay open instead of collapsing every tick.
    page._set_placeholder_idle(ph, raw, error=True)
    assert ph._detail_frame.get_visible()
    assert ph._details_btn.get_active() is True

    # A message that IS already the summary needs no details toggle; the
    # previous expansion is collapsed again.
    page._set_placeholder_idle(ph, "Connection timed out", error=True)
    assert ph._details_btn.get_visible() is False
    assert ph._details_btn.get_active() is False
    assert not ph._detail_frame.get_visible()
    assert ph.get_can_target() is True

    page._set_placeholder_idle(ph, "No containers")
    assert ph._details_btn.get_visible() is False
    assert not ph.has_css_class("docker-error")
    assert ph.get_title() == "No containers"
    assert ph.get_can_target() is False

    # The crossfade revealer spans the overlay even when unrevealed — it must
    # never intercept scroll/clicks meant for the list (scrollability bug).
    page._hide_placeholder(ph)
    assert ph._revealer.get_can_target() is False
    page._set_placeholder_idle(ph, "boom", error=True)
    assert ph._revealer.get_can_target() is True


def test_text_view_dialog_is_selectable():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import TextViewDialog

    dlg = TextViewDialog(None, "Error details", "copy me\nline 2")
    assert dlg._view.get_editable() is False
    assert dlg._view.get_cursor_visible() is True
    buf = dlg._view.get_buffer()
    start, end = buf.get_bounds()
    assert "copy me" in buf.get_text(start, end, False)


# --- loading status feed under the Docker mark ------------------------------

def test_describe_docker_failure_parses_real_output():
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    cases = [
        ("Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
         "Is the docker daemon running?", "daemon isn't running"),
        ("bash: docker: command not found", "isn't installed"),
        ("'podman' is not recognized as an internal or external command,\r\n"
         "operable program or batch file.", "Podman isn't installed"),
        ("dial unix /var/run/docker.sock: connect: permission denied",
         "sudo or the docker group"),
        ("ssh: Could not resolve hostname web: Name or service not known",
         "resolve the host name"),
        ("connect to host web port 22: Connection refused", "refused"),
        ("connect to host web port 22: Connection timed out", "timed out"),
    ]
    for raw, expected_fragment in cases:
        assert expected_fragment in w.describe_docker_failure(raw)
    # Unknown output falls back to its first line, never invented text.
    assert w.describe_docker_failure("some odd error\nmore") == "some odd error"
    assert w.describe_docker_failure("") == "Command failed"
    # SSH -v chatter is never mistaken for the failure itself.
    noisy = ("debug1: OpenSSH_10.2p1 Ubuntu\n"
             "debug1: auto-mux: Trying existing master\n"
             "ash: podman: not found")
    assert w.describe_docker_failure(noisy) == "Podman isn't installed on this host"


def test_status_feed_shows_under_mark_while_loading():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    ph = page._containers_placeholder
    lbl = ph._status_lbl
    assert lbl.get_selectable() is True   # mouse-selectable
    assert not lbl.get_visible()          # hidden until a load starts

    page._status("Connecting to web…")
    page._status("Docker found")
    page._set_placeholder_loading(ph, "Loading containers…")
    assert lbl.get_visible()
    assert ph.get_can_target() is True    # selectable while loading
    assert "Connecting to web…" in lbl.get_text()
    assert "Docker found" in lbl.get_text()

    # Feed is shared: every placeholder mirrors the same lines.
    assert "Docker found" in page._images_placeholder._status_lbl.get_text()

    # Capped to the last few stage messages.
    for i in range(20):
        page._status(f"stage {i}")
    assert "stage 19" in lbl.get_text()
    assert "Connecting to web…" not in lbl.get_text()

    page._set_placeholder_idle(ph, "No containers")
    assert not lbl.get_visible()

    page._clear_status()
    assert lbl.get_text() == ""


def test_containers_sync_updates_in_place():
    """Polling refresh should reuse list rows when state/actions are unchanged."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [
        {"Names": "web", "Image": "nginx", "ID": "a1",
         "Status": "Up 1 second", "State": "running"},
    ]
    page._sync_containers_list()
    first = page._containers_list.get_first_child()
    page._containers[0]["Status"] = "Up 2 minutes"
    page._sync_containers_list()
    assert page._containers_list.get_first_child() is first
    box = first.get_child()
    assert box._sub_lbl.get_text() == "nginx · 2 minutes"
    assert box._sub_lbl.get_tooltip_text() == "Up 2 minutes"


def _descendants(widget):
    child = widget.get_first_child()
    while child is not None:
        yield child
        yield from _descendants(child)
        child = child.get_next_sibling()


def _row_action(box, tip):
    from gi.repository import Gtk
    for child in _descendants(box):
        if isinstance(child, (Gtk.Button, Gtk.MenuButton)) \
                and child.get_tooltip_text() == tip:
            return child
    raise AssertionError(f"no {tip!r} button")


def test_containers_sync_reenables_kept_row_actions():
    """#1453: a Restart leaves the container running, so its row is kept and the
    pressed (disabled) button stayed disabled for good."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [
        {"Names": "web", "Image": "nginx", "ID": "a1",
         "Status": "Up 1 second", "State": "running"},
    ]
    page._sync_containers_list()
    first = page._containers_list.get_first_child()
    restart = _row_action(first.get_child(), "Stop")
    restart.set_sensitive(False)  # what a click does

    page._busy_cids.add("a1")  # still restarting: keep it disabled
    page._sync_containers_list()
    assert not restart.get_sensitive()

    page._busy_cids.discard("a1")
    page._sync_containers_list()
    assert page._containers_list.get_first_child() is first
    assert restart.get_sensitive()


def test_containers_refresh_during_poll_runs_again():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    started = []
    page._client = lambda: object()
    page._run_async = lambda fn, done: started.append(done)
    page._containers_busy = False
    page._refresh_containers()
    page._refresh_containers()  # an action finished while the poll runs
    assert len(started) == 1 and page._containers_refresh_again

    idle = []
    from gi.repository import GLib
    orig = GLib.idle_add
    GLib.idle_add = lambda fn, *a: idle.append(fn)
    try:
        started[0]([], None, page._load_gen)
    finally:
        GLib.idle_add = orig
    assert idle and not page._containers_refresh_again
    idle[0]()
    assert len(started) == 2


def test_loaded_flags_suppress_repulse():
    """Auto-refresh of an already-loaded (even empty) view must not re-pulse —
    otherwise the logo flaps every tick."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    assert page._containers_loaded is False
    page._on_containers([], None, page._load_gen)  # empty-but-successful load
    assert page._containers_loaded is True
    page._on_stats([], None, page._load_gen)
    assert page._stats_loaded is True


def test_shared_selection_updates_selected_cid():
    """Containers list selection updates shared ``_selected_cid``."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [
        {"Names": "web", "ID": "a1", "Image": "nginx", "Status": "Up", "State": "running"},
        {"Names": "db", "ID": "b2", "Image": "postgres", "Status": "Up", "State": "running"},
    ]
    page._set_selected_container("b2", "db", source="containers")
    assert page._selected_cid == "b2"
    assert page._selected_name == "db"


def test_logs_dialog_opens_for_container():
    """Logs is a row action dialog, not a stack tab."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [{"Names": "web", "ID": "a1"}]
    calls = []
    page._reload_logs = lambda: calls.append(page._selected_cid)
    page._open_container_logs("a1", "web")
    assert page._logs_window is not None
    assert page._logs_window.get_visible()
    assert page._selected_cid == "a1"
    assert calls == ["a1"]


def test_timestamps_switch_applies_at_once():
    """The user asked 2026-12-14: flipping Timestamps changed nothing until
    the next Load. It reloads the snapshot, or restarts Follow with -t."""
    _gtk_or_skip()
    from gi.repository import GLib
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [{"Names": "web", "ID": "a1"}]
    snaps, follows = [], []

    class Client:
        _password_mode = False

        def logs_snapshot(self, cid, tail, timestamps):
            snaps.append(timestamps)
            return "line"

        def logs_follow_stream_command(self, cid, tail, timestamps):
            follows.append(timestamps)
            return "docker logs -f"

    page._client = lambda: Client()
    page._run_async = lambda fn, done: done(fn(), None)
    page._start_command_stream = lambda *a, **k: types.SimpleNamespace(stop=lambda: None)

    def settle():
        ctx = GLib.MainContext.default()
        while ctx.iteration(False):
            pass

    page._open_container_logs("a1", "web")
    settle()
    page._logs_follow.set_active(False)
    settle()
    snaps.clear()
    page._ts_switch.set_active(True)
    settle()
    assert snaps == [True]
    page._logs_follow.set_active(True)
    settle()
    follows.clear()
    page._ts_switch.set_active(False)
    settle()
    assert follows == [False]


def test_on_docker_event_line_triggers_refresh():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    calls = []
    page._refresh_containers = lambda: calls.append("refresh")
    page._containers_busy = False
    page._on_docker_event_line(
        '{"Type":"container","status":"start","Actor":{"Attributes":{"name":"web"}}}')
    assert calls == ["refresh"]
    page._on_docker_event_line('{"Type":"image","status":"pull"}')
    assert calls == ["refresh"]  # image events ignored


# --- published-port discovery (web UIs) --------------------------------------

def test_parse_published_ports():
    # IPv4/IPv6 duplicates collapse to one entry.
    assert parse_published_ports(
        "0.0.0.0:8080->80/tcp, :::8080->80/tcp") == [(8080, 80, "http")]
    # Conventional TLS ports get an https scheme.
    assert parse_published_ports("0.0.0.0:443->8443/tcp") == [(443, 8443, "https")]
    # UDP and unpublished (exposed-only) entries are skipped.
    assert parse_published_ports("0.0.0.0:53->53/udp, 80/tcp") == []
    # Podman-style entry without a host address still counts; sorted by host port.
    assert parse_published_ports("9000->9000/tcp, 0.0.0.0:3000->3000/tcp") == [
        (3000, 3000, "http"), (9000, 9000, "http")]
    # Garbage and empty input are tolerated.
    assert parse_published_ports("") == []
    assert parse_published_ports(None) == []
    assert parse_published_ports("not ports at all") == []


# --- local mode on Windows (cmd quoting) -------------------------------------

def _local_runner(calls, stdout=""):
    """A run_command shaped like the page's local runner (see
    ``DockerConsolePage._run_command_for``)."""
    from sshpilot.plugins import api as plugin_api

    def run_local(_nickname, command, **_kwargs):
        calls.append(command)
        return FakeResult(stdout=stdout)

    run_local.command_line = plugin_api.local_command_line
    run_local.windows = plugin_api._windows()
    return run_local


def _exercise(client):
    """Every command string the client builds, captured or returned."""
    out = []
    client.ps()
    client.stats()
    client.stats_one("my box")
    client.images()
    client.volumes()
    client.volume_inspect("data vol")
    client.networks()
    client.network_inspect("net")
    client.inspect("c1")
    client.image_history("nginx:latest")
    client.lifecycle("rm", "c 1", force=True)
    client.compose("proj x", "restart")
    client.read_file("/srv/my dc.yml")
    client.create_container(
        "nginx", name="web 1", ports=[(8080, 80)], envs=[("A", "b c")],
        command=["sh", "-c", "echo hi"])
    out += [
        client.logs_follow_command("c 1"),
        client.logs_follow_stream_command("c 1", timestamps=True),
        client.exec_shell_command("c1", user="root", workdir="/my app"),
        client.events_command(),
        client.pull_command("nginx"),
        client.compose_up_command("/srv/my dc.yml"),
        client.compose_down_command("proj x"),
    ]
    return out


@pytest.mark.parametrize("sudo", [
    {}, {"use_sudo": True}, {"use_sudo": True, "sudo_password": "pw"}])
def test_local_posix_commands_match_remote_byte_for_byte(monkeypatch, sudo):
    monkeypatch.setattr("sshpilot.plugins.api._windows", lambda: False)
    remote_calls, local_calls = [], []

    def remote(_nickname, command, **_kwargs):
        remote_calls.append(command)
        return FakeResult()

    remote_client = DockerClient(remote, "srv", "docker", **sudo)
    local_client = DockerClient(_local_runner(local_calls), "__local__",
                                "docker", **sudo)
    remote_out = _exercise(remote_client)
    local_out = _exercise(local_client)
    remote_client.detect_runtime()
    local_client.detect_runtime()
    assert local_calls == remote_calls
    assert local_out == remote_out
    # Spot-check the sh forms are the historical ones.
    assert remote_calls[1] == (f"{remote_client._captured_runtime()} stats --no-stream "
                               f"--format {shlex.quote(client_mod._STATS_FORMAT)}")
    assert remote_calls[-1].startswith("sh -c 'command -v docker")


def test_local_windows_commands_use_cmd_quoting(monkeypatch):
    monkeypatch.setattr("sshpilot.plugins.api._windows", lambda: True)
    calls = []
    client = DockerClient(_local_runner(calls), "__local__", "docker")
    out = _exercise(client)
    # No sh single quotes reach cmd, which would keep them literally.
    assert not any("'" in c for c in calls + out)
    win_q = subprocess.list2cmdline
    assert calls[0] == "docker ps -a --format " + win_q([client_mod._PS_FORMAT])
    assert calls[1] == "docker stats --no-stream --format " + win_q([client_mod._STATS_FORMAT])
    assert calls[2] == ("docker stats --no-stream --format "
                        + win_q([client_mod._STATS_FORMAT]) + ' "my box"')
    assert 'volume inspect "data vol" --format "{{json .}}"' in calls[5]
    assert calls[12] == 'type "/srv/my dc.yml"'
    assert calls[13] == ('docker run -d --name "web 1" -p 8080:80 -e "A=b c" '
                         'nginx sh -c "echo hi"')
    assert out[2] == ('docker exec -it -u root -w "/my app" c1 sh -c '
                      '"command -v bash >/dev/null 2>&1 && exec bash || exec sh"')
    assert out[3] == ('docker events --filter type=container '
                      '--format "{{json .}}"')


def test_local_windows_format_round_trips_through_msvcrt_parsing(monkeypatch):
    """The quoted template parses back to the exact Go template (the MSVCRT
    rules that docker.exe, a Go program, also follows)."""
    import subprocess
    from sshpilot.plugins.builtin.docker_manager import client as client_mod
    monkeypatch.setattr("sshpilot.plugins.api._windows", lambda: True)
    calls = []
    DockerClient(_local_runner(calls), "__local__", "docker").ps()
    assert calls[0].endswith(subprocess.list2cmdline([client_mod._PS_FORMAT]))


def test_local_windows_detect_runtime_uses_where(monkeypatch):
    monkeypatch.setattr("sshpilot.plugins.api._windows", lambda: True)
    calls = []
    client = DockerClient(_local_runner(calls, stdout="docker\r\n"),
                          "__local__")
    assert client.detect_runtime() == "docker"
    assert calls == ["where docker >nul 2>&1 && echo docker || "
                     "(where podman >nul 2>&1 && echo podman)"]


def test_local_windows_json_output_parses(monkeypatch):
    monkeypatch.setattr("sshpilot.plugins.api._windows", lambda: True)
    calls = []
    client = DockerClient(
        _local_runner(calls, stdout='{"ID":"a1","Names":"web"}\r\n'),
        "__local__", "docker")
    assert client.ps() == [{"ID": "a1", "Names": "web"}]


def _placeholder_shown(ph):
    return ph._revealer.get_reveal_child()


def _visible_rows(listbox):
    n = 0
    ch = listbox.get_first_child()
    while ch is not None:
        if ch.get_visible():
            n += 1
        ch = ch.get_next_sibling()
    return n


def test_filter_entries_on_images_volumes_networks_compose():
    """#1335: every list tab, not just Containers, has a filter entry."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    cases = [
        (page._on_images, page._images_search, page._images_list,
         page._images_placeholder,
         [{"Repository": "nginx", "Tag": "latest", "ID": "aaa111"},
          {"Repository": "postgres", "Tag": "16", "ID": "bbb222"},
          {"Repository": "redis", "Tag": "7", "ID": "ccc333"}],
         "postgres:16"),
        (page._on_volumes, page._volumes_search, page._volumes_list,
         page._volumes_placeholder,
         [{"Name": "pgdata", "Driver": "local"},
          {"Name": "cache", "Driver": "local"}],
         "PGDATA"),
        (page._on_networks, page._networks_search, page._networks_list,
         page._networks_placeholder,
         [{"Name": "bridge", "Driver": "bridge", "ID": "n1"},
          {"Name": "app_net", "Driver": "overlay", "ID": "n2"}],
         "overlay"),
        (page._on_compose, page._compose_search, page._compose_list,
         page._compose_placeholder,
         [{"Name": "shop", "Status": "running(2)", "ConfigFiles": "/a.yml"},
          {"Name": "blog", "Status": "exited(1)", "ConfigFiles": "/b.yml"}],
         "exited"),
    ]
    for on_rows, search, listbox, ph, rows, query in cases:
        search.set_text(query)
        on_rows(rows, None)  # a refresh keeps the active filter
        assert _visible_rows(listbox) == 1, query
        assert not _placeholder_shown(ph)
        search.set_text("no-such-thing")
        search.emit("search-changed")
        assert _visible_rows(listbox) == 0
        assert _placeholder_shown(ph)
        assert ph.get_title().startswith("No matching")
        search.set_text("")
        search.emit("search-changed")
        assert _visible_rows(listbox) == len(rows)
        assert not _placeholder_shown(ph)


# --- daemon socket (rootless / custom DOCKER_HOST) -------------------------

@pytest.mark.parametrize("value,expected", [
    ("", ""),
    ("  ", ""),
    (None, ""),
    ("/run/user/1000/docker.sock", "unix:///run/user/1000/docker.sock"),
    ("unix:///run/user/1000/docker.sock", "unix:///run/user/1000/docker.sock"),
    ("tcp://10.0.0.5:2375", "tcp://10.0.0.5:2375"),
])
def test_normalize_docker_host(value, expected):
    from sshpilot.plugins.builtin.docker_manager.client import normalize_docker_host
    assert normalize_docker_host(value) == expected


def test_docker_host_adds_flag_to_captured_and_interactive_commands():
    calls = []

    def run_command(nickname, command, *, timeout=None, input=None):
        calls.append(command)
        return FakeResult(stdout="")

    sock = "unix:///run/user/1000/docker.sock"
    client = DockerClient(run_command, "srv", "docker", docker_host=sock)
    client.ping()
    assert calls[-1] == f"docker -H {sock} ps -q"
    assert client.exec_shell_command("abc").startswith(f"docker -H {sock} exec -it ")

    sudo = DockerClient(run_command, "srv", "docker", use_sudo=True, docker_host=sock)
    sudo.ping()
    assert calls[-1] == f"sudo -n docker -H {sock} ps -q"

    podman = DockerClient(run_command, "srv", "podman", docker_host=sock)
    podman.ping()
    assert calls[-1] == f"podman --url {sock} ps -q"

    # A bare path is taken as a unix socket; no host keeps the plain runtime.
    DockerClient(run_command, "srv", docker_host="/tmp/d.sock").ping()
    assert calls[-1] == "docker -H unix:///tmp/d.sock ps -q"
    DockerClient(run_command, "srv").ping()
    assert calls[-1] == "docker ps -q"


def test_missing_socket_is_not_a_permission_error():
    text = ("failed to connect to the docker API at "
            "unix:///home/user/.docker/run/docker.sock; check if the path is "
            "correct and if the daemon is running: dial unix "
            "/home/user/.docker/run/docker.sock: connect: no such file or directory")
    assert DockerClient.is_missing_socket_error(text) is True
    assert DockerClient.is_permission_error(text) is False
    assert DockerClient.is_missing_socket_error(
        "dial unix /var/run/docker.sock: connect: permission denied") is False


def test_find_rootless_socket():
    seen = []

    def found(nickname, command, *, timeout=None):
        seen.append(command)
        return FakeResult(stdout="/run/user/1000/docker.sock\n")

    client = DockerClient(found, "srv")
    assert client.find_rootless_socket() == "unix:///run/user/1000/docker.sock"
    assert seen[-1].startswith("sh -c ")
    assert not seen[-1].startswith("sudo")

    def missing(nickname, command, *, timeout=None):
        return FakeResult(exit_code=1)

    assert DockerClient(missing, "srv").find_rootless_socket() is None


def _probe_page(settings, rc):
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    ctx = _sudo_ctx(settings)
    ctx.run_command = rc
    page = DockerConsolePage(ctx, initial_host="web")
    page._ensure_ssh_password = lambda nick: True
    page._run_async = lambda fn, done: done(fn(), None)
    page._finish_probe_and_refresh = lambda: None
    return page


_MISSING = ("dial unix /var/run/docker.sock: connect: no such file or directory")
_ROOTLESS = "unix:///run/user/1000/docker.sock"


def test_probe_detects_rootless_socket_instead_of_sudo():
    _gtk_or_skip()
    calls = []

    def rc(nick, command, *, timeout=None, input=None, **_kw):
        calls.append(command)
        if command.startswith("sh -c 'command -v"):
            return FakeResult(stdout="docker\n")
        if command.startswith("sh -c"):
            return FakeResult(stdout="/run/user/1000/docker.sock\n")
        if command == f"docker -H {_ROOTLESS} ps -q":
            return FakeResult()
        return FakeResult(exit_code=1, stderr=_MISSING)

    settings = {"runtime_mode:web": "docker"}
    page = _probe_page(settings, rc)
    page._on_host_changed()
    assert settings["docker_host_auto:web"] == _ROOTLESS
    assert not any(c.startswith("sudo") for c in calls)
    assert settings.get("sudo:web") is not True
    assert page._client().docker_host == _ROOTLESS


def test_quick_lookups_and_slow_commands_use_their_own_runner():
    ran = {"lookup": [], "own": []}

    def run_command(_nick, command, *, timeout=None):
        ran["own"].append(command)
        return FakeResult(stdout="{}")

    def lookup(_nick, command, *, timeout=None):
        ran["lookup"].append(command)
        return FakeResult(stdout="{}")

    run_command.lookup = lookup
    client = DockerClient(run_command, "srv")
    for quick in (client.detect_runtime, client.ping, client.ps, client.stats,
                  client.images, client.compose_ls, lambda: client.compose_ps("app")):
        quick()
    assert ran["own"] == [] and len(ran["lookup"]) == 7

    ran["lookup"].clear()
    for slow in (client.system_prune, client.system_df,
                 lambda: client.lifecycle("stop", "web"),
                 lambda: client.compose("app", "restart")):
        slow()
    assert ran["lookup"] == [] and len(ran["own"]) == 4


def test_probe_respects_user_socket_and_skips_detection():
    _gtk_or_skip()
    calls = []

    def rc(nick, command, *, timeout=None, input=None, **_kw):
        calls.append(command)
        return FakeResult(exit_code=1, stderr=_MISSING)

    settings = {"runtime_mode:web": "docker",
                "docker_host:web": "unix:///srv/docker.sock"}
    page = _probe_page(settings, rc)
    page._on_host_changed()
    assert calls == ["docker -H unix:///srv/docker.sock ps -q"]
    assert "docker_host_auto:web" not in settings


def test_settings_dialog_docker_host_row():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import DockerConsoleSettingsDialog

    seen = []
    dlg = DockerConsoleSettingsDialog(
        None, host_name="web", docker_host="unix:///srv/docker.sock",
        on_docker_host_changed=seen.append)
    assert dlg._docker_host_row.get_text() == "unix:///srv/docker.sock"
    dlg._docker_host_row.emit("apply")
    assert seen == ["unix:///srv/docker.sock"]


# --- Podman parity, crash display, compose services (2026-12 audit) --------

def test_podman_network_keys_are_mapped_to_docker_names():
    # Real `podman network ls --format '{{json .}}'` output: lower-case keys.
    out = ('{"name":"cprobe_default","id":"d7a0d95af27a1c203ad6ac6005c990a1",'
           '"driver":"bridge","network_interface":"podman1"}\n')
    client, _ = _recording_client(lambda c: FakeResult(stdout=out), runtime="podman")
    rows = client.networks()
    assert rows[0]["Name"] == "cprobe_default"
    assert rows[0]["Driver"] == "bridge"
    assert rows[0]["ID"] == "d7a0d95af27a"


def test_docker_network_keys_are_left_alone():
    out = '{"Name":"bridge","ID":"974c13133ce8","Driver":"bridge","Scope":"local"}\n'
    client, _ = _recording_client(lambda c: FakeResult(stdout=out))
    assert client.networks() == [
        {"Name": "bridge", "ID": "974c13133ce8", "Driver": "bridge", "Scope": "local"}]


def test_ps_template_carries_the_compose_project():
    assert '(.Label "com.docker.compose.project")' in client_mod._PS_FORMAT


def test_compose_ports_formats_publishers():
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    # Shape of `docker compose ps --format json` (also behind podman compose).
    web = {"Service": "web", "Publishers": [
        {"URL": "0.0.0.0", "TargetPort": 80, "PublishedPort": 18080, "Protocol": "tcp"},
        {"URL": "::", "TargetPort": 80, "PublishedPort": 18080, "Protocol": "tcp"},
        {"URL": "", "TargetPort": 443, "PublishedPort": 0, "Protocol": "tcp"},
    ]}
    assert w.compose_ports(web) == "18080→80/tcp"
    assert w.compose_ports({"Service": "worker", "Publishers": None}) == ""
    assert w.compose_ports({"Ports": "0.0.0.0:80->80/tcp"}) == "0.0.0.0:80->80/tcp"


@pytest.mark.parametrize("status, expected", [
    ("Exited (3) 4 minutes ago", ("exited", 3)),
    ("Exited (0) 2 days ago", ("exited", 0)),
    ("Restarting (1) 4 seconds ago", ("restarting", 1)),
    ("Up 2 minutes (healthy)", (None, None)),
    ("Created", (None, None)),
])
def test_exit_status_parses_ps_status(status, expected):
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    assert w.exit_status(status) == expected


@pytest.mark.parametrize("code, failed", [
    (None, False), (0, False), (130, False), (137, False), (143, False),
    (1, True), (3, True), (127, True), (255, True),
])
def test_failed_exit_codes(code, failed):
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    assert w.is_failed_exit(code) is failed


def test_container_condition_tells_crashes_from_stops():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.tab_containers import (
        ContainersTabMixin as M)

    assert M._container_condition({"Status": "Up 5 minutes"}) == "running"
    assert M._container_condition({"Status": "Up 5 minutes (Paused)"}) == "paused"
    assert M._container_condition({"Status": "Exited (0) 1 hour ago"}) == "stopped"
    assert M._container_condition({"Status": "Exited (3) 1 hour ago"}) == "failed"
    assert M._container_condition({"Status": "Restarting (3) 1 second ago"}) == "restarting"
    assert M._container_condition({"Status": "Created"}) == "stopped"


def test_containers_sorted_by_project_then_running_then_name():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.tab_containers import (
        ContainersTabMixin as M)

    rows = [
        {"Names": "solo", "Status": "Up 1 minute", "Project": ""},
        {"Names": "b-db", "Status": "Exited (0) 1 hour ago", "Project": "shop"},
        {"Names": "c-web", "Status": "Up 1 minute", "Project": "shop"},
        {"Names": "a-api", "Status": "Up 1 minute", "Project": "Blog"},
        {"Names": "old", "Status": "Exited (1) 1 hour ago", "Project": ""},
    ]
    assert [r["Names"] for r in M._sorted_containers(rows)] == [
        "a-api", "c-web", "b-db", "solo", "old"]

    # A group with nothing running goes after the groups that have a live one.
    rows = [
        {"Names": "x", "Status": "Exited (1) 1 hour ago", "Project": "dead"},
        {"Names": "tvh", "Status": "Up 2 days", "Project": ""},
    ]
    assert [r["Names"] for r in M._sorted_containers(rows)] == ["tvh", "x"]


def test_compose_missing_only_for_real_missing_compose():
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    banner = ('\x1b[4m>>>> Executing external compose provider '
              '"/usr/libexec/docker/cli-plugins/docker-compose". Please see '
              'podman-compose(1) for how to disable this message. <<<<\x1b[0m\n\n')
    socket_down = banner + (
        "Cannot connect to the Docker daemon at "
        "unix:///run/user/1000/podman/podman.sock. Is the docker daemon running?\n"
        "Error: executing /usr/libexec/docker/cli-plugins/docker-compose ls: exit status 1")
    assert not w.is_compose_missing(socket_down)
    assert w.is_compose_missing("docker: 'compose' is not a docker command.")
    assert w.is_compose_missing("docker: unknown command: docker compose")
    assert w.is_compose_missing("Error: looking up compose provider failed\n7 errors occurred:")
    # The banner is never the summary; a stopped Podman API service gets its own.
    summary = w.describe_docker_failure(socket_down)
    assert "podman.socket" in summary
    assert "Executing external" not in w.strip_ssh_noise(socket_down)


def test_details_dialog_state_rows_and_markup_safety():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager import dialogs

    data = {
        "Name": "/crasher", "Id": "0c57670c75051234",
        "Created": "2026-12-10T17:33:04.51376235+03:30",
        "RestartCount": 3,
        "HostConfig": {"RestartPolicy": {"Name": "on-failure", "MaximumRetryCount": 3}},
        "Config": {"Image": "alpine", "Cmd": ["sh", "-c", "a && b"],
                   "Labels": {"maintainer": "NGINX <docker-maint@nginx.com>"}},
        "State": {"Status": "exited", "Running": False, "ExitCode": 3,
                  "OOMKilled": True,
                  "StartedAt": "2026-12-10T17:33:14.593605281+03:30",
                  "FinishedAt": "2026-12-10T17:33:17.6+03:30"},
    }
    groups = dialogs.ContainerDetailsDialog._build_overview_groups(data)

    def rows(group):
        out = {}
        listbox = group
        stack = [listbox]
        while stack:
            node = stack.pop()
            if hasattr(node, "get_subtitle") and hasattr(node, "get_title"):
                out[node.get_title()] = node.get_subtitle()
            child = node.get_first_child()
            while child is not None:
                stack.append(child)
                child = child.get_next_sibling()
        return out

    general, state = rows(groups[0]), rows(groups[1])
    assert general["Restart policy"] == "on-failure, at most 3 retries"
    assert "T" not in general["Created"] and general["Created"].count(":") == 2
    assert state["Restarts"] == "3"
    assert state["Exit code"] == "3"
    assert state["Stopped by"] == "Out of memory"
    assert "Finished" in state
    labels = rows(groups[5])
    assert labels["maintainer"] == "NGINX <docker-maint@nginx.com>"


def test_local_time_handles_zero_and_garbage():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager import dialogs

    assert dialogs._local_time("0001-01-01T00:00:00Z") == ""
    assert dialogs._local_time("") == ""
    assert dialogs._local_time("not a date") == "not a date"


def test_container_row_has_more_actions_menu_and_crash_icon():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [
        {"Names": "crasher", "Image": "alpine", "ID": "c1",
         "Status": "Exited (3) 4 minutes ago", "Project": "cprobe"},
        {"Names": "web", "Image": "nginx", "ID": "w1",
         "Status": "Up 2 minutes", "Project": "cprobe"},
    ]
    page._sync_containers_list()
    first = page._containers_list.get_row_at_index(0)
    box = first.get_child()
    assert box._docker_cid == "c1"
    assert box._status_dot.get_tooltip_text() == "Exited with code 3"
    assert box._status_dot.has_css_class("error")
    assert box._more_menu.get_tooltip_text() == "More actions"
    for tip in ("Env", "Kill", "Pause", "Restart", "Remove"):
        with pytest.raises(AssertionError):
            _row_action(box, tip)
    # Details has its own info button (it opens the side panel).
    _row_action(box, "Details")
    header = first.get_header()
    assert header is not None
    from gi.repository import Gtk
    labels = [c.get_label() for c in _descendants(header) if isinstance(c, Gtk.Label)]
    assert "cprobe" in labels and "1 of 2 running" in labels
    assert page._containers_list.get_row_at_index(1).get_header() is None
    # A refresh that keeps the rows must keep working with headers present.
    page._containers[1]["Status"] = "Up 3 minutes"
    page._sync_containers_list()
    assert page._containers_list.get_row_at_index(0) is first


# --- stack logs, compose editing, networks, volumes, updates, bulk (2026-12) --

def test_compose_up_command_can_pull():
    client, _ = _recording_client(None)
    assert client.compose_up_command(["/s/compose.yaml"], "s", pull=True) == (
        "docker compose -p s -f /s/compose.yaml up -d --pull always")


def test_compose_logs_commands():
    client, calls = _recording_client(lambda c: FakeResult(stdout="web-1  | hi\n"))
    assert client.compose_logs_snapshot("my app", tail=50) == "web-1  | hi"
    assert calls[-1] == "docker compose -p 'my app' logs --no-color --tail 50"
    assert client.compose_logs_follow_command("s", tail=10, timestamps=True) == (
        "docker compose -p s logs -f --no-color -t --tail 10")
    assert client.compose_logs_follow_command("s", tail=10, interactive=True) == (
        "docker compose -p s logs -f --tail 10")


def test_compose_logs_snapshot_raises_on_failure():
    client, _ = _recording_client(lambda c: FakeResult(exit_code=1, stderr="no such project"))
    with pytest.raises(DockerError, match="no such project"):
        client.compose_logs_snapshot("x")


def _save_rig(responses=None):
    """A DockerClient whose host records (command, stdin) and answers like a
    real host: the draft script prints its temp path."""
    calls = []

    def run_command(nickname, command, *, timeout=None, input=None, **_k):
        calls.append((command, input))
        if "mktemp)" in command:
            return FakeResult(stdout="/tmp/tmp.Ab12")
        for marker, result in (responses or {}).items():
            if marker in command:
                return result
        return FakeResult()

    return run_command, calls


def test_save_compose_file_validates_a_private_draft_then_publishes():
    run_command, calls = _save_rig()
    client = DockerClient(run_command, "srv", "docker")
    client.save_compose_file("app", ["/srv/a.yaml", "/srv/b.yaml"], "/srv/b.yaml",
                             "services: {}\n")
    (draft_cmd, draft_in), (check_cmd, _), (publish_cmd, publish_in), (rm_cmd, _) = calls
    assert draft_cmd.startswith("sh -c ") and "mktemp" in draft_cmd
    assert draft_in == "services: {}\n"
    # The draft takes the edited file's place; the project folder is the
    # first file's, so relative paths and .env resolve as for the real file.
    assert check_cmd == ("docker compose -p app --project-directory /srv "
                         "-f /srv/a.yaml -f /tmp/tmp.Ab12 config -q")
    assert publish_cmd.endswith(" sh /tmp/tmp.Ab12 /srv/b.yaml")
    assert "mv -f" in publish_cmd and publish_in is None
    assert rm_cmd == "sh -c 'rm -f -- \"$1\"' sh /tmp/tmp.Ab12"


def test_save_compose_file_keeps_original_when_compose_rejects_draft():
    run_command, calls = _save_rig({" config -q": FakeResult(
        exit_code=15, stderr="failed to parse /tmp/tmp.Ab12: yaml: line 3")})
    client = DockerClient(run_command, "srv", "docker")
    with pytest.raises(DockerError) as info:
        client.save_compose_file("app", "/srv/a.yaml", "/srv/a.yaml", "bad")
    # The error names the file the user edits, not the temp draft.
    assert str(info.value) == "failed to parse /srv/a.yaml: yaml: line 3"
    assert not any("mv -f" in c for c, _i in calls)
    assert calls[-1][0] == "sh -c 'rm -f -- \"$1\"' sh /tmp/tmp.Ab12"


def test_save_compose_file_never_mixes_sudo_password_and_content():
    """Review P1: the password and the YAML were one stdin stream, so a
    sudo that needed no password let the password become the draft."""
    run_command, calls = _save_rig()
    client = DockerClient(run_command, "srv", "docker", use_sudo=True,
                          sudo_password="hunter2")
    client.save_compose_file("app", "/a/c.yaml", "/a/c.yaml", "x: 1\n")
    for command, stdin in calls:
        if stdin and "x: 1" in stdin:
            assert not command.startswith("sudo")  # content: unprivileged only
            assert "hunter2" not in stdin
        if command.startswith("sudo"):
            assert stdin in (None, "hunter2\n")  # the password and nothing else
    draft_cmd = calls[0][0]
    assert not draft_cmd.startswith("sudo")
    publish = next(c for c, _i in calls if "mv -f" in c)
    assert publish.startswith("sudo -S -p '' sh -c ")
    # The privileged script cannot read a stray password as data.
    assert "exec </dev/null" in publish


def test_save_compose_file_failed_publish_reports_and_cleans_up():
    run_command, calls = _save_rig({"mv -f": FakeResult(
        exit_code=1, stderr="cat: write error: No space left on device")})
    client = DockerClient(run_command, "srv", "docker")
    with pytest.raises(DockerError, match="No space left"):
        client.save_compose_file("app", "/a/c.yaml", "/a/c.yaml", "x: 1\n")
    assert calls[-1][0] == "sh -c 'rm -f -- \"$1\"' sh /tmp/tmp.Ab12"


_POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="runs the POSIX sh scripts")


def _sh(script, *args, stdin=None):
    return subprocess.run(["sh", "-c", script, "sh", *args], input=stdin,
                          capture_output=True, text=True, check=False)


@_POSIX_ONLY
def test_draft_script_creates_a_private_unique_file():
    first = _sh(DockerClient._DRAFT_SCRIPT, stdin="a: 1\n")
    second = _sh(DockerClient._DRAFT_SCRIPT, stdin="a: 2\n")
    try:
        assert first.returncode == 0 and second.returncode == 0
        p1, p2 = first.stdout, second.stdout
        assert p1 != p2
        assert open(p1).read() == "a: 1\n"
        assert oct(os.stat(p1).st_mode & 0o777) == "0o600"
    finally:
        for p in (first.stdout, second.stdout):
            if p:
                os.unlink(p)


@_POSIX_ONLY
def test_publish_script_replaces_atomically_and_keeps_mode(tmp_path):
    target = tmp_path / "compose.yaml"
    target.write_text("old\n")
    target.chmod(0o640)
    draft = tmp_path / "draft"
    draft.write_text("new\n")
    old_inode = target.stat().st_ino
    res = _sh(DockerClient._PUBLISH_SCRIPT, str(draft), str(target))
    assert res.returncode == 0, res.stderr
    assert target.read_text() == "new\n"
    assert oct(target.stat().st_mode & 0o777) == "0o640"
    assert target.stat().st_ino != old_inode  # renamed into place, not rewritten
    assert sorted(p.name for p in tmp_path.iterdir()) == ["compose.yaml", "draft"]


@_POSIX_ONLY
def test_publish_script_failure_leaves_original_intact(tmp_path):
    target = tmp_path / "compose.yaml"
    target.write_text("old\n")
    res = _sh(DockerClient._PUBLISH_SCRIPT, str(tmp_path / "missing-draft"), str(target))
    assert res.returncode != 0
    assert target.read_text() == "old\n"
    assert [p.name for p in tmp_path.iterdir()] == ["compose.yaml"]  # no temp left


@_POSIX_ONLY
def test_publish_script_updates_a_symlinks_target_and_keeps_the_link(tmp_path):
    real = tmp_path / "real.yaml"
    real.write_text("old\n")
    link = tmp_path / "compose.yaml"
    link.symlink_to(real)
    draft = tmp_path / "draft"
    draft.write_text("new\n")
    res = _sh(DockerClient._PUBLISH_SCRIPT, str(draft), str(link))
    assert res.returncode == 0, res.stderr
    assert link.is_symlink() and real.read_text() == "new\n"


@_POSIX_ONLY
def test_publish_script_ignores_planted_files_next_to_target(tmp_path):
    """Review P1: a predictable draft name next to the target could be a
    symlink to another file, which the old save truncated."""
    victim = tmp_path / "victim"
    victim.write_text("keep me\n")
    target = tmp_path / "compose.yaml"
    target.write_text("old\n")
    (tmp_path / "compose.yaml.sshpilot-draft").symlink_to(victim)
    draft = tmp_path / "draft"
    draft.write_text("new\n")
    res = _sh(DockerClient._PUBLISH_SCRIPT, str(draft), str(target))
    assert res.returncode == 0, res.stderr
    assert victim.read_text() == "keep me\n"
    assert target.read_text() == "new\n"


def test_network_connect_and_disconnect():
    client, calls = _recording_client(None)
    client.network_connect("my net", "c1")
    assert calls[-1] == "docker network connect 'my net' c1"
    client.network_disconnect("bridge", "c1")
    assert calls[-1] == "docker network disconnect bridge c1"
    failing, _ = _recording_client(lambda c: FakeResult(exit_code=1, stderr="not found"))
    with pytest.raises(DockerError, match="not found"):
        failing.network_connect("x", "c1")


def test_volume_list_parses_stat_output_and_sorts_dirs_first():
    out = ("regular file|12|1700000000|b.txt\n"
           "directory|4096|1700000000|conf\n"
           "symbolic link|7|1700000000|current\n"
           "regular empty file|0|1700000000|A empty\n"
           "regular file|5|1700000000|with|pipe\n")
    client, calls = _recording_client(lambda c: FakeResult(stdout=out))
    rows = client.volume_list("data vol", "/conf/../")
    assert calls[-1].startswith(
        "docker run --rm --network none -v 'data vol:/v:ro' "
        "docker.io/library/busybox:latest sh -c ")
    assert calls[-1].endswith(" sh /")
    assert [(r["name"], r["type"]) for r in rows] == [
        ("conf", "dir"), ("A empty", "file"), ("b.txt", "file"),
        ("current", "link"), ("with|pipe", "file")]
    assert rows[2]["size"] == 12


@pytest.mark.parametrize("raw, norm", [
    ("/", "/"), ("", "/"), ("a/b", "/a/b"), ("/a/../../etc", "/etc"),
    ("/a/./b/", "/a/b"),
])
def test_volume_path_cannot_leave_the_mount(raw, norm):
    assert DockerClient._volume_path(raw) == norm


def test_volume_shell_command():
    client, _ = _recording_client(None)
    assert client.volume_shell_command("db") == (
        "docker run --rm -it -v db:/volume -w /volume "
        "docker.io/library/busybox:latest sh")


def test_image_digests_uses_one_inspect():
    out = '{"ID":"sha256:abc","RepoTags":["nginx:alpine"],"RepoDigests":["nginx@sha256:1"]}\n'
    client, calls = _recording_client(lambda c: FakeResult(stdout=out))
    rows = client.image_digests(["abc", "def"])
    assert calls[-1].startswith("docker image inspect --format ")
    assert calls[-1].endswith(" abc def")
    assert rows[0]["RepoDigests"] == ["nginx@sha256:1"]
    assert client.image_digests([]) == []


@pytest.mark.parametrize("ref, parsed", [
    ("nginx", ("registry-1.docker.io", "library/nginx", "latest")),
    ("nginx:alpine", ("registry-1.docker.io", "library/nginx", "alpine")),
    ("docker.io/library/nginx:alpine", ("registry-1.docker.io", "library/nginx", "alpine")),
    ("akshaykannan/tvh-proxy:latest", ("registry-1.docker.io", "akshaykannan/tvh-proxy", "latest")),
    ("ghcr.io/org/app:1.2", ("ghcr.io", "org/app", "1.2")),
    ("registry.local:5000/team/app", ("registry.local:5000", "team/app", "latest")),
    ("localhost/off-deb:latest", None),
    ("localhost:5000/x:1", None),
    ("nginx@sha256:abc", None),
    ("<none>:<none>", None),
])
def test_registry_parse_reference(ref, parsed):
    from sshpilot.plugins.builtin.docker_manager import registry

    assert registry.parse_reference(ref) == parsed


@pytest.mark.parametrize("ref, parsed", [
    ("localhost:5000/fernhill/orders-sync:stable",
     ("localhost:5000", "fernhill/orders-sync", "stable")),
    ("localhost/off-deb", ("localhost", "off-deb", "latest")),
    ("nginx:alpine", ("registry-1.docker.io", "library/nginx", "alpine")),
    ("nginx@sha256:abc", None),
    ("<none>:<none>", None),
])
def test_registry_normalize_reference_keeps_local_registries(ref, parsed):
    from sshpilot.plugins.builtin.docker_manager import registry

    assert registry.normalize_reference(ref) == parsed


@pytest.mark.parametrize("repo, tag", [
    ("localhost:5000/fernhill/orders-sync", "stable"),  # a registry on the server
    ("localhost:5000/fernhill/orders-sync", "1.0"),     # same ID, other tag
    ("localhost/off-deb", "latest"),                     # Podman's local build
])
def test_used_by_counts_images_from_local_registries(repo, tag):
    """Sam 2026-12-14: an image from localhost:5000 read "Unused" while a
    running container used it, under both of its tags."""
    import types
    from sshpilot.plugins.builtin.docker_manager.tab_images import ImagesTabMixin

    sync = "localhost:5000/fernhill/orders-sync"
    images = [
        {"Repository": sync, "Tag": "stable", "ID": "4d6637190d0c"},
        {"Repository": sync, "Tag": "1.0", "ID": "4d6637190d0c"},
        {"Repository": sync, "Tag": "0.9", "ID": "0a0a0a0a0a0a"},
        {"Repository": "localhost/off-deb", "Tag": "latest", "ID": "bbbbbbbbbbbb"},
    ]
    page = types.SimpleNamespace(_cached_images=images, _usage_rows=[
        {"ID": "c1", "Image": f"{sync}:stable", "State": "running"},
        {"ID": "c2", "Image": "localhost/off-deb:latest", "State": "running"}])
    img = next(i for i in images if i["Repository"] == repo and i["Tag"] == tag)
    assert ImagesTabMixin._image_usage(page, img) == ("inuse", "1 container")
    # An older tag with another ID is not in use.
    old = images[2]
    assert ImagesTabMixin._image_usage(page, old)[0] == "unused"


def _fake_registry(digest, *, needs_token=True):
    calls = []

    def request(method, url, headers):
        calls.append((method, url, dict(headers)))
        if url.startswith("https://auth.example/token"):
            return 200, {}, b'{"token": "T"}'
        if needs_token and headers.get("Authorization") != "Bearer T":
            return 401, {"www-authenticate":
                         'Bearer realm="https://auth.example/token",'
                         'service="reg",scope="repository:library/nginx:pull"'}, b""
        return 200, {"docker-content-digest": digest}, b""

    return request, calls


def test_registry_check_up_to_date_and_update():
    from sshpilot.plugins.builtin.docker_manager import registry

    request, calls = _fake_registry("sha256:new")
    assert registry.check("nginx:alpine", ["nginx@sha256:old"], request) == registry.UPDATE
    # HEAD, token, HEAD with the token — never a GET of the manifest itself.
    assert [c[0] for c in calls] == ["HEAD", "GET", "HEAD"]
    assert calls[0][1] == "https://registry-1.docker.io/v2/library/nginx/manifests/alpine"
    assert "scope=repository%3Alibrary%2Fnginx%3Apull" in calls[1][1]

    request, _ = _fake_registry("sha256:old", needs_token=False)
    assert registry.check(
        "nginx:alpine", ["docker.io/library/nginx@sha256:x", "nginx@sha256:old"],
        request) == registry.UP_TO_DATE


def test_registry_check_unknown_never_claims_an_update():
    from sshpilot.plugins.builtin.docker_manager import registry

    def denied(method, url, headers):
        return 401, {"www-authenticate": 'Basic realm="private"'}, b""

    def offline(method, url, headers):
        raise OSError("no network")

    assert registry.check("nginx", ["nginx@sha256:a"], denied) == registry.UNKNOWN
    assert registry.check("nginx", ["nginx@sha256:a"], offline) == registry.UNKNOWN
    assert registry.check("myapp:dev", [], offline) == registry.UNKNOWN  # built locally


def test_readable_status_drops_podman_zero_time():
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    assert w.readable_status("Exited (0) 292 years ago") == "Exited (0)"
    assert w.readable_status("Exited (3) 4 minutes ago") == "Exited (3) 4 minutes ago"
    assert w.readable_status("Up 2 years") == "Up 2 years"


def test_bulk_selection_tracks_checked_rows():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    ran = []
    bulk = w.BulkSelection([("Stop", ran.append, False)])
    assert not bulk.bar.get_revealed()
    a, b = bulk.check_for("a"), bulk.check_for("b")
    assert not a.get_visible()
    bulk.toggle.set_active(True)
    assert a.get_visible() and bulk.bar.get_revealed()
    a.set_active(True)
    b.set_active(True)
    assert bulk.keys == ["a", "b"]
    bulk.retain(["b"])  # "a" disappeared on refresh
    assert bulk.keys == ["b"]
    bulk._buttons[0].emit("clicked")
    assert ran == [["b"]]
    bulk.toggle.set_active(False)
    assert bulk.keys == [] and not b.get_active()


def test_bulk_run_reports_failures_once():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._run_async = lambda fn, done: done(fn(), None)
    toasts, refreshed = [], []
    page._toast = toasts.append

    def action(key):
        return FakeResult(exit_code=1, stderr="Error: busy") if key == "b" else FakeResult()

    page._bulk_run(["a", "b", "c"], action, lambda: refreshed.append(1),
                   page._containers_bulk)
    assert toasts == ["1 of 3 failed: Error: busy"]
    assert refreshed == [1]


def test_container_row_shows_update_badge_after_check():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager import registry
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [{"Names": "web", "Image": "nginx:alpine", "ID": "w1",
                         "Status": "Up 2 minutes", "Project": "shop"}]
    page._sync_containers_list()
    box = page._containers_list.get_row_at_index(0).get_child()

    from gi.repository import Gtk

    def labels(widget):
        return [c.get_label() for c in _descendants(widget) if isinstance(c, Gtk.Label)]

    assert "Update available" not in labels(box)
    page._image_updates = {("registry-1.docker.io", "library/nginx", "latest"): "update",
                           registry.parse_reference("docker.io/library/nginx:alpine"): "update"}
    page._sync_containers_list()
    box = page._containers_list.get_row_at_index(0).get_child()
    assert "Update available" in labels(box)
    assert page._project_has_updates("shop")
    assert not page._project_has_updates("other")


def test_volume_browser_dialog_navigates():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import VolumeBrowserDialog

    listed = []

    def list_dir(path, done):
        listed.append(path)
        done([{"name": "conf", "type": "dir", "size": 0, "mtime": 0},
              {"name": "a.txt", "type": "file", "size": 3, "mtime": 0}], None)

    read = []
    dlg = VolumeBrowserDialog(None, "data", list_dir=list_dir,
                              read_file=lambda p, done: read.append(p),
                              open_shell=lambda: None)
    assert listed == ["/"]
    first = dlg.listbox.get_row_at_index(0)
    dlg._on_row_activated(dlg.listbox, first)
    assert listed == ["/", "/conf"]
    dlg._on_row_activated(dlg.listbox, dlg.listbox.get_row_at_index(1))
    assert read == ["/conf/a.txt"]
    dlg._up_btn.emit("clicked")
    assert listed[-1] == "/"
    dlg.close()


def test_networks_dialog_reverts_switch_on_failure():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import ContainerNetworksDialog

    calls = []

    def toggle(net, attach, done):
        calls.append((net, attach))
        done("Error: cannot disconnect" if net == "bridge" else None)

    from gi.repository import GLib

    def settle():
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)

    dlg = ContainerNetworksDialog(None, "web", ["bridge", "backend"], ["bridge"], toggle)
    dlg.switches["backend"].set_active(True)
    settle()
    assert dlg.switches["backend"].get_active()
    assert dlg.switches["backend"].get_sensitive()
    dlg.switches["bridge"].set_active(False)
    settle()
    assert dlg.switches["bridge"].get_active()  # put back after the failure
    assert calls == [("backend", True), ("bridge", False)]
    dlg.close()


def test_compose_file_dialog_keeps_draft_on_error():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import ComposeFileDialog

    saved = []

    def on_save(text, deploy, done):
        saved.append((text, deploy))
        done("services.web.image must be a string" if len(saved) == 1 else None)

    dlg = ComposeFileDialog(None, "/srv/compose.yaml", "services: {}\n", on_save)
    dlg._view.get_buffer().set_text("services: {web: {image: 1}}\n")
    dlg._save(False)
    assert dlg._banner.get_revealed()
    assert dlg.text() == "services: {web: {image: 1}}\n"
    dlg._save(True)
    assert saved[-1] == ("services: {web: {image: 1}}\n", True)

    readonly = ComposeFileDialog(None, "/x.yaml", "a: 1", None)
    assert not readonly._view.get_editable()
    readonly.close()


@pytest.mark.parametrize("runtime", [{"example": {"com": "docker"}}, ["podman"], "docker; id", "", None])
def test_unknown_runtime_value_falls_back_to_docker(runtime):
    # ANT-2026-30HDVR77: a runtime read back as a dict was pasted unquoted at
    # the front of every command line.
    client, _calls = _recording_client(None, runtime=runtime)
    assert client.stats_stream_command().startswith("docker stats")
    assert client.pull_command("alpine").startswith("docker pull")


# --- issues found by a simulated user (Docker Console, 2026-12-13) ----------

def test_restarting_follow_replaces_the_shown_log_instead_of_appending(monkeypatch):
    """Load (or a new Tail) while Follow is on restarts ``logs -f --tail N``,
    which replays the history. It used to be appended to what was shown, so
    every line appeared twice and Save wrote a doubled file."""
    from collections import deque
    from sshpilot.plugins.builtin.docker_manager import tab_logs

    log = [f"line {i}" for i in range(1, 402)]

    class _Flag:
        def __init__(self, on=False):
            self.on = on

        def get_active(self):
            return self.on

        def set_active(self, on):
            self.on = on

    class _Buffer:
        text = ""

        def set_text(self, text, _n):
            self.text = text

        def get_bounds(self):
            return (0, 0)

        def remove_tag(self, *_a):
            pass

    class Probe(tab_logs.LogsTabMixin):
        def __init__(self):
            self._logs_lines = deque(maxlen=2000)
            self._logs_raw = ""
            self._logs_stream = None
            self._logs_stream_gen = 0
            self._logs_pending_lines = []
            self._logs_flush_source = None
            self._logs_follow = _Flag(True)
            self._tail_spin = types.SimpleNamespace(get_value=lambda: self.tail)
            self.tail = 200
            self._ts_switch = _Flag()
            self._logs_buffer = _Buffer()
            self._logs_match_label = types.SimpleNamespace(set_text=lambda _t: None)
            self._logs_search = types.SimpleNamespace(get_text=lambda: "")
            self._logs_errors_only = _Flag()
            self._logs_highlight_mode = _Flag()
            self._logs_case = _Flag()
            self._logs_autoscroll = _Flag()
            self._logs_match_index = -1
            self._logs_tag_match = self._logs_tag_current = None
            self.ctx = types.SimpleNamespace(settings={})
            self._selected_cid = "orders-sync"
            self._logs_project = None

        def _client(self):
            return types.SimpleNamespace(
                _password_mode=False,
                logs_follow_stream_command=lambda cid, tail, timestamps: str(tail))

        def _current_nickname(self):
            return "docker02"

        def _start_command_stream(self, _nick, cmd, on_line, on_done, input):
            for line in log[-int(cmd):]:   # the stream replays its tail first
                on_line(line)
            return types.SimpleNamespace(stop=lambda: None)

    monkeypatch.setattr(tab_logs, "GLib", types.SimpleNamespace(
        idle_add=lambda *_a: 1, source_remove=lambda _s: None))
    page = Probe()
    page._start_logs_follow()
    page._flush_pending_log_lines()
    assert list(page._logs_lines) == log[-200:]
    page.tail = 5000
    page._reload_logs()                 # Load with Follow on
    page._flush_pending_log_lines()
    assert list(page._logs_lines) == log
    page._reload_logs()                 # and again
    page._flush_pending_log_lines()
    assert page._logs_buffer.text.split("\n") == log


@pytest.mark.parametrize("ref,local", [
    ("localhost:5000/fernhill/orders-sync:stable", True),
    ("127.0.0.1:5000/app:1", True),
    ("[::1]:5000/app", True),
    ("localhost/built:1", False),          # Podman's local build, no registry
    ("registry.example:5000/app:1", False),
    ("nginx:alpine", False),
    ("<none>:<none>", False),
])
def test_server_local_registry_refs(ref, local):
    from sshpilot.plugins.builtin.docker_manager import registry

    assert registry.is_server_local_registry(ref) is local


def test_describe_docker_failure_reports_a_failed_pull_not_its_progress_line():
    """Podman prints "Trying to pull …" before the error: as the summary it
    read as "still loading" while the pull had failed."""
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    podman = ("Trying to pull docker.io/library/busybox:latest...\n"
              "Error: initializing source docker://busybox:latest: pinging container "
              "registry registry-1.docker.io: dial tcp: lookup registry-1.docker.io "
              "on 10.89.0.1:53: no such host")
    docker = ("Unable to find image 'busybox:latest' locally\n"
              "docker: Error response from daemon: Get \"https://registry-1.docker.io/v2/\": "
              "dial tcp: lookup registry-1.docker.io: no such host.")
    for raw in (podman, docker):
        text = w.describe_docker_failure(raw)
        assert text.startswith("Could not download the image: ")
        assert "no such host" in text and "Trying to pull" not in text
    assert w.describe_docker_failure("noise\nError: no such container: x") == \
        "Error: no such container: x"


def test_details_overview_shows_network_addresses():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.dialogs import _network_addresses

    assert _network_addresses({"IPAddress": "10.77.208.2", "IPPrefixLen": 24}) == \
        "10.77.208.2/24"
    assert _network_addresses({"IPAddress": "172.18.0.3", "IPPrefixLen": 16,
                               "GlobalIPv6Address": "fd00::3",
                               "GlobalIPv6PrefixLen": 64}) == "172.18.0.3/16, fd00::3/64"
    assert _network_addresses({"IPAddress": ""}) == ""   # stopped / host network
    assert _network_addresses(None) == ""


def test_detect_runtime_tells_a_connection_failure_from_no_runtime():
    """A timed-out or refused connection made the console say "Neither Docker
    nor Podman found"; the probe itself only ever exits 0 or 1."""
    def runner(result):
        return lambda *_a, **_k: result

    timed_out = DockerClient(runner(FakeResult(exit_code=-1, stderr="Command timed out")), "h")
    assert timed_out.detect_runtime() is None
    assert timed_out.detect_error == "Command timed out"
    neither = DockerClient(runner(FakeResult(exit_code=1)), "h")
    assert neither.detect_runtime() is None and neither.detect_error is None
    found = DockerClient(runner(FakeResult(stdout="podman\n")), "h")
    assert found.detect_runtime() == "podman" and found.detect_error is None


# --- redesigned console: helpers, filter pills, inline stats, disk chip ----

def test_uptime_and_status_pill_helpers():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    assert w.uptime_text("Up 3 days (healthy)") == "3 days"
    assert w.uptime_text("Exited (0) 2 hours ago") == "2 hours ago"
    assert w.uptime_text("Restarting (1) 12 seconds ago") == "exit 1, 12 seconds ago"
    assert w.status_pill("failed", "Exited (3) 1 minute ago") == ("Exited 3", "error")
    assert w.status_pill("stopped", "Exited (0) 1 minute ago") == ("Exited 0", "stopped")
    assert w.status_pill("running", "Up 1 minute (unhealthy)") == ("Unhealthy", "error")
    assert w.container_category("restarting", "Restarting (1) now") == "problem"
    assert w.container_category("running", "Up 2 min (unhealthy)") == "problem"
    assert w.container_category("paused", "Up 2 min (Paused)") == "running"
    assert w.container_category("stopped", "Exited (0) 1 min ago") == "stopped"
    assert w.parse_size("6.4GB") == 6.4e9
    assert w.parse_size("2MiB") == 2 * 1024 ** 2
    assert w.parse_size("3.1GB (48%)") == 3.1e9
    assert w.parse_size("n/a") == 0
    assert w.format_size(12.4e9) == "12.4 GB"
    assert w.mem_used("210MiB / 7.6GiB") == "210 MiB"
    assert w.exposed_ports("5432/tcp, 0.0.0.0:80->80/tcp") == ["5432"]
    assert w.parse_percent("12.80%") == 12.8


def _three_containers(page):
    page._containers = page._sorted_containers([
        {"Names": "web", "Image": "nginx", "ID": "a1" * 6,
         "Status": "Up 2 minutes", "Ports": "0.0.0.0:8080->80/tcp"},
        {"Names": "worker", "Image": "busybox", "ID": "b2" * 6,
         "Status": "Restarting (1) 3 seconds ago"},
        {"Names": "old", "Image": "redis", "ID": "c3" * 6,
         "Status": "Exited (0) 2 days ago"},
    ])
    page._sync_containers_list()


def test_filter_pills_count_and_filter_rows():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    _three_containers(page)
    labels = {k: b.get_label() for k, b in page._filter_buttons.items()}
    assert labels == {"all": "All  3", "running": "Running  1",
                      "problem": "Problems  1", "stopped": "Stopped  1"}

    def visible():
        from sshpilot.plugins.builtin.docker_manager import widgets as w
        return [r.get_child()._docker_name
                for r in w.listbox_rows(page._containers_list) if r.get_visible()]

    page._filter_buttons["problem"].set_active(True)
    assert visible() == ["worker"]
    page._filter_buttons["stopped"].set_active(True)
    assert visible() == ["old"]
    page._filter_buttons["all"].set_active(True)
    assert sorted(visible()) == ["old", "web", "worker"]
    # The crash loop gets the banner, with a shortcut to its logs.
    assert page._problem_banner.get_revealed()
    assert "worker keeps restarting" in page._problem_banner.get_title()
    assert page._problem_cid == ("b2" * 6, "worker")


def test_stats_fill_inline_meters_on_running_rows():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    _three_containers(page)
    page._on_stats([{"ID": "a1" * 6, "Name": "web", "CPUPerc": "91.50%",
                     "MemUsage": "64MiB / 2GiB", "MemPerc": "3.13%"}],
                   None, page._load_gen)
    rows = {r.get_child()._docker_name: r.get_child()
            for r in page._containers_list}
    web = rows["web"]
    assert web._cpu_meter._value.get_label() == "91.5%"
    assert web._cpu_meter._bar.has_css_class("hot")
    assert web._mem_meter._value.get_label() == "64 MiB"
    # Stopped containers show a dash, not stale numbers.
    assert rows["old"]._cpu_meter._value.get_label() == "—"


def test_disk_chip_sums_system_df():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._on_disk([
        {"Type": "Images", "Size": "6GB", "Reclaimable": "2GB (33%)"},
        {"Type": "Containers", "Size": "1GB", "Reclaimable": "0B"},
        {"Type": "Local Volumes", "Size": "2GB", "Reclaimable": "1GB"},
        {"Type": "Build Cache", "Size": "1GB", "Reclaimable": "1GB"},
    ], None, page._load_gen)
    assert page._disk_btn.get_visible()
    assert page._disk_label.get_label() == "10.0 GB"
    assert "4.0 GB reclaimable" in page._disk_btn.get_tooltip_text()
    page._on_disk(None, RuntimeError("no df"), page._load_gen)
    assert not page._disk_btn.get_visible()


def test_system_df_and_ps_templates():
    from sshpilot.plugins.builtin.docker_manager import client as client_mod

    assert '"com.docker.compose.project.config_files"' in client_mod._PS_FORMAT
    calls = []

    class R:
        exit_code = 0
        stdout = '{"Type":"Images","Size":"1GB","Reclaimable":"0B"}'
        stderr = ""

    c = client_mod.DockerClient(lambda nick, cmd, **kw: calls.append(cmd) or R(), "h")
    assert c.system_df() == [{"Type": "Images", "Size": "1GB", "Reclaimable": "0B"}]
    assert calls[-1].startswith("docker system df --format ")


def test_stack_header_moves_when_search_hides_first_row():
    """Searching away a stack's first container moves its heading to the next
    visible row of the stack, and clearing the search moves it back."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = page._sorted_containers([
        {"Names": "api", "Image": "x", "ID": "a" * 12, "Status": "Up 1 minute",
         "Project": "shop"},
        {"Names": "db", "Image": "y", "ID": "b" * 12, "Status": "Up 1 minute",
         "Project": "shop"},
    ])
    page._sync_containers_list()
    first, second = (page._containers_list.get_row_at_index(i) for i in (0, 1))
    assert first.get_header() is not None and second.get_header() is None
    page._container_search.set_text("db")
    page._on_container_search(page._container_search)
    assert second.get_header() is not None
    page._container_search.set_text("")
    page._on_container_search(page._container_search)
    assert first.get_header() is not None
    assert first.get_header()._summary.get_label() == "2 of 2 running"


def test_stats_failure_and_recreated_container_clear_meters():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    _three_containers(page)
    sample = {"ID": "a1" * 6, "Name": "web", "CPUPerc": "5%",
              "MemUsage": "1MiB / 1GiB", "MemPerc": "0.1%"}
    page._on_stats([sample], None, page._load_gen)
    # Same name, different id: the old sample must not be shown.
    assert page._stats_for("ffffffffffff", "web") is None
    assert page._stats_for("a1" * 6, "web") is sample
    page._on_stats(None, RuntimeError("stats failed"), page._load_gen)
    row = page._containers_list.get_row_at_index(0).get_child()
    assert row._cpu_meter._value.get_label() == "—"


def test_ports_beyond_two_stay_reachable():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [{"Names": "web", "Image": "nginx", "ID": "a" * 12,
                         "Status": "Up 1 minute",
                         "Ports": "0.0.0.0:8080->80/tcp, 0.0.0.0:8081->81/tcp, "
                                  "0.0.0.0:8082->82/tcp"}]
    page._sync_containers_list()
    from gi.repository import Gtk
    box = page._containers_list.get_row_at_index(0).get_child()._ports_box
    buttons = [c for c in _descendants(box) if isinstance(c, Gtk.MenuButton)]
    assert len(buttons) == 3 and buttons[-1].get_label() == "+1"
    labels = [c.get_label() for c in _descendants(buttons[-1].get_popover())
              if isinstance(c, Gtk.Label)]
    assert "Open 8082 → 82 in browser" in labels

    # Unpublished (exposed-only) ports beyond the chips are listed too.
    page._containers[0]["Ports"] = ("0.0.0.0:8080->80/tcp, 0.0.0.0:8081->81/tcp, "
                                    "0.0.0.0:8082->82/tcp, 9090/tcp")
    page._sync_containers_list()
    box = page._containers_list.get_row_at_index(0).get_child()._ports_box
    buttons = [c for c in _descendants(box) if isinstance(c, Gtk.MenuButton)]
    assert buttons[-1].get_label() == "+2"
    labels = [c.get_label() for c in _descendants(buttons[-1].get_popover())
              if isinstance(c, Gtk.Label)]
    assert "Open 8082 → 82 in tab" in labels
    assert any("9090" in label for label in labels)


def test_host_dot_settles_from_disk_probe():
    """The host dot leaves its loading state even when Containers isn't the
    visible section, because ``system df`` runs on every host load."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._set_host_state("")
    page._on_disk([], None, page._load_gen)
    assert page._host_dot.has_css_class("ok")
    page._set_host_state("")
    page._on_disk(None, RuntimeError("no system df"), page._load_gen)
    assert not page._host_dot.has_css_class("ok")
    assert not page._host_dot.has_css_class("bad")


def test_details_summary_health_and_inspect_page():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager import dialogs

    data = {"Name": "/api", "RestartCount": 3, "Created": "2026-01-01T00:00:00Z",
            "State": {"Status": "running", "Running": True,
                      "Health": {"Status": "unhealthy", "FailingStreak": 2,
                                 "Log": [{"End": "2026-01-02T00:00:00Z",
                                          "ExitCode": 1, "Output": "refused\n"}]}},
            "Config": {"Healthcheck": {"Test": ["CMD-SHELL", "curl -f localhost"]}},
            "NetworkSettings": {"Networks": {"shop_default": {"IPAddress": "10.0.0.2"}}}}
    assert dialogs.health_summary(data) == ("Unhealthy · 2 failures in a row", "error")
    assert dialogs.health_summary({"State": {}}) == ("No health check", "dim-label")
    titles = [g.get_title() for g in
              dialogs.ContainerDetailsDialog._build_overview_groups(data)]
    assert "Health check" in titles
    dlg = dialogs.ContainerDetailsDialog(None, "api", data, initial_page="raw")
    assert dlg._stack.get_visible_child_name() == "raw"
    labels = [c.get_label() for c in _descendants(dlg._view._build_summary(data))
              if hasattr(c, "get_label") and c.get_label()]
    assert "3" in labels and "shop_default" in labels
    dlg.destroy()


def test_cancelled_ssh_prompt_clears_previous_host():
    """Cancelling the SSH prompt for a new host leaves no rows, counts or
    crash-loop banner from the previous host on screen."""
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    _three_containers(page)
    assert page._problem_banner.get_revealed()
    page._ensure_ssh_password = lambda nick: False
    page._toast = lambda *a, **k: None
    page._on_host_changed()
    assert page._containers == []
    assert page._containers_list.get_row_at_index(0) is None
    assert not page._problem_banner.get_revealed()
    assert page._filter_buttons["problem"].get_label() == "Problems"
    assert page._host_dot.has_css_class("bad")


def test_udp_and_range_ports_stay_visible():
    from sshpilot.plugins.builtin.docker_manager import widgets as w

    assert w.other_ports("0.0.0.0:5353->53/udp, :::5353->53/udp") == [
        ("5353 → 53/udp", True)]
    assert w.other_ports("0.0.0.0:80->80/tcp, 5432/tcp") == [("5432", False)]
    assert w.other_ports("0.0.0.0:7000-7001->7000-7001/tcp") == [
        ("7000-7001 → 7000-7001/tcp", True)]
    _gtk_or_skip()
    from gi.repository import Gtk
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [{"Names": "dns", "Image": "coredns", "ID": "d" * 12,
                         "Status": "Up 1 minute", "Ports": "0.0.0.0:5353->53/udp"}]
    page._sync_containers_list()
    box = page._containers_list.get_row_at_index(0).get_child()._ports_box
    labels = [c.get_label() for c in _descendants(box) if isinstance(c, Gtk.Label)]
    assert "5353 → 53/udp" in labels and "—" not in labels


def test_stack_headers_use_one_pass_project_index():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    rows = []
    for i in range(30):
        rows.append({"Names": f"svc{i}", "Image": "x", "ID": f"{i:012d}",
                     "Status": "Up 1 minute" if i % 2 else "Exited (0) 1 minute ago",
                     "Project": f"p{i}", "ComposeFiles": f"/srv/p{i}/compose.yaml"})
    page._containers = page._sorted_containers(rows)
    calls = []
    real = page._container_project
    page._container_project = lambda c: calls.append(1) or real(c)
    page._sync_containers_list()
    # Linear in the number of containers, not containers × stacks.
    assert len(calls) < 30 * 8
    header = page._containers_list.get_row_at_index(0).get_header()
    assert header is not None
    assert page._project_files("p3") == ["/srv/p3/compose.yaml"]
    assert page._project_entry("p3")[:2] == [1, 1]


def test_host_dot_settles_from_any_section():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._set_host_state("")
    page._on_compose([], None)
    assert page._host_dot.has_css_class("ok")
    page._set_host_state("")
    page._on_images(None, RuntimeError("Cannot connect to the Docker daemon"))
    assert page._host_dot.has_css_class("bad")


def test_content_is_clamped_and_standalone_header_counts():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    assert page._content_clamp.get_maximum_size() == DockerConsolePage._CONTENT_WIDTH
    page._containers = page._sorted_containers([
        {"Names": "api", "Image": "x", "ID": "a" * 12, "Status": "Up 1 minute",
         "Project": "shop"},
        {"Names": "job", "Image": "y", "ID": "b" * 12,
         "Status": "Exited (0) 1 minute ago"},
    ])
    page._sync_containers_list()
    headers = [page._containers_list.get_row_at_index(i).get_header()
               for i in (0, 1)]
    assert headers[1]._summary.get_label() == "0 of 1 running"


def test_health_summary_unrun_and_stopped_checks():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager import dialogs

    configured = {"State": {"Health": {"Status": ""}},
                  "Config": {"Healthcheck": {"Test": ["CMD", "true"]}}}
    assert dialogs.health_summary(configured)[0] == "Waiting for first check"
    disabled = {"State": {}, "Config": {"Healthcheck": {"Test": ["NONE"]}}}
    assert dialogs.health_summary(disabled)[0] == "No health check"
    stopped = {"State": {"Health": {"Status": "stopped"}}}
    assert dialogs.health_summary(stopped) == ("Stopped", "dim-label")


def test_details_state_label_keeps_style_when_translated():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager import dialogs

    dlg = dialogs.ContainerDetailsDialog(
        None, "w", {"Name": "/w", "State": {"Status": "restarting",
                                            "Restarting": True}})
    from gi.repository import Gtk
    labels = [c for c in _descendants(dlg._stack) if isinstance(c, Gtk.Label)
              and c.get_label() == "Restarting"]
    assert labels and labels[0].has_css_class("warning")


def test_cached_image_repaint_does_not_touch_host_dot():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._set_host_state("bad")
    page._on_images([], None, from_host=False)
    assert page._host_dot.has_css_class("bad")


def _panel_page():
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    inspected = []

    class Client:
        def inspect(self, cid):
            inspected.append(cid)
            return {"Id": cid, "Name": "/web", "State": {"Status": "running",
                                                          "Running": True},
                    "Config": {"Env": ["A=1"]}}

    page._client = lambda: Client()
    page._run_async = lambda fn, done: done(fn(), None)
    _three_containers(page)
    return page, inspected


def test_row_click_opens_side_panel_with_inspect_pages():
    _gtk_or_skip()
    page, inspected = _panel_page()
    row = page._containers_list.get_row_at_index(0)
    page._containers_list.emit("row-activated", row)
    assert page._panel_revealer.get_reveal_child()
    assert page._panel_cid == "a1" * 6 and inspected == ["a1" * 6]
    assert page._panel_title.get_label() == "web"
    assert page._panel_view is not None
    assert page._panel_view._stack.get_visible_child_name() == "overview"
    assert page._containers_list.has_css_class("with-panel")
    # The column widens by the panel so the list keeps its width.
    assert page._content_clamp.get_maximum_size() > page._CONTENT_WIDTH
    page._close_container_panel()
    assert not page._panel_revealer.get_reveal_child()
    assert page._content_clamp.get_maximum_size() == page._CONTENT_WIDTH
    assert not page._containers_list.has_css_class("with-panel")


def test_info_button_and_double_click_open_side_panel():
    _gtk_or_skip()
    from gi.repository import Gtk
    page, inspected = _panel_page()
    # A single click only selects; a double-click activates the row.
    assert not page._containers_list.get_activate_on_single_click()
    row = page._containers_list.get_row_at_index(1)
    # GTK only activates activatable rows; the shared wrapper turns that off.
    assert row.get_activatable()
    page._containers_list.select_row(row)
    assert page._panel_cid is None
    info = [b for b in _descendants(row.get_child())
            if isinstance(b, Gtk.Button) and b.get_tooltip_text() == "Details"]
    assert len(info) == 1
    info[0].emit("clicked")
    cid = row.get_child()._docker_cid
    assert page._panel_revealer.get_reveal_child()
    assert page._panel_cid == cid and inspected == [cid]


def test_details_menu_items_open_panel_pages():
    _gtk_or_skip()
    page, _inspected = _panel_page()
    page._show_details("a1" * 6, "web", page="raw")
    assert page._panel_view._stack.get_visible_child_name() == "raw"
    page._show_details("a1" * 6, "web", page="env")
    assert page._panel_view._stack.get_visible_child_name() == "env"


def test_panel_follows_list_and_closes_when_container_goes():
    _gtk_or_skip()
    page, inspected = _panel_page()
    page._open_container_panel("a1" * 6, "web")
    # Same state: no new inspect.
    page._on_containers(list(page._containers), None, page._load_gen)
    assert len(inspected) == 1
    # State change: header and pages reload.
    rows = [dict(c) for c in page._containers]
    for c in rows:
        if c["ID"] == "a1" * 6:
            c["Status"] = "Exited (0) 1 second ago"
    page._on_containers(rows, None, page._load_gen)
    assert len(inspected) == 2
    labels = [c.get_label() for c in _descendants(page._panel_actions)
              if hasattr(c, "get_label") and c.get_label()]
    assert "Start" in labels and "Stop" not in labels
    # Gone: the panel closes.
    page._on_containers([c for c in rows if c["ID"] != "a1" * 6], None,
                        page._load_gen)
    assert page._panel_cid is None


def test_panel_sparkline_history_and_host_change():
    _gtk_or_skip()
    page, _inspected = _panel_page()
    page._open_container_panel("a1" * 6, "web")
    for cpu in ("1.0%", "5.0%", "3.0%"):
        page._on_stats([{"ID": "a1" * 6, "Name": "web", "CPUPerc": cpu,
                         "MemPerc": "2%", "MemUsage": "20MiB / 1GiB"}],
                       None, page._load_gen)
    assert [p[0] for p in page._panel_history()] == [1.0, 5.0, 3.0]
    assert page._panel_meters["cpu"][0].get_label() == "3.0%"
    assert page._panel_meters["mem"][0].get_label() == "20 MiB"
    page._ensure_ssh_password = lambda nick: False
    page._toast = lambda *a, **k: None
    page._on_host_changed()
    assert page._panel_cid is None and page._stats_history == {}


_USAGE = [
    {"ID": "c1", "Image": "nginx:latest", "State": "running",
     "Mounts": "pgdata", "Networks": "app_net"},
    {"ID": "c2", "Image": "postgres:16", "State": "exited",
     "Mounts": "pgdata,cache", "Networks": "app_net,bridge"},
    {"ID": "c3", "Image": "sha256:ccc333dddeee", "State": "running",
     "Mounts": [], "Networks": ["bridge"]},  # Podman-style lists
]
_IMAGES = [
    {"Repository": "nginx", "Tag": "latest", "ID": "aaa111bbb222", "Size": "48MB",
     "CreatedSince": "1 month ago"},
    {"Repository": "postgres", "Tag": "16", "ID": "bbb222ccc333", "Size": "438MB",
     "CreatedSince": "3 weeks ago"},
    {"Repository": "redis", "Tag": "7", "ID": "ccc333dddeee", "Size": "117MB",
     "CreatedSince": "5 months ago"},
    {"Repository": "node", "Tag": "20", "ID": "ddd444", "Size": "1.1GB",
     "CreatedSince": "2 months ago"},
    {"Repository": "<none>", "Tag": "<none>", "ID": "eee555", "Size": "402MB",
     "CreatedSince": "4 days ago"},
]


def _row_texts(listbox):
    from gi.repository import Gtk
    from sshpilot.plugins.builtin.docker_manager import widgets as w
    out = []
    for row in w.listbox_rows(listbox):
        out.append([c.get_label() for c in _descendants(row)
                    if isinstance(c, Gtk.Label) and c.get_label()])
    return out


def test_images_table_shows_usage_and_filters():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._on_images(_IMAGES, None)
    # Usage unknown yet: a dash, not a wrong "Unused".
    assert "—" in _row_texts(page._images_list)[0]
    page._on_usage(_USAGE, None)
    texts = _row_texts(page._images_list)
    assert "1 container" in texts[0]       # nginx, running
    assert "1 stopped" in texts[1]         # postgres, exited
    assert "1 container" in texts[2]       # redis, matched by image id
    assert "Unused" in texts[3]
    assert "Dangling" in texts[4]
    buttons = page._image_filter_buttons
    assert buttons["all"].get_label() == "All  5"
    assert buttons["inuse"].get_label() == "In use  3"
    assert buttons["unused"].get_label() == "Unused  2"
    buttons["unused"].set_active(True)
    assert _visible_rows(page._images_list) == 2
    buttons["updates"].set_active(True)
    assert _visible_rows(page._images_list) == 0
    buttons["all"].set_active(True)
    assert _visible_rows(page._images_list) == 5


def test_volumes_and_networks_used_by_columns():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._on_volumes([{"Name": "pgdata", "Driver": "local"},
                      {"Name": "cache", "Driver": "local"},
                      {"Name": "old", "Driver": "local"}], None)
    page._on_networks([{"Name": "bridge", "Driver": "bridge", "ID": "n1"},
                       {"Name": "app_net", "Driver": "bridge", "ID": "n2"},
                       {"Name": "spare", "Driver": "bridge", "ID": "n3"}], None)
    page._on_usage(_USAGE, None)
    vols = _row_texts(page._volumes_list)
    assert "2 containers" in vols[0] and "1 stopped" in vols[1] and "Unused" in vols[2]
    assert page._volume_filter_buttons["inuse"].get_label() == "In use  2"
    page._volume_filter_buttons["unused"].set_active(True)
    assert _visible_rows(page._volumes_list) == 1
    nets = _row_texts(page._networks_list)
    assert "Built-in" in nets[0] and "2 containers" in nets[0]
    assert "2 containers" in nets[1] and "Unused" in nets[2]


def test_usage_failure_and_basic_runtime_show_dashes():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._on_volumes([{"Name": "pgdata", "Driver": "local"}], None)
    # A runtime whose ps has no Mounts field: usage of volumes is unknown.
    page._on_usage([{"ID": "c1", "Image": "x", "State": "running"}], None)
    assert "—" in _row_texts(page._volumes_list)[0]
    page._on_usage(None, RuntimeError("ps failed"))
    assert page._usage_rows is None


def test_container_usage_falls_back_to_basic_template():
    from sshpilot.plugins.builtin.docker_manager import client as client_mod

    calls = []

    class R:
        def __init__(self, code, out=""):
            self.exit_code, self.stdout, self.stderr = code, out, "bad template"

    def run(nick, cmd, **kw):
        calls.append(cmd)
        if "Mounts" in cmd:
            return R(1)
        return R(0, '{"ID":"c1","Image":"x","State":"running"}')

    c = client_mod.DockerClient(run, "h")
    assert c.container_usage() == [{"ID": "c1", "Image": "x", "State": "running"}]
    assert "Mounts" in calls[0] and "Mounts" not in calls[1]


def test_host_switch_drops_cached_images():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._on_images(_IMAGES, None)
    page._ensure_ssh_password = lambda nick: False
    page._toast = lambda *a, **k: None
    page._on_host_changed()
    # A usage reply from the new host must not bring the old images back.
    page._on_usage(_USAGE, None)
    assert page._cached_images == []
    assert page._images_list.get_row_at_index(0) is None


def test_container_usage_asks_for_untruncated_mounts():
    from sshpilot.plugins.builtin.docker_manager import client as client_mod

    calls = []

    class R:
        exit_code, stdout, stderr = 0, "", ""

    client_mod.DockerClient(lambda n, cmd, **k: calls.append(cmd) or R(), "h"
                            ).container_usage()
    assert "--no-trunc" in calls[0]


def test_panel_reloads_on_health_only_change_and_escape_from_list():
    _gtk_or_skip()
    from gi.repository import Gdk
    page, inspected = _panel_page()
    page._open_container_panel("a1" * 6, "web")
    rows = [dict(c) for c in page._containers]
    for c in rows:
        if c["ID"] == "a1" * 6:
            c["Status"] = "Up 2 minutes (unhealthy)"
    page._on_containers(rows, None, page._load_gen)
    assert len(inspected) == 2
    assert page._panel_status.get_label() == page._containers_list \
        .get_row_at_index(0).get_child()._status_dot.get_label()
    # Escape is handled by the box holding both the list and the panel.
    outer = page._panel_revealer.get_parent()
    assert page._containers_list.is_ancestor(outer)
    from gi.repository import Gtk
    ctrls = outer.observe_controllers()
    assert any(isinstance(ctrls.get_item(i), Gtk.EventControllerKey)
               for i in range(ctrls.get_n_items()))
    page._on_panel_key(None, Gdk.KEY_Escape, 0, 0)
    assert page._panel_cid is None


# --- collapsible stacks and the stack filter (2026-12) ----------------------

def _stack_page(store=None):
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    store = {} if store is None else store
    ctx = _gtk_ctx()
    ctx.settings = types.SimpleNamespace(
        get=lambda k, d=None: store.get(k, d),
        set=lambda k, v: store.__setitem__(k, v))
    page = DockerConsolePage(ctx, initial_host="web")
    page._selected_nick = "web"
    page._containers = page._sorted_containers([
        {"Names": "api", "Image": "x", "ID": "a" * 12, "Status": "Up 1 minute",
         "Project": "shop"},
        {"Names": "db", "Image": "y", "ID": "b" * 12, "Status": "Exited (0) 1 hour ago",
         "Project": "shop"},
        {"Names": "proxy", "Image": "z", "ID": "c" * 12, "Status": "Up 1 minute",
         "Project": "edge"},
        {"Names": "lone", "Image": "z", "ID": "d" * 12, "Status": "Up 1 minute"},
    ])
    page._sync_containers_list()
    return page, store


def _rows_by_name(page):
    from sshpilot.plugins.builtin.docker_manager import widgets as w
    return {r.get_child()._docker_name: r for r in w.listbox_rows(page._containers_list)}


def test_collapsing_a_stack_keeps_its_heading_and_hides_its_rows():
    page, store = _stack_page()
    rows = _rows_by_name(page)
    header = rows["api"].get_header()
    assert header._expander.get_active()
    header._expander.set_active(False)  # the arrow folds the stack
    assert store["collapsed_stacks:web"] == ["shop"]
    # The first row stays, emptied, to carry the heading and its summary.
    assert rows["api"].get_visible() and not rows["api"].get_child().get_visible()
    assert not rows["api"].get_selectable() and not rows["api"].get_can_focus()
    assert not rows["db"].get_visible()
    assert rows["api"].get_header() is header
    assert header._summary.get_label() == "1 of 2 running"
    assert not header._expander.get_active()
    # Other stacks are untouched.
    assert rows["proxy"].get_child().get_visible()
    header._expander.set_active(True)
    assert store["collapsed_stacks:web"] == []
    assert rows["db"].get_visible() and rows["api"].get_child().get_visible()
    assert rows["api"].get_selectable()


def test_collapsed_stacks_are_remembered_per_host_and_search_opens_them():
    page, _store = _stack_page({"collapsed_stacks:web": ["shop", ""]})
    rows = _rows_by_name(page)
    assert not rows["db"].get_visible() and not rows["lone"].get_child().get_visible()
    page._container_search.set_text("db")
    page._on_container_search(page._container_search)
    assert rows["db"].get_visible() and rows["db"].get_child().get_visible()
    header = rows["db"].get_header()
    assert header._expander.get_active() and not header._expander.get_sensitive()
    page._container_search.set_text("")
    page._on_container_search(page._container_search)
    assert not rows["db"].get_visible()


def test_expand_and_collapse_all():
    page, store = _stack_page()
    assert page._stack_view_buttons.get_visible()
    page._set_all_stacks_collapsed(True)
    assert set(store["collapsed_stacks:web"]) == {"shop", "edge", ""}
    rows = _rows_by_name(page)
    # Only the emptied heading rows remain: no container content shows.
    assert not any(r.get_visible() and r.get_child().get_visible()
                   for r in rows.values())
    page._set_all_stacks_collapsed(False)
    assert store["collapsed_stacks:web"] == []
    assert all(r.get_visible() for r in rows.values())


def test_stack_filter_shows_one_stack_and_counts_it():
    page, _store = _stack_page()
    drop = page._stack_filter_drop
    assert drop.get_visible()
    labels = [page._stack_filter_model.get_string(i)
              for i in range(page._stack_filter_model.get_n_items())]
    assert labels == ["All Stacks", "edge", "shop", "Standalone"]
    drop.set_selected(labels.index("shop"))
    rows = _rows_by_name(page)
    assert {n for n, r in rows.items() if r.get_visible()} == {"api", "db"}
    assert page._filter_buttons["all"]._docker_count == 2
    assert page._filter_buttons["running"]._docker_count == 1
    drop.set_selected(labels.index("Standalone"))
    assert {n for n, r in rows.items() if r.get_visible()} == {"lone"}
    # A stack that goes away drops the filter instead of emptying the list.
    drop.set_selected(labels.index("edge"))
    page._containers = [c for c in page._containers if c.get("Project") != "edge"]
    page._sync_containers_list()
    assert page._stack_filter is None and drop.get_selected() == 0
    assert {n for n, r in _rows_by_name(page).items() if r.get_visible()} == {
        "api", "db", "lone"}


def test_stack_filter_hidden_without_stacks():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    page = DockerConsolePage(_gtk_ctx(), initial_host="web")
    page._containers = [{"Names": "lone", "Image": "z", "ID": "d" * 12,
                         "Status": "Up 1 minute"}]
    page._sync_containers_list()
    assert not page._stack_filter_drop.get_visible()
    assert not page._stack_view_buttons.get_visible()


# --- Toolbox / Distrobox containers ------------------------------------------

def test_ps_reads_the_toolbox_and_distrobox_labels():
    assert '(.Label "com.github.containers.toolbox")' in client_mod._PS_FORMAT
    assert '(.Label "manager")' in client_mod._PS_FORMAT


@pytest.mark.parametrize("row, kind", [
    ({"Manager": "distrobox"}, "distrobox"),
    ({"Manager": "apx"}, "distrobox"),
    # Distrobox also sets Toolbox's label on some containers: it wins.
    ({"Manager": "distrobox", "Toolbox": "true"}, "distrobox"),
    ({"Toolbox": "true"}, "toolbox"),
    ({"Manager": "", "Toolbox": ""}, ""),
    ({"Manager": "someone-else"}, ""),
    ({}, ""),
])
def test_environment_kind(row, kind):
    assert client_mod.environment_kind(row) == kind


def _sh_script(cmd):
    """The script of a ``sh -c <script>`` command line."""
    words = shlex.split(cmd)
    assert words[:2] == ["sh", "-c"] and len(words) == 3, cmd
    return words[2]


def test_toolbox_container_is_entered_with_toolbox():
    client, _ = _recording_client(None, runtime="podman")
    script = _sh_script(client.exec_shell_command(
        "abc123", environment="toolbox", name="fedora-toolbox-41"))
    assert "command -v toolbox" in script
    assert "exec toolbox enter fedora-toolbox-41" in script
    # Without the tool, the plain exec still opens a shell.
    assert "exec podman exec -it abc123 sh -c" in script


def test_distrobox_container_is_entered_with_distrobox_on_this_runtime():
    for runtime in ("podman", "docker"):
        client, _ = _recording_client(None, runtime=runtime)
        script = _sh_script(client.exec_shell_command(
            "abc123", environment="distrobox", name="my box"))
        assert (f"exec env DBX_CONTAINER_MANAGER={runtime} distrobox enter "
                "'my box'") in script
        assert f"exec {runtime} exec -it abc123 sh -c" in script


def test_enter_script_runs_the_tool_or_the_fallback(tmp_path):
    """Run the script with sh: the tool when it is on PATH, else the exec."""
    client, _ = _recording_client(None, runtime="podman")
    script = _sh_script(client.exec_shell_command(
        "abc123", environment="toolbox", name="box"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("toolbox", "podman"):
        path = bin_dir / tool
        path.write_text(f'#!/bin/sh\necho {tool} "$@"\n')
        path.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    out = subprocess.run(["sh", "-c", script], env=env, capture_output=True,
                         text=True, timeout=10).stdout
    assert out.strip() == "toolbox enter box"
    (bin_dir / "toolbox").unlink()
    out = subprocess.run(["sh", "-c", script], env=env, capture_output=True,
                         text=True, timeout=10).stdout
    assert out.startswith("podman exec -it abc123 sh -c ")


@pytest.mark.parametrize("setup", [
    lambda c: setattr(c, "use_sudo", True),
    lambda c: setattr(c, "docker_host", "ssh://other"),
    lambda c: setattr(c, "runtime", "docker"),  # Toolbox is Podman only
])
def test_toolbox_falls_back_to_exec_where_the_tool_cannot_reach(setup):
    client, _ = _recording_client(None, runtime="podman")
    setup(client)
    cmd = client.exec_shell_command("abc123", environment="toolbox", name="box")
    assert "toolbox" not in cmd
    assert " exec -it abc123 sh -c " in cmd


def test_other_containers_keep_the_plain_exec():
    client, _ = _recording_client(None, runtime="podman")
    assert client.exec_shell_command("c1", environment="", name="web") == (
        "podman exec -it c1 sh -c "
        "'command -v bash >/dev/null 2>&1 && exec bash || exec sh'"
    )


def _descendants(widget):
    child = widget.get_first_child()
    while child is not None:
        yield child
        yield from _descendants(child)
        child = child.get_next_sibling()


def test_environment_rows_are_labelled_searchable_and_entered():
    """A Toolbox or Distrobox container says so on its row, the search finds
    it by that name, and Open shell enters it with its own tool."""
    _gtk_or_skip()
    from gi.repository import Gtk
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    opened = []
    ctx = _gtk_ctx()
    ctx.open_command_terminal = lambda nick, cmd, **k: opened.append(cmd) or True
    page = DockerConsolePage(ctx, initial_host="web")
    page._containers = [
        {"Names": "dev", "Image": "debian", "ID": "d1", "Status": "Up 1 minute",
         "Manager": "distrobox", "Toolbox": ""},
        {"Names": "tb", "Image": "fedora-toolbox", "ID": "t1",
         "Status": "Up 1 minute", "Manager": "", "Toolbox": "true"},
        {"Names": "web", "Image": "nginx", "ID": "w1", "Status": "Up 1 minute",
         "Manager": "", "Toolbox": ""},
    ]
    page._render_containers()

    rows = {}
    for row in _descendants(page._containers_list):
        if isinstance(row, Gtk.ListBoxRow):
            box = row.get_child()
            name = getattr(box, "_docker_name", None)
            if name:
                rows[name] = row
    labels = {name: {w.get_label() for w in _descendants(row)
                     if isinstance(w, Gtk.Label)} for name, row in rows.items()}
    assert "Distrobox" in labels["dev"]
    assert "Toolbox" in labels["tb"]
    assert not {"Toolbox", "Distrobox"} & labels["web"]

    page._container_query = "distrobox"
    page._apply_container_filter()
    assert [n for n, r in rows.items() if r.get_visible()] == ["dev"]

    shell = next(b for b in _descendants(rows["dev"])
                 if isinstance(b, Gtk.Button) and b.get_tooltip_text() == "Open shell")
    shell.emit("clicked")
    assert len(opened) == 1
    assert "distrobox enter dev" in opened[0]


# --- a new stack from a folder or compose file (#1489) ----------------------
def _sh_client(calls=None, **kwargs):
    """A client whose commands really run, in this computer's shell."""
    def run(_nick, command, **kw):
        if calls is not None:
            calls.append(command)
        res = subprocess.run(["sh", "-c", command], capture_output=True, text=True,
                             input=kw.get("input"))
        return FakeResult(exit_code=res.returncode, stdout=res.stdout, stderr=res.stderr)

    return DockerClient(run, "h", **kwargs)


@pytest.fixture
def projects(tmp_path):
    root = tmp_path / "my projects"
    for name, files in {"app": ("docker-compose.yml", "compose.yaml",
                                "docker-compose.override.yml", "notes.txt"),
                        "it's": ("prod.yml",), "empty": ()}.items():
        (root / name).mkdir(parents=True)
        for f in files:
            (root / name / f).write_text("services: {}\n")
    return root


@pytest.fixture
def folder_client():
    """The listing this system uses: a shell script, or Python on Windows."""
    client = _sh_client()
    client._windows = os.name == "nt"
    return client


def test_compose_folder_marks_the_folders_with_a_compose_file(folder_client, projects):
    info = folder_client.compose_folder(str(projects))
    assert info["path"] == str(projects) and info["parent"] == str(projects.parent)
    assert [(e["name"], e["type"]) for e in info["entries"]] == [
        ("app", "stack"), ("empty", "dir"), ("it's", "dir")]
    assert info["files"] == [] and info["is_file"] is False


def test_compose_folder_uses_the_files_compose_would_find(folder_client, projects):
    app = projects / "app"
    info = folder_client.compose_folder(str(app))
    assert info["files"] == [str(app / "compose.yaml"),
                             str(app / "docker-compose.override.yml")]
    assert "notes.txt" not in [e["name"] for e in info["entries"]]


def test_compose_folder_takes_a_named_file_alone(folder_client, projects):
    path = projects / "it's" / "prod.yml"
    info = folder_client.compose_folder(str(path))
    assert info["files"] == [str(path)] and info["is_file"] is True
    assert info["path"] == str(path.parent)


@pytest.mark.skipif(os.name == "nt", reason="needs sh")
def test_compose_folder_home_and_missing(projects, monkeypatch):
    from sshpilot.plugins.builtin.docker_manager.client import FolderError

    monkeypatch.setenv("HOME", str(projects))
    client = _sh_client()
    assert client.compose_folder("")["path"] == str(projects)
    assert client.compose_folder("~/app")["path"] == str(projects / "app")
    with pytest.raises(FolderError):
        client.compose_folder(str(projects / "gone"))


def test_compose_folder_asks_sudo_only_for_a_folder_the_user_cannot_read():
    from sshpilot.plugins.builtin.docker_manager.client import FolderError

    client, calls = _recording_client(lambda c: FakeResult(exit_code=3))
    client.use_sudo = True
    with pytest.raises(FolderError):
        client.compose_folder("/root/app")
    assert [c.startswith("sudo") for c in calls] == [False, True]
    client, calls = _recording_client(
        lambda c: FakeResult(exit_code=255, stderr="lost"))
    client.use_sudo = True
    with pytest.raises(DockerError, match="lost"):
        client.compose_folder("/root/app")
    assert len(calls) == 1


def _new_stack_page(store, listing, services, terminals, monkeypatch):
    from sshpilot.plugins.builtin.docker_manager.page import DockerConsolePage

    ctx = _sudo_ctx(store)
    ctx.open_command_terminal = (
        lambda nick, cmd, **k: terminals.append((nick, cmd, k["title"])) or True)
    page = DockerConsolePage(ctx, initial_host="web")
    monkeypatch.setattr(page, "_run_async", lambda fn, done: done(*_result_of(fn)))
    monkeypatch.setattr(DockerClient, "compose_folder", lambda _self, p: listing(p))
    monkeypatch.setattr(DockerClient, "compose_services", lambda _self, files: services(files))
    return page


def _result_of(fn):
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001
        return None, exc


def test_new_stack_deploys_and_remembers_the_folder(monkeypatch):
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager import dialogs, tab_compose
    from sshpilot.plugins.builtin.docker_manager.client import FolderError

    def listing(path):
        if path == "/gone":
            raise FolderError(path)
        return {"path": path, "parent": "/srv", "is_file": False, "entries": [],
                "files": [] if path == "/srv" else [path + "/compose.yaml"]}

    def services(files):
        if files == ["/srv/broken/compose.yaml"]:
            raise DockerError("yaml: line 3: did not find expected key")
        if files == ["/srv/none/compose.yaml"]:
            return []
        return [{"name": n, "image": "img", "scale": s}
                for n, s in (("web", 1), ("db", 1), ("jobs", 0), ("many", 3))]

    opened = []

    class Dialog(dialogs.NewStackDialog):
        def present(self):
            opened.append(self)

    monkeypatch.setattr(tab_compose, "NewStackDialog", Dialog)
    store = {"recent_stacks:web": ["/srv/old", "/srv/app"]}
    terminals = []
    page = _new_stack_page(store, listing, services, terminals, monkeypatch)

    page._new_stack()
    dlg = opened[-1]
    assert not dlg._next_btn.get_sensitive()
    for bad in ("/gone", "/srv", "/srv/broken", "/srv/none"):
        dlg._path_row.set_text(bad)
        dlg._on_next_clicked()
        assert dlg._error.has_css_class("error") and dlg._next_btn.get_sensitive()
        assert dlg._pages.get_visible_child_name() == "path"
    assert terminals == [] and store["recent_stacks:web"] == ["/srv/old", "/srv/app"]

    dlg.recent_rows[1].emit("activated")
    assert not dlg._error.get_visible()
    dlg._options_row.set_text("--timeout 5")
    dlg._pull_switch.set_active(True)
    dlg._on_next_clicked()
    assert dlg._pages.get_visible_child_name() == "services"
    switches = dlg.service_switches
    assert {n: s.get_active() for n, s in switches.items()} == {
        "web": True, "db": True, "jobs": False, "many": True}
    for name in ("web", "db", "many"):
        switches[name].set_active(False)
    assert not dlg._deploy_btn.get_sensitive()  # nothing left to start
    for name in ("web", "many", "jobs"):
        switches[name].set_active(True)
    assert terminals == []
    dlg._on_deploy_clicked()
    assert terminals == [(
        "web", "docker compose -f /srv/app/compose.yaml up -d --pull always "
               "--scale db=0 --scale jobs=1 --timeout 5", "compose up: app")]
    assert store["recent_stacks:web"] == ["/srv/app", "/srv/old"]
    assert store["stacks_folder:web"] == "/srv"


def test_compose_folder_dialog_browses_and_picks():
    _gtk_or_skip()
    from sshpilot.plugins.builtin.docker_manager.client import FolderError
    from sshpilot.plugins.builtin.docker_manager.dialogs import ComposeFolderDialog

    def entry(folder, name, kind):
        return {"name": name, "path": f"{folder}/{name}", "type": kind}

    tree = {
        "": {"path": "/home/u", "parent": "/home", "files": [], "is_file": False,
             "entries": [entry("/home/u", "a & b", "stack")]},
        "/home/u/a & b": {
            "path": "/home/u/a & b", "parent": "/home/u", "is_file": False,
            "files": ["/home/u/a & b/compose.yaml"],
            "entries": [entry("/home/u/a & b", "compose.yaml", "file")]},
    }

    def list_dir(path, done):
        done(tree.get(path), None if path in tree else FolderError(path))

    picked = []
    # The remembered folder is gone: the home folder opens instead.
    dlg = ComposeFolderDialog(None, start="/gone", list_dir=list_dir,
                              on_pick=picked.append)
    assert dlg._path_label.get_label() == "/home/u"
    assert not dlg._choose_btn.get_sensitive()
    dlg._on_row_activated(dlg.listbox, dlg.listbox.get_row_at_index(0))
    assert dlg._choose_btn.get_sensitive()
    dlg._on_row_activated(dlg.listbox, dlg.listbox.get_row_at_index(0))
    assert picked == ["/home/u/a & b/compose.yaml"]


def test_compose_services_reads_the_scale_the_files_set(caplog):
    config = {"name": "app", "services": {
        "web": {"image": "nginx", "environment": {"PW": "hunter2"}},
        "off": {"build": {"context": "."}, "scale": 0},
        "none": {"image": "a", "deploy": {"replicas": 0}},
        "many": {"image": "b", "scale": 3}, "bare": None}}
    client, calls = _recording_client(
        lambda c: FakeResult(stdout=json.dumps(config, indent=2)))
    with caplog.at_level("DEBUG"):
        services = client.compose_services(["/srv/my app/compose.yaml"])
    assert calls == ["docker compose -f '/srv/my app/compose.yaml' config --format json"]
    assert [(s["name"], s["image"], s["scale"]) for s in services] == [
        ("web", "nginx", 1), ("off", "", 0), ("none", "a", 0), ("many", "b", 3),
        ("bare", "", 1)]
    assert "hunter2" not in caplog.text


def test_compose_services_does_not_log_what_it_cannot_read(caplog):
    client, _calls = _recording_client(
        lambda c: FakeResult(stdout='{"services": {"PW": "hunter2"'))
    with caplog.at_level("DEBUG"), pytest.raises(DockerError) as err:
        client.compose_services(["/a.yml"])
    assert "hunter2" not in caplog.text + str(err.value)


def test_compose_services_falls_back_to_names():
    client, calls = _recording_client(
        lambda c: FakeResult(stdout="web\ndb\n") if c.endswith("--services")
        else FakeResult(2, stderr="error: unrecognized arguments: --format json"))
    assert [(s["name"], s["scale"]) for s in client.compose_services(["/a.yml"])] == [
        ("web", 1), ("db", 1)]
    client, calls = _recording_client(lambda c: FakeResult(1, stderr="bad yaml"))
    with pytest.raises(DockerError, match="bad yaml"):
        client.compose_services(["/a.yml"])
    assert len(calls) == 1
