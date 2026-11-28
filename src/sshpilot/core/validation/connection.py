"""Form-input validation for the connection dialog.

Extracted verbatim from connection_dialog.py into a leaf module so the
validation logic can be imported and tested without the GTK dialog. These
validate user-entered fields (connection name, hostname/IP, port, username) and
Key-passphrase verification is daemon-owned and deliberately absent here.
"""

import encodings.idna
import ipaddress
import re
import socket
from typing import Optional

from gettext import gettext as _

class ValidationResult:
    def __init__(self, is_valid: bool = True, message: str = "", severity: str = "info"):
        self.is_valid = is_valid
        self.message = message
        self.severity = severity  # "error", "warning", "info"

# Characters OpenSSH's valid_hostname() refuses (besides space/control).
_HOSTNAME_FORBIDDEN = frozenset("'`\"$\\;&<>|(){},")
# Also refused: "#" starts an ssh_config comment ("HostName #db" is a fatal
# missing-argument error for the whole file) and no resolver name has one;
# ":" only belongs to an IP address, which is parsed before the name check
# (a malformed IPv6 or "server:2222" must not pass as a name); a leading
# "=" is read as the keyword separator ("HostName =actual" is "actual").
_HOSTNAME_FORBIDDEN_EXTRA = frozenset("#:=")


def _dns_label_length(label: str) -> Optional[int]:
    """Length of *label* as DNS carries it, or None if it has no IDNA form.

    A non-ASCII label is measured after IDNA ToASCII (nameprep, then
    ``xn--`` Punycode): full-width "ｅ" maps to "e", so sixty of them are
    sixty bytes, not an overlong Punycode label.
    """
    if label.isascii():
        return len(label)
    try:
        return len(encodings.idna.ToASCII(label))
    except UnicodeError:
        return None


class SSHConnectionValidator:
    def __init__(self):
        self.reserved_usernames = {
            'root', 'daemon', 'bin', 'sys', 'sync', 'games', 'man', 'lp', 'mail',
            'news', 'uucp', 'proxy', 'www-data', 'backup', 'list', 'irc', 'gnats',
            'nobody', 'systemd-timesync', 'systemd-network', 'systemd-resolve'
        }
        self.common_ssh_ports = {22, 2222, 222, 2022}
        self.system_ports = set(range(1, 1024))
        self.service_ports = {
            21: "FTP", 22: "SSH", 23: "Telnet", 25: "SMTP", 53: "DNS",
            80: "HTTP", 110: "POP3", 143: "IMAP", 443: "HTTPS",
            993: "IMAPS", 995: "POP3S", 3389: "RDP", 5432: "PostgreSQL",
            3306: "MySQL", 27017: "MongoDB", 6379: "Redis", 5672: "RabbitMQ"
        }
        self.existing_names: set[str] = set()

    def set_existing_names(self, names: set[str]):
        self.existing_names = {str(n).strip().lower() for n in (names or set())}

    def validate_connection_name(self, name: str) -> 'ValidationResult':
        if not name or not name.strip():
            return ValidationResult(False, _("Connection name is required"), "error")
        name = name.strip()
        if re.search(r"\s", name):
            return ValidationResult(False, _("Connection name cannot contain whitespace"), "error")
        if name[0] in "#=":
            # OpenSSH reads "Host #db" as a comment and "Host =db" as alias
            # "db": the block's settings would never apply to this name.
            return ValidationResult(False, _("Connection name cannot start with # or ="), "error")
        if name.strip().lower() in self.existing_names:
            return ValidationResult(False, _("Nickname already exists"), "error")
        return ValidationResult(True, _("Valid connection name"))

    def _validate_ip_address(self, ip_str: str) -> 'ValidationResult':
        # ipaddress accepts any text after "%" as an IPv6 zone id, but ssh
        # substitutes the host name into the shell command it runs for a
        # jump host or ProxyCommand.
        _address, _percent, zone = ip_str.partition('%')
        if zone and not re.fullmatch(r'[A-Za-z0-9_.-]+', zone):
            return ValidationResult(False, _("Invalid IPv6 zone id"), "error")
        try:
            ip = ipaddress.ip_address(ip_str)
            if ip.is_loopback:
                return ValidationResult(True, _("Loopback address (localhost)"), "info")
            elif ip.is_private:
                return ValidationResult(True, _("Private network address"), "info")
            elif ip.is_multicast:
                return ValidationResult(True, _("Multicast address"), "warning")
            elif getattr(ip, 'is_reserved', False):
                return ValidationResult(True, _("Reserved IP address"), "warning")
            elif ip.version == 4 and str(ip).startswith('169.254.'):
                return ValidationResult(True, _("Link-local address"), "warning")
            return ValidationResult(True, _("Valid IPv{ver} address").format(ver=ip.version))
        except ValueError:
            return ValidationResult(False, _("Invalid IP address format"), "error")

    def _validate_hostname(self, hostname: str) -> 'ValidationResult':
        # Accept what OpenSSH accepts. It resolves the name with the system
        # resolver, so underscores (/etc/hosts, Docker), non-ASCII names,
        # single-label LAN names and any top-level domain are all usable.
        # The characters OpenSSH itself refuses in a host name stay refused:
        # ssh substitutes the name into ProxyCommand / jump-host shell lines.
        if hostname.startswith('-') or any(
            c in _HOSTNAME_FORBIDDEN or c in _HOSTNAME_FORBIDDEN_EXTRA
            or c.isspace() or not c.isprintable()
            for c in hostname
        ):
            return ValidationResult(False, _("Invalid hostname format"), "error")
        # IDNA label separators (ideographic and full-width full stops) are
        # dots to the resolver: "a。b" is "a.b".
        hostname = re.sub('[\u3002\uff0e\uff61]', '.', hostname)
        # HostName accepts the %h (the alias) and %% tokens only.
        structural = re.sub(r'%[%h]', 'x', hostname)
        if '%' in structural:
            return ValidationResult(False, _("Invalid hostname format"), "error")
        if hostname.startswith('.'):
            return ValidationResult(False, _("Hostname cannot start with dot"), "error")
        if '..' in hostname:
            return ValidationResult(False, _("Hostname cannot contain consecutive dots"), "error")
        # A trailing dot is an absolute name ("example.com."), which resolves.
        labels = structural.rstrip('.').split('.')
        # DNS limits are in bytes of the on-the-wire (IDNA) form, and the
        # optional root dot is not part of the 253.
        lengths = [_dns_label_length(label) for label in labels]
        if None in lengths:
            return ValidationResult(False, _("Invalid hostname format"), "error")
        if sum(lengths) + len(labels) - 1 > 253:
            return ValidationResult(False, _("Hostname too long (max 253 characters)"), "error")
        for label, length in zip(labels, lengths):
            if not label:
                return ValidationResult(False, _("Empty hostname segment"), "error")
            if length > 63:
                return ValidationResult(False, _("Hostname segment too long (max 63 chars)"), "error")
            if label.startswith('-') or label.endswith('-'):
                return ValidationResult(False, _("Hostname segment cannot start/end with hyphen"), "error")
        if hostname.lower() in ('localhost', 'localhost.'):
            return ValidationResult(True, _("Local hostname"), "info")
        # An all-digit last label reads as a malformed address, not a name.
        if len(labels) > 1 and labels[-1].isdigit():
            return ValidationResult(False, _("Invalid top-level domain"), "error")
        return ValidationResult(True, _("Valid hostname"))

    def validate_hostname(self, hostname: str, allow_empty: bool = False) -> 'ValidationResult':
        if not hostname or not hostname.strip():
            if allow_empty:
                return ValidationResult(True, "")
            return ValidationResult(False, _("Hostname is required"), "error")
        hostname = hostname.strip()

        # Entry fields commonly preserve brackets around IPv6 literals. Keep
        # that presentation concern out of callers and validate the address
        # itself here.
        if hostname.startswith('[') or hostname.endswith(']'):
            if not (
                hostname.startswith('[')
                and hostname.endswith(']')
                and len(hostname) > 2
            ):
                return ValidationResult(
                    False, _("Invalid bracketed IP address"), "error"
                )
            hostname = hostname[1:-1]
            try:
                ipaddress.ip_address(hostname)
            except ValueError:
                return ValidationResult(
                    False, _("Invalid bracketed IP address"), "error"
                )
            return self._validate_ip_address(hostname)

        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            pass
        else:
            return self._validate_ip_address(hostname)

        # If looks like numeric IPv4 but invalid, treat as error explicitly
        if re.fullmatch(r"[0-9.]+", hostname):
            # The system resolver accepts the inet_aton shorthand ssh relies
            # on ("127.1" is 127.0.0.1, "10.1.1" is 10.1.0.1).
            try:
                packed = socket.inet_aton(hostname)
            except OSError:
                return ValidationResult(False, _("Invalid IPv4 address format"), "error")
            return self._validate_ip_address(socket.inet_ntoa(packed))
        # Pure structural validation (avoid DNS on typing to reduce lag)
        return self._validate_hostname(hostname)

    def validate_port(
        self, port: str, context: str = "SSH", allow_empty: bool = False
    ) -> 'ValidationResult':
        if not port or not str(port).strip():
            if allow_empty:
                # Empty means "inherit": the Host block authors no ``Port`` and
                # OpenSSH resolves it, possibly from a global block. Requiring a
                # value forced one into the config and overrode that global.
                return ValidationResult(True, "")
            return ValidationResult(False, _("Port is required"), "error")
        # int() also reads "2_2" and full-width digits, which OpenSSH rejects
        # as "Bad port"; it accepts only ASCII digits (an optional "+").
        if not re.fullmatch(r"\+?[0-9]+", str(port).strip()):
            return ValidationResult(False, _("Port must be a number"), "error")
        try:
            port_num = int(str(port).strip())
        except ValueError:  # over Python's int() digit limit
            return ValidationResult(False, _("Port must be between 1-65535"), "error")
        if not (1 <= port_num <= 65535):
            return ValidationResult(False, _("Port must be between 1-65535"), "error")
        # The "SSH" context is the remote server's port: connecting to a port
        # below 1024 needs no privileges on this machine, so the system-port
        # warnings only apply to ports this machine binds (other contexts).
        if context != "SSH" and port_num in self.system_ports:
            if port_num in self.service_ports:
                service = self.service_ports[port_num]
                if context == "SSH" and port_num in self.common_ssh_ports:
                    return ValidationResult(True, _("Standard {svc} port").format(svc=service), "info")
                else:
                    return ValidationResult(True, _("System port for {svc} service").format(svc=service), "warning")
            else:
                return ValidationResult(True, _("System port - requires administrator privileges"), "warning")
        if context == "SSH" and port_num not in self.common_ssh_ports:
            if port_num in self.service_ports:
                service = self.service_ports[port_num]
                return ValidationResult(True, _("Unusual for SSH - typically used for {svc}").format(svc=service), "warning")
            elif port_num > 49152:
                return ValidationResult(True, _("Dynamic port range"), "info")
        return ValidationResult(True, _("Valid port number"))

    def validate_username(
        self, username: str, allow_empty: bool = False
    ) -> 'ValidationResult':
        if not username or not username.strip():
            if allow_empty:
                # An empty username in the connection editor means "inherit":
                # the Host block authors no ``User`` and OpenSSH resolves the
                # account (from a global block, or its local-user default).
                # Requiring a value here forced a fabricated one into the
                # config, which then overrode the global the user relied on.
                return ValidationResult(True, "")
            return ValidationResult(False, _("Username is required"), "error")
        return ValidationResult(True, _("Valid username"))
