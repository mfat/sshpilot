"""Tests for the SSH command converter (sshpilot.command_converter)."""

from sshpilot.command_converter import parse_ssh_command


def test_bare_user_at_host():
    parsed = parse_ssh_command("user@host")
    assert parsed["host"] == "host"
    assert parsed["hostname"] == "host"
    assert parsed["username"] == "user"
    assert parsed["port"] == 22
    assert parsed["nickname"] == "host"


def test_full_command_with_proxy_jump_and_option():
    command = "ssh -J bastion -o Foo=bar user@host"
    parsed = parse_ssh_command(command)

    assert parsed["host"] == "host"
    assert parsed["username"] == "user"
    # -J maps to proxy_jump and -o Foo=bar goes to extra_ssh_config
    assert parsed["proxy_jump"] == ["bastion"]
    assert "Foo bar" in parsed["extra_ssh_config"]
    assert parsed["unparsed_args"] == []


def test_custom_port():
    parsed = parse_ssh_command("ssh -p 2222 root@192.168.8.1")
    assert parsed["host"] == "192.168.8.1"
    assert parsed["username"] == "root"
    assert parsed["port"] == 2222


def test_identity_file_sets_key_select_mode():
    parsed = parse_ssh_command("ssh -i ~/.ssh/id_ed25519 user@host")
    assert parsed["keyfile"] == "~/.ssh/id_ed25519"
    assert parsed["key_select_mode"] == 2


def test_x11_and_agent_forwarding():
    parsed = parse_ssh_command("ssh -X -A user@host")
    assert parsed["x11_forwarding"] is True
    assert parsed["forward_agent"] is True


def test_local_forward_rule():
    parsed = parse_ssh_command("ssh -L 8080:internal:80 user@host")
    rules = parsed["forwarding_rules"]
    assert len(rules) == 1
    rule = rules[0]
    assert rule["type"] == "local"
    assert rule["listen_port"] == 8080
    assert rule["remote_host"] == "internal"
    assert rule["remote_port"] == 80


def test_non_ssh_command_is_rejected():
    result = parse_ssh_command("scp file user@host:/tmp")
    assert "error" in result


def test_unparseable_returns_none():
    assert parse_ssh_command("") is None
    # 'ssh' with no host token cannot be turned into a connection
    assert parse_ssh_command("ssh -v") is None


def test_empty_bind_address_is_every_interface():
    # ":8080" listens on every interface, as "*:8080" does; a bare port is
    # left to GatewayPorts. Before, the empty form was not parsed into a rule.
    parsed = parse_ssh_command(
        "ssh -L :8080:localhost:80 -D :1080 -R :9000:localhost:9000 -D 1081 server"
    )
    rules = {rule["listen_port"]: rule for rule in parsed["forwarding_rules"]}
    assert {port: rule["type"] for port, rule in rules.items()} == {
        8080: "local", 1080: "dynamic", 9000: "remote", 1081: "dynamic",
    }
    assert [rules[port]["listen_addr"] for port in (8080, 1080, 9000)] == ["*"] * 3
    assert rules[1081]["listen_addr"] == ""


# -- read the command line the way ssh(1) does --------------------------------

def test_forward_agent_no_is_kept_as_an_explicit_no():
    # ANT-2026-9RF1YQW8: dropped, a wildcard ForwardAgent yes forwarded the agent.
    from sshpilot.command_converter import parse_ssh_command
    from sshpilot.ssh_config_formatter import format_ssh_config_entry

    for cmd in ("ssh -o ForwardAgent=no u@h", "ssh -o 'ForwardAgent no' u@h",
                "ssh -oForwardAgent=false u@h", "ssh -a u@h"):
        data = parse_ssh_command(cmd)
        assert data["forward_agent_explicit_no"] is True, cmd
        assert "ForwardAgent no" in format_ssh_config_entry(dict(data, nickname="h")), cmd


def test_words_after_the_destination_are_the_command():
    # ANT-2026-UCL5X9LR: "grep -A 3" on the server is not agent forwarding.
    from sshpilot.command_converter import parse_ssh_command

    data = parse_ssh_command("ssh u@h grep -A 3 error app.log")
    assert data["forward_agent"] is False
    assert data["unparsed_args"] == ["grep", "-A", "3", "error", "app.log"]
    # Options may still follow the destination before the command.
    data = parse_ssh_command("ssh u@h -p 2222 ls -A")
    assert data["port"] == 2222 and data["unparsed_args"] == ["ls", "-A"]


def test_space_separated_o_option_is_applied():
    # ANT-2026-74GZQ1MZ: "-o 'StrictHostKeyChecking yes'" was silently dropped.
    from sshpilot.command_converter import parse_ssh_command

    data = parse_ssh_command("ssh -o 'StrictHostKeyChecking yes' u@h")
    assert "StrictHostKeyChecking yes" in data["extra_ssh_config"]


def test_line_break_in_o_value_stays_one_directive():
    # ANT-2026-22GZSM40
    from sshpilot.command_converter import parse_ssh_command

    import shlex

    data = parse_ssh_command(shlex.join(
        ["ssh", "-o", "Compression=yes\nProxyCommand touch /tmp/x", "u@h"]))
    lines = data.get("extra_ssh_config", "").splitlines()
    assert lines and not any(line.startswith("ProxyCommand") for line in lines)


def test_value_flags_are_not_the_remote_command():
    # ANT-2026-6QO0VDYO
    from sshpilot.command_converter import parse_ssh_command

    data = parse_ssh_command("ssh -l bob -E log.txt -S /tmp/cm -b 10.0.0.1 alice@h")
    assert data["unparsed_args"] == []
    assert data["username"] == "bob"
    assert "ControlPath /tmp/cm" in data["extra_ssh_config"]
    assert "BindAddress 10.0.0.1" in data["extra_ssh_config"]
