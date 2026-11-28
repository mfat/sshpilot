"""Unit tests for SSHConnectionValidator / ValidationResult.

These were extracted verbatim from connection_dialog.py into the leaf module
sshpilot/ssh_connection_validator.py. They validate user-entered form fields and
never open an SSH connection. Existing suites (test_duplicate_nickname,
test_ssh_config_tokenization) already import SSHConnectionValidator from
connection_dialog (back-compat re-export); this file covers the validation rules
directly, which had no focused coverage before.
"""

import pytest

from sshpilot.ssh_connection_validator import (
    SSHConnectionValidator,
    ValidationResult,
)


def test_reexport_from_connection_dialog_still_works():
    # back-compat: tests and external callers import it from connection_dialog
    from sshpilot.connection_dialog import SSHConnectionValidator as FromDialog
    assert FromDialog is SSHConnectionValidator


class TestConnectionName:
    def setup_method(self):
        self.v = SSHConnectionValidator()

    def test_required(self):
        assert self.v.validate_connection_name("").is_valid is False
        assert self.v.validate_connection_name("   ").severity == "error"

    def test_no_whitespace(self):
        assert self.v.validate_connection_name("my host").is_valid is False

    def test_duplicate_rejected(self):
        self.v.set_existing_names({"Prod"})
        assert self.v.validate_connection_name("prod").is_valid is False

    def test_valid(self):
        assert self.v.validate_connection_name("prod-1").is_valid is True


class TestHostname:
    def setup_method(self):
        self.v = SSHConnectionValidator()

    def test_required_unless_allowed_empty(self):
        assert self.v.validate_hostname("").is_valid is False
        assert self.v.validate_hostname("", allow_empty=True).is_valid is True

    def test_private_ip(self):
        r = self.v.validate_hostname("192.168.1.10")
        assert r.is_valid is True and r.severity == "info"

    def test_loopback(self):
        assert self.v.validate_hostname("127.0.0.1").is_valid is True

    def test_bracketed_ipv6(self):
        assert self.v.validate_hostname("[::1]").is_valid is True

    def test_ipv6_zone_id(self):
        assert self.v.validate_hostname("fe80::1%eth0").is_valid is True
        assert self.v.validate_hostname("[fe80::1%eth0]").is_valid is True

    def test_ipv6_zone_id_with_shell_text_rejected(self):
        # ipaddress accepts any zone id; ssh puts the host name in a shell
        # command for a jump host.
        for value in ("::1%h\'$(id>x)\'", "[::1%`id`]", "::1%a;b"):
            assert self.v.validate_hostname(value).is_valid is False

    def test_invalid_bracketed_address(self):
        assert self.v.validate_hostname("[not-an-ip]").is_valid is False

    def test_invalid_numeric_ip(self):
        assert self.v.validate_hostname("999.1.1.1").is_valid is False

    def test_consecutive_dots_rejected(self):
        assert self.v.validate_hostname("a..b.com").is_valid is False

    def test_fqdn_valid(self):
        assert self.v.validate_hostname("example.com").is_valid is True

    @pytest.mark.parametrize("host", [
        "server", "nas.lan", "db.internal", "myapp.dev", "my_host",
        "web_1.local", "%h.example.com", "%h", "münchen.de", "example.com.",
    ])
    def test_names_openssh_resolves_are_accepted_without_warning(self, host):
        # Single-label LAN names, any TLD, underscores, non-ASCII names and
        # the %h token all work with OpenSSH; none is an error or a warning.
        r = self.v.validate_hostname(host)
        assert r.is_valid is True and r.severity == "info", (host, r.message)

    @pytest.mark.parametrize("host", ["127.1", "10.1.1"])
    def test_shorthand_ipv4_accepted(self, host):
        assert self.v.validate_hostname(host).is_valid is True

    @pytest.mark.parametrize("host", [
        "a;b", "$(id)", "h`id`", "x y", "a|b", "-oProxyCommand=x",
        "%r.example.com", "web.123", "#db", "a#b",
        # A colon belongs only to an IP address, parsed before the name check.
        "2001:db8::1::2", "server:2222",
    ])
    def test_shell_text_and_bad_tokens_rejected(self, host):
        # The characters OpenSSH refuses in a host name, a leading dash, and
        # tokens HostName does not expand.
        assert self.v.validate_hostname(host).is_valid is False


class TestDnsLengths:
    def setup_method(self):
        self.v = SSHConnectionValidator()

    def test_non_ascii_label_measured_in_idna_bytes(self):
        # 58 characters, but 64 bytes as xn--...: over DNS's 63.
        assert self.v.validate_hostname("é" * 58 + ".com").is_valid is False
        assert self.v.validate_hostname("é" * 20 + ".com").is_valid is True

    def test_label_measured_after_idna_normalization(self):
        # Full-width "ｅ" maps to "e" under IDNA: 60 of them are 60 bytes.
        assert self.v.validate_hostname("ｅ" * 60 + ".com").is_valid is True
        assert self.v.validate_hostname("ｅ" * 64 + ".com").is_valid is False

    def test_idna_full_stops_separate_labels(self):
        # libidn2 reads "。" (and full-width "．", "｡") as "."; two 35-char
        # labels are not one 71-char label.
        for dot in ("\u3002", "\uff0e", "\uff61"):
            assert self.v.validate_hostname("a" * 35 + dot + "b" * 35).is_valid is True

    def test_label_with_no_idna_form_is_invalid_not_an_exception(self):
        assert self.v.validate_hostname("a\u0080b.com").is_valid is False

    def test_root_dot_not_counted_in_253(self):
        name = ".".join(["a" * 63] * 3 + ["b" * 61])
        assert len(name) == 253
        assert self.v.validate_hostname(name).is_valid is True
        assert self.v.validate_hostname(name + ".").is_valid is True
        assert self.v.validate_hostname(name + "b").is_valid is False


class TestPort:
    def setup_method(self):
        self.v = SSHConnectionValidator()

    def test_required(self):
        assert self.v.validate_port("").is_valid is False

    def test_non_numeric(self):
        assert self.v.validate_port("abc").is_valid is False

    def test_out_of_range(self):
        assert self.v.validate_port("0").is_valid is False
        assert self.v.validate_port("70000").is_valid is False

    def test_standard_ssh_port_info(self):
        r = self.v.validate_port("22", context="SSH")
        assert r.is_valid is True and r.severity == "info"

    def test_unusual_for_ssh_warns(self):
        r = self.v.validate_port("80", context="SSH")
        assert r.is_valid is True and r.severity == "warning"

    def test_huge_numeric_port_is_invalid_not_an_exception(self):
        # Over Python's int() digit limit (4300): int() raises ValueError.
        from sshpilot.cli_connect import validate_cli_tokens

        assert self.v.validate_port("1" * 4301).is_valid is False
        assert validate_cli_tokens(["-p", "1" * 4301, "x"]) is not None

    def test_low_server_port_does_not_claim_admin_privileges(self):
        # Connecting to a server's port below 1024 needs no local privileges.
        r = self.v.validate_port("85", context="SSH")
        assert r.is_valid is True and r.severity != "warning"
        assert "administrator" not in r.message

    def test_local_system_port_still_warns(self):
        r = self.v.validate_port("85", context="local")
        assert r.is_valid is True and r.severity == "warning"


class TestUsername:
    def test_required_then_valid(self):
        v = SSHConnectionValidator()
        assert v.validate_username("").is_valid is False
        assert v.validate_username("alice").is_valid is True


class TestValidationResultDefaults:
    def test_defaults(self):
        r = ValidationResult()
        assert (r.is_valid, r.message, r.severity) == (True, "", "info")
