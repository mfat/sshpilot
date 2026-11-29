"""The forwarding rules OpenSSH opens for an edited connection (#1443).

The Port Forwarding page edits the host's own rules; these tests pin what
it learns about the others from OpenSSH's real answer (``ssh -G`` through
the daemon's draft evaluator): inherited rules and their blocks, included
files, Settings, ClearAllForwardings, and the own lines the list cannot
edit (port 0, Unix sockets).
"""
from __future__ import annotations

import shutil
import textwrap
from types import SimpleNamespace

import pytest

from sshpilot.api.models.connections import EvaluateSshConfigDraftRequest
from sshpilot.connection_dialog_forward_answer import (
    EffectiveForward,
    canonical_forward,
    forward_rule,
    read_forwards,
)

needs_ssh = pytest.mark.skipif(shutil.which("ssh") is None, reason="needs OpenSSH")


def _evaluate(tmp_path, text, host="production", overrides=()):
    from sshpilot.core.ssh_config_draft import DraftContext, evaluate_draft
    from tests.core.test_ssh_config_draft import _as_user_folder

    # Windows OpenSSH refuses an included file in pytest's folder ("Bad
    # permissions": its OWNER RIGHTS entry) as it would no user's own folder.
    _as_user_folder(tmp_path)
    text = textwrap.dedent(text)
    root = tmp_path / "config"
    root.write_text(text)
    evaluation = evaluate_draft(
        EvaluateSshConfigDraftRequest(text=text, host=host),
        DraftContext(str(root), isolated=True, overrides=tuple(overrides)),
        text,
    )
    assert evaluation.evaluated, evaluation.errors
    return read_forwards(evaluation, text, host)


def _summary(answer):
    return [(f.directive, f.origin, f.block, f.editable) for f in answer.forwards]


@pytest.mark.parametrize("keyword,authored,printed", [
    ("localforward", "8080 localhost:80", "8080 [localhost]:80"),
    ("localforward", ":8083 h:1", "[]:8083 [h]:1"),
    ("localforward", "*:8082 [::1]:80", "[*]:8082 [::1]:80"),
    ("localforward", "[::1]:8084 h:2", "[::1]:8084 [h]:2"),
    ("localforward", "/tmp/l.sock h:4", "/tmp/l.sock [h]:4"),
    ("remoteforward", "9000", "9000 [socks]:0"),
    ("remoteforward", "0 localhost:22", "0 [localhost]:22"),
    ("dynamicforward", "127.0.0.1:1081", "[127.0.0.1]:1081"),
])
def test_authored_and_ssh_g_spellings_compare_equal(keyword, authored, printed):
    assert canonical_forward(keyword, authored) == canonical_forward(keyword, printed)


def test_bare_and_empty_bind_differ():
    """"8080" leaves the bind to GatewayPorts; ":8080" is every interface."""
    assert canonical_forward("localforward", "8080 h:1") != canonical_forward(
        "localforward", ":8080 h:1"
    )


def test_no_answer_is_none():
    assert read_forwards(None, "", "h") is None
    rejected = SimpleNamespace(evaluated=False, errors=("x",), pending_exec=(), values=())
    assert read_forwards(rejected, "", "h") is None


@needs_ssh
def test_inherited_host_star_forward_is_named_with_its_block(tmp_path):
    """The issue's fixture: Host * adds a SOCKS listener the page must show."""
    answer = _evaluate(tmp_path, """\
        Host *
            DynamicForward 1080
            ExitOnForwardFailure yes

        Host production
            HostName 192.0.2.20
            LocalForward 8080 localhost:80
        """)
    assert _summary(answer) == [
        ("DynamicForward 1080", "block", "Host *", False),
        ("LocalForward 8080 localhost:80", "host", "Host production", True),
    ]
    assert [f.directive for f in answer.inherited] == ["DynamicForward 1080"]
    assert answer.kept == ()
    assert answer.inherited[0].line == 2
    assert not answer.cleared


@needs_ssh
def test_every_origin_is_told_apart(tmp_path):
    from tests.core.test_ssh_config_draft import _as_user_folder

    _as_user_folder(tmp_path)  # before the included file exists: it inherits
    extra = tmp_path / "extra.conf"
    extra.write_text("Host prod*\n    LocalForward 6000 inc:60\n")
    answer = _evaluate(tmp_path, f"""\
        DynamicForward 7000
        Include {extra}
        Host production
            LocalForward 8080 localhost:80
            RemoteForward 0 localhost:22
            LocalForward 8086 /tmp/r.sock
        Host other
            LocalForward 1 a:1
        Host prod*
            LocalForward 8080 localhost:80
            RemoteForward 0.0.0.0:9001 localhost:22
        """, overrides=("-o", "DynamicForward=5555"))
    by_directive = {f.directive: f for f in answer.forwards}
    # Settings ▸ SSH Options, the top of the file, an included file.
    assert by_directive["DynamicForward 5555"].origin == "forced"
    assert (by_directive["DynamicForward 7000"].origin, by_directive["DynamicForward 7000"].block) == ("block", "")
    assert by_directive["LocalForward 6000 [inc]:60"].origin == ""
    # The host's own lines the list cannot edit are "others" too.
    assert by_directive["RemoteForward 0 localhost:22"].origin == "host"
    assert not by_directive["RemoteForward 0 localhost:22"].editable
    assert not by_directive["LocalForward 8086 /tmp/r.sock"].editable
    # OpenSSH opens an identical rule once: the host's own line supplies it.
    assert by_directive["LocalForward 8080 localhost:80"].editable
    assert by_directive["RemoteForward 0.0.0.0:9001 localhost:22"].block == "Host prod*"
    # A block that does not apply adds nothing.
    assert "LocalForward 1 a:1" not in by_directive
    assert {f.directive for f in answer.kept} == {
        "RemoteForward 0 localhost:22", "LocalForward 8086 /tmp/r.sock",
    }
    assert all(f.origin != "host" for f in answer.inherited)
    # No phantom DynamicForward 8086 (ssh -G prints one for a socket destination).
    assert not any(f.keyword == "dynamicforward" and "8086" in f.value for f in answer.forwards)


@needs_ssh
def test_clear_all_forwardings_opens_nothing(tmp_path):
    answer = _evaluate(tmp_path, """\
        Host production
            LocalForward 8080 localhost:80
        Host *
            ClearAllForwardings yes
            DynamicForward 1080
        """)
    assert answer.cleared
    assert answer.forwards == ()


@pytest.mark.parametrize("item,rule", [
    (EffectiveForward("dynamicforward", "1080"),
     {"type": "dynamic", "listen_addr": "", "listen_port": 1080}),
    (EffectiveForward("localforward", "[*]:8082 [::1]:80"),
     {"type": "local", "listen_addr": "*", "listen_port": 8082,
      "remote_host": "::1", "remote_port": 80}),
    (EffectiveForward("remoteforward", "9000 [socks]:0"),
     {"type": "remote", "listen_addr": "", "listen_port": 9000, "socks": True}),
    (EffectiveForward("remoteforward", "0 localhost:22"), None),
    (EffectiveForward("localforward", "8086 /tmp/r.sock"), None),
])
def test_forward_rule_draws_tcp_forms_only(item, rule):
    assert forward_rule(item) == rule
