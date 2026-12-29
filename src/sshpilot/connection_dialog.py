"""
Connection Dialog for sshPilot
Dialog for adding/editing SSH connections
"""

import os
import logging
import re
import threading
import types
from typing import Optional, Dict, Any, Mapping

try:
    from gi.repository import Gtk, Adw, Gio, GLib, GObject, Gdk, Pango
except (ImportError, AttributeError):  # pragma: no cover - used in tests without GTK
    class _DummyGIMeta(type):
        def __getattr__(cls, name):
            value = _DummyGIMeta(name, (object,), {})
            setattr(cls, name, value)
            return value

        def __call__(cls, *args, **kwargs):
            return object()

    class _DummyGIModule(metaclass=_DummyGIMeta):
        pass

    Gtk = _DummyGIModule
    Adw = _DummyGIModule
    Gio = _DummyGIModule
    GObject = _DummyGIModule
    Gdk = _DummyGIModule
    Pango = _DummyGIModule

    class _DummyGLib(_DummyGIModule):
        @staticmethod
        def idle_add(*args, **kwargs):
            return None

    GLib = _DummyGLib
    GObject.SignalFlags = types.SimpleNamespace(RUN_FIRST=None)
from .platform_utils import is_macos
from .key_sources import KeySourcesMixin
from .shortcut_utils import install_esc_to_close
from .ssh_key_fingerprint import (
    _fingerprint_for_path,
)
from .ssh_config_formatter import MANAGED_HOST_OPTIONS
from .core.connections.auth_preferences import AUTH_POLICY_KEYWORDS
from .connection_dialog_auth import (
    METHODS as AUTH_METHODS,
    AuthPolicy,
    AuthPolicyGroup,
    join_extra,
    split_policy_lines,
)

# Dialog attribute of each authentication method row (override marking and
# the contract tests reach the rows through these).
AUTH_METHOD_ROWS = {
    "gssapi-with-mic": "auth_gssapi_row",
    "hostbased": "auth_hostbased_row",
    "publickey": "auth_publickey_row",
    "keyboard-interactive": "auth_kbdinteractive_row",
    "password": "auth_password_row",
}
from .ssh_option_list import OPENSSH_KEYWORDS, SshOptionList, check_ssh_option
from .ssh_connection_validator import (  # SSHConnectionValidator also re-exported for tests/back-compat
    SSHConnectionValidator,
    ValidationResult,
)
from .path_list import PathList
from .connection_dialog_login_profile import (
    ConnectionDialogLoginProfileMixin,
)
from .connection_dialog_validation import ConnectionDialogValidationMixin
from .connection_dialog_field_helpers import ConnectionDialogFieldHelpersMixin
from .connection_dialog_forward_stays import ConnectionDialogForwardStaysMixin
from .connection_dialog_port_forwarding import ConnectionDialogPortForwardingMixin
from .connection_dialog_effective import ConnectionDialogEffectiveMixin
from .connection_dialog_route import ConnectionDialogRouteMixin
from .connection_dialog_login_check import ConnectionDialogLoginCheckMixin
from .connection_dialog_multiplex import (
    OWN_KEYWORDS as MULTIPLEX_KEYWORDS,
    ConnectionDialogMultiplexMixin,
    split_multiplex_lines,
)
from .connection_dialog_search import ConnectionDialogSearchMixin
from .connection_dialog_host_names import ConnectionDialogHostNamesMixin
from .connection_dialog_overrides import (
    ConnectionDialogOverridesMixin,
)
from .gtk.automatic_entry_text import AutomaticEntryText
from .plugins.registry import protocol_registry

from gettext import gettext as _
from .i18n import N_
from .accessibility import set_accessible_name

logger = logging.getLogger(__name__)

#: How far the fields under each pre-connection radio are inset, on both
#: sides. Left so a field sits under its radio's label rather than its circle,
#: which is what marks it as belonging to that choice; right by the same
#: amount, so the field is evenly placed in the row instead of running flush
#: into the card edge while the left side is indented.
_PRE_COMMAND_INDENT = 16


def _protocol_display_name(backend) -> str:
    """Return a localized GTK label without changing the plugin contract."""
    protocol_id = getattr(backend, "protocol_id", "") or ""
    if protocol_id == "serial":
        return _("Serial")
    return getattr(backend, "display_name", "") or protocol_id


def _entry_row_text(row):
    """The Gtk.Text inside an Adw.EntryRow, or None.

    Input constraints are applied to the text widget inside the layout box.
    """
    try:
        pending = [row.get_first_child()]
        while pending:
            widget = pending.pop()
            if widget is None:
                continue
            if isinstance(widget, Gtk.Text):
                return widget
            pending.append(widget.get_next_sibling())
            pending.append(widget.get_first_child())
    except Exception:
        pass
    return None


def _set_entry_row_hint(row, placeholder="", *, digits=False, max_length=0):
    # The inner Gtk.Text placeholder overlaps the floating EntryRow title.
    if placeholder:
        row.set_tooltip_text(placeholder)
    if not (digits or max_length):
        return
    text = _entry_row_text(row)
    if text is None:
        return
    try:
        if digits:
            text.set_input_purpose(Gtk.InputPurpose.DIGITS)
        if max_length:
            text.set_max_length(max_length)
    except Exception:
        logger.debug("Could not set an entry-row hint", exc_info=True)


def _reveal_after_unlock(app_window, anchor, start_worker, on_declined=None):
    """Run ``start_worker`` once the secret backend is confirmed unlocked.

    Password/passphrase reveal is a best-effort background fetch: a locked
    session backend (Bitwarden/Vaultwarden) silently resolves lookups to
    nothing, which used to leave the field blank with no indication the
    secret exists (#1199). Query the backend's lock state first and, if it
    needs unlocking — or the state can't be determined at all, which is
    treated conservatively as locked, mirroring the save-path gate
    (``_needs_secret_unlock_before_save``) — prompt through the daemon-owned
    unlock flow before fetching.

    ``start_worker`` runs only once ``prompt_unlock`` reports the backend is
    actually unlocked. A declined/failed/unreachable unlock must not attempt
    a lookup that is guaranteed to resolve to nothing: on a locked backend
    that would record a false "no secret saved" result (e.g. clearing
    ``_password_saved``), permanently hiding a secret that *is* saved. When
    declined, ``on_declined`` runs instead so callers can reset any "reveal
    pending" bookkeeping to allow a later retry (after the vault is unlocked
    some other way).
    """
    controller = getattr(app_window, 'secrets_controller', None)
    state = None
    if controller is not None:
        try:
            state = controller.load_state()
        except Exception:
            logger.debug("Secret backend state query failed; treating as locked", exc_info=True)
            state = None
    if state is None or state.needs_unlock or state.login_required:
        from .secret_unlock_dialog import prompt_unlock

        def _after_unlock(ok):
            if ok:
                start_worker()
            elif on_declined:
                on_declined()

        prompt_unlock(anchor, on_done=_after_unlock)
        return
    start_worker()


def _editor_details_to_connection(details):
    """Adapt a daemon ``ConnectionEditorDetails`` DTO to a form source.

    ``load_connection_data`` reads from ``self.connection``; in daemon mode we
    point that at this adapter so every editable field is populated from the
    same authoritative daemon snapshot that supplies ``expected_generation``
    (never from a stale local ``Connection``).
    """
    from .api.models.connections import AuthenticationMethod, ForwardingRule
    from .api.models.connections import forwarding_rule_to_dict

    identity_files = [
        p for p in (getattr(details, 'identity_files', None) or []) if str(p).strip()
    ]
    certificate_files = [
        p for p in (getattr(details, 'certificate_files', None) or []) if str(p).strip()
    ]
    authentication_method = getattr(details, 'authentication_method', None)

    # The dialog's forwarding UI (and the save handler) consume the dict
    # schema (``rule.get("enabled", True)``…); the DTO carries typed
    # ForwardingRule objects, so normalize them here.
    forwarding_rules = [
        forwarding_rule_to_dict(rule)
        if isinstance(rule, ForwardingRule)
        else dict(rule)
        for rule in (getattr(details, 'forwarding_rules', None) or ())
    ]
    hostname = getattr(details, 'hostname', '') or ''
    host = getattr(details, 'host', '') or ''
    port = getattr(details, 'port', None) or 22
    protocol = getattr(details, 'protocol', None) or 'ssh'
    # Seed core columns into ``data`` so plugin FieldSpecs that reuse those
    # names (e.g. telnet ``host``/``port``) can round-trip from editor DTOs
    # that have no separate plugin_data blob.
    data = dict(getattr(details, 'data', None) or {})
    plugin_data = getattr(details, 'plugin_data', None) or {}
    if isinstance(plugin_data, Mapping):
        data.update(dict(plugin_data))
    data.setdefault('hostname', hostname)
    data.setdefault('host', hostname or host)
    data.setdefault('port', port)
    data.setdefault('protocol', protocol)
    return types.SimpleNamespace(
        nickname=getattr(details, 'nickname', '') or '',
        display_name=getattr(details, 'display_name', '') or '',
        hostname=hostname,
        host=host,
        username=getattr(details, 'username', '') or '',
        port=port,
        protocol=protocol,
        proxy_jump=getattr(details, 'proxy_jump', None) or (),
        proxy_command=getattr(details, 'proxy_command', '') or '',
        forward_agent=bool(getattr(details, 'forward_agent', False)),
        forward_agent_explicit_no=bool(
            getattr(details, 'forward_agent_explicit_no', False)
        ),
        forward_agent_target=getattr(details, 'forward_agent_target', '') or '',
        auth_method=(
            1 if authentication_method == AuthenticationMethod.PASSWORD else 0
        ),
        pubkey_auth_no=bool(getattr(details, 'pubkey_auth_no', False)),
        identity_files=identity_files,
        keyfile=(identity_files[0] if identity_files else ''),
        certificate_files=certificate_files,
        certificate=(certificate_files[0] if certificate_files else ''),
        identity_agent=getattr(details, 'identity_agent', '') or '',
        pkcs11_provider=getattr(details, 'pkcs11_provider', '') or '',
        security_key_provider=getattr(details, 'security_key_provider', '') or '',
        add_keys_to_agent=getattr(details, 'add_keys_to_agent', '') or '',
        key_select_mode=int(getattr(details, 'key_select_mode', 0) or 0),
        identities_only_explicit_no=bool(
            getattr(details, 'identities_only_explicit_no', False)
        ),
        identity_file_none=bool(getattr(details, 'identity_file_none', False)),
        x11_forwarding=bool(getattr(details, 'x11_forwarding', False)),
        extra_ssh_config=getattr(details, 'extra_ssh_config', '') or '',
        pre_command=getattr(details, 'pre_command', '') or '',
        local_command=getattr(details, 'local_command', '') or '',
        remote_command=getattr(details, 'remote_command', '') or '',
        forwarding_rules=forwarding_rules,
        aliases=getattr(details, 'aliases', None) or (),
        shared_host_tokens=tuple(getattr(details, 'shared_host_tokens', None) or ()),
        source=getattr(details, 'source', '') or '',
        generation=getattr(details, 'generation', 0) or 0,
        data=data,
        authored_directives=frozenset(
            getattr(details, 'authored_directives', None) or ()
        ),
    )


_FORWARD_AGENT_NO = frozenset({"no", "false", "0", "off"})
_FORWARD_AGENT_YES = frozenset({"yes", "true", "1", "on"})
_FORWARD_AGENT_FIELDS = (
    "forward_agent",
    "forward_agent_explicit_no",
    "forward_agent_target",
)
_FORWARD_AGENT_MODES = ("default", "yes", "no", "path", "env")
_FORWARD_AGENT_INHERIT = {
    "forward_agent": False,
    "forward_agent_explicit_no": False,
    "forward_agent_target": "",
}


def _forward_agent_fields_from_connection(connection) -> Dict[str, Any]:
    data = getattr(connection, "data", None)
    data = data if isinstance(data, dict) else {}

    def _get(name, default=None):
        value = getattr(connection, name, None)
        if value is None or value == "":
            value = data.get(name, default)
        return value

    return {
        "forward_agent": bool(_get("forward_agent", False)),
        "forward_agent_explicit_no": bool(_get("forward_agent_explicit_no", False)),
        "forward_agent_target": str(_get("forward_agent_target", "") or ""),
    }


def forward_agent_text_from_fields(
    *,
    forward_agent: bool = False,
    forward_agent_explicit_no: bool = False,
    forward_agent_target: str = "",
) -> str:
    """ssh_config(5) ForwardAgent token: yes, no, a socket, or $ENV."""
    target = str(forward_agent_target or "").strip()
    if target:
        return target
    if forward_agent_explicit_no:
        return "no"
    if forward_agent:
        return "yes"
    return ""


def forward_agent_fields_from_text(text: str) -> Dict[str, Any]:
    """Split an ssh_config ForwardAgent token into the persistence fields.

    Empty means inherit: the Host block authors no ForwardAgent line.
    """
    value = str(text or "").strip()
    if not value:
        return dict(_FORWARD_AGENT_INHERIT)
    lowered = value.lower()
    if lowered in _FORWARD_AGENT_NO:
        return {
            "forward_agent": False,
            "forward_agent_explicit_no": True,
            "forward_agent_target": "",
        }
    if lowered in _FORWARD_AGENT_YES:
        return {
            "forward_agent": True,
            "forward_agent_explicit_no": False,
            "forward_agent_target": "",
        }
    return {
        "forward_agent": True,
        "forward_agent_explicit_no": False,
        "forward_agent_target": value,
    }


def _normalize_forward_agent_env(extra: str) -> str:
    extra = str(extra or "").strip()
    if not extra:
        return ""
    return extra if extra.startswith("$") else f"${extra}"


def forward_agent_mode_from_fields(
    *,
    forward_agent: bool = False,
    forward_agent_explicit_no: bool = False,
    forward_agent_target: str = "",
) -> tuple[str, str]:
    """Return ``(mode, extra)`` for the ForwardAgent combo + value row."""
    target = str(forward_agent_target or "").strip()
    if target:
        if target.startswith("$"):
            return "env", target
        return "path", target
    if forward_agent_explicit_no:
        return "no", ""
    if forward_agent:
        return "yes", ""
    return "default", ""


def forward_agent_fields_from_mode(mode: str, extra: str = "") -> Dict[str, Any]:
    """Combo selection plus the path/env field → persistence fields."""
    kind = str(mode or "default").strip().lower()
    extra = str(extra or "").strip()
    if kind == "yes":
        return {
            "forward_agent": True,
            "forward_agent_explicit_no": False,
            "forward_agent_target": "",
        }
    if kind == "no":
        return {
            "forward_agent": False,
            "forward_agent_explicit_no": True,
            "forward_agent_target": "",
        }
    if kind == "path":
        if not extra:
            return dict(_FORWARD_AGENT_INHERIT)
        return {
            "forward_agent": True,
            "forward_agent_explicit_no": False,
            "forward_agent_target": extra,
        }
    if kind == "env":
        extra = _normalize_forward_agent_env(extra)
        if not extra:
            return dict(_FORWARD_AGENT_INHERIT)
        return {
            "forward_agent": True,
            "forward_agent_explicit_no": False,
            "forward_agent_target": extra,
        }
    return dict(_FORWARD_AGENT_INHERIT)


def forward_agent_text_from_connection(connection) -> str:
    return forward_agent_text_from_fields(**_forward_agent_fields_from_connection(connection))


def forward_agent_mode_from_connection(connection) -> tuple[str, str]:
    return forward_agent_mode_from_fields(**_forward_agent_fields_from_connection(connection))


_IDENTITY_AGENT_MODES = ("default", "none", "ssh_auth_sock", "path", "env")


def identity_agent_mode_from_value(value: str) -> tuple[str, str]:
    """Return ``(mode, extra)`` for the IdentityAgent combo + value row."""
    token = str(value or "").strip()
    if not token:
        return "default", ""
    if token.lower() == "none":
        return "none", ""
    if token.upper() == "SSH_AUTH_SOCK":
        return "ssh_auth_sock", ""
    if token.startswith("$"):
        return "env", token
    return "path", token


def identity_agent_value_from_mode(mode: str, extra: str = "") -> str:
    """Combo selection plus the path/env field → IdentityAgent token.

    Empty means inherit. ``SSH_AUTH_SOCK`` (no ``$``) is the ssh_config(5)
    special token; a leading ``$`` names an environment variable.
    """
    kind = str(mode or "default").strip().lower()
    extra = str(extra or "").strip()
    if kind == "none":
        return "none"
    if kind == "ssh_auth_sock":
        return "SSH_AUTH_SOCK"
    if kind == "path":
        return extra
    if kind == "env":
        if not extra:
            return ""
        return extra if extra.startswith("$") else f"${extra}"
    return ""


class _AuthMethodToggleFallback(Gtk.Box):
    """Segmented-control fallback for Adw.ToggleGroup (libadwaita < 1.7).

    Adw.ToggleGroup/Adw.Toggle only exist in libadwaita 1.7+, so on older
    runtimes (e.g. Ubuntu 24.04 ships 1.5) the connection dialog would crash
    while building the auth-method selector. This implements the subset of the
    AdwToggleGroup API the dialog relies on: an integer ``active`` property
    (emits ``notify::active``), plus ``get_active``/``set_active``, built from
    linked Gtk.ToggleButtons.
    """

    __gtype_name__ = "SshPilotAuthMethodToggleFallback"
    active = GObject.Property(type=int, default=0)

    def __init__(self, labels):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL)
        self.add_css_class("linked")
        self.set_hexpand(True)
        self._buttons = []
        self._syncing = False
        for index, label in enumerate(labels):
            button = Gtk.ToggleButton(label=label)
            button.set_hexpand(True)
            if self._buttons:
                button.set_group(self._buttons[0])
            button.connect("toggled", self._on_toggled, index)
            self.append(button)
            self._buttons.append(button)
        if self._buttons:
            self._syncing = True
            self._buttons[0].set_active(True)
            self._syncing = False

    def _on_toggled(self, button, index):
        if self._syncing or not button.get_active():
            return
        self.set_property("active", index)  # emits notify::active when changed

    def get_active(self):
        return int(self.get_property("active"))

    def set_active(self, index):
        if 0 <= index < len(self._buttons):
            self._syncing = True
            try:
                self._buttons[index].set_active(True)
            finally:
                self._syncing = False
            self.set_property("active", index)


_TOGGLE_SUGGESTED_CSS_REGISTERED = False


def _ensure_toggle_suggested_css():
    """Register accent styling for the active item in connection-dialog toggle groups."""
    global _TOGGLE_SUGGESTED_CSS_REGISTERED
    if _TOGGLE_SUGGESTED_CSS_REGISTERED:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_data(b"""
    toggle-group.toggle-suggested,
    inline-view-switcher.toggle-suggested toggle-group {
        --active-toggle-bg-color: @accent_bg_color;
        --active-toggle-fg-color: @accent_fg_color;
    }
    .linked-toggle-suggested button:checked {
        background-color: @accent_bg_color;
        color: @accent_fg_color;
    }
    """)
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    _TOGGLE_SUGGESTED_CSS_REGISTERED = True


_INHERITED_ROW_CSS_REGISTERED = False


def _ensure_inherited_row_css():
    """An inherited value is dimmed, not the row: Adwaita's dim-label fades
    the whole row, its buttons and its source pill with it, and a child can
    never be brighter than its parent. The row keeps dim-label (the marker
    that the value is inherited); only its text is drawn dimmed."""
    global _INHERITED_ROW_CSS_REGISTERED
    if _INHERITED_ROW_CSS_REGISTERED:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_data(b"""
    row.sshpilot-inherited.dim-label { opacity: 1; }
    row.sshpilot-inherited.dim-label text { opacity: 0.55; }
    """)
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    _INHERITED_ROW_CSS_REGISTERED = True


def _build_expanding_toggle_group(labels):
    """Build a full-width Adw.ToggleGroup, or Gtk toggle fallback on older libadwaita."""
    _ensure_toggle_suggested_css()
    if hasattr(Adw, "ToggleGroup"):
        toggle = Adw.ToggleGroup()
        toggle.add_css_class("toggle-suggested")
        toggle.set_valign(Gtk.Align.CENTER)
        toggle.set_hexpand(True)
        try:
            toggle.set_homogeneous(True)
        except Exception:
            pass
        try:
            for label in labels:
                toggle.add(Adw.Toggle(label=label))
        except Exception:
            logger.debug("Failed to build ToggleGroup", exc_info=True)
    else:
        toggle = _AuthMethodToggleFallback(labels)
        toggle.add_css_class("linked-toggle-suggested")
        toggle.set_valign(Gtk.Align.CENTER)
        toggle.set_hexpand(True)
    try:
        toggle.set_active(0)
    except Exception:
        pass
    return toggle


def _set_action_row_child(row, widget):
    """Place *widget* as the sole content of an ActionRow when supported."""
    try:
        row.set_child(widget)
    except Exception:
        widget.set_hexpand(True)
        row.add_prefix(widget)


# OpenSSH keywords offered on the Advanced tab. Directives in
# MANAGED_HOST_OPTIONS already have typed dialog fields (or are Host-block
# structure) and must not appear here: the loader routes them out of
# extra_ssh_config, so they would vanish from this tab after save/reload.
# The authentication section's and the Share connection row's keywords are
# theirs: the page is for options no other field covers.
ADVANCED_TAB_SSH_OPTIONS = tuple(
    name for name in OPENSSH_KEYWORDS
    if name.lower() not in MANAGED_HOST_OPTIONS
    and name.lower() not in AUTH_POLICY_KEYWORDS
    and name.lower() not in MULTIPLEX_KEYWORDS
)


class SSHConfigAdvancedTab(Gtk.Box):
    """Advanced SSH Configuration Tab for GTK 4.

    The rows are the shared :class:`SshOptionList`, the same component
    Settings ▸ SSH Options uses for its additional options. This class keeps
    the dialog-facing API (entries in, ``extra_ssh_config`` text out).
    """

    def __init__(self, connection_manager, parent_dialog=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.set_margin_top(12)
        self.set_margin_bottom(12)
        self.set_margin_start(12)
        self.set_margin_end(12)

        self.connection_manager = connection_manager
        self.parent_dialog = parent_dialog

        self.ssh_options = list(ADVANCED_TAB_SSH_OPTIONS)

        self.setup_ui()

    def setup_ui(self):
        """Setup the user interface"""

        # Header
        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        # The page is "Extra Options" in the sidebar; "Advanced Configuration"
        # is the window that shows the whole SSH configuration.
        title = Gtk.Label(label=_("Extra SSH options"))
        title.add_css_class("heading")
        title.set_halign(Gtk.Align.START)

        subtitle = Gtk.Label(label=_("Add custom SSH configuration options"))
        subtitle.add_css_class("dim-label")
        subtitle.set_halign(Gtk.Align.START)

        header.append(title)
        header.append(subtitle)
        self.append(header)

        own_field = _("“{keyword}” has its own field in this dialog.")
        self.option_list = SshOptionList(
            keywords=self.ssh_options,
            validate=lambda keyword, value: check_ssh_option(
                keyword, value,
                reserved=MANAGED_HOST_OPTIONS | AUTH_POLICY_KEYWORDS | MULTIPLEX_KEYWORDS,
                reserved_message=own_field,
            ),
            note=self._override_note,
            follow=self._follow_option_pill,
        )
        self.option_list.connect("edited", self.on_entry_changed)
        self.option_list.connect("changed", self.on_entry_changed)

        # What the host gets for the options it does not set: another
        # block, another file, or Settings ▸ SSH Options decide them.
        # Read-only.
        self.inherited_group = Adw.PreferencesGroup(
            title=_("Inherited Options"),
            description=_(
                "This host gets these options from other blocks of your SSH "
                "configuration or from Settings ▸ SSH Options."
            ),
        )
        self.inherited_group.set_visible(False)
        self._inherited_rows = []
        self._inherited_shown = None

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        content.append(self.option_list)
        content.append(self.inherited_group)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_min_content_height(200)
        scrolled.set_vexpand(True)
        scrolled.set_child(content)
        self.append(scrolled)

    def show_inherited(self, answer) -> None:
        """List what the host inherits for the options this page offers,
        from OpenSSH's answer for the form (None: not known, nothing listed)."""
        found = ()
        if answer is not None and answer.available:
            # A switch's option (SessionType, ExitOnForwardFailure) shows
            # where its value comes from on the switch: not listed twice.
            owned = {
                keyword.lower()
                for _row, keyword, _value in getattr(
                    self.parent_dialog, "_SWITCH_LINES", ()
                )
            }
            found = tuple(answer.inherited_options(
                [k for k in self.ssh_options if k.lower() not in owned]
            ))
        if found == self._inherited_shown:
            return
        self._inherited_shown = found
        for row in self._inherited_rows:
            self.inherited_group.remove(row)
        self._inherited_rows = []
        from .advanced_config_widgets import ensure_shared_css, show_verdict, verdict_pill
        from .gtk import advanced_config_messages as messages
        from .ssh_config_answer import LineVerdict

        ensure_shared_css()
        follow = getattr(self.parent_dialog, "_reveal_config_line", None)
        for keyword, value, where in found:
            row = Adw.ActionRow()
            # Keywords, values and file names are not markup.
            row.set_use_markup(False)
            row.set_title(keyword)
            row.set_subtitle(value)
            row.set_subtitle_selectable(True)
            row.add_css_class("property")
            # As in Advanced Configuration's Effective view, the source opens
            # its line there (its own window), or Settings ▸ SSH Options.
            target = answer.source_target(keyword) if callable(follow) else None
            hint = "" if target is None else (
                messages.open_settings_text() if target[0] == messages.SETTINGS_LINK
                else messages.show_line_hint()
            )
            source = verdict_pill(lambda t: follow(t) if callable(follow) else None)
            show_verdict(source, LineVerdict(
                tag=where, style=answer.source_style(keyword),
                tooltip="\n".join(t for t in (where, hint) if t), target=target,
            ))
            # A long source (a system file's path) would take the row's width
            # and wrap the keyword and value a few letters a line: it is cut
            # at its start, keeping the line and block, and whole in the tooltip.
            source.set_ellipsize(Pango.EllipsizeMode.START)
            source.set_max_width_chars(28)
            row.add_suffix(source)
            self.inherited_group.add(row)
            self._inherited_rows.append(row)
        self.inherited_group.set_visible(bool(found))

    def _follow_option_pill(self, target):
        """An option row's state pill was clicked: what the editor's other
        pills do (the line used instead, or Settings ▸ SSH Options)."""
        follow = getattr(self.parent_dialog, "_reveal_config_line", None)
        if callable(follow):
            follow(target)

    def _override_note(self, keyword, value):
        """What Settings ▸ SSH Options do to this option, from the dialog."""
        note = getattr(self.parent_dialog, '_advanced_option_note', None)
        return note(keyword, value) if callable(note) else None

    def on_add_option(self, button):
        """Add a new, empty SSH option row and focus it."""
        self.option_list.add_empty_row()

    def on_entry_changed(self, widget, pspec=None):
        """Ask OpenSSH about the form again."""
        self.update_config_preview()
        parent = getattr(self, 'parent_dialog', None)
        refresh = getattr(parent, '_schedule_effective_refresh', None)
        if callable(refresh):
            refresh()
        sync_banner = getattr(parent, '_sync_override_banner', None)
        if callable(sync_banner):
            sync_banner()

    def update_config_preview(self):
        """No-op retained for existing callers.

        The live "Generated SSH Config" dump was replaced by the on-demand
        effective-config viewer opened from the dialog's "Verify Configuration"
        button; nothing needs to be refreshed as fields change.
        """
        return

    def has_invalid_options(self):
        """Check every edited row; True when one is refused.

        Called before saving so a refused option is fixed or removed by the
        user instead of being dropped from the Host block without a word.
        """
        return not self.option_list.commit_all()

    def get_config_entries(self):
        """Get all valid config entries"""
        return list(self.option_list.get_options())

    def get_option(self, keyword):
        """Return the first value for an extra SSH option, if configured."""
        wanted = str(keyword or '').strip().lower()
        if not wanted:
            return None
        for key, value in self.get_config_entries():
            if key.strip().lower() == wanted:
                return value
        return None

    def set_option(self, keyword, value):
        """Set one extra SSH option, removing case-insensitive duplicates."""
        keyword = str(keyword or '').strip()
        value = str(value or '').strip()
        if not keyword or not value:
            return

        wanted = keyword.lower()
        entries = [
            (key, entry_value)
            for key, entry_value in self.get_config_entries()
            if key.strip().lower() != wanted
        ]
        entries.append((keyword, value))
        self.set_config_entries(entries)
        # set_options trusts its rows and emits nothing: say it changed.
        self.on_entry_changed(None)

    def remove_option(self, keyword, value=None):
        """Remove an extra SSH option, optionally matching its value too."""
        wanted = str(keyword or '').strip().lower()
        wanted_value = None if value is None else str(value).strip().lower()
        if not wanted:
            return

        entries = [
            (key, entry_value)
            for key, entry_value in self.get_config_entries()
            if not (
                key.strip().lower() == wanted
                and (wanted_value is None or entry_value.strip().lower() == wanted_value)
            )
        ]
        self.set_config_entries(entries)
        self.on_entry_changed(None)

    def set_config_entries(self, entries):
        """Set config entries from saved data"""
        self.option_list.set_options(entries)

    def generate_ssh_config(self, hostname="your-host-name"):
        """Generate SSH config block"""
        entries = self.get_config_entries()
        if not entries:
            return ""

        config_lines = [f"Host {hostname}"]
        for key, value in entries:
            config_lines.append(f"    {key} {value}")

        return "\n".join(config_lines)

    def get_extra_ssh_config(self):
        """Get extra SSH config as a string for saving"""
        return "\n".join(f"{key} {value}" for key, value in self.get_config_entries())

    def set_extra_ssh_config(self, config_string):
        """Set extra SSH config from a string"""
        logger.debug(f"set_extra_ssh_config called with: '{config_string}'")

        # A blank snapshot must clear previously loaded Advanced options, not
        # leave stale options (and their convenience switches) in the editor.
        config_string = config_string or ""
        entries = []
        for line in config_string.split('\n'):
            line = line.strip()
            if line and not line.startswith('#'):
                # "Keyword value" or "Keyword=value", any whitespace between.
                parts = re.split(r'\s*=\s*|\s+', line, maxsplit=1)
                key = parts[0].strip()
                value = parts[1].strip() if len(parts) == 2 and parts[1].strip() else "yes"
                if key.lower() == 'host':
                    continue
                entries.append((key, value))

        logger.debug(f"Parsed entries: {entries}")
        self.set_config_entries(entries)
        # Update preview after loading data
        self.update_config_preview()


_KEY_BADGE_CSS_REGISTERED = False


def _ensure_key_badge_css():
    """The .key-order-badge / .key-type-pill styles now live in the bundled
    style.css (loaded once at startup); nothing to register here."""
    return


def _accent_hex():
    """Current libadwaita accent colour as #RRGGBB (theme-aware)."""
    try:
        sm = Adw.StyleManager.get_default()
        rgba = sm.get_accent_color().to_standalone_rgba(sm.get_dark())
        return "#%02x%02x%02x" % (
            int(rgba.red * 255), int(rgba.green * 255), int(rgba.blue * 255))
    except Exception:
        return "#3584e4"  # GNOME blue fallback


def _type_tag_markup(ktype):
    """Pango markup for a key-type tag (e.g. ED25519) tinted with the accent
    colour — used inside an Adw.ActionRow subtitle, which is text-only."""
    if not ktype:
        return ""
    accent = _accent_hex()
    return (f"<span background='{accent}' bgalpha='12%' foreground='{accent}' "
            f"weight='bold'> {GLib.markup_escape_text(ktype)} </span>")


@Gtk.Template(resource_path="/io/github/mfat/sshpilot/ui/key_chooser_dialog.ui")
class KeyChooserDialog(Adw.Window):
    """Modal chooser listing keys on disk and in the agent across two tabs.

    Each tab is a boxed list of selectable rows showing type · fingerprint ·
    comment/path. Checked rows are committed via ``on_add(path)`` when the user
    presses Add. Agent keys are materialised to a real path at add time.
    """

    __gtype_name__ = 'SshPilotKeyChooserDialog'

    cancel_btn = Gtk.Template.Child()
    add_btn = Gtk.Template.Child()
    stack = Gtk.Template.Child()

    def __init__(self, parent, *, disk_keys, agent_keys, existing_paths,
                 on_add, on_browse=None):
        super().__init__()
        if parent is not None:
            self.set_transient_for(parent)
        install_esc_to_close(self)

        self._on_add = on_add
        self._on_browse = on_browse
        self._checks = []  # (payload, check_button); payload is path or callable
        self._existing = {
            os.path.realpath(os.path.expanduser(p))
            for p in (existing_paths or []) if p
        }

        # Static shell (toolbar, header Cancel/Add, view switcher + stack) is in
        # the template; the disk/agent pages are built and added here.
        self.cancel_btn.connect("clicked", lambda *_a: self.close())
        self.add_btn.connect("clicked", self._on_add_clicked)

        self.stack.add_titled_with_icon(
            self._build_disk_page(disk_keys), "disk", _("On disk"),
            "computer-symbolic")
        self.stack.add_titled_with_icon(
            self._build_agent_page(agent_keys), "agent", _("In agent"),
            "dialog-password-symbolic")

    # ---- page builders --------------------------------------------------
    def _wrap_group(self, group):
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.set_margin_top(12); box.set_margin_bottom(12)
        box.set_margin_start(12); box.set_margin_end(12)
        box.append(group)
        scrolled.set_child(box)
        return scrolled

    def _build_disk_page(self, disk_keys):
        group = Adw.PreferencesGroup()
        for item in disk_keys:
            group.add(self._make_choice_row(
                title=item.get("name") or item.get("path"),
                ktype=item.get("ktype"),
                meta=item.get("meta"),
                path=item.get("path"),
                payload=item.get("path"),
                dedup_path=item.get("path"),
            ))
        if not disk_keys:
            group.add(self._placeholder_row(_("No private keys found in ~/.ssh")))
        if callable(self._on_browse):
            try:
                browse = Adw.ButtonRow(title=_("Browse…"), start_icon_name="folder-symbolic")
            except AttributeError:
                # Adw.ButtonRow requires libadwaita >= 1.6 (GNOME 47). On older
                # runtimes such as Ubuntu 24.04 (libadwaita 1.5) we fall back to
                # an AdwActionRow — which defaults to activatable=FALSE, so
                # GtkListBox never emits ::row-activated for it and the
                # "activated" handler below can never fire. That is why Browse
                # silently did nothing there (issue #1103); make it activatable.
                browse = Adw.ActionRow(title=_("Browse…"))
                browse.set_activatable(True)
                try:
                    browse.add_prefix(Gtk.Image.new_from_icon_name("folder-symbolic"))
                except Exception:
                    pass
            browse.connect("activated", self._on_browse_clicked)
            group.add(browse)
        return self._wrap_group(group)

    def _build_agent_page(self, agent_keys):
        group = Adw.PreferencesGroup()
        for item in agent_keys:
            group.add(self._make_choice_row(
                title=item.get("title"),
                ktype=item.get("ktype"),
                meta=item.get("meta"),
                path=None,
                payload=item.get("materializer"),
                dedup_path=None,
            ))
        if not agent_keys:
            group.add(self._placeholder_row(_("No keys loaded in ssh-agent")))
        return self._wrap_group(group)

    def _placeholder_row(self, text):
        row = Adw.ActionRow(title=text)
        row.set_sensitive(False)
        return row

    def _make_choice_row(self, *, title, ktype=None, meta=None, path=None,
                         payload, dedup_path):
        row = Adw.ActionRow(title=title or _("key"))
        check = Gtk.CheckButton()
        check.set_valign(Gtk.Align.CENTER)
        already = bool(dedup_path) and (
            os.path.realpath(os.path.expanduser(dedup_path)) in self._existing)
        meta_text = meta or ""
        if already:
            meta_text = (meta_text + " · " if meta_text else "") + _("Added")

        # Subtitle: type tag + fingerprint on top, the path dimmed below.
        tag = _type_tag_markup(ktype)
        first = "  ".join(p for p in (tag, GLib.markup_escape_text(meta_text) if meta_text else "") if p)
        lines = []
        if first:
            lines.append(first)
        if path:
            lines.append(f"<span alpha='55%'>{GLib.markup_escape_text(path)}</span>")
        if lines:
            row.set_subtitle("\n".join(lines))
            try:
                row.set_subtitle_lines(len(lines))
            except Exception:
                pass

        row.add_prefix(check)
        if already:
            check.set_active(True)
            check.set_sensitive(False)
            row.set_sensitive(False)
        else:
            check.connect("toggled", lambda *_a: self._update_add_sensitivity())
            row.set_activatable_widget(check)
            self._checks.append((payload, check))
        return row

    # ---- actions --------------------------------------------------------
    def _update_add_sensitivity(self):
        self.add_btn.set_sensitive(any(c.get_active() for _p, c in self._checks))

    def _on_add_clicked(self, *_a):
        for payload, check in self._checks:
            if not check.get_active():
                continue
            try:
                path = payload() if callable(payload) else payload
            except Exception:
                logger.debug("Key chooser: failed to resolve a selection", exc_info=True)
                path = None
            if path:
                self._on_add(path)
        self.close()

    def _on_browse_clicked(self, *_a):
        logger.debug("Key chooser: Browse row activated")

        def _chosen(path):
            if path:
                self._on_add(path)
            self.close()
        try:
            # Pass THIS dialog as the parent: it's the topmost window the
            # user is looking at when they click Browse, stacked above
            # ConnectionDialog. Letting the callback default to
            # ConnectionDialog would reopen the file chooser one layer below
            # the visible modal (issue #1103 regression).
            self._on_browse(_chosen, self)
        except Exception:
            logger.debug("Key chooser browse failed", exc_info=True)


class FileListEditor(Adw.PreferencesGroup):
    """An editable list of file paths shown as an Adwaita preferences group.

    The group *title* is the section label (e.g. "Identity files (private
    keys)"); each path is an AdwActionRow with an optional per-key passphrase
    button and a remove button. The bottom of the group holds one Adw.ButtonRow
    per *add action* \u2014 e.g. "Add key from disk" and "Add key from agent" \u2014 so
    different key sources are never mixed in a single menu.

    add_actions: list of dicts, each:
        {'label': str, 'icon': str (optional),
         'discover': callable() -> [(display, value)],
         'browse':  callable(on_chosen) (optional)}
    A *value* may be a path string or a zero-arg callable returning a path
    (used to materialise an agent key's public key on demand).
    """

    __gtype_name__ = 'SshPilotFileListEditor'

    def __init__(self, *, title, add_actions=None,
                 with_passphrase=False, connection_manager=None,
                 parent_window=None,
                 on_changed=None, verify=None, rows_group=None,
                 add_at_bottom=False, empty_placeholder=None,
                 reorderable=False):
        super().__init__()
        self.set_title(title)
        self._model = PathList()
        self._rows = []
        self._with_passphrase = with_passphrase
        self._reorderable = reorderable
        self._connection_manager = connection_manager
        self._parent_window = parent_window
        self._on_changed = on_changed
        self._rows_group = rows_group or self
        self._rows_visible = True
        self._add_at_bottom = add_at_bottom
        self._empty_row = None
        if empty_placeholder:
            self._empty_row = Adw.ActionRow(title=empty_placeholder)
            self._empty_row.set_sensitive(False)
            self._empty_row.set_activatable(False)
        # verify(path, passphrase) -> bool before storing (None disables it).
        self._verify = verify

        # Add actions sit in the group header by default, or in list rows below
        # the path rows when add_at_bottom is True.
        self._add_rows = []
        self._add_buttons = []
        add_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        add_box.set_valign(Gtk.Align.CENTER)
        for action in (add_actions or []):
            icon = action.get('icon', 'list-add-symbolic')
            label = action.get('label', '')
            btn = Gtk.Button()
            if label:
                btn.set_child(Adw.ButtonContent(
                    icon_name=icon,
                    label=label,
                ))
            else:
                btn.set_icon_name(icon)
                btn.add_css_class('flat')
                btn.set_tooltip_text(action.get('tooltip') or _("Add"))
            btn.connect('clicked', self._on_add_clicked, action)
            if add_at_bottom:
                row = Adw.ActionRow()
                row.set_activatable(False)
                btn.set_valign(Gtk.Align.CENTER)
                btn.set_halign(Gtk.Align.START)
                row.add_prefix(btn)
                row._add_button = btn
                self._add_rows.append(row)
            else:
                add_box.append(btn)
                self._add_buttons.append(btn)
        if self._add_buttons:
            self.set_header_suffix(add_box)
        if self._add_at_bottom:
            for row in self._add_rows:
                self._add_row_widget(row)
        self._sync_empty_placeholder()

    # ---- public API -----------------------------------------------------
    def get_paths(self):
        return self._model.get()

    def set_paths(self, paths):
        for row in list(self._rows):
            if row.get_parent() is not None:
                self._remove_row_widget(row)
        self._rows = []
        self._model.set(paths)
        for p in self._model.get():
            self._append_key_row(p)
        self._ensure_add_rows_last()
        self._sync_empty_placeholder()

    def set_visible(self, visible):
        super().set_visible(visible)
        self._rows_visible = visible
        for row in self._rows:
            row.set_visible(visible)
        for row in self._add_rows:
            row.set_visible(visible)
        if self._empty_row is not None:
            self._empty_row.set_visible(visible)

    def set_sensitive(self, sensitive):
        super().set_sensitive(sensitive)
        for row in self._rows:
            row.set_sensitive(sensitive)
        for row in self._add_rows:
            row.set_sensitive(sensitive)

    def add_path(self, path):
        if self._model.add(path):
            self._append_key_row(self._model.get()[-1])
            self._emit_changed()

    # ---- internals ------------------------------------------------------
    def _emit_changed(self):
        if callable(self._on_changed):
            try:
                self._on_changed(self)
            except Exception:
                logger.debug("FileListEditor on_changed callback failed", exc_info=True)

    def _ensure_add_rows_last(self):
        """Re-append the add buttons so they stay below the key rows, in order."""
        for btn in self._add_rows:
            if btn.get_parent() is not None:
                self._remove_row_widget(btn)
        for btn in self._add_rows:
            self._add_row_widget(btn)

    def set_empty_placeholder(self, text):
        """Change what the empty list says (``empty_placeholder`` set it)."""
        if self._empty_row is not None:
            self._empty_row.set_title(text)

    def _sync_empty_placeholder(self):
        """Show or hide the empty-state row above the add button."""
        if self._empty_row is None:
            return
        if self._model.get():
            if self._empty_row.get_parent() is not None:
                self._remove_row_widget(self._empty_row)
            return
        if self._empty_row.get_parent() is not None:
            return
        for btn in self._add_rows:
            if btn.get_parent() is not None:
                self._remove_row_widget(btn)
        self._add_row_widget(self._empty_row)
        for btn in self._add_rows:
            self._add_row_widget(btn)

    def _add_row_widget(self, row):
        row.set_visible(self._rows_visible)
        self._rows_group.add(row)

    def _remove_row_widget(self, row):
        parent = row.get_parent()
        if parent is not None and hasattr(parent, 'remove'):
            parent.remove(row)

    def _append_key_row(self, path):
        for btn in self._add_rows:
            if btn.get_parent() is not None:
                self._remove_row_widget(btn)
        if self._with_passphrase:
            row = self._make_key_expander_row(path)
        else:
            row = Adw.ActionRow(title=os.path.basename(path) or path, subtitle=path)
            try:
                row.set_subtitle_lines(1)
            except Exception:
                pass
            remove_btn = Gtk.Button(icon_name='user-trash-symbolic')
            remove_btn.add_css_class('flat')
            remove_btn.set_valign(Gtk.Align.CENTER)
            remove_btn.set_tooltip_text(_("Remove"))
            remove_btn.connect('clicked', lambda _b, p=path, r=row: self._remove_row(p, r))
            row.add_suffix(remove_btn)
        row._path = path
        if self._reorderable:
            self._setup_row_dnd(row)
        self._add_row_widget(row)
        self._rows.append(row)
        for btn in self._add_rows:
            self._add_row_widget(btn)
        self._renumber_rows()
        self._sync_empty_placeholder()

    def _renumber_rows(self):
        """Keep the circular order badges in sync with each key's position."""
        n = 0
        for row in self._rows:
            badge = getattr(row, '_order_badge', None)
            if badge is None:
                continue
            n += 1
            badge.set_label(str(n))

    # ---- drag-and-drop reordering ----------------------------------------
    def _setup_row_dnd(self, row):
        """Let *row* be dragged onto another row to change the offer order."""
        handle = Gtk.Image.new_from_icon_name('list-drag-handle-symbolic')
        handle.set_valign(Gtk.Align.CENTER)
        handle.add_css_class('dim-label')
        row.add_prefix(handle)

        source = Gtk.DragSource()
        source.set_actions(Gdk.DragAction.MOVE)
        source.connect('prepare', self._on_drag_prepare, row)
        source.connect('drag-begin', self._on_drag_begin, row)
        row.add_controller(source)

        target = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
        target.connect('drop', self._on_drop, row)
        row.add_controller(target)

    def _on_drag_prepare(self, _source, _x, _y, row):
        path = getattr(row, '_path', None)
        if not path or not row.get_sensitive():
            return None
        return Gdk.ContentProvider.new_for_value(path)

    def _on_drag_begin(self, source, _drag, row):
        try:
            source.set_icon(Gtk.WidgetPaintable.new(row), 0, 0)
        except Exception:
            pass

    def _on_drop(self, _target, value, _x, y, row):
        src_path = str(value)
        dest_path = getattr(row, '_path', None)
        paths = self._model.get()
        # Only accept drags that originate from this editor's own rows.
        if src_path not in paths or dest_path not in paths or src_path == dest_path:
            return False
        src_index = paths.index(src_path)
        dest_index = paths.index(dest_path)
        # Dropping on the lower half of a row inserts after it, upper half before.
        after = y > row.get_height() / 2
        new_index = dest_index - (1 if src_index < dest_index else 0) + (1 if after else 0)
        if not self._model.move(src_path, new_index):
            return False
        self._sync_row_order()
        self._emit_changed()
        return True

    def _sync_row_order(self):
        """Re-attach the existing row widgets in model order (preserves entry state)."""
        order = {p: i for i, p in enumerate(self._model.get())}
        self._rows.sort(key=lambda r: order.get(getattr(r, '_path', None), len(order)))
        for row in self._rows:
            if row.get_parent() is not None:
                self._remove_row_widget(row)
        for row in self._rows:
            self._add_row_widget(row)
        self._ensure_add_rows_last()
        self._renumber_rows()

    def _make_key_expander_row(self, path):
        """A key row with its passphrase entry shown beside it (two columns)."""
        _ensure_key_badge_css()
        norm = os.path.realpath(os.path.expanduser(path))
        ktype, _fp, _comment = _fingerprint_for_path(path)
        # Key list shows name as title; the type tag + path live in the subtitle.
        # The fingerprint is only shown in the key selector dialog.
        row = Adw.ActionRow(title=os.path.basename(path) or path)
        tag = _type_tag_markup(ktype)
        row.set_subtitle("  ".join(p for p in (tag, GLib.markup_escape_text(path)) if p))
        try:
            row.set_subtitle_lines(1)
        except Exception:
            pass

        # Prefixes render as number, then icon (add_prefix prepends, so the
        # icon is added first and the badge last to get this order).
        key_icon = Gtk.Image.new_from_icon_name('dialog-password-symbolic')
        key_icon.set_valign(Gtk.Align.CENTER)
        row.add_prefix(key_icon)

        # Order badge (number in a circle) reflecting the offer order.
        badge = Gtk.Label(label="")
        badge.add_css_class('key-order-badge')
        badge.set_valign(Gtk.Align.CENTER)
        badge.set_halign(Gtk.Align.CENTER)
        row.add_prefix(badge)
        row._order_badge = badge

        # Second column: per-key passphrase entry, always visible next to the key.
        pass_entry = Gtk.PasswordEntry()
        pass_entry.set_show_peek_icon(True)
        row._pass_saved = False
        pass_entry.connect(
            "notify::visibility",
            lambda _entry, r=row, e=pass_entry, n=norm: self._on_passphrase_visibility_changed(
                r, e, n
            ),
        )
        pass_entry.set_valign(Gtk.Align.CENTER)
        pass_entry.set_width_chars(18)
        try:
            pass_entry.set_property('placeholder-text', _("Key passphrase"))
        except Exception:
            pass
        row._pass_initial = ''
        # A stored passphrase can come from a slow secret backend (rbw on a large vault
        # is ≈1s per lookup), so load it off the main thread: the dialog opens instantly
        # and the entry fills in when ready, unless the user is already typing.
        if self._connection_manager is not None or getattr(self, '_parent_window', None) is not None:
            self._load_passphrase_async(pass_entry, row, norm)
        # Clear the error state as soon as the user edits the value again.
        pass_entry.connect('changed', lambda e: e.remove_css_class('error'))
        # Commit on Enter and when focus leaves the entry.
        pass_entry.connect('activate', self._commit_passphrase, path, norm)
        focus = Gtk.EventControllerFocus()
        focus.connect('leave', lambda _c, e=pass_entry, p=path, n=norm: self._commit_passphrase(e, p, n))
        pass_entry.add_controller(focus)
        row.add_suffix(pass_entry)
        # Track the entry on the row so the save flow can flush all passphrases at once.
        row._pass_entry = pass_entry
        row._pass_path = path
        row._pass_norm = norm

        remove_btn = Gtk.Button(icon_name='user-trash-symbolic')
        remove_btn.add_css_class('flat')
        remove_btn.set_valign(Gtk.Align.CENTER)
        remove_btn.set_tooltip_text(_("Remove"))
        remove_btn.connect('clicked', lambda _b, p=path, r=row: self._remove_row(p, r))
        row.add_suffix(remove_btn)
        return row

    def _load_passphrase_async(self, pass_entry, row, norm):
        """Load the saved passphrase into the masked editor field."""
        parent = getattr(self, '_parent_window', None)
        client = getattr(parent, 'client', None)
        use_daemon = (
            callable(getattr(parent, '_daemon_ready', None))
            and parent._daemon_ready()
            and callable(getattr(client, 'reveal_key_passphrase', None))
        )
        if not use_daemon:
            return

        def _apply(value):
            try:
                if type(value) is str:
                    if not pass_entry.get_text():
                        pass_entry.set_text(value)
                        row._pass_initial = value
                    row._pass_saved = bool(value)
                else:
                    row._pass_saved = bool(value)
                if row._pass_saved and hasattr(pass_entry, 'set_show_peek_icon'):
                    pass_entry.set_show_peek_icon(True)
            except Exception:
                pass
            return False

        def _start_worker():
            def worker():
                try:
                    secret = client.reveal_key_passphrase(norm)
                    try:
                        value = secret.decode('utf-8')
                    finally:
                        secret[:] = b'\0' * len(secret)
                        secret.clear()
                except Exception:
                    logger.warning("Daemon key passphrase reveal unavailable", exc_info=True)
                    value = False
                GLib.idle_add(_apply, value)

            threading.Thread(target=worker, daemon=True).start()

        _reveal_after_unlock(parent, parent, _start_worker)

    def _on_passphrase_visibility_changed(self, row, pass_entry, norm):
        try:
            visible = bool(pass_entry.get_visibility())
        except Exception:
            return
        if not visible or pass_entry.get_text() or not getattr(row, '_pass_saved', False):
            return
        if getattr(row, '_pass_reveal_pending', False):
            return
        row._pass_reveal_pending = True
        parent = getattr(self, '_parent_window', None)
        client = getattr(parent, 'client', None)
        use_daemon = (
            callable(getattr(parent, '_daemon_ready', None))
            and parent._daemon_ready()
            and callable(getattr(client, 'reveal_key_passphrase', None))
        )
        if not use_daemon:
            row._pass_reveal_pending = False
            return

        def apply(value):
            try:
                if value and not pass_entry.get_text():
                    pass_entry.set_text(value)
                    row._pass_initial = value
                if not value:
                    pass_entry.set_visibility(False)
            except Exception:
                pass
            row._pass_reveal_pending = False
            return False

        def _start_worker():
            def worker():
                value = ''
                try:
                    secret = client.reveal_key_passphrase(norm)
                    try:
                        value = secret.decode('utf-8')
                    finally:
                        secret[:] = b'\0' * len(secret)
                        secret.clear()
                except Exception:
                    logger.warning("Daemon key passphrase reveal unavailable", exc_info=True)
                    value = ''
                GLib.idle_add(apply, value)

            threading.Thread(target=worker, daemon=True).start()

        def _on_declined():
            row._pass_reveal_pending = False

        _reveal_after_unlock(parent, parent, _start_worker, on_declined=_on_declined)

    def _commit_passphrase(self, pass_entry, path, norm, force=False):
        """Validate an edited passphrase; persistence is deferred to dialog save."""
        text = pass_entry.get_text()
        # A passphrase loaded from the daemon is already an authoritative
        # stored value.  Saving an unrelated connection field must not ask
        # OpenSSH to re-verify that value: the key may have been rotated,
        # temporarily unavailable, or the dialog may have been opened while
        # daemon mode confirmation was still pending.  Only a new/edited value
        # needs validation before it is queued for protected storage.
        for row in getattr(self, '_rows', ()):
            if getattr(row, '_pass_entry', None) is pass_entry:
                if text == (getattr(row, '_pass_initial', '') or ''):
                    pass_entry.remove_css_class('error')
                    return True
                break
        if text and callable(self._verify):
            secret = bytearray(text.encode("utf-8"))
            try:
                ok = bool(self._verify(path, secret))
            except Exception:
                ok = False
            finally:
                secret[:] = b"\0" * len(secret)
                secret.clear()
            if not ok:
                pass_entry.add_css_class('error')
                return False
        pass_entry.remove_css_class('error')
        return True

    def _passphrase_rows(self):
        """(entry, path, norm) for each key row that carries a passphrase entry."""
        out = []
        for row in self._rows:
            entry = getattr(row, '_pass_entry', None)
            if entry is not None:
                out.append((entry, getattr(row, '_pass_path', None),
                            getattr(row, '_pass_norm', None)))
        return out

    def has_pending_passphrases(self) -> bool:
        """True if any key row's passphrase changed — a store or a clear — pending save."""
        if not self._with_passphrase:
            return False
        for row in self._rows:
            entry = getattr(row, '_pass_entry', None)
            if entry is None:
                continue
            try:
                if entry.get_text() != (getattr(row, '_pass_initial', '') or ''):
                    return True
            except Exception:
                pass
        return False

    def pending_passphrase_operations(self):
        """Return changed passphrases as GTK-free worker operations.

        Each tuple is ``("store"|"delete", normalized_path, value)``.  Reading and
        validating entries stays on the GTK thread; only backend I/O uses these snapshots.
        """
        operations = []
        for entry, path, norm in self._passphrase_rows():
            try:
                if not self._commit_passphrase(entry, path, norm):
                    return None
                text = entry.get_text()
                row = next(
                    (candidate for candidate in self._rows
                     if getattr(candidate, '_pass_entry', None) is entry),
                    None,
                )
                initial = getattr(row, '_pass_initial', '') if row is not None else ''
                if text == initial:
                    continue
                operations.append(('store' if text else 'delete', norm, text))
            except Exception:
                logger.debug("Failed to collect passphrase for %s", norm, exc_info=True)
        return operations

    def _remove_row(self, path, row):
        self._model.remove(path)
        try:
            self._remove_row_widget(row)
        except Exception:
            pass
        if row in self._rows:
            self._rows.remove(row)
        self._renumber_rows()
        self._sync_empty_placeholder()
        self._emit_changed()

    def _on_add_clicked(self, row, action):
        # A 'chooser' action opens a custom dialog instead of the inline popover.
        chooser = action.get('chooser')
        if callable(chooser):
            chooser(self)
            return

        popover = Gtk.Popover()
        popover.set_parent(row)
        popover.set_position(Gtk.PositionType.TOP)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        for m in ('top', 'bottom', 'start', 'end'):
            getattr(box, f'set_margin_{m}')(6)

        present = set(self._model.get())
        discover = action.get('discover')
        items = []
        if callable(discover):
            try:
                items = discover() or []
            except Exception:
                logger.debug("FileListEditor discover() failed", exc_info=True)
                items = []
        fresh = [(d, v) for d, v in items if callable(v) or (v and v not in present)]
        rendered_any = False
        for display, value in fresh:
            item = Gtk.Button(label=display)
            item.add_css_class('flat')
            try:
                item.get_child().set_halign(Gtk.Align.START)
            except Exception:
                pass
            # Close the popover first, then add on the next idle tick: adding a
            # row reparents the add-button rows to keep them last, which would
            # crash if done while a popover is still anchored to one of them.
            item.connect('clicked', lambda _x, v=value, pop=popover: (
                pop.popdown(), GLib.idle_add(self._add_value, v)))
            box.append(item)
            rendered_any = True

        if not rendered_any and not action.get('browse'):
            none_lbl = Gtk.Label(label=_("Nothing detected"))
            none_lbl.add_css_class('dim-label')
            none_lbl.set_margin_start(6)
            none_lbl.set_margin_end(6)
            box.append(none_lbl)

        browse = action.get('browse')
        if callable(browse):
            if rendered_any:
                box.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            browse_item = Gtk.Button(label=_("Browse\u2026"))
            browse_item.add_css_class('flat')
            browse_item.connect('clicked', lambda _x, pop=popover, b=browse: (pop.popdown(), self._do_browse(b)))
            box.append(browse_item)

        popover.set_child(box)
        popover.popup()

    def _add_value(self, value):
        """Add a path, resolving a callable value (materialise-on-add) first."""
        try:
            path = value() if callable(value) else value
        except Exception:
            logger.debug("FileListEditor value producer failed", exc_info=True)
            path = None
        if path:
            self.add_path(path)

    def _do_browse(self, browse):
        if callable(browse):
            try:
                browse(self.add_path)
            except Exception:
                logger.debug("FileListEditor browse() failed", exc_info=True)

@Gtk.Template(resource_path="/io/github/mfat/sshpilot/ui/connection_dialog.ui")
class ConnectionDialog(
    Adw.Window,
    KeySourcesMixin,
    ConnectionDialogLoginProfileMixin,
    ConnectionDialogValidationMixin,
    ConnectionDialogFieldHelpersMixin,
    ConnectionDialogPortForwardingMixin,
    ConnectionDialogForwardStaysMixin,
    ConnectionDialogOverridesMixin,
    ConnectionDialogEffectiveMixin,
    ConnectionDialogSearchMixin,
    ConnectionDialogHostNamesMixin,
    ConnectionDialogRouteMixin,
    ConnectionDialogMultiplexMixin,
    ConnectionDialogLoginCheckMixin,
):
    """Dialog for adding/editing SSH connections using custom layout with pinned buttons"""

    __gtype_name__ = 'ConnectionDialog'

    __gsignals__ = {
        # Config, metadata, secrets and completion deliberately travel as
        # separate objects.  In particular, secret values must never be added
        # to the dictionary that is accepted by ConnectionManager or encoded
        # into a daemon mutation DTO.
        'connection-saved': (
            GObject.SignalFlags.RUN_FIRST, None,
            (object, object, object, object),
        ),
        # The whole save (settings, metadata and secrets) succeeded and the
        # dialog is about to close. ``_saved_connection_id`` names the saved
        # connection and ``connect_after_save`` says whether the user chose
        # Save and Connect.
        'save-finished': (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    class SaveRequest:
        """Claimable, cancellable, exactly-once save completion."""

        def __init__(self, callback):
            self.claimed = False
            self.completed = False
            self.cancelled = False
            self._callback = callback

        def claim(self):
            self.claimed = True
            return self

        def complete(self, ok, result=None, meta_error=None):
            # Synchronous consumers claim implicitly by completing; asynchronous
            # consumers must call claim() before returning from signal dispatch.
            self.claimed = True
            if self.completed or self.cancelled:
                return None
            self.completed = True
            return self._callback(ok, result, meta_error)

        __call__ = complete

        def cancel(self):
            if not self.completed:
                self.cancelled = True

    content_mount = Gtk.Template.Child()
    cancel_button = Gtk.Template.Child()
    save_button = Gtk.Template.Child()
    test_connection_button = Gtk.Template.Child()
    test_connection_icon = Gtk.Template.Child()
    advanced_config_button = Gtk.Template.Child()
    config_buttons_box = Gtk.Template.Child()
    split_view = Gtk.Template.Child()
    sidebar_page = Gtk.Template.Child()
    sidebar_list = Gtk.Template.Child()
    sidebar_stack = Gtk.Template.Child()
    search_button = Gtk.Template.Child()
    search_bar = Gtk.Template.Child()
    search_entry = Gtk.Template.Child()
    search_results = Gtk.Template.Child()
    content_page = Gtk.Template.Child()
    content_title = Gtk.Template.Child()
    content_stack = Gtk.Template.Child()
    narrow_breakpoint = Gtk.Template.Child()

    def __init__(self, parent, connection=None, connection_manager=None, force_split_from_group=False, split_group_source=None, split_original_nickname=None, as_new=False):
        super().__init__()
        
        self.parent_window = parent
        self.connection = connection
        self.connection_manager = connection_manager
        # as_new: pre-fill from *connection* but save as a brand-new entry
        # (CLI "Save as new connection" after an ad-hoc session).
        self.is_editing = connection is not None and not as_new
        #: The unsaved session's connection this dialog was opened to save.
        self.unsaved_source = connection if as_new else None

        self.force_split_from_group = bool(force_split_from_group)
        self.split_group_source = split_group_source or (getattr(connection, 'source', None) if connection else None)
        if split_original_nickname:
            self.split_original_nickname = split_original_nickname
        elif connection is not None:
            self.split_original_nickname = getattr(connection, 'nickname', '')
        else:
            self.split_original_nickname = ''

        self._loading_connection_data = False
        self._loading_switch_lines = False
        self._active_key_path: Optional[str] = None

        # Daemon editor-snapshot state.  A daemon edit is gated on the
        # authoritative ``ConnectionEditorDetails`` response: Save stays
        # disabled and the form stays unpopulated until it arrives, and a
        # failed fetch permanently disables Save. ``_daemon_generation`` is
        # None until loaded (never a zero sentinel).
        self._editor_source = 'local'  # 'daemon' when the DTO flow owns the form
        self._daemon_editor_loaded = False
        self._daemon_generation: Optional[int] = None
        self._editor_load_failed = False

        self.set_title(_('Edit Connection') if self.is_editing else _('New Connection'))
        # Set modal and transient parent to ensure dialog stays on top
        self.set_modal(True)
        self.set_transient_for(parent)
        # Register with the app so routed prompts (e.g. a vault master-password
        # unlock triggered while this dialog is open) can find this modal
        # window as their parent — a bare Adw.Window is otherwise absent from
        # Gtk.Application.get_windows().
        from .window_dialogs import associate_window_with_parent_application
        associate_window_with_parent_application(self, parent)
        # Room for the section sidebar beside a full-width page.
        self.set_default_size(880, 680)
        try:
            self.sidebar_page.set_title(self.get_title())
        except Exception:
            pass
        
        self.validator = SSHConnectionValidator()
        self.validation_results: Dict[str, ValidationResult] = {}
        self._save_buttons = []
        self._active_save_request = None
        self.connect('close-request', self._cancel_active_save_request)
        self.connect('close-request', lambda *_a: self._cancel_effective_refresh())
        self.connect('close-request', self._forget_dropped_forwards)
        self.connect('notify::is-active', self._on_dialog_active_changed)
        
        # Fills the form too, once: a second, later load would put the old
        # values back over what the user typed meanwhile.
        self.setup_ui()

    def _cancel_active_save_request(self, *_args):
        request = self._active_save_request
        if request is not None:
            request.cancel()
            self._active_save_request = None
        return False
    
    def setup_ui(self):
        """Wire the dynamic content + buttons into the template skeleton."""
        # The skeleton (split view, header bars with Cancel/Save, the SSH
        # configuration buttons) lives in connection_dialog.blp; here the
        # pages go into content_stack and their rows into the sidebar.
        self.preferences_content = self.create_preferences_content()

        self.cancel_button.connect("clicked", self.on_cancel_clicked)
        self.save_button.connect("clicked", self._on_save_button_clicked)
        self._save_buttons = [self.save_button]
        self.connect_after_save = False
        editor_actions = Gio.SimpleActionGroup()
        self._save_connect_action = Gio.SimpleAction.new("save-connect", None)
        self._save_connect_action.connect(
            "activate", lambda *_a: self.save_and_connect()
        )
        editor_actions.add_action(self._save_connect_action)
        self.insert_action_group("editor", editor_actions)
        try:
            self.save_button.set_dropdown_tooltip(_("Save and Connect"))
        except Exception:
            pass
        self._setup_config_buttons()
        self._setup_login_check()
        self.setup_keyboard_shortcuts()

        # Install inline validators for key fields
        try:
            self._install_inline_validators()
        except Exception as e:
            logger.debug(f"Failed to install inline validators: {e}")
        # After building views, populate existing data if editing
        try:
            self.load_connection_data()
            # Re-run validations after loading existing values
            try:
                self._run_initial_validation()
            except Exception:
                pass
        except Exception as e:
            logger.error(f"Failed to populate connection data: {e}")
        try:
            self._start_override_awareness()
        except Exception:
            logger.debug("Override awareness unavailable", exc_info=True)
        # Saving a search-box target: fill in what its session used.
        if self._typed_target_directives() is not None:
            try:
                self._load_inherited_values_async()
            except Exception:
                logger.debug("Could not start inherited-value lookup", exc_info=True)
        try:
            self.start_login_profile_load()
        except Exception:
            logger.debug("Login profile picker unavailable", exc_info=True)
        self._wire_content_title()

    def _build_connection_tab_pages(self):
        """Build the connection editor tab pages as (name, title, widget) tuples."""

        def _page_box():
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            box.set_margin_top(12)
            box.set_margin_bottom(24)
            box.set_margin_start(24)
            box.set_margin_end(24)
            return box

        general_page = _page_box()
        # Container for declarative FieldSpec rows rendered when a plugin
        # protocol is selected; empty and hidden for SSH. It goes before
        # Organize, which stays the page's last word for every protocol.
        self._plugin_fields_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._plugin_fields_box.set_visible(False)
        for group in self.build_connection_groups():
            if group is getattr(self, '_organize_group', None):
                general_page.append(self._plugin_fields_box)
            general_page.append(group)

        routing_page = _page_box()
        routing_page.append(self._build_route_group())
        routing_page.append(self._routing_group)

        authentication_page = _page_box()
        for group in self.build_authentication_groups():
            authentication_page.append(group)

        forwarding_page = _page_box()
        for group in self.build_port_forwarding_groups():
            forwarding_page.append(group)

        commands_page = _page_box()
        for group in self.build_commands_groups():
            commands_page.append(group)

        advanced_page = _page_box()
        self.advanced_tab = SSHConfigAdvancedTab(self.connection_manager, parent_dialog=self)
        advanced_group = Adw.PreferencesGroup()
        advanced_group.add(self.advanced_tab)
        advanced_page.append(advanced_group)
        self._wire_switch_lines()

        # Wake on LAN on its own page (built by build_connection_groups above).
        wol_page = _page_box()
        wol_page.append(self._wol_group)

        return [
            ("connection", _("Connection"), general_page),
            ("authentication", _("Authentication"), authentication_page),
            ("routing", _("Routing"), routing_page),
            ("forwarding", _("Port Forwarding"), forwarding_page),
            ("commands", _("Commands"), commands_page),
            ("advanced", _("Extra Options"), advanced_page),
            ("wol", _("Wake on LAN"), wol_page),
        ]

    #: Sidebar icon of each page, bundled where the app ships one
    #: (icon_utils falls back to the icon theme).
    _PAGE_ICONS = {
        "connection": "network-server-symbolic",
        "routing": "connector-symbolic",
        "authentication": "dialog-password-symbolic",
        "forwarding": "mail-forward-symbolic",
        "commands": "utilities-terminal-symbolic",
        "advanced": "preferences-system-symbolic",
        "wol": "system-shutdown-symbolic",
    }

    #: Port Forwarding switches that each stand for one line of the Host
    #: block: (row attribute, keyword, the value the switch writes). They own
    #: that line as the authentication section owns its keywords: it is taken
    #: out of the extra lines on load and joined back on save. Another value
    #: (``SessionType subsystem``, ``ExitOnForwardFailure no``) is not theirs
    #: and stays on the Extra Options page.
    _SWITCH_LINES = (
        ("port_forwarding_only_row", "SessionType", "none"),
        ("exit_on_forward_failure_row", "ExitOnForwardFailure", "yes"),
    )

    @classmethod
    def _split_switch_lines(cls, extra):
        """``(row attributes whose line is there, the other lines)``."""
        owned = {
            f"{keyword.lower()} {value}": name
            for name, keyword, value in cls._SWITCH_LINES
        }
        found, other = set(), []
        for line in (extra or "").splitlines():
            if not line.strip():
                continue
            normalized = " ".join(line.replace("=", " ").split()).lower()
            if normalized in owned:
                found.add(owned[normalized])
            else:
                other.append(line)
        return found, "\n".join(other)

    def _wire_switch_lines(self):
        for name, keyword, _value in self._SWITCH_LINES:
            getattr(self, name).connect(
                "notify::active", self._on_switch_line_toggled, keyword
            )

    def _load_switch_lines(self, found):
        self._loading_switch_lines = True
        try:
            for name, _keyword, _value in self._SWITCH_LINES:
                row = getattr(self, name, None)
                if row is not None:
                    row.set_active(name in found)
        finally:
            self._loading_switch_lines = False

    def _switch_extra_lines(self):
        """The lines of the switches that are on, to join with the others."""
        lines = []
        for name, keyword, value in self._SWITCH_LINES:
            row = getattr(self, name, None)
            if row is not None and row.get_active():
                lines.append(f"{keyword} {value}")
        return lines

    def _on_switch_line_toggled(self, row, _pspec, keyword):
        if getattr(self, '_loading_switch_lines', False):
            return
        advanced_tab = getattr(self, 'advanced_tab', None)
        if row.get_active() and advanced_tab is not None:
            # OpenSSH keeps the first value: another one on the Extra
            # Options page would make the switch do nothing.
            if advanced_tab.get_option(keyword) is not None:
                advanced_tab.remove_option(keyword)
        refresh = getattr(self, '_schedule_effective_refresh', None)
        if callable(refresh):
            refresh()

    # Wider than Adw.PreferencesPage's 600 so the page doesn't feel empty;
    # only reins in content on very wide windows.
    _CLAMP_ARGS = {"maximum_size": 900, "tightening_threshold": 700}

    @classmethod
    def _wrap_page_scrolled(cls, widget):
        """Give a page its own scroller so scroll position doesn't carry over between pages."""
        clamp = Adw.Clamp(**cls._CLAMP_ARGS)
        clamp.set_child(widget)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)
        scrolled.set_child(clamp)
        return scrolled

    def _sidebar_page_icon(self, name):
        """A new image of the page's sidebar icon."""
        try:
            from . import icon_utils
            return icon_utils.new_image_from_icon_name(self._PAGE_ICONS.get(name, ""))
        except Exception:
            return Gtk.Image.new_from_icon_name(self._PAGE_ICONS.get(name, ""))

    def _build_sidebar_row(self, name, title):
        """One sidebar entry, built like a Settings sidebar row.

        The suffix icon marks a page holding a setting that something else
        overrides (_sync_sidebar_override_marks): the banner says those
        fields are marked, and on another page they would not be seen.
        """
        row = Adw.ActionRow()
        try:
            row.set_use_markup(False)
        except Exception:
            pass
        row.set_title(title)
        row.set_name(name)
        row.add_prefix(self._sidebar_page_icon(name))
        mark = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        mark.add_css_class("warning")
        mark.set_tooltip_text(_("A setting on this page is overridden"))
        mark.set_visible(False)
        row.add_suffix(mark)
        row._sshpilot_override_mark = mark
        return row

    def _build_sidebar_navigation(self, pages):
        """Pages in content_stack, one sidebar row each (Settings-window layout).

        Works on every supported libadwaita (NavigationSplitView is 1.4+), so
        there is no separate fallback layout to keep in step.
        """
        stack = self.content_stack
        self._stack_pages = {}
        self._sidebar_rows = {}
        self._page_titles = {}
        self._page_widgets = {}
        for name, title, widget in pages:
            scrolled = self._wrap_page_scrolled(widget)
            self._stack_pages[name] = stack.add_named(scrolled, name)
            self._page_widgets[name] = scrolled
            self._page_titles[name] = title
            row = self._build_sidebar_row(name, title)
            self.sidebar_list.append(row)
            self._sidebar_rows[name] = row

        self._selected_page_name = None
        self._narrow_layout = False
        self._single_page_layout = False
        self.sidebar_list.connect("row-selected", self._on_sidebar_row_selected)
        try:
            if hasattr(Adw, 'LengthUnit'):
                self.split_view.set_sidebar_width_unit(Adw.LengthUnit.SP)
        except Exception:
            pass
        try:
            self.narrow_breakpoint.connect("apply", self._on_narrow_breakpoint, True)
            self.narrow_breakpoint.connect("unapply", self._on_narrow_breakpoint, False)
        except Exception:
            logger.debug("Could not watch the narrow-layout breakpoint", exc_info=True)
        self._setup_sidebar_search()
        if pages:
            self.select_page(pages[0][0])
        return stack

    def create_preferences_content(self):
        """Build the pages and the sidebar that selects them."""
        return self._build_sidebar_navigation(self._build_connection_tab_pages())

    # -- sidebar navigation ------------------------------------------------

    def _on_sidebar_row_selected(self, _listbox, row):
        if row is None:
            return
        name = row.get_name()
        changed = name != getattr(self, '_selected_page_name', None)
        self._selected_page_name = name
        try:
            self.content_stack.set_visible_child_name(name)
        except Exception:
            logger.debug("Could not show page %s", name, exc_info=True)
        self._update_content_title()
        self._sync_forward_stays_banner()
        # Collapsed: go to the page. Only on a real change, so returning to
        # the list (which reselects the current row) doesn't bounce back.
        if changed:
            try:
                if self.split_view.get_collapsed():
                    self.split_view.set_show_content(True)
            except Exception:
                pass

    def select_page(self, name) -> bool:
        """Show page *name* (e.g. ``"authentication"``); False if hidden or unknown."""
        row = (getattr(self, '_sidebar_rows', None) or {}).get(name)
        if row is None or not row.get_visible():
            return False
        if self.sidebar_list.get_selected_row() is not row:
            self.sidebar_list.select_row(row)
        try:
            if self.split_view.get_collapsed():
                self.split_view.set_show_content(True)
        except Exception:
            pass
        return True

    def _page_containing(self, widget):
        """Name of the page *widget* is on, or None."""
        pages = {id(w): name for name, w in (getattr(self, '_page_widgets', None) or {}).items()}
        while widget is not None:
            name = pages.get(id(widget))
            if name is not None:
                return name
            try:
                widget = widget.get_parent()
            except Exception:
                return None
        return None

    def _focus_row(self, row):
        """Bring the row's page forward before focusing it.

        A row on a page that isn't shown cannot take focus, so a Save
        refused over, say, the hostname used to do nothing visible while
        another page was open.
        """
        name = self._page_containing(row)
        if name is not None:
            self.select_page(name)
        super()._focus_row(row)

    def _on_narrow_breakpoint(self, _breakpoint, narrow):
        self._narrow_layout = bool(narrow)
        self._sync_split_layout()

    def _sync_split_layout(self):
        """Collapse to list -> page when narrow, or when one page is left.

        A lone page (e.g. Serial) shows without a sidebar, and without a
        back button to a list of one.
        """
        single = bool(getattr(self, '_single_page_layout', False))
        collapsed = single or bool(getattr(self, '_narrow_layout', False))
        try:
            was_collapsed = self.split_view.get_collapsed()
            self.split_view.set_collapsed(collapsed)
            self.content_page.set_can_pop(not single)
            # Open on the page rather than the list: a new connection starts
            # with typing the host.
            if collapsed and (single or not was_collapsed):
                self.split_view.set_show_content(True)
        except Exception:
            logger.debug("Could not update the split layout", exc_info=True)

    def _wire_content_title(self):
        """Keep the header subtitle on the connection it edits."""
        for name in ('nickname_row', 'hostname_row', 'username_row', 'port_row'):
            row = getattr(self, name, None)
            if row is not None:
                try:
                    row.connect('changed', lambda *_a: self._update_content_title())
                except Exception:
                    pass
        self._update_content_title()

    def _used_row_text(self, row_name: str, keyword: str) -> str:
        """What a row stands for: the typed text, or, while that line has no
        effect (an earlier block, or Settings ▸ SSH Options, decide the
        option), the value OpenSSH uses instead. A title or a route that
        showed the typed "Port 2222" while ssh connects to 2200 says the
        wrong thing."""
        from .connection_dialog_overrides import OVERRIDDEN

        row = getattr(self, row_name, None)
        try:
            typed = (row.get_text() or "").strip() if row is not None else ""
        except Exception:
            typed = ""
        # An inherited username is never filled in, only named by the row's tag.
        inherited = row_name == 'username_row' and not typed
        if inherited or getattr(row, '_sshpilot_override_state', None) == OVERRIDDEN:
            used = (getattr(self, '_effective_resolved', None) or {}).get(keyword)
            if used:
                return str(used).strip()
        return typed

    def _connection_target_text(self) -> str:
        """``user@host:port`` as OpenSSH connects (as typed, but for a line
        that has no effect); the port only when not the default."""
        try:
            host, user, port = self._connection_target()
            if self._selected_protocol_id() == 'ssh':
                host = self._used_row_text('hostname_row', 'hostname')
                user = self._used_row_text('username_row', 'user')
                try:
                    port = int(self._used_row_text('port_row', 'port') or 0)
                except ValueError:
                    port = 0
        except Exception:
            return ""
        if not host:
            return ""
        text = f"{user}@{host}" if user else host
        if self._selected_protocol_id() == 'ssh':
            default_port = 22
        else:
            default_port = getattr(self._selected_protocol_backend(), 'default_port', 0) or 0
        if port and port != default_port:
            text = f"{text}:{port}"
        return text

    def _content_subtitle_text(self) -> str:
        """The header subtitle: an SSH connection's Host alias, the name
        ``ssh <alias>`` takes; until one is typed, and for the other
        protocols, which have none, ``user@host:port``."""
        try:
            if self._selected_protocol_id() == 'ssh':
                row = getattr(self, 'nickname_row', None)
                alias = (row.get_text() or "").strip() if row is not None else ""
                if alias:
                    return alias
        except Exception:
            pass
        return self._connection_target_text()

    def _update_content_title(self):
        name = getattr(self, '_selected_page_name', None)
        title = (getattr(self, '_page_titles', None) or {}).get(name) or _("Connection")
        try:
            self.content_page.set_title(title)
            self.content_title.set_title(title)
            self.content_title.set_subtitle(self._content_subtitle_text())
        except Exception:
            pass

    def _sync_sidebar_override_marks(self):
        """Mark each sidebar entry whose page holds an overridden setting."""
        rows = getattr(self, '_sidebar_rows', None) or {}
        if not rows:
            return
        from .connection_dialog_overrides import OVERRIDDEN

        marked = set()
        try:
            ssh = self._selected_protocol_id() == 'ssh'
        except Exception:
            ssh = True
        if ssh:
            row_count = 0
            for name, page in (getattr(self, '_page_widgets', None) or {}).items():
                pending = [page]
                while pending:
                    widget = pending.pop()
                    if getattr(widget, '_sshpilot_override_state', None) == OVERRIDDEN:
                        marked.add(name)
                        row_count += 1
                    child = widget.get_first_child()
                    while child is not None:
                        pending.append(child)
                        child = child.get_next_sibling()
            # The rest of the count is Advanced's free-form options, which
            # mark their own entries rather than a field row.
            try:
                if self._overridden_field_count() > row_count:
                    marked.add('advanced')
            except Exception:
                pass
        for name, row in rows.items():
            mark = getattr(row, '_sshpilot_override_mark', None)
            if mark is not None:
                mark.set_visible(name in marked)
    
    def setup_keyboard_shortcuts(self):
        """Setup keyboard shortcuts for common actions"""
        
        shortcut_controller = Gtk.ShortcutController()
        
        # Ctrl/Command+S to save
        save_trigger = "<Meta>s" if is_macos() else "<Primary>s"
        
        save_shortcut = Gtk.Shortcut()
        save_shortcut.set_trigger(Gtk.ShortcutTrigger.parse_string(save_trigger))
        save_shortcut.set_action(Gtk.CallbackAction.new(
            lambda widget, args: self._on_save_button_clicked(None)
        ))
        shortcut_controller.add_shortcut(save_shortcut)

        # Ctrl/Command+Enter to save and connect
        connect_shortcut = Gtk.Shortcut()
        connect_shortcut.set_trigger(Gtk.ShortcutTrigger.parse_string(
            "<Meta>Return|<Meta>KP_Enter" if is_macos()
            else "<Primary>Return|<Primary>KP_Enter"
        ))
        connect_shortcut.set_action(Gtk.CallbackAction.new(
            lambda widget, args: self.save_and_connect() or True
        ))
        shortcut_controller.add_shortcut(connect_shortcut)
        
        # Escape to cancel
        cancel_shortcut = Gtk.Shortcut()
        cancel_shortcut.set_trigger(Gtk.ShortcutTrigger.parse_string("Escape"))
        cancel_shortcut.set_action(Gtk.CallbackAction.new(
            lambda widget, args: self.on_cancel_clicked(None)
        ))
        shortcut_controller.add_shortcut(cancel_shortcut)

        # Ctrl/Command+F to search the fields
        search_shortcut = Gtk.Shortcut()
        search_shortcut.set_trigger(Gtk.ShortcutTrigger.parse_string(
            "<Meta>f" if is_macos() else "<Primary>f"
        ))
        search_shortcut.set_action(Gtk.CallbackAction.new(
            lambda widget, args: self.start_search()
        ))
        shortcut_controller.add_shortcut(search_shortcut)

        self.add_controller(shortcut_controller)
    
    def _combined_extra_ssh_config(self) -> str:
        """The Advanced tab's options plus the lines of the authentication
        section, the Share connection row and the Port Forwarding switches.

        All are plain lines of the Host block (``extra_ssh_config``); the
        section and the rows only present their own lines separately.
        """
        other = ''
        if hasattr(self, 'advanced_tab'):
            try:
                other = self.advanced_tab.get_extra_ssh_config()
            except Exception as e:
                logger.error(f"Error getting extra SSH config from advanced tab: {e}")
        section = getattr(self, 'auth_policy', None)
        policy_lines = section.policy.to_lines() if section is not None else []
        return join_extra(other, [
            *policy_lines, *self._multiplex_extra_lines(), *self._switch_extra_lines(),
        ])

    def _on_auth_policy_changed(self) -> None:
        apply_notes = getattr(self, '_apply_override_notes', None)
        if callable(apply_notes):
            apply_notes()
        # The lines changed: ask OpenSSH what the host uses with them.
        self._schedule_effective_refresh()

    def _auth_policy_set_fallback(self, inherited) -> None:
        """What the host inherits without its own authentication lines.

        ``None``: the lookup failed, which is shown as unknown. Once OpenSSH
        itself has answered for the pending block (the draft evaluation,
        see ``connection_dialog_effective``), that answer stands: this one
        comes from a walk of the files that cannot judge ``Match`` blocks.
        """
        section = getattr(self, 'auth_policy', None)
        if section is None or getattr(self, '_effective_draft_answered', False):
            return
        if inherited is None:
            section.policy.set_lookup_failed()
        else:
            section.policy.set_fallback(inherited)
        section.sync()

    #: "Only offer listed identities" choices -> IdentitiesOnly value.
    _IDENTITIES_ONLY_VALUES = ("", "yes", "no")

    def _selected_identities_only(self) -> str:
        """IdentitiesOnly this block sets: ``""`` (not set), ``yes`` or ``no``."""
        try:
            index = self.key_only_row.get_selected()
        except Exception:
            return ""
        values = self._IDENTITIES_ONLY_VALUES
        return values[index] if 0 <= index < len(values) else ""

    def _selected_key_mode(self) -> int:
        """The stored key mode, derived from what the block sets.

        There is no mode in the dialog: the identity file list and
        IdentitiesOnly are edited directly. The stored encoding stays
        (0 = no IdentityFile lines, 1 = IdentitiesOnly yes, 2 = IdentityFile
        lines without it) so the writer, the daemon and login profiles read
        it unchanged.
        """
        if self._selected_identities_only() == "yes":
            return 1
        return 2 if self._collect_identity_files() else 0

    def _collect_identity_files(self):
        try:
            return self.key_editor.get_paths()
        except Exception:
            return []

    def _collect_certificate_files(self):
        try:
            return self.cert_editor.get_paths()
        except Exception:
            return []

    def _selected_add_keys_to_agent(self) -> str:
        """Return the AddKeysToAgent value for the selected combo row ('' = default)."""
        try:
            idx = self.add_keys_to_agent_row.get_selected()
            return self._add_keys_values[idx] if 0 <= idx < len(self._add_keys_values) else ''
        except Exception:
            return ''

    def _selected_forward_agent_mode(self) -> str:
        modes = getattr(self, "_forward_agent_modes", None) or _FORWARD_AGENT_MODES
        try:
            idx = int(self.forward_agent_row.get_selected())
        except Exception:
            return "default"
        if 0 <= idx < len(modes):
            return modes[idx]
        return "default"

    def _selected_forward_agent_fields(self) -> Dict[str, Any]:
        mode = self._selected_forward_agent_mode()
        extra = ""
        if mode in ("path", "env"):
            row = getattr(self, "forward_agent_value_row", None)
            try:
                extra = row.get_text().strip() if row is not None else ""
            except Exception:
                extra = ""
        return forward_agent_fields_from_mode(mode, extra)

    def _on_forward_agent_mode_changed(self, *_args):
        mode = self._selected_forward_agent_mode()
        value_row = getattr(self, "forward_agent_value_row", None)
        browse = getattr(self, "_forward_agent_browse_btn", None)
        if value_row is None:
            return
        show = mode in ("path", "env")
        try:
            value_row.set_visible(show)
        except Exception:
            pass
        if browse is not None:
            try:
                browse.set_visible(mode == "path")
            except Exception:
                pass
        if not show:
            return
        try:
            if mode == "path":
                value_row.set_title(_("Agent socket"))
                value_row.set_subtitle(_("Path to an ssh-agent socket"))
            else:
                value_row.set_title(_("Environment variable"))
                value_row.set_subtitle(
                    _("Name of a variable holding the socket path, e.g. $SSH_AUTH_SOCK")
                )
        except Exception:
            pass

    def _selected_identity_agent_mode(self) -> str:
        modes = getattr(self, "_identity_agent_modes", None) or _IDENTITY_AGENT_MODES
        try:
            idx = int(self.identity_agent_row.get_selected())
        except Exception:
            return "default"
        if 0 <= idx < len(modes):
            return modes[idx]
        return "default"

    def _selected_identity_agent(self) -> str:
        if not hasattr(self, "identity_agent_row"):
            return ""
        mode = self._selected_identity_agent_mode()
        extra = ""
        if mode in ("path", "env"):
            row = getattr(self, "identity_agent_value_row", None)
            try:
                extra = row.get_text().strip() if row is not None else ""
            except Exception:
                extra = ""
        return identity_agent_value_from_mode(mode, extra)

    def _on_identity_agent_mode_changed(self, *_args):
        mode = self._selected_identity_agent_mode()
        value_row = getattr(self, "identity_agent_value_row", None)
        browse = getattr(self, "_identity_agent_browse_btn", None)
        if value_row is None:
            return
        show = mode in ("path", "env")
        try:
            value_row.set_visible(show)
        except Exception:
            pass
        if browse is not None:
            try:
                browse.set_visible(mode == "path")
            except Exception:
                pass
        if not show:
            return
        try:
            if mode == "path":
                value_row.set_title(_("Agent socket"))
                value_row.set_subtitle(
                    _("Unix-domain socket; tilde and tokens are allowed")
                )
            else:
                value_row.set_title(_("Environment variable"))
                value_row.set_subtitle(
                    _("Variable holding the socket path, e.g. $SSH_AUTH_SOCK")
                )
        except Exception:
            pass

    #: Key rows a linked login profile can lock, and the field that does.
    _PROFILE_KEY_ROWS = (
        ('key_editor', 'identity_files'),
        ('key_only_row', 'identities_only'),
    )

    def on_key_select_changed(self, *args):
        """Apply the profile locks to the key rows.

        The identity file list and "Only offer listed identities" are always
        editable, like any other field of the Host block; only a linked
        login profile that sets one of them locks its row.
        """
        locked = getattr(self, '_profile_locked_fields', None) or set()
        for name, field in self._PROFILE_KEY_ROWS:
            widget = getattr(self, name, None)
            if widget is not None:
                widget.set_sensitive(field not in locked)

    def _generate_ssh_config_from_settings(self):
        """Generate SSH config block from current connection settings"""
        try:
            # Get current connection data
            nickname = getattr(self, 'nickname_row', None)
            host = getattr(self, 'hostname_row', None)
            username = getattr(self, 'username_row', None)
            port = getattr(self, 'port_row', None)

            # Get values from UI or use defaults
            nickname_val = nickname.get_text().strip() if nickname else "my-server"
            host_val = host.get_text().strip() if host else "example.com"
            username_val = username.get_text().strip() if username else "user"
            port_val = port.get_text().strip() if port else "22"

            # Full lists of identity files / certificates from the editors
            identity_files = self._collect_identity_files()
            certificate_files = self._collect_certificate_files()

            # Build SSH config block
            config_lines = []
            config_lines.append(f"# SSH Config Block for {nickname_val}")
            config_lines.append(f"Host {nickname_val}")
            
            # Add basic connection info
            config_lines.append(f"    HostName {host_val}")
            config_lines.append(f"    User {username_val}")
            
            # Add port if not default
            if port_val and port_val != "22":
                config_lines.append(f"    Port {port_val}")

            # Add proxy settings
            proxy_hosts = []
            if hasattr(self, 'proxy_jump_row'):
                proxy_hosts = [h.strip() for h in re.split(r'[\s,]+', self.proxy_jump_row.get_text()) if h.strip()]
            if proxy_hosts:
                config_lines.append(f"    ProxyJump {','.join(proxy_hosts)}")
            proxy_command_val = ''
            if hasattr(self, 'proxy_command_row'):
                proxy_command_val = self.proxy_command_row.get_text().strip()
            if proxy_command_val:
                config_lines.append(f"    ProxyCommand {proxy_command_val}")
            if hasattr(self, 'forward_agent_row'):
                fa_text = forward_agent_text_from_fields(
                    **self._selected_forward_agent_fields()
                )
                if fa_text:
                    config_lines.append(f"    ForwardAgent {fa_text}")

            # Identity files, IdentitiesOnly and certificates, each on its own
            # (as ssh_config_formatter writes them).
            for kf in identity_files:
                config_lines.append(f"    IdentityFile {kf}")
            identities_only = self._selected_identities_only()
            if identities_only:
                config_lines.append(f"    IdentitiesOnly {identities_only}")
            for cert in certificate_files:
                config_lines.append(f"    CertificateFile {cert}")
            # The authentication order and switches, as written
            section = getattr(self, 'auth_policy', None)
            if section is not None:
                for line in section.policy.to_lines():
                    config_lines.append(f"    {line}")
            
            # Add X11 forwarding if enabled
            if hasattr(self, 'x11_row') and self.x11_row.get_active():
                config_lines.append("    ForwardX11 yes")
            
            # Add local command if specified
            if hasattr(self, 'local_command_row') and self.local_command_row.get_text().strip():
                local_cmd = self.local_command_row.get_text().strip()
                config_lines.append("    PermitLocalCommand yes")
                config_lines.append(f"    LocalCommand {local_cmd}")
            
            if hasattr(self, 'remote_command_row') and self.remote_command_row.get_text().strip():
                remote_cmd = self.remote_command_row.get_text().strip()
                config_lines.append(f"    RemoteCommand {remote_cmd}")
            
            return '\n'.join(config_lines)
            
        except Exception as e:
            logger.debug(f"Failed to generate SSH config from settings: {e}")
            # Return a basic template if generation fails
            return f"""# SSH Config Block for this connection
# Generated from current settings
Host {getattr(self, 'nickname_row', None).get_text().strip() if hasattr(self, 'nickname_row') else 'my-server'}
    HostName {getattr(self, 'hostname_row', None).get_text().strip() if hasattr(self, 'hostname_row') else 'example.com'}
    User {getattr(self, 'username_row', None).get_text().strip() if hasattr(self, 'username_row') else 'user'}
    Port {getattr(self, 'port_row', None).get_text().strip() if hasattr(self, 'port_row') else '22'}"""
    
    # Rows whose value OpenSSH can inherit, mapped to the ``ssh -G`` key that
    # reports the resolved value. Accumulating directives (IdentityFile, the
    # forwards) are deliberately absent: the command line cannot override them,
    # so they are not presented as if this connection controlled them.
    # (row attribute, ssh_config directive, `ssh -G` key). Every text row that
    # maps to a directive OpenSSH can inherit belongs here — anything missing
    # silently shows blank while the session uses the global's value.
    #
    # Deliberately absent:
    #   * IdentityFile / CertificateFile / the forwards accumulate rather than
    #     replace, so the command line cannot make this host's value win.
    #   * display name, SSH alias, tags, Wake-on-LAN and the pre-connection
    #     command are app metadata, not ssh_config directives.
    #   * switch and combo rows (ForwardAgent, IdentityAgent, ForwardX11,
    #     PubkeyAuthentication, IdentitiesOnly, AddKeysToAgent) always render
    #     *some* state, so "inherited" cannot be shown by dimming their text.
    #     ForwardAgent and IdentityAgent use Default as inherit.
    _INHERITABLE_ROWS = (
        ('hostname_row', 'hostname', 'hostname'),
        ('username_row', 'user', 'user'),
        ('port_row', 'port', 'port'),
        ('proxy_jump_row', 'proxyjump', 'proxyjump'),
        ('proxy_command_row', 'proxycommand', 'proxycommand'),
        ('pkcs11_provider_row', 'pkcs11provider', 'pkcs11provider'),
        ('security_key_provider_row', 'securitykeyprovider', 'securitykeyprovider'),
        ('local_command_row', 'localcommand', 'localcommand'),
        ('remote_command_row', 'remotecommand', 'remotecommand'),
    )

    # connection_data key each inheritable row feeds, so adopting an inherited
    # value can force that field into the save delta.
    _INHERITED_ROW_FIELDS = {
        'hostname_row': 'hostname',
        'username_row': 'username',
        'port_row': 'port',
        'proxy_jump_row': 'proxy_jump',
        'proxy_command_row': 'proxy_command',
        'pkcs11_provider_row': 'pkcs11_provider',
        'security_key_provider_row': 'security_key_provider',
        'local_command_row': 'local_command',
        'remote_command_row': 'remote_command',
    }

    def _clear_inherited_row_state(self) -> None:
        """Drop dim styling and edit watchers left by a previous load."""
        handlers = getattr(self, '_inherited_row_handlers', None) or {}
        for row_name, handler_id in list(handlers.items()):
            row = getattr(self, row_name, None)
            if row is None:
                continue
            try:
                row.disconnect(handler_id)
                row.remove_css_class('dim-label')
                self._set_row_inherited_note(row, '')
            except Exception:
                logger.debug("Could not reset inherited row %s", row_name, exc_info=True)
        self._inherited_row_handlers = {}

    def _show_inherited_value(self, row_name, row, value) -> None:
        """Put an inherited value in *row*, dimmed, and watch for adoption."""
        handlers = getattr(self, '_inherited_row_handlers', None)
        if handlers is None:
            handlers = self._inherited_row_handlers = {}
        if row_name in handlers:
            row.disconnect(handlers.pop(row_name))

        self._applying_inherited_value = True
        try:
            row.set_text(str(value))
        finally:
            self._applying_inherited_value = False

        _ensure_inherited_row_css()
        row.add_css_class('sshpilot-inherited')
        row.add_css_class('dim-label')
        self._select_inherited_on_focus(row_name, row)
        # Composed with any validation message rather than replacing it: a row
        # has one tooltip, and setting it directly made whichever ran last win.
        handlers[row_name] = row.connect(
            'changed', lambda _row, name=row_name: self._on_inherited_row_edited(name)
        )
        overridden = bool(getattr(row, '_sshpilot_override_note', ''))
        # While Settings ▸ SSH Options force this option, editing the row
        # would not put the host's value in force, so the note is not shown.
        self._set_row_inherited_note(
            row, '' if overridden else self._inherited_advice(row_name)
        )

    def _select_inherited_on_focus(self, row_name, row) -> None:
        """Entering a row that shows an inherited value selects it.

        The dimmed value reads as a hint, so people click it and type their
        own: that has to replace it, not append to it (``web01web01``). A
        second click places the cursor as usual, to edit the value instead.
        """
        if getattr(row, '_sshpilot_selects_inherited', False):
            return
        text = _entry_row_text(row)
        if text is None:
            return
        row._sshpilot_selects_inherited = True

        def select():
            if (row_name in (getattr(self, '_inherited_row_handlers', None) or {})
                    and text.has_focus()):
                text.select_region(0, -1)
            return False

        # After the click that gave the focus has placed the cursor.
        focus = Gtk.EventControllerFocus()
        focus.connect('enter', lambda *_a: GLib.idle_add(select))
        text.add_controller(focus)

    def _on_inherited_row_edited(self, row_name) -> None:
        """Adopt an inherited value once the user edits its row.

        The row already holds the resolved value, so a user pinning it as-is
        produces no text change. Authorship therefore follows the edit itself:
        the field joins the save delta and the daemon writes it into this Host
        block, where it stops being overridable by a global.
        """
        if getattr(self, '_applying_inherited_value', False):
            return
        if getattr(self, '_loading_connection_data', False):
            return
        row = getattr(self, row_name, None)
        if row is not None:
            row.remove_css_class('dim-label')
            self._set_row_inherited_note(row, '')
        handlers = getattr(self, '_inherited_row_handlers', None) or {}
        handler_id = handlers.pop(row_name, None)
        if handler_id is not None and row is not None:
            row.disconnect(handler_id)
        field = self._INHERITED_ROW_FIELDS.get(row_name)
        if field:
            adopted = getattr(self, '_adopted_inherited_fields', None)
            if adopted is None:
                adopted = self._adopted_inherited_fields = set()
            adopted.add(field)
            if field in _FORWARD_AGENT_FIELDS:
                adopted.update(_FORWARD_AGENT_FIELDS)
        # The row is this connection's own from now on.
        remark = getattr(self, '_apply_override_notes', None)
        if callable(remark):
            remark()

    def _typed_target_directives(self):
        """Directives an unsaved search-box target authored, or None.

        The rows for everything else are filled in with what the session
        used, resolved through the same -F file under the target's daemon id.
        """
        if self.is_editing:
            return None
        transient = getattr(self.connection, 'transient_connection_id', None)
        if not (isinstance(transient, str) and transient.strip()):
            return None
        data = getattr(self.connection, 'data', None)
        data = data if isinstance(data, dict) else {}

        def typed(name):
            value = getattr(self.connection, name, None) or data.get(name)
            return bool(value.strip() if isinstance(value, str) else value)

        authored = set()
        if typed('username'):
            authored.add('user')
        if data.get('port_explicit'):
            authored.add('port')
        for field, directive in (
            ('proxy_jump', 'proxyjump'),
            ('proxy_command', 'proxycommand'),
            ('pkcs11_provider', 'pkcs11provider'),
            ('security_key_provider', 'securitykeyprovider'),
            ('local_command', 'localcommand'),
            ('remote_command', 'remotecommand'),
        ):
            if typed(field):
                authored.add(directive)
        return frozenset(authored)

    # What ``ssh -G`` prints for a directive nothing set. Written into a
    # Host block it would only restate the default, so it is not filled in.
    _EFFECTIVE_UNSET_VALUES = {
        'proxyjump': 'none',
        'proxycommand': 'none',
        'pkcs11provider': 'none',
        'securitykeyprovider': 'internal',
        'localcommand': 'none',
        'remotecommand': 'none',
    }

    @classmethod
    def _fillable_effective_value(cls, ssh_key, value):
        """*value* as a save-dialog row should hold it, or '' for unset."""
        value = str(value or '').strip()
        if value.lower() == cls._EFFECTIVE_UNSET_VALUES.get(ssh_key):
            return ''
        return value

    def _apply_inherited_rows(self, answer) -> None:
        """Show, in each text row the Host block leaves empty, the value
        OpenSSH uses for it (from OpenSSH's answer for the form).

        The first answer after loading fills the empty rows with that value,
        dimmed (:meth:`_show_inherited_value`); editing such a row adopts it.
        Later answers keep those rows current. A row the user emptied stays
        empty: typing is never undone. It names the value as a hint and in
        its note instead.
        """
        if self._typed_target_directives() is not None:
            # Saving a search-box target: its rows were filled once with what
            # its session used, as the user's own values.
            return
        handlers = getattr(self, '_inherited_row_handlers', None) or {}
        first = not getattr(self, '_inherited_filled', False)
        self._inherited_filled = True
        # The names this connection goes by. A new one has only the alias
        # OpenSSH was asked about, which may be half typed by now.
        aliases = {
            str(getattr(self.connection, name, '') or '').lower()
            for name in ('nickname', 'host')
        } if self.connection is not None else set()
        aliases.add(str(getattr(answer, 'host', '') or '').lower())
        # The rows whose text this pass sets (not the user).
        filled = set()
        for row_name, directive, ssh_key in self._INHERITABLE_ROWS:
            row = getattr(self, row_name, None)
            if row is None:
                continue
            showing = row_name in handlers
            if answer.sets(directive) and not showing:
                # The user's own value now: no longer "OpenSSH default: …".
                self._set_row_inherited_note(row, '')
                continue
            value = self._fillable_effective_value(ssh_key, answer.used(ssh_key))
            if row_name == 'hostname_row' and value.lower() in aliases:
                # `ssh -G` echoes the alias when no HostName is set. That is
                # the connection's own identity, not an inherited value.
                value = ''
            if row_name == 'username_row':
                # Never filled in: the local user name in the field reads as
                # this host's own. The row's tag names the account instead,
                # "Not set (alice, OpenSSH default)".
                value = ''
            try:
                if showing:
                    if value and row.get_text() != value:
                        self._show_inherited_value(row_name, row, value)
                        filled.add(row_name)
                    elif not value:
                        # Nothing is inherited any more: the row is empty,
                        # and still not this host's own.
                        row.disconnect(handlers.pop(row_name))
                        self._applying_inherited_value = True
                        try:
                            row.set_text('')
                        finally:
                            self._applying_inherited_value = False
                        row.remove_css_class('dim-label')
                        self._set_row_inherited_note(row, '')
                        filled.add(row_name)
                elif row.get_text().strip():
                    continue
                elif first and value:
                    self._show_inherited_value(row_name, row, value)
                    filled.add(row_name)
                else:
                    # The row's tag shows the value (row_mark, empty=True).
                    self._set_row_inherited_note(row, answer.inherited_note(ssh_key))
            except Exception:
                logger.debug("Could not show inherited value for %s", row_name, exc_info=True)
        if filled:
            # The rows were filled programmatically: an untouched inherited
            # value is not an edit. Only those rows are re-baselined; the
            # rest of the form keeps its loaded baseline, so what the user
            # changed meanwhile (a key added, a field typed) is still saved.
            self._rebaseline_fields(
                {self._INHERITED_ROW_FIELDS[name] for name in filled
                 if name in self._INHERITED_ROW_FIELDS}
            )

    def _rebaseline_fields(self, fields) -> None:
        """Take the form's current values of *fields* as their loaded ones,
        leaving every other field's baseline as it was."""
        old = dict(getattr(self, '_editor_delta_baseline', None) or {})
        self._capture_editor_delta_baseline()
        if not old:
            return
        new = self._editor_delta_baseline
        for key in list(new):
            if key not in fields and key in old:
                new[key] = old[key]

    def _load_inherited_values_async(self):
        """Saving a search-box target: fill its rows, once, with what its
        session used, as the user's own values (Save writes them into the
        new Host block). Other connections show inherited values from
        OpenSSH's answer for the form (:meth:`_apply_inherited_rows`).
        """
        authored = self._typed_target_directives()
        if authored is None:
            return
        pending = []
        for row_name, directive, ssh_key in self._INHERITABLE_ROWS:
            if directive in authored:
                continue
            row = getattr(self, row_name, None)
            if row is None:
                continue
            try:
                pending.append((row_name, ssh_key, row.get_text()))
            except Exception:
                continue
        if not pending:
            return
        parent = getattr(self, 'parent_window', None)
        client = getattr(parent, 'client', None)
        if not (
            callable(getattr(parent, '_daemon_ready', None))
            and parent._daemon_ready()
            and callable(getattr(client, 'get_effective_config', None))
        ):
            return

        def _apply(resolved):
            if not resolved:
                return False
            for row_name, ssh_key, text_at_schedule in pending:
                row = getattr(self, row_name, None)
                value = self._fillable_effective_value(ssh_key, resolved.get(ssh_key))
                if not value or row is None:
                    continue
                try:
                    if row.get_text() != text_at_schedule:
                        continue  # edited while the daemon was resolving
                    if row_name == 'proxy_jump_row':
                        self._set_text_without_completion(row, value)
                    else:
                        row.set_text(value)
                except Exception:
                    logger.debug("Could not fill %s", row_name, exc_info=True)
            return False

        def worker():
            resolved = None
            try:
                from .api.connection_identity import connection_id_for
                result = client.get_effective_config(connection_id_for(self.connection))
                if getattr(result, 'available', False):
                    resolved = {}
                    for line in getattr(result, 'full', ()) or ():
                        key, _sep, value = str(line).partition(' ')
                        resolved.setdefault(key.strip().lower(), value.strip())
            except Exception:
                logger.debug("Daemon effective-config lookup unavailable", exc_info=True)
            GLib.idle_add(_apply, resolved)

        threading.Thread(target=worker, daemon=True).start()

    def _load_password_async(self):
        """Load the saved password into the masked editor field."""
        def _apply(value):
            try:
                if type(value) is str and not self.password_row.get_text():
                    self.password_row.set_text(value)
                    self._orig_password = value
                self._password_saved = bool(value)
            except Exception:
                pass

        self._reveal_saved_password_async(_apply)

    def _reveal_saved_password_async(self, apply):
        """Fetch this connection's saved login password off the main thread.

        ``apply`` runs on the main loop with the password string, or False
        when the reveal failed. Nothing runs without a ready daemon.
        """
        if not hasattr(self.connection, 'username'):
            return

        parent = getattr(self, 'parent_window', None)
        client = getattr(parent, 'client', None)
        use_daemon = (
            callable(getattr(parent, '_daemon_ready', None))
            and parent._daemon_ready()
            and callable(getattr(client, 'reveal_connection_password', None))
        )
        if not use_daemon:
            return

        def _apply(value):
            apply(value)
            return False

        def _start_worker():
            def worker():
                try:
                    from .api.connection_identity import connection_id_for
                    secret = client.reveal_connection_password(
                        connection_id_for(self.connection)
                    )
                    try:
                        value = secret.decode('utf-8')
                    finally:
                        secret[:] = b'\0' * len(secret)
                        secret.clear()
                except Exception:
                    logger.warning("Daemon connection password reveal unavailable", exc_info=True)
                    value = False
                GLib.idle_add(_apply, value)

            threading.Thread(target=worker, daemon=True).start()

        _reveal_after_unlock(parent, self, _start_worker)

    def _on_password_visibility_changed(self, *_args):
        try:
            visible = bool(self.password_row.get_visibility())
        except Exception:
            return
        if not visible or self.password_row.get_text() or not self._password_saved:
            return
        if getattr(self, '_password_reveal_pending', False):
            return
        self._password_reveal_pending = True
        parent = getattr(self, 'parent_window', None)
        client = getattr(parent, 'client', None)
        use_daemon = (
            callable(getattr(parent, '_daemon_ready', None))
            and parent._daemon_ready()
            and callable(getattr(client, 'reveal_connection_password', None))
        )
        if not use_daemon:
            self._password_reveal_pending = False
            self.show_error(_("Secure storage is unavailable."))
            return

        def apply(value):
            try:
                if value and not self.password_row.get_text():
                    self.password_row.set_text(value)
                    self._orig_password = value
                if not value:
                    self.password_row.set_visibility(False)
            except Exception:
                pass
            self._password_reveal_pending = False
            return False

        def _start_worker():
            def worker():
                value = ''
                try:
                    from .api.connection_identity import connection_id_for
                    secret = client.reveal_connection_password(
                        connection_id_for(self.connection)
                    )
                    try:
                        value = secret.decode('utf-8')
                    finally:
                        secret[:] = b'\0' * len(secret)
                        secret.clear()
                except Exception:
                    logger.warning("Daemon connection password reveal unavailable", exc_info=True)
                    value = ''
                GLib.idle_add(apply, value)

            threading.Thread(target=worker, daemon=True).start()

        def _on_declined():
            self._password_reveal_pending = False

        _reveal_after_unlock(parent, self, _start_worker, on_declined=_on_declined)

    def _capture_editor_delta_baseline(self):
        """Capture the authoritative form values used to build update deltas."""
        def text(name, default=""):
            row = getattr(self, name, None)
            try:
                return row.get_text().strip() if row is not None else default
            except Exception:
                return default

        def active(name, default=False):
            row = getattr(self, name, None)
            try:
                return bool(row.get_active()) if row is not None else default
            except Exception:
                return default

        self._editor_delta_baseline = {
            "display_name": text("display_name_row"),
            "nickname": text("nickname_row"),
            "hostname": text("hostname_row"),
            "username": text("username_row"),
            "port": (int(t) if (t := text("port_row")) else ""),
            "protocol": getattr(self.connection, "protocol", "ssh") or "ssh",
            "key_select_mode": self._selected_key_mode(),
            "identities_only_explicit_no": self._selected_identities_only() == "no",
            "add_keys_to_agent": self._selected_add_keys_to_agent(),
            "aliases": tuple(getattr(self.connection, "aliases", ()) or ()),
            "identity_files": tuple(self._collect_identity_files()),
            "certificate_files": tuple(self._collect_certificate_files()),
            "proxy_jump": tuple(
                item.strip() for item in text("proxy_jump_row").replace(",", " ").split()
                if item.strip()
            ),
            "proxy_command": text("proxy_command_row"),
            **self._selected_forward_agent_fields(),
            "x11_forwarding": active("x11_row"),
            "identity_agent": self._selected_identity_agent(),
            "pkcs11_provider": text("pkcs11_provider_row"),
            "security_key_provider": text("security_key_provider_row"),
            "local_command": text("local_command_row"),
            "remote_command": text("remote_command_row"),
            "extra_ssh_config": self._combined_extra_ssh_config(),
            # Saves always send '' (the pre-connect command is metadata now);
            # that is a change only when the block still carries the old
            # ``# sshpilot:PreCommand`` comment, which the save then removes.
            "pre_command": str(getattr(self.connection, "pre_command", "") or ""),
            "forwarding_rules": tuple(
                tuple(sorted(dict(rule).items()))
                for rule in (getattr(self, "forwarding_rules", None) or [])
            ),
        }

    def _changed_editor_fields(self, values):
        baseline = getattr(self, "_editor_delta_baseline", None)
        if not baseline:
            return tuple(values)
        changed = []
        for key, current in values.items():
            if key.startswith("__") or key in {"password", "keyfile", "certificate"}:
                # ``keyfile``/``certificate`` are derived from the identity /
                # certificate file lists, which are compared themselves; their
                # singular aliases must never flag a spurious change (they are
                # absent from the baseline, so a literal comparison is always
                # unequal).
                continue
            candidate = current
            if key in {"identity_files", "certificate_files", "proxy_jump"}:
                candidate = tuple(current or ())
            elif key == "forwarding_rules":
                candidate = tuple(
                    tuple(sorted(dict(rule).items())) for rule in (current or [])
                )
            if candidate != baseline.get(key):
                changed.append(key)
        # A field whose inherited value the user adopted has to be saved even
        # though its text never changed — pinning `Port 22` under a global
        # `Port 2222` is exactly that case, and comparing values would drop it.
        for key in getattr(self, '_adopted_inherited_fields', None) or ():
            if key in values and key not in changed:
                changed.append(key)
        # The three ForwardAgent persistence fields are one OpenSSH value.
        # Changing yes→socket (or clearing a socket) has to ship all three or
        # the store will preserve the omitted half of the old directive.
        if any(key in changed for key in _FORWARD_AGENT_FIELDS):
            for key in _FORWARD_AGENT_FIELDS:
                if key in values and key not in changed:
                    changed.append(key)
        return tuple(changed)

    def load_connection_data(self):
        """Load connection data into the dialog fields"""
        # Load whenever we have a connection object — including as_new prefills
        # from CLI/ad-hoc connect (is_editing is False in that case).
        if not self.connection:
            return

        # Daemon edits must never render from a stale local Connection: keep
        # the form untouched until the authoritative editor snapshot arrives.
        if self.is_daemon_editor() and not self._daemon_editor_loaded:
            return

        required_attrs = [
            'display_name_row', 'nickname_row', 'hostname_row', 'username_row', 'port_row',
            'proxy_jump_row', 'forward_agent_row',
            'auth_policy', 'key_editor', 'cert_editor', 'password_row',
            'key_only_row'
        ]
        for attr in required_attrs:
            if not hasattr(self, attr):
                return

        if getattr(self, '_loading_connection_data', False):
            return

        self._loading_connection_data = True

        # Plugin-protocol connections: select the protocol (which renders the
        # declarative rows), load the shared rows + plugin fields, and skip
        # all SSH-specific loads below.
        protocol = getattr(self.connection, 'protocol', 'ssh') or 'ssh'
        if protocol != 'ssh':
            try:
                backends = getattr(self, '_protocol_backends', None) or []
                for index, backend in enumerate(backends):
                    if backend.protocol_id == protocol:
                        self.protocol_row.set_selected(index)
                        break
                self._apply_protocol_to_ui()
                if hasattr(self.connection, 'nickname'):
                    self.nickname_row.set_text(self.connection.nickname or "")
                self.display_name_row.set_text(
                    getattr(self.connection, 'display_name', None)
                    or self.connection.nickname or ""
                )
                self._load_shared_meta_rows()
                # That load set the stored knock/command mode; a knock means
                # nothing for a protocol with no host, so rescope after it.
                self._apply_pre_connect_scope(
                    'host' in self._backend_field_keys(
                        self._selected_protocol_backend()
                    )
                )
                self._load_plugin_field_values()
                self._load_plugin_password()
            finally:
                self._loading_connection_data = False
            return

        try:
            # Load basic connection data
            if hasattr(self.connection, 'nickname'):
                self.nickname_row.set_text(self.connection.nickname or "")
            self.display_name_row.set_text(
                getattr(self.connection, 'display_name', None)
                or self.connection.nickname or ""
            )
            if hasattr(self.connection, 'hostname'):
                self.hostname_row.set_text(self.connection.hostname or "")
            if hasattr(self.connection, 'username'):
                self.username_row.set_text(self.connection.username or "")
            if hasattr(self.connection, 'port'):
                # Only an authored Port belongs in the row. When it is
                # inherited the row starts empty and the resolved value is
                # filled in dimmed by _load_inherited_values_async; if that
                # cannot run, empty still correctly means "inherit".
                authored = getattr(self.connection, 'authored_directives', None)
                data = getattr(self.connection, 'data', None)
                # A target typed in the search box without a port inherits
                # one, often from ``Host *`` (#1320); a 22 here would be
                # written as this host's Port on save.
                port_typed = not (
                    isinstance(data, dict) and data.get('port_explicit') is False
                )
                try:
                    if not port_typed or (
                        authored is not None and 'port' not in authored
                    ):
                        self.port_row.set_text("")
                    else:
                        self.port_row.set_text(
                            str(int(self.connection.port) if self.connection.port else 22)
                        )
                except Exception:
                    self.port_row.set_text("")

            # Load proxy settings (without triggering inline completion)
            # A search-box target (``-J``) carries it only in ``data``.
            jump_data = getattr(self.connection, 'data', None)
            if hasattr(self.connection, 'proxy_jump') or (
                isinstance(jump_data, dict) and jump_data.get('proxy_jump')
            ):
                try:
                    jumps = getattr(self.connection, 'proxy_jump', None)
                    if jumps is None:
                        jumps = jump_data.get('proxy_jump')
                    if isinstance(jumps, str):
                        jumps = [h for h in re.split(r'[\s,]+', jumps) if h]
                    self._set_text_without_completion(
                        self.proxy_jump_row,
                        ",".join(jumps or []),
                    )
                except Exception:
                    self._set_text_without_completion(self.proxy_jump_row, "")
            # ProxyCommand shares the Routing group with ProxyJump; both rows
            # show what the Host block authors, even when both are set.
            proxy_command_row = getattr(self, 'proxy_command_row', None)
            if proxy_command_row is not None:
                try:
                    command = getattr(self.connection, 'proxy_command', '')
                    if not command:
                        data = getattr(self.connection, 'data', None)
                        if isinstance(data, dict):
                            command = data.get('proxy_command', '')
                    proxy_command_row.set_text(str(command or ''))
                except Exception:
                    try:
                        proxy_command_row.set_text('')
                    except Exception:
                        pass
            try:
                mode, extra = forward_agent_mode_from_connection(self.connection)
                modes = getattr(self, "_forward_agent_modes", None) or _FORWARD_AGENT_MODES
                idx = modes.index(mode) if mode in modes else 0
                self.forward_agent_row.set_selected(idx)
                value_row = getattr(self, "forward_agent_value_row", None)
                if value_row is not None:
                    value_row.set_text(extra)
                self._on_forward_agent_mode_changed()
            except Exception:
                try:
                    self.forward_agent_row.set_selected(0)
                except Exception:
                    pass
                self._on_forward_agent_mode_changed()

            # Load Wake-on-LAN and tags metadata from connections_meta
            self._load_shared_meta_rows()

            # Populate the identity-file editor with the FULL list the parser
            # resolved (fall back to the single keyfile for older/partial data).
            def _clean(value, placeholder):
                v = str(value or '').strip()
                return '' if v.lower() in (placeholder, '') else v

            identity_files = [p for p in (getattr(self.connection, 'identity_files', None) or []) if str(p).strip()]
            if not identity_files:
                single = _clean(
                    getattr(self.connection, 'keyfile', None) or getattr(self.connection, 'private_key', None),
                    'select key file or leave empty for auto-detection',
                )
                if single:
                    identity_files = [single]
            self.key_editor.set_paths(identity_files)

            # Certificates: full list, with single-value fallback.
            certificate_files = [p for p in (getattr(self.connection, 'certificate_files', None) or []) if str(p).strip()]
            if not certificate_files:
                single_cert = _clean(getattr(self.connection, 'certificate', None), 'select certificate file (optional)')
                if single_cert:
                    certificate_files = [single_cert]
            self.cert_editor.set_paths(certificate_files)

            # Agent / hardware key sources (text fields)
            try:
                mode, extra = identity_agent_mode_from_value(
                    str(getattr(self.connection, "identity_agent", "") or "")
                )
                modes = getattr(self, "_identity_agent_modes", None) or _IDENTITY_AGENT_MODES
                idx = modes.index(mode) if mode in modes else 0
                self.identity_agent_row.set_selected(idx)
                value_row = getattr(self, "identity_agent_value_row", None)
                if value_row is not None:
                    value_row.set_text(extra)
                self._on_identity_agent_mode_changed()
            except Exception:
                try:
                    self.identity_agent_row.set_selected(0)
                except Exception:
                    pass
                self._on_identity_agent_mode_changed()
            for attr, row in (
                ('pkcs11_provider', getattr(self, 'pkcs11_provider_row', None)),
                ('security_key_provider', getattr(self, 'security_key_provider_row', None)),
            ):
                if row is not None:
                    try:
                        row.set_text(str(getattr(self.connection, attr, '') or ''))
                    except Exception:
                        pass
            # AddKeysToAgent → ComboRow selection
            if hasattr(self, 'add_keys_to_agent_row'):
                try:
                    val = str(getattr(self.connection, 'add_keys_to_agent', '') or '').strip().lower()
                    if val not in self._add_keys_values:
                        # A lifetime ("1h", "confirm 30m"): listed as
                        # written, so the row says what is in force and
                        # Default can clear it.
                        self._add_keys_values.append(val)
                        self.add_keys_to_agent_row.get_model().append(val)
                    self.add_keys_to_agent_row.set_selected(
                        self._add_keys_values.index(val)
                    )
                except Exception:
                    self.add_keys_to_agent_row.set_selected(0)

            if hasattr(self.connection, 'password') and self.connection.password:
                self.password_row.set_text(self.connection.password)
            else:
                # Fallback: fetch from the selected secret backend off the main thread —
                # rbw on a large vault is ≈1s per lookup and would otherwise freeze the
                # dialog open. The masked row fills in when ready (see _load_password_async).
                self._load_password_async()
            # Capture original password value to detect user changes later. The async
            # fetch updates this when it fills the row, so a loaded value isn't seen as
            # a user edit on save.
            try:
                self._orig_password = self.password_row.get_text()
            except Exception:
                self._orig_password = ""

            # IdentitiesOnly as the block sets it: mode 1 is "yes", the
            # explicit-no flag "no", anything else not set.
            # (Per-key passphrases are loaded on demand by the editor's key button.)
            try:
                try:
                    mode = int(getattr(self.connection, 'key_select_mode', 0) or 0)
                except Exception:
                    mode = 0
                if mode == 1:
                    choice = 1
                elif getattr(self.connection, 'identities_only_explicit_no', False):
                    choice = 2
                else:
                    choice = 0
                self.key_only_row.set_selected(choice)
            except Exception:
                pass
            # "IdentityFile none" is kept as written; the empty list says so.
            try:
                self.key_editor.set_empty_placeholder(
                    _("Set to none: no identity files are offered.")
                    if getattr(self.connection, 'identity_file_none', False)
                    else _("No identity files set for this host.")
                )
            except Exception:
                pass

            # Apply any profile lock to the key rows.
            try:
                self.on_key_select_changed()
            except Exception:
                pass

            # Set X11 forwarding
            self.x11_row.set_active(getattr(self.connection, 'x11_forwarding', False))
            

            
                        # SSH config block content is now handled by the SSH config editor window
            # No need to load it into an inline editor anymore
            
            # Load extra SSH config into advanced tab
            try:
                extra_config = getattr(self.connection, 'extra_ssh_config', '') or ''
                logger.debug(f"Loading extra SSH config from connection: {extra_config}")
                # The authentication lines have their own section; the rest
                # goes to the Advanced tab.
                policy_lines, extra_config = split_policy_lines(extra_config)
                section = getattr(self, 'auth_policy', None)
                if section is not None:
                    section.load(AuthPolicy.from_lines(policy_lines))
                # So do the Share connection row's.
                multiplex_lines, extra_config = split_multiplex_lines(extra_config)
                self._load_multiplex_lines(multiplex_lines)
                # And the Port Forwarding switches theirs.
                switch_lines, extra_config = self._split_switch_lines(extra_config)
                self._load_switch_lines(switch_lines)
                if hasattr(self, 'advanced_tab'):
                    self.advanced_tab.set_extra_ssh_config(extra_config)
                    logger.debug(f"Set extra SSH config in advanced tab: {extra_config}")
                    # Update the preview to show existing connection data
                    self.advanced_tab.update_config_preview()
            except Exception as e:
                logger.error(f"Error loading extra SSH config: {e}")
            
            # Load commands if present
            try:
                def _display_safe(val: str) -> str:
                    # Show exactly as in config; if user had quoted, keep quotes intact
                    if not isinstance(val, str):
                        return ''
                    return val

                if hasattr(self, 'local_command_row'):
                    local_cmd_val = ''
                    try:
                        local_cmd_val = getattr(self.connection, 'local_command', '') or (
                            self.connection.data.get('local_command') if hasattr(self.connection, 'data') else ''
                        ) or ''
                    except Exception:
                        local_cmd_val = ''
                    self.local_command_row.set_text(_display_safe(local_cmd_val))
                if hasattr(self, 'remote_command_row'):
                    remote_cmd_val = ''
                    try:
                        remote_cmd_val = getattr(self.connection, 'remote_command', '') or (
                            self.connection.data.get('remote_command') if hasattr(self.connection, 'data') else ''
                        ) or ''
                    except Exception:
                        remote_cmd_val = ''
                    self.remote_command_row.set_text(_display_safe(remote_cmd_val))
            except Exception:
                pass
            
            # Always replace the editor-owned forwarding draft, including
            # empty snapshots; editing must not mutate a live Connection.
            self._load_forwarding_rule_draft(self.connection)

        except Exception as e:
            logger.error(f"Error loading connection data: {e}")
            self.show_error(_("Failed to load connection data"))
        finally:
            try:
                if self.is_editing:
                    self._capture_editor_delta_baseline()
            except Exception:
                logger.debug("Failed to capture editor delta baseline", exc_info=True)
            self._loading_connection_data = False


    def set_editor_source(self, source):
        """Mark the dialog as owned by the daemon editor flow (or local)."""
        self._editor_source = source if source == 'daemon' else 'local'


    def is_daemon_editor(self):
        return getattr(self, '_editor_source', 'local') == 'daemon'


    def set_daemon_editor_loading(self):
        """Enter the loading state: keep the form empty and Save disabled."""
        self._daemon_editor_loaded = False
        self._daemon_generation = None
        self._editor_load_failed = False
        self._refresh_save_sensitivity()


    def set_daemon_editor_loaded(self, generation):
        """Populate the form from the daemon snapshot; enable Save."""
        self._daemon_editor_loaded = True
        self._daemon_generation = generation
        self._editor_load_failed = False
        self._refresh_save_sensitivity()


    def set_daemon_editor_load_failed(self):
        """Terminal fetch failure: block saving, keep form empty."""
        self._daemon_editor_loaded = False
        self._daemon_generation = None
        self._editor_load_failed = True
        self._refresh_save_sensitivity()


    def populate_from_editor_details(self, details):
        """Populate the whole form from a daemon ``ConnectionEditorDetails``.

        Both the visible values and ``expected_generation`` come from this one
        authoritative DTO so a freshly saved generation can never be attached
        to stale form content. Called on the GTK thread only.
        """
        self.connection = _editor_details_to_connection(details)
        # A fresh editor snapshot supersedes any inherited-value state from a
        # previous load, including which rows the user had adopted.
        self._adopted_inherited_fields = set()
        self._clear_inherited_row_state()
        self.is_editing = True
        self.set_title(_('Edit Connection'))
        self._daemon_editor_loaded = True
        self._daemon_generation = getattr(details, 'generation', None)
        self._editor_load_failed = False
        try:
            self.load_connection_data()
        finally:
            self._refresh_save_sensitivity()
        self._sync_shared_block_ui()
        # After the authored values are in place: ask OpenSSH about the form,
        # and fill unauthored rows with what it resolves from the first
        # answer, so the form never implies this block owns a value it merely
        # inherits (see _apply_inherited_rows).
        self._inherited_filled = False
        try:
            self._schedule_effective_refresh(0)
        except Exception:
            logger.debug("Could not ask OpenSSH about the form", exc_info=True)


    def _refresh_save_sensitivity(self):
        """Gate every save button on the daemon snapshot (daemon edits only)."""
        has_errors = False
        if hasattr(self, 'validation_results'):
            # A plugin protocol hides the SSH rows (its ID is generated, not
            # typed), so text left in them must not disable a save whose
            # error nobody can see.
            keys = (('name', 'hostname', 'port', 'username')
                    if self._selected_protocol_id() == 'ssh' else ())
            has_errors = any(
                (k in self.validation_results and not self.validation_results[k].is_valid)
                for k in keys
            )
        form_is_valid = not has_errors
        secret_busy = getattr(self, '_secret_save_in_progress', False)
        
        if self.is_daemon_editor():
            snapshot_ok = self._daemon_editor_loaded
            load_failed = self._editor_load_failed
        else:
            snapshot_ok = True
            load_failed = False
            
        sensitive = (
            form_is_valid and not secret_busy and snapshot_ok and not load_failed
            and not self._config_read_only_active()
        )

        for button in getattr(self, '_save_buttons', ()):
            try:
                button.set_sensitive(sensitive)
            except Exception:
                pass
        action = getattr(self, '_save_connect_action', None)
        if action is not None:
            action.set_enabled(sensitive)
                
        if hasattr(self, 'set_response_enabled'):
            try:
                self.set_response_enabled('save', sensitive)
            except Exception:
                pass


    def _build_forward_agent_rows(self, group):
        """Forward agent, on the Authentication page: it lends this
        computer's agent (and so its keys) to the remote host."""
        # ssh_config(5): yes, no, an agent socket path, or $VARIABLE.
        # Default leaves the Host block unauthored so a broader block wins.
        self._forward_agent_modes = _FORWARD_AGENT_MODES
        fa_model = Gtk.StringList()
        for label in (
            _("Default"),
            _("Yes"),
            _("No"),
            _("Socket path"),
            _("Environment variable"),
        ):
            fa_model.append(label)
        self.forward_agent_row = Adw.ComboRow(title=_("Forward agent"))
        self.forward_agent_row.set_subtitle(
            _("Allow the remote host to use your local ssh-agent")
        )
        self.forward_agent_row.set_model(fa_model)
        self.forward_agent_row.set_selected(0)
        self.forward_agent_row.connect(
            "notify::selected", self._on_forward_agent_mode_changed
        )
        group.add(self.forward_agent_row)

        self.forward_agent_value_row = Adw.EntryRow(title=_("Agent socket"))
        try:
            self.forward_agent_value_row.set_subtitle(
                _("Path to an ssh-agent socket")
            )
        except Exception:
            pass
        self._forward_agent_browse_btn = Gtk.Button(icon_name='document-open-symbolic')
        self._forward_agent_browse_btn.add_css_class('flat')
        self._forward_agent_browse_btn.set_valign(Gtk.Align.CENTER)
        self._forward_agent_browse_btn.set_tooltip_text(_("Browse for agent socket"))
        self._forward_agent_browse_btn.connect(
            'clicked',
            lambda *_a: self._browse_file(
                _("Select agent socket"),
                lambda p: self.forward_agent_value_row.set_text(p),
            ),
        )
        self.forward_agent_value_row.add_suffix(self._forward_agent_browse_btn)
        self.forward_agent_value_row.set_visible(False)
        self._forward_agent_browse_btn.set_visible(False)
        group.add(self.forward_agent_value_row)

    def build_authentication_groups(self):
        """Build PreferencesGroups for authentication settings."""
        cm = getattr(self, 'connection_manager', None)

        # --- Authentication order and per-method switches ---
        # Plain Host-block lines (PreferredAuthentications, PubkeyAuthentication,
        # ...); see connection_dialog_auth.py.
        self.auth_policy = AuthPolicyGroup.create(self._on_auth_policy_changed)
        auth_group = self.auth_policy.group
        auth_group.add(self._build_accepted_methods_row())
        # Marked when an earlier block decides the order.
        self.auth_order_row = self.auth_policy.order_row
        self.auth_order_row._sshpilot_own_value = lambda: (
            ",".join(self.auth_policy.policy.order)
            if self.auth_policy.policy.order is not None else None
        )
        for method in AUTH_METHODS:
            row = self.auth_policy.rows[method]
            row._sshpilot_own_value = (
                lambda m=method: (
                    ("yes" if self.auth_policy.policy.switches[m] else "no")
                    if m in self.auth_policy.policy.switches else None
                )
            )
            setattr(self, AUTH_METHOD_ROWS[method], row)

        # --- Identity files: this block's IdentityFile lines, in order ---
        self.key_editor = FileListEditor(
            title=_("SSH Keys"),
            on_changed=lambda _editor: self._schedule_effective_refresh(),
            empty_placeholder=_("No identity files set for this host."),
            with_passphrase=True,
            connection_manager=cm,
            parent_window=self.parent_window,
            add_actions=[{
                'icon': 'plus-large-symbolic',
                'label': _("Add"),
                'chooser': lambda editor: self._open_key_chooser(editor),
            }],
            add_at_bottom=True,
            reorderable=True,
            verify=lambda path, secret: self.parent_window.key_manager.verify_key_passphrase(
                os.path.expanduser(path), secret
            ),
        )
        # Only this block's lines: what other blocks add is listed under
        # "Keys OpenSSH offers", next to IdentitiesOnly. "Keys" is the word
        # people look for; the caption gives OpenSSH's.
        self.key_editor.set_description(
            _("Identity files (IdentityFile) for this host, offered in this order.")
        )

        # --- Certificates ---
        self.cert_editor = FileListEditor(
            title=_("Certificates"),
            add_actions=[
                {'icon': 'plus-large-symbolic', 'label': _("Add"),
                 'discover': self._discover_certs, 'browse': self._browse_cert},
            ],
            add_at_bottom=True,
            with_passphrase=False,
            connection_manager=cm,
            parent_window=self.parent_window,
        )
        self.cert_editor.set_description(
            _("Certificates for your private keys (CertificateFile).")
        )

        # --- Key handling ---
        self.idonly_group = Adw.PreferencesGroup(title=_("Key handling"))
        # IdentitiesOnly on its own: a block may set it with no identity file
        # (the identities then come from other blocks or the agent).
        identities_only_model = Gtk.StringList()
        for label in (_("Default"), _("Yes"), _("No")):
            identities_only_model.append(label)
        self.key_only_row = Adw.ComboRow(title=_("Only offer listed identities"))
        self.key_only_row.set_subtitle("IdentitiesOnly")
        self.key_only_row.set_model(identities_only_model)
        self.key_only_row.set_selected(0)
        self.key_only_row._sshpilot_own_value = lambda: (
            self._selected_identities_only() or None
        )
        self.key_only_row.connect(
            "notify::selected", lambda *_a: self._schedule_effective_refresh()
        )
        self.idonly_group.add(self.key_only_row)
        # Every identity file that applies, other blocks' included, in the
        # order OpenSSH offers them.
        self.idonly_group.add(self._build_effective_identity_row())

        self._add_keys_values = ['', 'yes', 'no', 'ask', 'confirm']
        akta_model = Gtk.StringList()
        for lbl in (_("Default"), _("Yes"), _("No"), _("Ask"), _("Confirm")):
            akta_model.append(lbl)
        self.add_keys_to_agent_row = Adw.ComboRow(title=_("Add keys to agent"))
        self.add_keys_to_agent_row.set_subtitle(
            _("Load keys into ssh-agent on first use (AddKeysToAgent)")
        )
        self.add_keys_to_agent_row.set_model(akta_model)
        self.add_keys_to_agent_row.set_selected(0)
        self.idonly_group.add(self.add_keys_to_agent_row)
        self._build_forward_agent_rows(self.idonly_group)

        # --- Password / password-only options ---
        password_group = Adw.PreferencesGroup(title=_("Password"))
        self.password_row = Adw.PasswordEntryRow(title=_("Password (optional)"))
        self.password_row.set_show_apply_button(False)
        try:
            self.password_row.set_show_peek_icon(True)
        except Exception:
            pass
        self._password_saved = False
        try:
            self.password_row.connect(
                "notify::visibility",
                self._on_password_visibility_changed,
            )
        except Exception:
            pass
        password_group.add(self.password_row)

        # --- Agent & hardware key sources -------------------------------------
        # A key (and any cert that pairs with it) may come from an ssh-agent, a
        # PKCS#11 smartcard, or a FIDO security key rather than an on-disk file.
        self.hw_group = hw_group = Adw.PreferencesGroup(
            title=_("Agent and hardware keys"),
            description=_("Optional sources for IdentityAgent, PKCS#11, and FIDO security keys."),
        )
        # ssh_config(5): none, SSH_AUTH_SOCK, a socket path, or $VARIABLE.
        # Default leaves the Host block unauthored so a broader block wins.
        self._identity_agent_modes = _IDENTITY_AGENT_MODES
        ia_model = Gtk.StringList()
        for label in (
            _("Default"),
            _("None"),
            _("SSH_AUTH_SOCK"),
            _("Socket path"),
            _("Environment variable"),
        ):
            ia_model.append(label)
        self.identity_agent_row = Adw.ComboRow(title=_("IdentityAgent"))
        self.identity_agent_row.set_subtitle(
            _("Unix-domain socket used to communicate with ssh-agent")
        )
        self.identity_agent_row.set_model(ia_model)
        self.identity_agent_row.set_selected(0)
        self.identity_agent_row.connect(
            "notify::selected", self._on_identity_agent_mode_changed
        )
        hw_group.add(self.identity_agent_row)

        self.identity_agent_value_row = Adw.EntryRow(title=_("Agent socket"))
        try:
            self.identity_agent_value_row.set_subtitle(
                _("Unix-domain socket; tilde and tokens are allowed")
            )
        except Exception:
            pass
        self._identity_agent_browse_btn = Gtk.Button(icon_name='document-open-symbolic')
        self._identity_agent_browse_btn.add_css_class('flat')
        self._identity_agent_browse_btn.set_valign(Gtk.Align.CENTER)
        self._identity_agent_browse_btn.set_tooltip_text(_("Browse for agent socket"))
        self._identity_agent_browse_btn.connect(
            'clicked',
            lambda *_a: self._browse_file(
                _("Select agent socket"),
                lambda p: self.identity_agent_value_row.set_text(p),
            ),
        )
        self.identity_agent_value_row.add_suffix(self._identity_agent_browse_btn)
        self.identity_agent_value_row.set_visible(False)
        self._identity_agent_browse_btn.set_visible(False)
        hw_group.add(self.identity_agent_value_row)

        self.pkcs11_provider_row = Adw.EntryRow(title=_("PKCS#11 provider"))
        try:
            self.pkcs11_provider_row.set_subtitle(_("Provider library path"))
        except Exception:
            pass
        pkcs_btn = Gtk.Button(icon_name='document-open-symbolic')
        pkcs_btn.add_css_class('flat')
        pkcs_btn.set_valign(Gtk.Align.CENTER)
        pkcs_btn.set_tooltip_text(_("Browse for provider library"))
        pkcs_btn.connect('clicked', lambda *_a: self._browse_file(
            _("Select PKCS#11 provider library"),
            lambda p: self.pkcs11_provider_row.set_text(p)))
        self.pkcs11_provider_row.add_suffix(pkcs_btn)
        hw_group.add(self.pkcs11_provider_row)

        self.security_key_provider_row = Adw.EntryRow(title=_("FIDO security key provider"))
        try:
            self.security_key_provider_row.set_subtitle(_("Provider library path"))
        except Exception:
            pass
        sk_btn = Gtk.Button(icon_name='document-open-symbolic')
        sk_btn.add_css_class('flat')
        sk_btn.set_valign(Gtk.Align.CENTER)
        sk_btn.set_tooltip_text(_("Browse for provider library"))
        sk_btn.connect('clicked', lambda *_a: self._browse_file(
            _("Select FIDO security key provider library"),
            lambda p: self.security_key_provider_row.set_text(p)))
        self.security_key_provider_row.add_suffix(sk_btn)
        hw_group.add(self.security_key_provider_row)

        # Initialize the specific-key rows for new connections.
        try:
            self.on_key_select_changed()
        except Exception:
            pass
        self.auth_policy.sync()

        # The password sits right after the order that decides whether it is
        # used (Password or keyboard-interactive), ahead of the key settings.
        auth_groups = [
            auth_group,
            password_group,
            self.key_editor,
            self.cert_editor,
            self.idonly_group,
            hw_group,
        ]
        return [self._build_login_profile_group(), *auth_groups]

    def build_connection_groups(self):
        """Build PreferencesGroups for the General page"""
        # Create main container
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        page.set_margin_top(12)
        page.set_margin_bottom(12)
        page.set_margin_start(12)
        page.set_margin_end(12)
        page.set_hexpand(True)
        page.set_vexpand(True)
        
        # Host Group
        basic_group = Adw.PreferencesGroup(
            title=_("Host"),
        )

        # Protocol selector. Invisible while SSH is the only registered
        # backend; insensitive when editing (no cross-store migration).
        try:
            # SSH leads: it is the default and the common case, while
            # registry.all() is alphabetical and would bury it mid-list.
            self._protocol_backends = sorted(
                protocol_registry().all(),
                key=lambda b: getattr(b, 'protocol_id', '') != 'ssh',
            )
        except Exception:
            self._protocol_backends = []
        self.protocol_row = Adw.ComboRow(title=_("Protocol"))
        try:
            names = Gtk.StringList()
            for backend in self._protocol_backends:
                names.append(_protocol_display_name(backend))
            self.protocol_row.set_model(names)
        except Exception:
            pass
        self.protocol_row.set_visible(len(self._protocol_backends) > 1)
        if self.is_editing:
            self.protocol_row.set_sensitive(False)
        # Reflect the right protocol in the dropdown: the connection's own when
        # editing, otherwise SSH. Selected by id rather than trusting index 0,
        # which is SSH only while an SSH backend is registered.
        target_protocol = 'ssh'
        if self.is_editing:
            target_protocol = getattr(self.connection, 'protocol', 'ssh') or 'ssh'
        try:
            for i, backend in enumerate(self._protocol_backends):
                if getattr(backend, 'protocol_id', '') == target_protocol:
                    self.protocol_row.set_selected(i)
                    break
        except Exception:
            pass
        # What the form currently shows, so the first switch away can keep
        # the values typed for it (_stash_protocol_values).
        self._ui_protocol_id = target_protocol
        self.protocol_row.connect('notify::selected', self._on_protocol_changed)
        basic_group.add(self.protocol_row)

        # SSH alias / Host token: first, the one field SSH requires
        self.nickname_row = Adw.EntryRow(title=self._alias_row_title())
        basic_group.add(self.nickname_row)
        # Shown when what is typed there is a Host line this dialog does
        # not save (connection_dialog_host_names.py).
        basic_group.add(self._build_host_line_offer_row())

        # Display Name (SSH Pilot-owned presentation metadata)
        self.display_name_row = Adw.EntryRow(title=_("Display Name (optional)"))
        self.display_name_row.set_tooltip_text(
            _("Shown in connection list. Leave empty to skip setting a display name.")
        )
        # The name an empty row is saved with.
        _ensure_inherited_row_css()
        self._automatic_name_text = AutomaticEntryText(
            self.display_name_row, _entry_row_text(self.display_name_row)
        )
        basic_group.add(self.display_name_row)

        # Hostname
        self.hostname_row = Adw.EntryRow(title=_("Hostname / IP address"))
        basic_group.add(self.hostname_row)

        # Port next to the host it belongs to, then the user: the order the
        # plugin protocols' fields take, and the familiar host/port/user one.
        self.port_row = Adw.EntryRow(title=_("Port"))
        _set_entry_row_hint(self.port_row, digits=True, max_length=5)
        self.port_row.set_text("22")
        basic_group.add(self.port_row)

        # Username
        self.username_row = Adw.EntryRow(title=_("Username"))
        self._add_username_profile_button(self.username_row)
        basic_group.add(self.username_row)

        # Where the connection sits in the sidebar: app metadata, kept apart
        # from what it connects to, and the same for every protocol.
        organize_group = Adw.PreferencesGroup(title=_("Organize"))

        # Tags (app metadata, stored in connections_meta — not in ssh_config).
        # Adw.EntryRow has no subtitle/placeholder, so the hint lives in the title.
        self.tags_row = Adw.EntryRow(title=_("Tags (comma-separated)"))
        self.tags_row.set_tooltip_text(_("Used by the sidebar search, e.g. production, web"))
        tag_pick_btn = Gtk.Button()
        tag_pick_btn.set_icon_name('view-list-symbolic')
        tag_pick_btn.set_tooltip_text(_("Pick from existing tags"))
        tag_pick_btn.add_css_class('flat')
        tag_pick_btn.set_valign(Gtk.Align.CENTER)
        tag_pick_btn.connect('clicked', self._show_tag_picker_popover)
        self.tags_row.add_suffix(tag_pick_btn)
        # Inline autocompletion from existing tags (GtkEntryCompletion is
        # deprecated and never supported Adw.EntryRow, so done by hand).
        self._setup_comma_autocomplete(self.tags_row, self._tag_candidates)
        organize_group.add(self.tags_row)

        # Group (sidebar folder, owned by the daemon's group store). Applied
        # by the window after the save succeeds, and only when changed.
        self.group_row = self._build_group_row()
        # The login profile picker offers (and, for a new connection, picks)
        # "Inherit from group" from the group chosen here.
        self.group_row.connect(
            'notify::selected', lambda *_a: self._on_login_profile_group_changed())
        organize_group.add(self.group_row)

        # Wake-on-LAN Group
        wol_group = Adw.PreferencesGroup(
            title=_("Wake on LAN"),
            description=_("Optional. With a MAC address, opening this connection wakes the host when it does not answer, and the context menu wakes it on demand. Host must be on the same subnet for detection.")
        )
        self.wol_mac_row = Adw.EntryRow(title=_("MAC address"))
        _set_entry_row_hint(self.wol_mac_row, "aa:bb:cc:dd:ee:ff")
        wol_group.add(self.wol_mac_row)
        self.wol_broadcast_row = Adw.EntryRow(title=_("Broadcast IP (optional)"))
        _set_entry_row_hint(self.wol_broadcast_row, _("e.g. 192.168.1.255"))
        wol_group.add(self.wol_broadcast_row)
        self.wol_port_row = Adw.EntryRow(title=_("WoL port (optional)"))
        _set_entry_row_hint(self.wol_port_row, digits=True, max_length=5)
        self.wol_port_row.set_text("9")
        wol_group.add(self.wol_port_row)
        # On by default: saving a MAC address is the user saying the host
        # sleeps. Off leaves waking to the context menu.
        self.wol_on_connect_row = Adw.SwitchRow(
            title=_("Wake before connecting"),
            subtitle=_("Wake the host and wait for it when it does not answer"),
        )
        self.wol_on_connect_row.set_active(True)
        wol_group.add(self.wol_on_connect_row)
        # Detect MAC button (run in thread, update row from main thread)
        wol_detect_row = Adw.ActionRow(title=_("Detect MAC from network"))
        wol_detect_row.set_subtitle(_("Host must be on and reachable on the same subnet"))
        wol_detect_btn = Gtk.Button(label=_("Detect MAC"))
        wol_detect_btn.connect("clicked", self._on_wol_detect_mac_clicked)
        wol_detect_row.add_suffix(wol_detect_btn)
        wol_detect_row.set_activatable(False)
        wol_group.add(wol_detect_row)

        # Routing / jump hosts: on the Routing page, under the route they
        # draw (see _build_route_group).
        # No heading: the page is called Routing already.
        proxy_group = Adw.PreferencesGroup(
            description=_("Specify one or more jump proxies."),
        )
        # Adw.EntryRow has no subtitle/placeholder, so the hint lives in the title.
        self.proxy_jump_row = Adw.EntryRow(title=_("Jump hosts (comma-separated)"))
        self.proxy_jump_row.set_tooltip_text(_("Comma-separated ProxyJump chain, e.g. bastion1, bastion2"))
        # Inline autocompletion from saved connection nicknames. Bare-comma
        # separator to match the loaded format (",".join of proxy_jump).
        self._setup_comma_autocomplete(
            self.proxy_jump_row, self._jump_host_candidates, separator=","
        )

        # Inventory picker button — lets the user pick a host from the saved inventory.
        if self.connection_manager and self.connection_manager.connections:
            pick_btn = Gtk.Button()
            pick_btn.set_icon_name('view-list-symbolic')
            pick_btn.set_tooltip_text(_("Pick from inventory"))
            pick_btn.add_css_class('flat')
            pick_btn.set_valign(Gtk.Align.CENTER)
            pick_btn.connect('clicked', self._show_host_picker_popover)
            self.proxy_jump_row.add_suffix(pick_btn)

        proxy_group.add(self.proxy_jump_row)

        # ProxyCommand runs an arbitrary local command to relay the session.
        # Both rows show exactly what the Host block authors; when both are
        # set, OpenSSH applies the first line in the file.
        # Adw.EntryRow has no subtitle (like proxy_jump_row above), so the
        # hint lives in the tooltip.
        self.proxy_command_row = Adw.EntryRow(title=_("Proxy command"))
        self.proxy_command_row.set_tooltip_text(
            _("Runs locally to relay the connection, e.g. ssh -W %h:%p bastion. A ProxyCommand executes a local command — only keep values you trust.")
        )
        proxy_group.add(self.proxy_command_row)


        # Kept as attributes so _on_protocol_changed can hide the SSH-specific
        # parts when a plugin protocol is selected.
        self._host_group = basic_group
        self._routing_group = proxy_group
        self._organize_group = organize_group
        self._wol_group = wol_group

        # Wake on LAN and Routing live on pages of their own — see
        # _build_connection_tab_pages. Wake on LAN is shown only for
        # protocols that target a host, Routing only for SSH
        # (_apply_protocol_to_ui).
        # Multiplexing writes the Host block like the rows above;
        # absent where OpenSSH cannot multiplex (Windows).
        multiplex_group = self._build_multiplex_group()
        if multiplex_group is None:
            return [basic_group, organize_group]
        return [basic_group, multiplex_group, organize_group]
    
    def build_port_forwarding_groups(self):
        """Build PreferencesGroups for the Advanced page (Port Forwarding first, X11 last)"""
        # Create main container
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        page.set_margin_top(12)
        page.set_margin_bottom(12)
        page.set_margin_start(12)
        page.set_margin_end(12)
        page.set_hexpand(True)
        page.set_vexpand(True)
        
        # X11 Forwarding group (will be placed last)
        self.x11_row = Adw.SwitchRow(
            title=_("X11 Forwarding"), 
            subtitle=_("Forward X11 connections for GUI applications")
        )
        x11_group = Adw.PreferencesGroup(title=_("X11 Forwarding"))
        x11_group.add(self.x11_row)

        # SessionType none / ssh -N: a line of the Host block this switch
        # owns (see _SWITCH_LINES).
        self.port_forwarding_only_row = Adw.SwitchRow(
            title=_("Do not start a remote shell (ssh -N flag)"),
        )
        forwarding_only_group = Adw.PreferencesGroup(title=_("Session"))
        forwarding_only_group.add(self.port_forwarding_only_row)

        # ExitOnForwardFailure yes: a line of the Host block this switch owns
        # (see _SWITCH_LINES) — not daemon-backed forwards, and not part of
        # the Session group above.
        self.exit_on_forward_failure_row = Adw.SwitchRow(
            title=_("Exit if port forwarding fails"),
            subtitle=_("Terminate the connection when a requested forward cannot be set up (ExitOnForwardFailure=yes)"),
        )
        exit_on_forward_failure_group = Adw.PreferencesGroup(
            title=_("Forward Failure"),
        )
        exit_on_forward_failure_group.add(self.exit_on_forward_failure_row)
        
        # Port Forwarding Rules Group
        rules_group = Adw.PreferencesGroup(
            title=_("Port Forwarding Rules"),
            description=_("Add, edit, or remove port forwarding rules for this connection")
        )
        
        # Button box for actions
        button_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        button_box.set_halign(Gtk.Align.START)
        button_box.set_margin_top(6)
        button_box.set_margin_bottom(6)
        
        # Add rule button
        from sshpilot import icon_utils
        self.add_rule_button = Gtk.Button(label=_("Add Rule"))
        icon_utils.set_button_icon(self.add_rule_button, "list-add-symbolic")
        self.add_rule_button.set_tooltip_text(_("Add a new port forwarding rule"))
        self.add_rule_button.connect("clicked", self.on_add_forwarding_rule_clicked)
        button_box.append(self.add_rule_button)
        
        # Port info button
        self.port_info_button = Gtk.Button(label=_("View Port Info"))
        icon_utils.set_button_icon(self.port_info_button, "network-transmit-receive-symbolic")
        self.port_info_button.set_tooltip_text(_("View information about currently used ports and potential conflicts"))
        self.port_info_button.connect("clicked", self.on_view_port_info_clicked)
        self.port_info_button.add_css_class("flat")
        button_box.append(self.port_info_button)
        
        rules_group.add(button_box)
        
        # Rules list
        self.rules_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        rules_group.add(self.rules_list)
        
        # Add a placeholder if no rules
        self.placeholder = Gtk.Label(
            label=_("No port forwarding rules configured"),
            margin_top=12,
            margin_bottom=12
        )
        self.placeholder.add_css_class("dim-label")
        self.rules_list.append(self.placeholder)
        # The rows name the server by the alias or host fields.
        self._watch_forwarding_server_name()

        # Initialize empty rules list if it doesn't exist
        if not hasattr(self, 'forwarding_rules'):
            self.forwarding_rules = []

        # Load any existing rules if editing
        if self.is_editing and self.connection and hasattr(self.connection, 'forwarding_rules'):
            self.load_port_forwarding_rules()

        # Rules OpenSSH also opens for this host, from other blocks, other
        # files or Settings. Filled from OpenSSH's answer
        # (_show_forward_answer); hidden while there are none.
        self.other_forwards_group = Adw.PreferencesGroup(
            title=_("Inherited Rules"),
            description=_(
                "Set by your SSH configuration or app-side overrides "
                "(Settings ▸ SSH Options)"
            ),
        )
        self.other_forwards_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.other_forwards_group.add(self.other_forwards_list)
        self.other_forwards_group.set_visible(False)
        self._other_forwards_shown = None

        # About Port Forwarding Group
        about_group = Adw.PreferencesGroup(
            title=_("About Port Forwarding"),
            description=_(
                "Port forwarding allows you to securely tunnel network connections.\n\n"
                "• <b>Local Forwarding</b>: A port on the local machine is forwarded to the specified host and port from the remote machine.\n"
                "• <b>Remote Forwarding</b>: A port on the remote machine is forwarded to a specified host and port from the local machine.\n"
                "• <b>Dynamic Forwarding</b>: Starts a SOCKS proxy on the local machine listening on the specified port.\n"
                "• <b>Remote SOCKS</b>: Starts a SOCKS proxy on the remote machine listening on the specified port.\n\n"
                "These rules are saved in SSH config and start with connections using this Host. "
                "Separately managed tunnels have their own lifetime. Ports are checked when a connection starts."
            )
        )

        # Return groups for PreferencesPage: Port forwarding first, about, X11 last
        return [
            rules_group,
            self.other_forwards_group,
            forwarding_only_group,
            exit_on_forward_failure_group,
            about_group,
            x11_group,
        ]

    #: Names the choice, because the whole group is one either/or and a user
    #: who does not see that will look for the interaction between the two.
    _PRE_COMMAND_HELP = N_(
        "Opens the way to the host before SSH Pilot connects. Choose one."
    )
    #: For a protocol with no host of its own (a container, a pod): there is
    #: nothing to knock, so the command is the whole group.
    _PRE_COMMAND_HELP_NO_HOST = N_(
        "Runs before SSH Pilot connects, for example to bring up a VPN."
    )
    #: Carries the knock syntax: an Adw.EntryRow has no subtitle to put it in,
    #: and the syntax is the one thing a user cannot guess.
    _KNOCK_HELP = N_(
        "Ports to reach for, in order, such as 7000,8000,9000. Add :udp to a "
        "port for UDP. Sent by SSH Pilot itself, so no knock tool has to be "
        "installed."
    )
    _COMMAND_HELP = N_(
        "Anything else that has to run first — fwknop, a VPN dial-up, or a "
        "knock and a VPN together in one line."
    )
    _SSH_COMMANDS_HELP = N_(
        "Sent to OpenSSH.\n\n"
        "• Local Command: runs on your machine after connecting (requires PermitLocalCommand).\n"
        "• Remote Command: runs on the host (RequestTTY is configured separately)."
    )
    #: Shown under the command box. These are expanded before the command runs,
    #: so a knock does not have to hardcode a hostname that later changes.
    _PRE_COMMAND_TOKENS = N_("%h host · %p port · %u user")

    def build_commands_groups(self):
        """Two groups: what SSH Pilot runs first, and what OpenSSH is told.

        They were one group, which put a port knock next to ``LocalCommand``
        and ``RemoteCommand`` as though all three were the same kind of
        setting. Only the last two are OpenSSH directives; the first is an
        action this app takes before OpenSSH is involved at all, and it is the
        only one that applies to connections that are not SSH.
        """

        pre_group = Adw.PreferencesGroup(
            # "and", not "&": Adw.PreferencesGroup renders its title as
            # Pango markup, and a bare ampersand makes the parse fail, so
            # GTK drops the whole title silently.
            title=_("Port Knocking and Pre-Connect"),
            description=_(self._PRE_COMMAND_HELP),
        )
        self._pre_command_group = pre_group

        # The two halves are alternatives, so each is introduced by a radio
        # rather than simply stacked: stacked fields read as "fill in both",
        # which raises an ordering question only the command's users have.
        # Knock first because it is the simple case and what most people
        # opening this page came for.
        self.pre_command_knock_radio = Gtk.CheckButton(
            label=_("Port knock sequence")
        )
        self.pre_command_knock_radio.connect(
            "toggled", self._on_pre_command_mode_toggled
        )
        knock_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        knock_box.set_margin_top(6)
        knock_box.set_margin_bottom(6)
        knock_box.append(self.pre_command_knock_radio)

        self.pre_command_knock_row = Gtk.Entry()
        self.pre_command_knock_row.set_placeholder_text(_("7000,8000,9000"))
        self.pre_command_knock_row.set_hexpand(True)
        # Indented under its radio, so it plainly belongs to that choice, and
        # inset by the same amount on the right so the field sits evenly in
        # the row rather than running flush into the card edge.
        self.pre_command_knock_row.set_margin_start(_PRE_COMMAND_INDENT)
        self.pre_command_knock_row.set_margin_end(_PRE_COMMAND_INDENT)
        set_accessible_name(self.pre_command_knock_row, _("Port knock sequence"))
        self.pre_command_knock_row.connect(
            "changed", self._on_pre_command_knock_changed
        )
        knock_box.append(self.pre_command_knock_row)

        knock_hint = Gtk.Label(label=_(self._KNOCK_HELP), xalign=0)
        knock_hint.add_css_class("dim-label")
        knock_hint.add_css_class("caption")
        knock_hint.set_wrap(True)
        knock_hint.set_margin_start(_PRE_COMMAND_INDENT)
        knock_hint.set_margin_end(_PRE_COMMAND_INDENT)
        self._pre_command_knock_hint = knock_hint
        knock_box.append(knock_hint)

        knock_row = Adw.PreferencesRow()
        knock_row.set_activatable(False)
        knock_row.set_child(knock_box)
        pre_group.add(knock_row)
        # Hidden, with the radios, for a protocol that has no host to knock.
        self._pre_command_knock_prow = knock_row

        self.pre_command_view = Gtk.TextView()
        self.pre_command_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.pre_command_view.set_monospace(True)
        self.pre_command_view.set_top_margin(10)
        self.pre_command_view.set_bottom_margin(10)
        self.pre_command_view.set_left_margin(12)
        self.pre_command_view.set_right_margin(12)
        self.pre_command_view.set_size_request(-1, 92)
        self.pre_command_view.set_accessible_role(Gtk.AccessibleRole.TEXT_BOX)

        # A port sequence has its own field now, so suggesting the knock tool
        # here would point people at the one path that needs a binary
        # installed -- and that is missing in the Flatpak.
        self._pre_command_placeholder = Gtk.Label(
            label=_("fwknop -n %h"),
            xalign=0,
            yalign=0,
        )
        self._pre_command_placeholder.add_css_class("dim-label")
        self._pre_command_placeholder.set_margin_start(12)
        self._pre_command_placeholder.set_margin_top(10)
        self._pre_command_placeholder.set_can_target(False)
        overlay = Gtk.Overlay()
        overlay.set_child(self.pre_command_view)
        overlay.add_overlay(self._pre_command_placeholder)
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_child(overlay)
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_size_request(-1, 92)
        scrolled.add_css_class("card")

        # Its radio is the label, which also puts the name outside the box
        # rather than sitting inside the card looking like part of the field.
        self.pre_command_command_radio = Gtk.CheckButton(label=_("Run a command"))
        self.pre_command_command_radio.set_group(self.pre_command_knock_radio)
        self.pre_command_command_radio.connect(
            "toggled", self._on_pre_command_mode_toggled
        )
        set_accessible_name(self.pre_command_view, _("Command"))

        command_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        command_box.set_margin_top(6)
        command_box.set_margin_bottom(6)
        command_box.append(self.pre_command_command_radio)
        scrolled.set_margin_start(_PRE_COMMAND_INDENT)
        scrolled.set_margin_end(_PRE_COMMAND_INDENT)
        command_box.append(scrolled)

        # The hint and the Test row sit with the command, not under the
        # options: the result answers a question about the text directly
        # above it, and at the bottom of the group it was far enough away to
        # read as unrelated.
        self.pre_command_test_button = Gtk.Button(label=_("Test"))
        self.pre_command_test_button.set_valign(Gtk.Align.CENTER)
        self.pre_command_test_button.set_halign(Gtk.Align.END)
        self.pre_command_test_button.connect("clicked", self._on_pre_command_test)

        self._pre_command_result = Gtk.Label(xalign=0)
        self._pre_command_result.add_css_class("dim-label")
        self._pre_command_result.add_css_class("caption")
        self._pre_command_result.set_wrap(True)
        self._pre_command_result.set_hexpand(True)
        self._pre_command_result.set_valign(Gtk.Align.CENTER)
        self._pre_command_result.set_margin_start(_PRE_COMMAND_INDENT)

        hint = Gtk.Label(label=_(self._PRE_COMMAND_TOKENS), xalign=0)
        hint.add_css_class("dim-label")
        hint.add_css_class("caption")
        hint.set_hexpand(True)
        # Both line up with the command text above rather than the group
        # edge, so the answer reads as belonging to the box it is under.
        hint.set_margin_start(_PRE_COMMAND_INDENT)
        hint.set_margin_end(_PRE_COMMAND_INDENT)

        # The tokens belong to the command, so they stay with it and grey out
        # with it.
        self._pre_command_hint = hint
        command_box.append(hint)

        command_row = Adw.PreferencesRow()
        command_row.set_activatable(False)
        command_row.set_child(command_box)
        pre_group.add(command_row)

        # Test gets its own band rather than living inside the command
        # section. It tries whichever half is selected, so sitting in the
        # greyed-out half -- still enabled -- read as a bug.
        action_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        action_row.set_valign(Gtk.Align.CENTER)
        action_row.set_margin_top(6)
        action_row.set_margin_bottom(6)
        # Test lines up with the right edge of the fields it tries.
        action_row.set_margin_end(_PRE_COMMAND_INDENT)
        action_row.append(self._pre_command_result)
        action_row.append(self.pre_command_test_button)
        test_row = Adw.PreferencesRow()
        test_row.set_activatable(False)
        test_row.set_child(action_row)
        pre_group.add(test_row)

        buffer = self.pre_command_view.get_buffer()
        buffer.connect("changed", self._on_pre_command_changed)
        self._on_pre_command_changed(buffer)

        self.pre_command_timeout_row = Adw.SpinRow.new_with_range(0, 3600, 5)
        self.pre_command_timeout_row.set_title(_("Timeout"))
        self.pre_command_timeout_row.set_subtitle(
            _("Seconds before the command is stopped. 0 uses the app default.")
        )
        self.pre_command_timeout_row.set_value(0)
        pre_group.add(self.pre_command_timeout_row)

        self.pre_command_abort_row = Adw.SwitchRow()
        self.pre_command_abort_row.set_title(
            _("Do not connect if pre-connect command fails")
        )
        self.pre_command_abort_row.set_subtitle(
            _("Off: SSH Pilot warns and connects anyway, so the SSH error is "
              "the one you see.")
        )
        self.pre_command_abort_row.set_active(False)
        pre_group.add(self.pre_command_abort_row)

        ssh_group = Adw.PreferencesGroup(
            title=_("SSH Commands"),
            description=_(self._SSH_COMMANDS_HELP),
        )
        self._ssh_commands_group = ssh_group
        self.local_command_row = Adw.EntryRow(title=_("Local Command"))
        try:
            self.local_command_row.set_subtitle(_("Executed locally after connect"))
        except Exception:
            pass
        self.remote_command_row = Adw.EntryRow(title=_("Remote Command"))
        try:
            self.remote_command_row.set_subtitle(
                _("Executed on remote; TTY requested for interactivity")
            )
        except Exception:
            pass
        ssh_group.add(self.local_command_row)
        ssh_group.add(self.remote_command_row)

        return [pre_group, ssh_group]

    def _on_pre_command_changed(self, buffer):
        """Track the empty state, and drop a result the edit has invalidated.

        A "Ran successfully" sitting beside a command that has since been
        changed answers a question nobody asked any more, and it also brings
        back the token hint it replaced.
        """
        placeholder = getattr(self, "_pre_command_placeholder", None)
        if placeholder is not None:
            try:
                placeholder.set_visible(buffer.get_char_count() == 0)
            except Exception:
                logger.debug(
                    "Could not update the pre-command placeholder", exc_info=True
                )
        if getattr(self, "_loading_connection_data", False):
            return
        self._show_pre_command_result("", ok=None)

    def get_pre_command_text(self) -> str:
        view = getattr(self, "pre_command_view", None)
        if view is None:
            return ""
        try:
            buffer = view.get_buffer()
            start, end = buffer.get_bounds()
            return buffer.get_text(start, end, False).strip()
        except Exception:
            logger.debug("Could not read the pre-command text", exc_info=True)
            return ""

    def set_pre_command_text(self, value) -> None:
        view = getattr(self, "pre_command_view", None)
        if view is None:
            return
        try:
            view.get_buffer().set_text(value if isinstance(value, str) else "")
        except Exception:
            logger.debug("Could not set the pre-command text", exc_info=True)

    def _on_pre_command_mode_toggled(self, _radio) -> None:
        """Grey out the half that is not live, without clearing it.

        Both halves stay saved, so switching to compare the two and switching
        back does not destroy what was typed. Only the selected one runs.
        """
        self._apply_pre_command_mode()

    def _apply_pre_command_mode(self) -> None:
        knocking = self.get_pre_command_mode_is_knock()
        for widget, live in (
            (getattr(self, 'pre_command_knock_row', None), knocking),
            (getattr(self, '_pre_command_knock_hint', None), knocking),
            (getattr(self, 'pre_command_view', None), not knocking),
            # The tokens and the timeout describe the command only, so they
            # dim with it rather than sitting bright beside a dead field.
            (getattr(self, '_pre_command_hint', None), not knocking),
            (getattr(self, 'pre_command_timeout_row', None), not knocking),
        ):
            if widget is not None:
                try:
                    widget.set_sensitive(live)
                except Exception:
                    logger.debug("Could not set pre-command sensitivity", exc_info=True)
        # A result from the other half would now be answering a question
        # about a field the user just switched away from.
        self._show_pre_command_result("", ok=None)

    def get_pre_command_mode_is_knock(self) -> bool:
        radio = getattr(self, 'pre_command_knock_radio', None)
        if radio is None:
            return True
        try:
            return bool(radio.get_active())
        except Exception:
            return True

    def _on_pre_command_knock_changed(self, row) -> None:
        """Mark a sequence that will not parse, while it can still be fixed.

        The launcher is deliberately forgiving about a sequence it cannot
        read -- refusing to connect over a typo helps nobody at that point --
        so this is the only place the mistake can be caught. Pressing Test
        gives the precise reason; this just says which field to look at.
        """
        from .api.models.pre_command import parse_knock_sequence

        try:
            text = (row.get_text() or "").strip()
        except Exception:
            return
        valid = True
        if text:
            try:
                parse_knock_sequence(text)
            except ValueError:
                valid = False
        try:
            if valid:
                row.remove_css_class("error")
            else:
                row.add_css_class("error")
        except Exception:
            logger.debug("Could not mark the knock sequence field", exc_info=True)

    def get_pre_command_knock_text(self) -> str:
        row = getattr(self, 'pre_command_knock_row', None)
        if row is None:
            return ""
        try:
            return (row.get_text() or "").strip()
        except Exception:
            return ""

    def _on_pre_command_test(self, _button) -> None:
        """Run the command the user is looking at, and say what happened.

        Through the daemon, not here: the frontend does not run this command
        during a connection either, and a Test that took a different path
        would not be testing the thing that actually runs.
        """
        from .gtk.pre_command_messages import format_pre_command_test

        # Only the live half, because that is the only one that will run.
        knocking = self.get_pre_command_mode_is_knock()
        command = "" if knocking else self.get_pre_command_text()
        knock = self.get_pre_command_knock_text() if knocking else ""
        if not command and not knock:
            self._show_pre_command_result(
                _("Enter a knock sequence first.") if knocking
                else _("Enter a command first."),
                ok=False,
            )
            return
        client = getattr(self.parent_window, 'client', None)
        bridge = getattr(self.parent_window, 'client_bridge', None)
        tester = getattr(client, 'test_pre_command', None)
        if bridge is None or not callable(tester):
            self._show_pre_command_result(
                _("The background service is unavailable."), ok=False
            )
            return
        try:
            timeout = int(self.pre_command_timeout_row.get_value())
        except Exception:
            timeout = 0
        # From the fields as they stand, not from what was last saved: Test is
        # pressed mid-edit, and expanding %h to the stored hostname would test
        # a command the user is in the middle of changing.
        hostname = username = ""
        port = 0
        try:
            hostname, username, port = self._connection_target()
            if not username and self._selected_protocol_id() == 'ssh':
                # The field stays empty for an inherited account.
                username = self._used_row_text('username_row', 'user')
        except Exception:
            logger.debug("Could not read the host fields for Test", exc_info=True)
        self.pre_command_test_button.set_sensitive(False)
        self._show_pre_command_result(_("Running…"), ok=None)

        def _done(result):
            self.pre_command_test_button.set_sensitive(True)
            try:
                text, ok = format_pre_command_test(result)
            except ValueError:
                text, ok = _("The test could not be interpreted."), False
            self._show_pre_command_result(text, ok=ok)

        def _failed(error):
            self.pre_command_test_button.set_sensitive(True)
            self._show_pre_command_result(str(error), ok=False)

        try:
            bridge.submit(
                lambda: tester(
                    command,
                    timeout,
                    knock=knock,
                    hostname=hostname,
                    port=port,
                    username=username,
                ),
                on_success=_done,
                on_error=_failed,
            )
        except Exception as exc:
            self.pre_command_test_button.set_sensitive(True)
            self._show_pre_command_result(str(exc), ok=False)

    def _show_pre_command_result(self, text: str, *, ok) -> None:
        label = getattr(self, '_pre_command_result', None)
        if label is None:
            return
        try:
            label.set_text(text)
            for css in ('success', 'error', 'dim-label'):
                label.remove_css_class(css)
            label.add_css_class(
                'dim-label' if ok is None else ('success' if ok else 'error')
            )
        except Exception:
            logger.debug("Could not show the pre-command test result", exc_info=True)

    def _legacy_pre_command(self) -> str:
        """The pre-connection command from before it moved to metadata."""
        try:
            data = getattr(self.connection, 'data', None)
            value = getattr(self.connection, 'pre_command', '') or (
                data.get('pre_command') if isinstance(data, dict) else ''
            )
            return value.strip() if isinstance(value, str) else ''
        except Exception:
            return ''

    def _connection_metadata(self):
        """This connection's stored app metadata, or ``{}``."""
        try:
            store = getattr(self.parent_window, 'connection_manager', None)
            nickname = getattr(self.connection, 'nickname', '').strip()
            if store and nickname:
                return store.get_metadata(nickname) or {}
        except Exception:
            logger.debug("Connection metadata unavailable", exc_info=True)
        return {}

    def on_cancel_clicked(self, button):
        """Handle cancel button click"""
        self.close()
    
    # --- Protocol selector / plugin protocol support ----------------------

    # "commands" and "wol" are not here: they are decided per protocol in
    # _apply_protocol_to_ui. The pre-connection command applies to every
    # protocol that dials out (a VPN dial-up for a cluster, a port knock in
    # front of a Mosh host); the knock and Wake-on-LAN also need a host.
    _SSH_ONLY_PAGES = ("authentication", "routing", "forwarding", "advanced")
    #: Groups on the Commands page that are OpenSSH directives, so they mean
    #: nothing to a protocol sshPilot does not build an ssh command for.
    _SSH_ONLY_GROUPS = ("_ssh_commands_group", "_multiplex_group")

    @staticmethod
    def _backend_field_keys(backend):
        try:
            return {spec.key for spec in (backend.connection_fields() or [])}
        except Exception:
            return set()

    def _selected_protocol_backend(self):
        """The ProtocolBackend chosen in the selector (None -> SSH default)."""
        backends = getattr(self, '_protocol_backends', None) or []
        if not backends:
            return None
        try:
            index = int(self.protocol_row.get_selected())
        except Exception:
            index = -1
        if 0 <= index < len(backends):
            return backends[index]
        # Unselected / out of range -> prefer SSH (registry order is not SSH-first).
        for backend in backends:
            if getattr(backend, 'protocol_id', '') == 'ssh':
                return backend
        return backends[0]

    def _selected_protocol_id(self) -> str:
        backend = self._selected_protocol_backend()
        return getattr(backend, 'protocol_id', 'ssh') or 'ssh'

    def _set_page_visible(self, name: str, visible: bool):
        """Show or hide a page and its sidebar entry.

        Hiding the page on show moves to the first page still shown.
        """
        page = (getattr(self, '_stack_pages', None) or {}).get(name)
        if page is not None:
            try:
                page.set_visible(visible)
            except Exception:
                pass
        row = (getattr(self, '_sidebar_rows', None) or {}).get(name)
        if row is None:
            return
        row.set_visible(visible)
        if not visible and getattr(self, '_selected_page_name', None) == name:
            for other, other_row in self._sidebar_rows.items():
                if other_row.get_visible():
                    self.select_page(other)
                    break

    def _update_switcher_visibility(self):
        """Drop the sidebar when only one page is left (e.g. a non-SSH
        protocol with just 'Connection'), and the SSH configuration buttons
        when the protocol isn't SSH."""
        rows = getattr(self, '_sidebar_rows', None) or {}
        visible = sum(1 for row in rows.values() if row.get_visible())
        self._single_page_layout = bool(rows) and visible <= 1
        self._sync_split_layout()
        box = getattr(self, 'config_buttons_box', None)
        if box is not None:
            try:
                box.set_visible(self._selected_protocol_id() == 'ssh')
            except Exception:
                pass

    def _on_protocol_changed(self, *_args):
        self._apply_protocol_to_ui()
        self._sync_config_read_only_ui()
        self._sync_override_banner()
        self._update_content_title()

    def set_config_read_only(self, read_only, unavailable=False):
        """Offer an SSH connection view-only: its config file is read-only.

        The daemon marks a connection whose Host block lives in a file it
        cannot write (a Home Manager link into /nix/store), and a store
        whose root config cannot take a new connection. The banner says so
        up front and Save stays off while SSH is selected; a plugin
        protocol saves to the daemon's own state and is unaffected -- unless
        *unavailable*: while the SSH config can't be read at all the daemon
        refuses every change, so every protocol is view-only.
        """
        self._config_read_only = bool(read_only)
        self._config_unavailable = bool(read_only and unavailable)
        if self._config_read_only and getattr(self, '_read_only_banner', None) is None:
            from .gtk.ssh_config_access_messages import read_only_body
            banner = Adw.Banner()
            try:
                banner.set_use_markup(False)
            except Exception:
                pass
            banner.set_title(read_only_body(self._config_unavailable))
            banner.set_revealed(False)
            self._read_only_banner = banner
            try:
                self.content_mount.prepend(banner)
            except Exception:
                logger.debug("Could not mount the read-only banner", exc_info=True)
        self._sync_config_read_only_ui()

    # -- a Host line that is more than this host's --------------------------

    def _shared_host_tokens(self):
        """The other tokens on the Host line of the connection being edited
        (more names, patterns): its block is theirs too. Empty otherwise."""
        if not self.is_editing:
            return ()
        return tuple(getattr(self.connection, 'shared_host_tokens', None) or ())

    def _sync_shared_block_ui(self):
        """Say that the block is shared, and which of the two edits this is:
        of the block, for every host of its line (the line is kept, so the
        name is too), or of this host alone, in a block of its own."""
        tokens = self._shared_host_tokens()
        banner = getattr(self, '_shared_block_banner', None)
        if not tokens:
            if banner is not None:
                banner.set_revealed(False)
            return
        if banner is None:
            banner = Adw.Banner()
            try:
                banner.set_use_markup(False)
            except Exception:
                pass
            banner.connect('button-clicked', self._on_shared_block_mode_toggled)
            self._shared_block_banner = banner
            try:
                self.content_mount.prepend(banner)
            except Exception:
                logger.debug("Could not mount the shared-block banner", exc_info=True)
        name = getattr(self.connection, 'nickname', '') or ''
        others = ' '.join(tokens)
        separate = bool(getattr(self, 'force_split_from_group', False))
        if separate:
            banner.set_title(_(
                "“{name}” will get a Host block of its own, at the end of the "
                "file. The block it leaves stays for: {others}"
            ).format(name=name, others=others))
            banner.set_button_label(_("Edit for All"))
        else:
            banner.set_title(_(
                "“{name}” shares its Host block with: {others}. Changes "
                "apply to all of them."
            ).format(name=name, others=others))
            banner.set_button_label(_("Edit Separately"))
        banner.set_revealed(True)
        nickname_row = getattr(self, 'nickname_row', None)
        if nickname_row is not None:
            # The shared line is kept as written: a new name needs a block
            # of its own.
            nickname_row.set_sensitive(separate)
            nickname_row.set_tooltip_text(
                None if separate else _("To rename this host, edit it separately.")
            )

    def _on_shared_block_mode_toggled(self, *_args):
        self.force_split_from_group = not getattr(self, 'force_split_from_group', False)
        if not self.force_split_from_group:
            nickname_row = getattr(self, 'nickname_row', None)
            if nickname_row is not None:
                nickname_row.set_text(getattr(self.connection, 'nickname', '') or '')
        self._sync_shared_block_ui()

    def _config_read_only_active(self):
        if not getattr(self, '_config_read_only', False):
            return False
        if getattr(self, '_config_unavailable', False):
            return True
        try:
            return self._selected_protocol_id() == 'ssh'
        except Exception:
            return True

    def _sync_config_read_only_ui(self):
        banner = getattr(self, '_read_only_banner', None)
        if banner is not None:
            try:
                banner.set_revealed(self._config_read_only_active())
            except Exception:
                pass
        self._refresh_save_sensitivity()

    def _apply_protocol_to_ui(self):
        """Show only what the selected protocol uses.

        SSH owns the hand-built rows and pages. A plugin protocol shows its
        FieldSpec rows -- the general ones in the first group, beside the
        connection's name -- plus the shared pages that apply to it: the
        pre-connection command unless it opts out (``pre_connect``), and the
        port knock and Wake-on-LAN only when it has a ``host`` to target.
        """
        backend = self._selected_protocol_backend()
        protocol_id = self._selected_protocol_id()
        is_ssh = protocol_id == 'ssh'
        previous = getattr(self, '_ui_protocol_id', None)
        switched = previous is not None and previous != protocol_id
        if switched:
            self._stash_protocol_values(previous)
        self._ui_protocol_id = protocol_id
        targets_host = is_ssh or 'host' in self._backend_field_keys(backend)
        pre_connect = is_ssh or bool(getattr(backend, 'pre_connect', True))

        for row_name in ('hostname_row', 'username_row', 'port_row'):
            row = getattr(self, row_name, None)
            if row is not None:
                try:
                    row.set_visible(is_ssh)
                except Exception:
                    pass
        routing = getattr(self, '_routing_group', None)
        if routing is not None:
            try:
                routing.set_visible(is_ssh)
            except Exception:
                pass
        for page_name in self._SSH_ONLY_PAGES:
            self._set_page_visible(page_name, is_ssh)
        self._set_page_visible('commands', pre_connect)
        self._set_page_visible('wol', targets_host)
        self._apply_identity_labels(is_ssh, backend)
        self._apply_pre_connect_scope(targets_host)
        for group_name in self._SSH_ONLY_GROUPS:
            group = getattr(self, group_name, None)
            if group is not None:
                try:
                    group.set_visible(is_ssh)
                except Exception:
                    pass
        # A single remaining page (non-SSH protocols) shouldn't show a lone tab.
        self._update_switcher_visibility()
        # Which rows gate saving depends on the protocol.
        self._update_save_buttons()

        box = getattr(self, '_plugin_fields_box', None)
        if box is None:
            return
        host_group = getattr(self, '_host_group', None)
        for row in getattr(self, '_plugin_header_rows', None) or []:
            try:
                host_group.remove(row)
            except Exception:
                pass
        self._plugin_header_rows = []
        status_row = getattr(self, '_plugin_status_row', None)
        if status_row is not None:
            status_row.dispose()
        self._plugin_status_row = None
        try:
            while box.get_first_child():
                box.remove(box.get_first_child())
        except Exception:
            pass
        self._plugin_field_widgets = {}
        if not is_ssh and backend is not None:
            header_rows = []
            groups = self._build_plugin_field_rows(backend, header_rows)
            self._build_plugin_status_row(backend, header_rows)
            for group in groups:
                box.append(group)
            self._add_header_rows(header_rows)
            self._watch_automatic_name()
        box.set_visible(not is_ssh)
        if switched:
            self._restore_protocol_values(protocol_id, previous)
        self._sync_automatic_name()

    def _automatic_name(self, backend, data):
        """What a non-SSH connection saved without a name is called: what it
        reaches ("web · Podman"), as Tabby and GNOME Connections do. Empty
        while the backend has nothing to describe."""
        try:
            return str(backend.summary(dict(data)) or '').strip()
        except Exception:
            logger.debug("summary() failed for %r", backend.protocol_id,
                         exc_info=True)
            return ''

    def _watch_automatic_name(self):
        """Follow the plugin rows, any of which may be part of the name."""
        for _spec, row, _getter, _setter in self._plugin_field_widgets.values():
            for kind, signal in ((Adw.SpinRow, 'notify::value'),
                                 (Adw.ComboRow, 'notify::selected'),
                                 (Adw.SwitchRow, 'notify::active'),
                                 (Adw.EntryRow, 'changed'),
                                 (Adw.ActionRow, 'notify::subtitle')):
                if isinstance(row, kind):
                    row.connect(signal, self._sync_automatic_name)
                    break

    def _sync_automatic_name(self, *_args):
        """Show the name an empty Name row will be saved with."""
        name = ''
        protocol_id = self._selected_protocol_id()
        backend = protocol_registry().get(protocol_id)
        if protocol_id != 'ssh' and backend is not None:
            name = self._automatic_name(
                backend, self._current_protocol_values(protocol_id)
            )
        self._automatic_name_text.set(name)

    def _build_plugin_status_row(self, backend, header_rows):
        """A plugin's own state (an account to sign in to) before its fields."""
        if not getattr(backend, 'status_title', ''):
            return
        from .gtk.plugin_status_row import PluginStatusRow
        from .plugins.api import PluginContext

        protocol_id = backend.protocol_id
        registry = protocol_registry()
        ctx = PluginContext.for_editor(
            plugin_id=registry.plugin_id_for(protocol_id) or protocol_id,
            protocol_registry=registry,
        )
        self._plugin_status_row = PluginStatusRow(
            self, backend, ctx,
            lambda: self._current_protocol_values(protocol_id),
            announce=not self.is_editing,
        )
        self._plugin_status_row.watch(self._plugin_field_widgets)
        header_rows.insert(0, self._plugin_status_row.row)

    def _add_header_rows(self, rows):
        """Put a protocol's general fields in the first group.

        Tags and Group have their own group (Organize), so the fields simply
        follow the name.
        """
        host_group = getattr(self, '_host_group', None)
        if host_group is None or not rows:
            return
        try:
            for row in rows:
                host_group.add(row)
        except Exception:
            logger.debug("Could not place protocol fields", exc_info=True)
        self._plugin_header_rows = list(rows)

    def _apply_identity_labels(self, is_ssh, backend):
        """Name the first group and the connection for what they are.

        For SSH the identifier is the ``Host`` alias in ssh_config, which the
        user types (``ssh <alias>``) and which cannot hold spaces, so it gets
        its own row beside the free-text name. Other protocols live in the
        connection store, where the ID is only a key: it is generated from
        the name (_generate_connection_id), so they show the name alone.
        """
        try:
            host_group = getattr(self, '_host_group', None)
            if host_group is not None:
                host_group.set_title(
                    _("Host") if is_ssh or backend is None
                    else _protocol_display_name(backend)
                )
            self.nickname_row.set_visible(is_ssh)
            if is_ssh:
                # Beside the required Name (the Host alias) for SSH.
                self.display_name_row.set_title(_("Display Name (optional)"))
                self.display_name_row.set_tooltip_text(
                    _("Shown in connection list. Leave empty to skip setting a display name.")
                )
            else:
                self.display_name_row.set_title(_("Name (optional)"))
                self.display_name_row.set_tooltip_text(
                    _("Shown in the connection list. Leave empty to name it "
                      "after what it connects to.")
                )
            # The alias is a Host line for SSH only.
            self._sync_host_line_ui()
        except Exception:
            logger.debug("Could not relabel the identity rows", exc_info=True)

    def _apply_pre_connect_scope(self, targets_host):
        """Offer the port knock only where there is a host to knock.

        Without one (a container, a pod) the command is the only choice, so
        the radios go too and the command stays live.
        """
        if not targets_host and self.get_pre_command_mode_is_knock():
            try:
                self.pre_command_command_radio.set_active(True)
            except Exception:
                pass
        for name in ('_pre_command_knock_prow', 'pre_command_command_radio',
                     '_pre_command_hint'):
            widget = getattr(self, name, None)
            if widget is not None:
                try:
                    widget.set_visible(targets_host)
                except Exception:
                    pass
        group = getattr(self, '_pre_command_group', None)
        abort_row = getattr(self, 'pre_command_abort_row', None)
        try:
            if group is not None:
                if targets_host:
                    group.set_title(_("Port Knocking and Pre-Connect"))
                    group.set_description(_(self._PRE_COMMAND_HELP))
                else:
                    group.set_title(_("Pre-Connect Command"))
                    group.set_description(_(self._PRE_COMMAND_HELP_NO_HOST))
            if abort_row is not None:
                abort_row.set_subtitle(
                    _("Off: SSH Pilot warns and connects anyway, so the SSH error is "
                      "the one you see.")
                    if self._selected_protocol_id() == 'ssh'
                    else _("Off: SSH Pilot warns and connects anyway, so the "
                           "connection's own error is the one you see.")
                )
        except Exception:
            logger.debug("Could not rescope the pre-connection group", exc_info=True)

    def _current_protocol_values(self, protocol_id):
        if protocol_id == 'ssh':
            values = {}
            for key, row_name in (('host', 'hostname_row'),
                                  ('username', 'username_row'),
                                  ('port', 'port_row')):
                try:
                    values[key] = getattr(self, row_name).get_text().strip()
                except Exception:
                    pass
            return values
        values = {}
        for key, (_spec, _row, getter, _setter) in (
                getattr(self, '_plugin_field_widgets', None) or {}).items():
            try:
                values[key] = getter()
            except Exception:
                pass
        return values

    def _stash_protocol_values(self, protocol_id):
        """Remember what was typed for a protocol the user is switching away
        from, so switching back does not lose it."""
        cache = getattr(self, '_protocol_value_cache', None)
        if cache is None:
            cache = self._protocol_value_cache = {}
        cache[protocol_id] = self._current_protocol_values(protocol_id)

    def _restore_protocol_values(self, protocol_id, previous):
        """Refill a protocol's rows after a switch.

        Its own earlier values win. Otherwise the host and username typed for
        the previous protocol carry over -- the same machine is the likely
        intent -- but not the port, whose meaning differs per protocol.
        """
        cache = getattr(self, '_protocol_value_cache', None) or {}
        own = cache.get(protocol_id)
        carried = {
            key: value for key, value in (cache.get(previous) or {}).items()
            if key in ('host', 'username') and value
        }
        if protocol_id == 'ssh':
            for key, row_name in (('host', 'hostname_row'),
                                  ('username', 'username_row'),
                                  ('port', 'port_row')):
                row = getattr(self, row_name, None)
                value = (own or carried).get(key)
                if row is None or value in (None, ''):
                    continue
                try:
                    if own is not None or not row.get_text().strip():
                        row.set_text(str(value))
                except Exception:
                    pass
            return
        for key, (_spec, _row, _getter, setter) in (
                getattr(self, '_plugin_field_widgets', None) or {}).items():
            value = (own if own is not None else carried).get(key)
            if value is None or (own is None and value == ''):
                continue
            try:
                setter(value)
            except Exception:
                logger.debug("Could not restore %r", key, exc_info=True)

    def _connection_target(self):
        """(host, username, port) as typed, for whichever protocol is shown.

        The pre-connection Test and the MAC detection both act on the host
        in the form, and for a plugin protocol that is its own ``host``
        field, not the hidden SSH rows.
        """
        if self._selected_protocol_id() == 'ssh':
            hostname = (self.hostname_row.get_text() or "").strip()
            username = (self.username_row.get_text() or "").strip()
            try:
                port = int((self.port_row.get_text() or "0").strip() or 0)
            except ValueError:
                port = 0
            return hostname, username, port
        values = self._current_protocol_values(self._selected_protocol_id())
        backend = self._selected_protocol_backend()
        try:
            port = int(values.get('port') or getattr(backend, 'default_port', 0) or 0)
        except (TypeError, ValueError):
            port = 0
        return (str(values.get('host') or '').strip(),
                str(values.get('username') or '').strip(), port)

    def _build_plugin_field_rows(self, backend, header_rows=None):
        """Render the backend's FieldSpec list as Adw rows, grouped by
        FieldSpec.group. Returns a list of Adw.PreferencesGroup.

        With *header_rows*, ``general`` rows are appended to it instead of a
        group of their own, for the caller to place in the first group.
        """
        try:
            specs = list(backend.connection_fields() or [])
        except Exception:
            logger.exception("connection_fields() failed for %r",
                             getattr(backend, 'protocol_id', '?'))
            specs = []

        groups: Dict[str, Any] = {}
        ordered_groups = []
        self._plugin_field_widgets = {}

        for spec in specs:
            group_key = getattr(spec, 'group', 'general') or 'general'
            to_header = header_rows is not None and group_key == 'general'
            if not to_header and group_key not in groups:
                if group_key == 'general':
                    title = _protocol_display_name(backend)
                elif group_key == 'advanced':
                    title = _("Advanced")
                elif group_key == 'display':
                    title = _("Display")
                elif group_key == 'devices':
                    title = _("Devices")
                elif group_key == 'terminal':
                    title = _("Terminal")
                else:
                    title = group_key.replace('_', ' ').title()
                group = Adw.PreferencesGroup(title=title)
                groups[group_key] = group
                ordered_groups.append(group)
            group = None if to_header else groups[group_key]

            kind = getattr(spec, 'kind', 'text') or 'text'
            default = spec.default
            if kind == 'int':
                # A port gets the range every backend's validate() enforces,
                # so the spinner cannot offer a value saving then refuses.
                if spec.key == 'port':
                    row = Adw.SpinRow.new_with_range(1, 65535, 1)
                else:
                    row = Adw.SpinRow.new_with_range(0, 2 ** 31 - 1, 1)
                row.set_title(spec.label)
                initial = default
                if initial is None and spec.key == 'port':
                    initial = getattr(backend, 'default_port', None)
                try:
                    row.set_value(int(initial))
                except (TypeError, ValueError):
                    pass
                getter = lambda r=row: int(r.get_value())
                setter = lambda v, r=row: r.set_value(int(v))
            elif kind == 'password':
                row = Adw.PasswordEntryRow(title=spec.label)
                if default:
                    row.set_text(str(default))
                getter = lambda r=row: r.get_text()
                setter = lambda v, r=row: r.set_text(str(v or ''))
            elif kind == 'choice':
                row = Adw.ComboRow(title=spec.label)
                choices = list(spec.choices or [])
                values = [value for value, _label in choices]
                names = Gtk.StringList()
                for _value, label in choices:
                    names.append(label)
                row.set_model(names)
                if default in values:
                    row.set_selected(values.index(default))

                def _choice_getter(r=row, vals=values):
                    index = int(r.get_selected())
                    return vals[index] if 0 <= index < len(vals) else None

                def _choice_setter(v, r=row, vals=values):
                    if v in vals:
                        r.set_selected(vals.index(v))

                getter, setter = _choice_getter, _choice_setter
            elif kind == 'switch':
                row = Adw.SwitchRow()
                row.set_title(spec.label)
                row.set_active(bool(default))
                getter = lambda r=row: bool(r.get_active())
                setter = lambda v, r=row: r.set_active(bool(v))
            elif kind == 'file':
                row = Adw.ActionRow(title=spec.label)
                row.set_activatable(False)
                holder = [str(default) if default else '']
                if holder[0]:
                    row.set_subtitle(holder[0])
                browse_btn = Gtk.Button()
                browse_btn.set_icon_name('document-open-symbolic')
                browse_btn.add_css_class('flat')
                browse_btn.set_valign(Gtk.Align.CENTER)

                # Without it a chosen file could never be unset again.
                clear_btn = Gtk.Button()
                clear_btn.set_icon_name('edit-clear-symbolic')
                clear_btn.set_tooltip_text(_("Clear"))
                clear_btn.add_css_class('flat')
                clear_btn.set_valign(Gtk.Align.CENTER)
                clear_btn.set_visible(bool(holder[0]))

                def _on_browse(_btn, r=row, h=holder, title=spec.label,
                               clear=clear_btn):
                    dialog = Gtk.FileDialog()
                    dialog.set_title(title)

                    def _done(dlg, result):
                        try:
                            gfile = dlg.open_finish(result)
                            if gfile and gfile.get_path():
                                h[0] = gfile.get_path()
                                r.set_subtitle(h[0])
                                clear.set_visible(True)
                        except Exception:
                            pass

                    dialog.open(self, None, _done)

                def _file_setter(v, r=row, h=holder, clear=clear_btn):
                    h[0] = str(v or '')
                    r.set_subtitle(h[0])
                    clear.set_visible(bool(h[0]))

                clear_btn.connect('clicked', lambda _b, f=_file_setter: f(''))
                browse_btn.connect('clicked', _on_browse)
                row.add_suffix(clear_btn)
                row.add_suffix(browse_btn)
                getter = lambda h=holder: h[0]

                setter = _file_setter
            else:  # text
                row = Adw.EntryRow(title=spec.label)
                if default:
                    row.set_text(str(default))
                getter = lambda r=row: r.get_text().strip()
                setter = lambda v, r=row: r.set_text(str(v or ''))

            if isinstance(row, Adw.EntryRow) and getattr(spec, 'placeholder', ''):
                _set_entry_row_hint(row, spec.placeholder)
            if isinstance(row, Adw.EntryRow) and callable(getattr(spec, 'suggest', None)):
                self._add_field_suggestions(row, spec, backend)
            if group is None:
                header_rows.append(row)
            else:
                group.add(row)
            self._plugin_field_widgets[spec.key] = (spec, row, getter, setter)

        if getattr(backend, 'protocol_id', None) == 'rdp':
            from .connection_dialog_rdp import mark_window_only_rows

            mark_window_only_rows(self._plugin_field_widgets)
        return ordered_groups

    def _add_field_suggestions(self, row, spec, backend):
        button = Gtk.Button(icon_name='view-list-symbolic')
        button.add_css_class('flat')
        button.set_valign(Gtk.Align.CENTER)
        button.set_tooltip_text(_("Show suggestions"))
        button.connect(
            'clicked',
            lambda btn: self._show_field_suggestions(btn, row, spec, backend),
        )
        row.add_suffix(button)

    def _show_field_suggestions(self, button, row, spec, backend):
        """List what a field's ``suggest`` provider finds; picking one fills it.

        The provider may ask a local tool (``docker ps``, ``kubectl get``),
        so it runs on a worker thread against a snapshot of the form, and the
        popover says so while it waits. Known built-in failures are worded
        by the frontend, with the tool's own diagnostic kept separately.
        """
        from .plugins.api import PluginContext, SetupRequired
        from .gtk.closed_menu import detach_closed_menu
        from .gtk.protocol_suggestion_messages import format_protocol_suggestion_error

        popover = Gtk.Popover()
        popover.set_parent(button)
        state = {'closed': False}

        def _on_closed(_popover):
            state['closed'] = True
            detach_closed_menu(popover)

        popover.connect('closed', _on_closed)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for side in ('top', 'bottom', 'start', 'end'):
            getattr(outer, f'set_margin_{side}')(8)
        outer.set_size_request(320, -1)
        status = Gtk.Label(label=_("Looking…"), xalign=0)
        status.add_css_class('dim-label')
        status.set_wrap(True)
        # A tool's error is often one long line (or a URL). Unbounded, it asks
        # for a popover wider than the screen, and GTK closes that at once.
        status.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        status.set_max_width_chars(48)
        outer.append(status)
        popover.set_child(outer)
        popover.popup()

        protocol_id = getattr(backend, 'protocol_id', '')
        values = self._current_protocol_values(protocol_id)
        registry = protocol_registry()
        ctx = PluginContext.for_editor(
            plugin_id=registry.plugin_id_for(protocol_id) or protocol_id,
            protocol_registry=registry,
        )

        def _work():
            try:
                items = [(str(v), str(label)) for v, label in (spec.suggest(values, ctx) or [])]
                error = None
            except SetupRequired as exc:
                # An answer for the user, not a fault.
                logger.debug("Suggestions for %r: %s", spec.key, exc.title)
                items, error = [], exc
            except Exception as exc:
                logger.debug("Suggestions for %r failed", spec.key, exc_info=True)
                items, error = [], exc
            GLib.idle_add(_show, items, error)

        def _show(items, error):
            if state['closed']:
                return False
            if isinstance(error, SetupRequired):
                from .gtk.setup_dialog import SetupRequiredDialog

                popover.popdown()
                alert = SetupRequiredDialog(
                    self, error, ctx,
                    on_ready=lambda: self._show_field_suggestions(
                        button, row, spec, backend),
                )
                status_row = getattr(self, '_plugin_status_row', None)
                if status_row is not None:
                    alert.dialog.connect('closed', lambda _d: status_row.schedule(0))
                return False
            if error is not None:
                status.set_text(format_protocol_suggestion_error(error))
                return False
            if not items:
                status.set_text(_("Nothing found"))
                return False
            outer.remove(status)
            list_box = Gtk.ListBox()
            list_box.set_selection_mode(Gtk.SelectionMode.NONE)
            list_box.add_css_class('boxed-list')
            def _picked(item):
                row.set_text(item._value)
                popover.popdown()

            for value, label in items:
                # A machine or pod name is text: "R&D" is not markup.
                item = Adw.ActionRow(use_markup=False)
                item.set_title(label)
                item.set_activatable(True)
                item._value = value
                # ``activated`` fires for a click (libadwaita relays the
                # list's row-activated) and for the keyboard alike.
                item.connect('activated', _picked)
                list_box.append(item)
            if len(items) > 8:
                search = Gtk.SearchEntry()
                search.set_placeholder_text(_("Filter…"))
                list_box.set_filter_func(
                    lambda r: search.get_text().lower().strip() in r.get_title().lower()
                )
                search.connect('search-changed', lambda _e: list_box.invalidate_filter())
                outer.append(search)
            scrolled = Gtk.ScrolledWindow()
            scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scrolled.set_propagate_natural_height(True)
            scrolled.set_max_content_height(320)
            scrolled.set_child(list_box)
            outer.append(scrolled)
            return False

        threading.Thread(target=_work, name="field-suggest", daemon=True).start()

    def _load_shared_meta_rows(self):
        """Load protocol-agnostic app metadata into rows.

        Called on both the SSH and the plugin-protocol branches, which is why
        the pre-connection command reads from here: one path for every
        protocol, rather than the two this used to need.
        """
        if hasattr(self, 'pre_command_view'):
            try:
                meta = self._connection_metadata()
                command = meta.get('pre_command')
                if not (isinstance(command, str) and command.strip()):
                    # A connection written before this moved to metadata still
                    # carries it from the old config comment. Showing it means
                    # the editor does not look empty, and saving moves it --
                    # which is the whole migration.
                    command = self._legacy_pre_command()
                self.set_pre_command_text(command or '')
                knock = meta.get('pre_command_knock')
                self.pre_command_knock_row.set_text(
                    knock.strip() if isinstance(knock, str) else ''
                )
                # Derived by the model, which knows that a connection written
                # before the mode existed and carrying a command is in
                # command mode -- reading those as knock mode would silently
                # stop running something the user relies on.
                from .api.models.pre_command import (
                    PreCommandMode,
                    PreCommandSettings,
                )

                stored = PreCommandSettings.from_metadata(
                    {**meta, 'pre_command': command or ''}
                )
                if stored.mode is PreCommandMode.KNOCK:
                    self.pre_command_knock_radio.set_active(True)
                else:
                    self.pre_command_command_radio.set_active(True)
                self._apply_pre_command_mode()
                timeout = meta.get('pre_command_timeout')
                self.pre_command_timeout_row.set_value(
                    timeout if isinstance(timeout, int) and timeout >= 0 else 0
                )
                self.pre_command_abort_row.set_active(
                    meta.get('pre_command_abort') is True
                )
            except Exception as e:
                logger.debug("Load pre-connection meta: %s", e)

        if hasattr(self, 'wol_mac_row'):
            try:
                store = getattr(self.parent_window, 'connection_manager', None)
                nickname = getattr(self.connection, 'nickname', '').strip()
                if store and nickname:
                    meta = store.get_metadata(nickname)
                    if meta:
                        self.wol_mac_row.set_text((meta.get('wol_mac') or '').strip())
                        self.wol_broadcast_row.set_text((meta.get('wol_broadcast_ip') or '').strip())
                        self.wol_on_connect_row.set_active(meta.get('wol_on_connect') is not False)
                        port_val = meta.get('wol_port')
                        if port_val is not None:
                            try:
                                self.wol_port_row.set_text(str(int(port_val)))
                            except Exception:
                                self.wol_port_row.set_text("9")
            except Exception as e:
                logger.debug("Load WoL meta: %s", e)

        if hasattr(self, 'tags_row'):
            try:
                store = getattr(self.parent_window, 'connection_manager', None)
                nickname = getattr(self.connection, 'nickname', '').strip()
                if store and nickname:
                    # Suppress inline autocompletion while loading.
                    self._set_text_without_completion(
                        self.tags_row,
                        ', '.join(store.get_metadata(nickname).get('tags', [])),
                    )
            except Exception as e:
                logger.debug("Load tags meta: %s", e)

    def _load_plugin_field_values(self):
        """Populate rendered plugin rows from connection data / attributes.

        Daemon saves map some FieldSpec keys onto core columns (telnet's
        ``host`` → ``hostname``, ``port`` → ``port``). Editor DTOs and
        ``ConnectionSummary`` projections often have those attributes but an
        empty ``.data`` dict, so fall back to attributes before the field
        default.
        """
        data = getattr(self.connection, 'data', None) or {}
        conn = self.connection
        for key, (spec, _row, _getter, setter) in (
                getattr(self, '_plugin_field_widgets', None) or {}).items():
            if key in data and data.get(key) not in (None, ''):
                value = data.get(key)
            elif key == 'host':
                value = (
                    getattr(conn, 'hostname', None)
                    or getattr(conn, 'host', None)
                    or spec.default
                )
            elif hasattr(conn, key):
                attr = getattr(conn, key)
                value = spec.default if attr in (None, '') else attr
            else:
                value = spec.default
            if value is None:
                continue
            try:
                setter(value)
            except Exception as e:
                logger.debug("Failed to load plugin field %r: %s", key, e)

    def _load_plugin_password(self):
        """Fill a plugin ``password`` field from secure storage.

        The field is never part of ``plugin_data``: saves route it to the
        connection's stored login password, so an edit reads it back from
        there. The revealed value becomes the baseline for
        ``password_changed``; a reveal that fails leaves the field empty and
        unchanged, which a save must not mistake for clearing it.
        """
        self._orig_plugin_password = ''
        widget = (getattr(self, '_plugin_field_widgets', None) or {}).get('password')
        if widget is None or not self.is_editing:
            return
        _spec, _row, getter, setter = widget

        def _apply(value):
            try:
                if type(value) is str and value and not getter():
                    setter(value)
                    self._orig_plugin_password = value
            except Exception as e:
                logger.debug("Failed to load plugin password: %s", e)

        self._reveal_saved_password_async(_apply)

    def _generate_connection_id(self, name, protocol_id):
        """A free ID for a new non-SSH connection, derived from its name.

        "Office PC" becomes ``office-pc`` (``office-pc-2`` when taken). Any
        script's letters are kept -- the store only forbids a leading ``-``
        and NUL -- so a name in Persian or Chinese still reads in the ID;
        a name with nothing usable falls back to the protocol.
        """
        slug = re.sub(r'[^\w.]+', '-', name.lower()).strip('-.')[:64].strip('-.')
        slug = slug or protocol_id or 'connection'
        taken = set()
        try:
            manager = getattr(self.parent_window, 'connection_manager', None)
            for conn in getattr(manager, 'connections', None) or []:
                nickname = getattr(conn, 'nickname', None)
                if nickname:
                    taken.add(str(nickname).lower())
        except Exception:
            logger.debug("Could not list existing connection IDs", exc_info=True)
        candidate, suffix = slug, 2
        while candidate.lower() in taken:
            candidate = f"{slug}-{suffix}"
            suffix += 1
        return candidate

    def _save_plugin_connection(self, backend):
        """Collect, validate, and emit connection data for a plugin protocol."""
        name = self.display_name_row.get_text().strip()
        data = {'protocol': backend.protocol_id}
        for key, (spec, row, getter, _setter) in (
                getattr(self, '_plugin_field_widgets', None) or {}).items():
            try:
                data[key] = getter()
            except Exception as e:
                logger.debug("Failed to read plugin field %r: %s", key, e)
                data[key] = spec.default
            if getattr(spec, 'required', False) and not data[key]:
                self.show_error(_("{field} is required").format(field=spec.label))
                try:
                    self._focus_row(row)
                except Exception:
                    pass
                return

        try:
            errors = list(backend.validate(data) or [])
        except Exception as e:
            errors = [str(e)]
        if errors:
            self.show_error("\n".join(errors))
            return

        # Name is optional; the Name row shows this one while it is empty.
        if not name:
            name = (self._automatic_name(backend, data)
                    or _protocol_display_name(backend))
        data['display_name'] = name
        # The ID is the store's key, so it stays put once created: renaming
        # changes only the name, and tags, groups and metadata never move.
        nickname = self.nickname_row.get_text().strip() if self.is_editing else ''
        data['nickname'] = nickname or self._generate_connection_id(
            name, backend.protocol_id
        )

        if 'password' in data:
            data['password_changed'] = (
                (data['password'] or '')
                != (getattr(self, '_orig_plugin_password', '') or '')
            )

        # The live object is only mutated by the manager after a successful
        # persist; metadata rides the payload and the dialog closes only once
        # the window reports the save outcome. Match the SSH SaveRequest
        # contract so on_connection_saved can pass (ok, result, meta_error).
        metadata = self._collect_connection_meta()

        self._saved_connection_id = data['nickname']

        def _after_saved(ok, result=None, meta_error=None):
            self._active_save_request = None
            if meta_error:
                self.show_error(meta_error)
            elif ok:
                self._close_after_save()
            else:
                self.show_error(_("The connection settings could not be saved."))

        request = self.SaveRequest(_after_saved)
        self._active_save_request = request
        self.emit('connection-saved', data, metadata, {}, request)
        if not request.claimed:
            # No consumer (standalone dialog, e.g. in tests): keep the legacy
            # emit-then-close behavior.
            self._active_save_request = None
            self.close()
            # else: consumer claimed the request and will complete it
            # asynchronously (or already did synchronously).

    def _build_group_row(self):
        """A combo of "No group" plus every group, nested ones as paths."""
        row = Adw.ComboRow(title=_("Group"))
        self._group_choices = [""]
        names = Gtk.StringList()
        names.append(_("No group"))
        group_manager = getattr(self.parent_window, 'group_manager', None)

        def _walk(groups, prefix):
            for group in groups:
                path = f"{prefix}{group.get('name', '')}"
                self._group_choices.append(str(group.get('id', '')))
                names.append(path)
                _walk(group.get('children') or [], f"{path} / ")

        try:
            _walk(group_manager.get_group_hierarchy() if group_manager else [], "")
        except Exception:
            logger.debug("Could not list groups for the dialog", exc_info=True)
        row.set_model(names)

        self._initial_group_id = ""
        if self.is_editing and group_manager is not None:
            try:
                self._initial_group_id = (
                    group_manager.get_connection_group(self.connection) or ""
                )
            except Exception:
                logger.debug("Could not read the connection's group", exc_info=True)
        if self._initial_group_id in self._group_choices:
            row.set_selected(self._group_choices.index(self._initial_group_id))
        # Nothing to choose from: keep the form short.
        row.set_visible(len(self._group_choices) > 1)
        return row

    def get_group_change(self):
        """The group ID picked in the dialog ("" = ungrouped), or None when
        the selection is unchanged and membership must be left alone."""
        row = getattr(self, 'group_row', None)
        if row is None:
            return None
        index = row.get_selected()
        if index < 0 or index >= len(self._group_choices):
            return None
        chosen = self._group_choices[index]
        return None if chosen == self._initial_group_id else chosen

    def _collect_connection_meta(self):
        """Collect Wake-on-LAN, tags and pre-connection metadata (protocol-
        agnostic app meta) for the save payload; the window persists it only
        after the config write succeeds."""
        meta = {}
        # The pre-connection command belongs here rather than in the SSH
        # config: it is an SSH Pilot action, it applies to every protocol, and
        # metadata is JSON, so a multi-line command needs no escaping scheme.
        if hasattr(self, 'pre_command_view'):
            # Both halves are stored even though one runs, so switching back
            # does not lose what was typed. The mode says which is live.
            from .api.models.pre_command import PreCommandMode

            meta['pre_command'] = self.get_pre_command_text()
            meta['pre_command_knock'] = self.get_pre_command_knock_text()
            meta['pre_command_mode'] = (
                PreCommandMode.KNOCK if self.get_pre_command_mode_is_knock()
                else PreCommandMode.COMMAND
            ).value
            try:
                meta['pre_command_timeout'] = int(
                    self.pre_command_timeout_row.get_value()
                )
            except Exception:
                meta['pre_command_timeout'] = 0
            meta['pre_command_abort'] = bool(
                self.pre_command_abort_row.get_active()
            )
        if hasattr(self, 'wol_mac_row'):
            meta['wol_mac'] = (self.wol_mac_row.get_text() or '').strip()
            meta['wol_broadcast_ip'] = (self.wol_broadcast_row.get_text() or '').strip()
            meta['wol_on_connect'] = bool(self.wol_on_connect_row.get_active())
            try:
                meta['wol_port'] = int((self.wol_port_row.get_text() or '9').strip() or '9')
            except ValueError:
                meta['wol_port'] = 9
        # Tags are keyed by the new nickname, so renames carry them forward.
        if hasattr(self, 'tags_row'):
            tags_raw = (self.tags_row.get_text() or '').strip()
            meta['tags'] = [t.strip() for t in tags_raw.split(',') if t.strip()] if tags_raw else []
        return meta

    def _collect_connection_data(self):
        """The form as a save sends it: every field, and for an edit the
        names of the fields changed since it was loaded (``__changed_fields``).

        The save and the question to OpenSSH before it
        (``connection_dialog_effective``) both read the form here.
        """
        # Initialize forwarding_rules list if needed
        if not hasattr(self, 'forwarding_rules') or self.forwarding_rules is None:
            self.forwarding_rules = []
        
        # Persist all rules; disabled rules are stored as SSH-ignored comments.
        forwarding_rules = [dict(r) for r in self.forwarding_rules]
        # Identity files / certificates come straight from the editors (full
        # lists). Per-key passphrases are stored as the user edits them via each
        # key row's passphrase button, so there is nothing to persist here.
        identity_files = self._collect_identity_files()
        certificate_files = self._collect_certificate_files()
        keyfile_value = identity_files[0] if identity_files else ''
        certificate_value = certificate_files[0] if certificate_files else ''

        # Advanced-tab options plus the authentication section's lines
        extra_ssh_config = self._combined_extra_ssh_config()

        key_select_mode_val = self._selected_key_mode()

        # Gather connection data.  A few headless/plugin compatibility tests
        # construct the dialog without running the GTK widget builder; retain
        # the legacy alias fallback when the additive Name row is unavailable.
        display_name_row = getattr(self, 'display_name_row', None)
        if display_name_row is not None:
            display_name = display_name_row.get_text().strip()
        else:
            display_name = str(
                getattr(self.connection, 'display_name', None)
                or getattr(self.connection, 'nickname', '')
                or ''
            ).strip()
        connection_data = {
            'display_name': display_name,
            'nickname': (
                self._typed_primary_alias() or self.nickname_row.get_text().strip()
            ),
            'hostname': self.hostname_row.get_text().strip(),
            'username': self.username_row.get_text().strip(),
            # "" means inherit: the block authors no Port and OpenSSH resolves
            # it. Coercing to 22 here is what forced a Port line into every
            # block and overrode a global Port.
            'port': (
                int(self.port_row.get_text().strip())
                if self.port_row.get_text().strip()
                else ''
            ),
            'keyfile': keyfile_value,
            'identity_files': identity_files,
            'certificate': certificate_value,
            'certificate_files': certificate_files,
            'key_select_mode': key_select_mode_val,
            'identities_only_explicit_no': self._selected_identities_only() == "no",
            'identity_agent': self._selected_identity_agent(),
            'add_keys_to_agent': self._selected_add_keys_to_agent(),
            'pkcs11_provider': (self.pkcs11_provider_row.get_text().strip()
                                if hasattr(self, 'pkcs11_provider_row') else ''),
            'security_key_provider': (self.security_key_provider_row.get_text().strip()
                                      if hasattr(self, 'security_key_provider_row') else ''),
            'x11_forwarding': self.x11_row.get_active(),
            'proxy_jump': [h.strip() for h in re.split(r'[\s,]+', self.proxy_jump_row.get_text()) if h.strip()],
            'proxy_command': (self.proxy_command_row.get_text().strip()
                              if hasattr(self, 'proxy_command_row') else ''),
            **self._selected_forward_agent_fields(),

            'forwarding_rules': forwarding_rules,
            # Always empty, never read back: the pre-connection command is
            # metadata now, and sending '' here is what finally removes a
            # leftover ``# sshpilot:PreCommand`` comment from a config
            # written by an older build. A save that changes nothing else
            # would not rewrite the Host block at all, so the stale line
            # would otherwise outlive every edit the user makes.
            'pre_command': '',
            'local_command': (self.local_command_row.get_text() if hasattr(self, 'local_command_row') else ''),
            'remote_command': (self.remote_command_row.get_text() if hasattr(self, 'remote_command_row') else ''),
            'extra_ssh_config': extra_ssh_config,
        }
        if self.is_editing:
            connection_data['__changed_fields'] = self._changed_editor_fields(
                connection_data
            )
        return connection_data

    def _on_save_button_clicked(self, *_args):
        """Plain Save (button or Ctrl+S): save without connecting."""
        if self._save_in_progress():
            return  # the running save keeps the choice it was started with
        self.connect_after_save = False
        self.on_save_clicked()

    def save_and_connect(self):
        """Save, then let the window open (or reconnect) the connection."""
        if self._save_in_progress() or not self._save_connect_action.get_enabled():
            return
        self.connect_after_save = True
        self.on_save_clicked()

    def _save_in_progress(self) -> bool:
        """Whether a save is still running, for SSH or another protocol."""
        return bool(
            getattr(self, '_secret_save_in_progress', False)
            or getattr(self, '_active_save_request', None) is not None
        )

    def adopt_created_connection(self, connection):
        """Continue as an edit of *connection*, which this dialog created.

        For a create whose later stage failed: the dialog stays open, and the
        next Save must update that connection, not create a second one.
        """
        self.connection = connection
        self._plugin_source_connection = connection
        self.is_editing = True
        self.nickname_row.set_text(str(connection.nickname))
        self.protocol_row.set_sensitive(False)

    def _close_after_save(self):
        """Report a fully successful save to the window, then close."""
        try:
            self.emit('save-finished')
        except Exception:
            logger.debug("save-finished handler failed", exc_info=True)
        self.close()

    def on_save_clicked(self, *_args):
        """Handle save button click or dialog save response"""
        if self._save_in_progress():
            return
        # Ctrl+S bypasses the insensitive Save button: a read-only SSH config
        # explains itself again instead of failing at the daemon.
        if self._config_read_only_active():
            from .gtk.ssh_config_access_messages import (
                read_only_body,
                read_only_heading,
            )
            unavailable = getattr(self, '_config_unavailable', False)
            self.show_error(
                read_only_body(unavailable), heading=read_only_heading(unavailable)
            )
            return
        # Daemon edits: never save before the authoritative editor snapshot
        # arrived, and never save after a terminal load failure.
        if self.is_daemon_editor():
            if not self._daemon_editor_loaded:
                if self._editor_load_failed:
                    self.show_error(_("Could not load the connection from the daemon"))
                else:
                    self.show_error(_("Connection is still loading"))
                return
        # Plugin protocols collect their own (declarative) fields; the rest of
        # this method is the SSH path, which serializes to ~/.ssh/config.
        backend = self._selected_protocol_backend()
        if backend is not None and backend.protocol_id != 'ssh':
            self._save_plugin_connection(backend)
            return
        # A refused option on the Advanced tab would be left out of the Host
        # block; make the user fix or remove it instead of losing it quietly.
        advanced_tab = getattr(self, 'advanced_tab', None)
        has_invalid = getattr(advanced_tab, 'has_invalid_options', None)
        if callable(has_invalid) and has_invalid():
            self.select_page("advanced")
            self.show_error(
                _("An SSH option on the Extra Options page is not valid. Fix or remove it, then save again.")
            )
            return
        # Block save and focus the first invalid field if any inline validation fails
        invalid_row = None
        try:
            invalid_row = self._validate_all_required_for_save()
        except Exception:
            invalid_row = None
        if invalid_row is not None:
            try:
                self._focus_row(invalid_row)
            except Exception:
                pass
            return
        # Validate required fields
        if not self.nickname_row.get_text().strip():
            self.show_error(_("Please enter a nickname for this connection"))
            return
        if not self._prepare_multiplex_save():
            return

        connection_data = self._collect_connection_data()
        try:
            logger.info(
                "ConnectionDialog save: %d forwarding rules, %d identity files",
                len(connection_data.get('forwarding_rules') or []),
                len(connection_data.get('identity_files') or []),
            )
        except Exception:
            pass

        # Detect if password text was changed by user during this edit session
        try:
            # _orig_password is unset for new connections — treat it as empty so an
            # untouched empty field doesn't count as a change.
            password_changed = (self.password_row.get_text() != (getattr(self, '_orig_password', None) or ''))
        except Exception:
            password_changed = False

        # Create a separate local-only secret plan that never enters wire DTOs.
        passphrase_ops = []
        try:
            if hasattr(self, 'key_editor') and self.key_editor:
                ops = self.key_editor.pending_passphrase_operations()
                if ops is None:
                    self.show_error(_("Please correct the invalid key passphrase."))
                    return
                passphrase_ops = ops
        except Exception:
            logger.debug("Failed to collect key passphrase changes", exc_info=True)

        # Login profile link change, applied by the window around the save.
        try:
            self._login_profile_change = self.collect_login_profile_change()
        except Exception:
            logger.debug("Could not read the login profile choice", exc_info=True)
            self._login_profile_change = None
        self._login_profile_applied = False

        # A saved password is filed under host, user and port. The field shows
        # it, so saving keeps it: under the new address when that changed.
        if (
            self.is_editing
            and self.password_row.get_text()
            and {'hostname', 'username', 'port'}
            & set(connection_data.get('__changed_fields') or ())
        ):
            password_changed = True

        secret_plan = {
            'password_changed': bool(password_changed),
            'password': self.password_row.get_text(),
            'passphrase_operations': passphrase_ops,
        }
        
        if getattr(self, 'force_split_from_group', False):
            connection_data['__split_from_group'] = True
            
            # Prefer the authoritative daemon snapshot if available
            is_daemon = getattr(self, '_daemon_editor_loaded', False)
            source_path = getattr(self.connection, 'source', None) if is_daemon else None
            source_path = source_path or getattr(self, 'split_group_source', None)
            if source_path:
                connection_data['__split_source'] = source_path
                
            orig_nick = getattr(self.connection, 'nickname', None) if is_daemon else None
            orig_nick = orig_nick or getattr(self, 'split_original_nickname', None)
            if orig_nick:
                connection_data['__split_original_nickname'] = orig_nick
        elif self._shared_host_tokens():
            # The banner said so: this save is for every host of the line.
            connection_data['__shared_block'] = True

        # Wake-on-LAN and tags metadata ride the payload; the window persists
        # them only after the config write succeeds.
        metadata = self._collect_connection_meta()

        if self.is_editing and self.connection:
            secret_plan['previous_identity'] = {
                'nickname': getattr(self.connection, 'nickname', ''),
                'hostname': getattr(self.connection, 'hostname', ''),
                'host': getattr(self.connection, 'host', ''),
                'port': int(getattr(self.connection, 'port', 0) or 0),
                'username': getattr(self.connection, 'username', ''),
            }

        # Editing rewrites the block as `Host <nickname>` (multi-host blocks go
        # through the split path), so aliases are cleared via the payload. The
        # live object itself is NOT touched here: update_connection syncs it
        # via update_data() only after the config write succeeds, so a failed
        # save leaves the in-memory connection unchanged.
        if self.is_editing and self.connection:
            connection_data['aliases'] = []

        prepare_save = getattr(
            getattr(self, 'parent_window', None),
            'prepare_connection_save_for_client',
            None,
        )
        if callable(prepare_save):
            problem = prepare_save(self, connection_data)
            if problem:
                self._set_secret_save_busy(False)
                self.show_error(problem)
                return

        # Config and metadata are asynchronous too; all saves become busy
        # before emitting any persistence request, not only secret-bearing ones.
        self._set_secret_save_busy(True, stage='CONFIG_PENDING')

        # Unlock first when needed, then persist all changed secrets in one worker. Secret
        # backends may invoke external tools (notably ``bw``), so none of this I/O may run
        # in the GTK signal handler.
        if self._needs_secret_unlock_before_save(secret_plan):
            try:
                from .secret_unlock_dialog import prompt_unlock

                def _after_unlock(ok):
                    if ok:
                        self._store_secrets_then_save(connection_data, metadata, secret_plan)
                    else:
                        self._set_secret_save_busy(False)

                self._set_secret_save_busy(True)
                prompt_unlock(self, on_done=_after_unlock)
                return
            except Exception:
                logger.debug("Secret unlock-on-save gate failed", exc_info=True)
                self._set_secret_save_busy(False)
                self.show_error(_("The secure storage backend could not be unlocked."))
                return
        self._store_secrets_then_save(connection_data, metadata, secret_plan)

    def _set_secret_save_busy(self, busy, stage=None):
        self._secret_save_in_progress = bool(busy)
        self._save_stage = stage or ('CONFIG_PENDING' if busy else 'IDLE')
        self._refresh_save_sensitivity()

    def _store_secrets_then_save(self, connection_data, metadata=None, secret_plan=None):
        """Persist changed secrets off-thread, then emit the normal save signal."""
        metadata = metadata or {}
        secret_plan = secret_plan or {}
        operations = []
        previous_identity = secret_plan.get('previous_identity')
        password = secret_plan.get('password') or ''
        if secret_plan.get('password_changed'):
            operations.append(('password', 'store' if password else 'delete', '', password))

        passphrase_ops = secret_plan.get('passphrase_operations') or []
        for action, path, value in passphrase_ops:
            operations.append(('passphrase', action, path, value))

        # update_connection normally persists the password synchronously. Mark this save
        # as pre-handled even when nothing changed so it does not repeat backend I/O.
        connection_data['__secret_storage_done'] = True
        if not operations:
            # No secret I/O — but the dialog still only closes once the window
            # reports a successful config write.
            def _after_plain_save(ok, result=None, meta_error=None):
                self._active_save_request = None
                self._set_secret_save_busy(False)
                if meta_error:
                    self.show_error(meta_error)
                elif ok:
                    self._clear_save_checkpoint()
                    self._close_after_save()
                else:
                    self.show_error(_("The connection settings could not be saved."))

            request = self.SaveRequest(_after_plain_save)
            self._active_save_request = request
            self.emit('connection-saved', connection_data, metadata, secret_plan,
                      request)
            if not request.claimed:
                # An unclaimed request means there is no persistence consumer.
                # Never infer that from whether an asynchronous callback happened
                # to complete while emit() was on the stack.
                self._set_secret_save_busy(False)
                self.close()
            return
        from .secret_unlock_dialog import _friendly_backend_name, _spinner_dialog

        parent = getattr(self, 'parent_window', None)
        client = getattr(parent, 'client', None)
        bridge = getattr(parent, 'client_bridge', None)
        try:
            from .api.capabilities import Capability
            secret_write_supported = (
                client is not None
                and client.get_capabilities().supports(Capability.CONNECTIONS_SECRETS_WRITE)
            )
        except Exception:
            secret_write_supported = False
        use_daemon = (
            connection_data.get('protocol', 'ssh') == 'ssh'
            and callable(getattr(parent, '_daemon_ready', None))
            and parent._daemon_ready()
            and bridge is not None
            and secret_write_supported
        )
        if not use_daemon:
            self._set_secret_save_busy(False)
            self.show_error(_("Secure storage is unavailable."))
            return
        try:
            backend_name = _friendly_backend_name(
                self._secret_backend_state().selected_backend
            )
        except Exception:
            backend_name = _friendly_backend_name("")
        _set_status, close_spinner, spinner = _spinner_dialog(
            self,
            _("Saving to {backend}").format(backend=backend_name),
            _("Saving passwords and passphrases to secure storage…"),
        )
        self._set_secret_save_busy(True, stage='CONFIG_PENDING')

        pipeline = self.SaveRequest(lambda *_args: None)
        pipeline.claim()

        def _worker():
            ok = True
            try:
                for secret_type, action, key, value in operations:
                    if secret_type == 'password':
                        if use_daemon:
                            # Route through daemon RPCs
                            from .api.models.connections import (
                                StoreConnectionPasswordRequest,
                                DeleteConnectionPasswordRequest,
                            )
                            # Use the real connection_id returned by the mutation
                            mutation_result = getattr(self, '_save_mutation_result', None)
                            conn_id = getattr(mutation_result, 'connection_id', None)
                            if not conn_id:
                                raise RuntimeError(
                                    "Daemon secret save has no authoritative mutation result"
                                )
                            if conn_id and action == 'store':
                                req = StoreConnectionPasswordRequest(
                                    connection_id=conn_id,
                                    password=value,
                                    previous_hostname=previous_identity.get('hostname', '') if previous_identity else '',
                                    previous_host=previous_identity.get('host', '') if previous_identity else '',
                                    previous_username=previous_identity.get('username', '') if previous_identity else '',
                                    previous_port=previous_identity.get('port', 0) if previous_identity else 0,
                                )
                                ok = client.store_connection_password(req)
                            elif conn_id:
                                req = DeleteConnectionPasswordRequest(
                                    connection_id=conn_id,
                                    previous_hostname=previous_identity.get('hostname', '') if previous_identity else '',
                                    previous_host=previous_identity.get('host', '') if previous_identity else '',
                                    previous_username=previous_identity.get('username', '') if previous_identity else '',
                                    previous_port=previous_identity.get('port', 0) if previous_identity else 0,
                                )
                                ok = client.delete_connection_password(req)
                    elif action == 'store':
                        if use_daemon:
                            key_manager = getattr(parent, 'key_manager', None)
                            if key_manager is None:
                                raise RuntimeError(
                                    "Daemon key passphrase storage is unavailable"
                                )
                            secret = bytearray(value.encode('utf-8'))
                            try:
                                ok = key_manager.store_key_passphrase(key, secret)
                            finally:
                                secret[:] = b'\0' * len(secret)
                                secret.clear()
                        else:
                            raise RuntimeError(
                                "Daemon key passphrase storage is unavailable"
                            )
                    else:
                        if use_daemon:
                            from .api.models.connections import DeleteKeyPassphraseRequest
                            req = DeleteKeyPassphraseRequest(key_path=key)
                            ok = client.delete_key_passphrase(req)
                        else:
                            raise RuntimeError(
                                "Daemon key passphrase deletion is unavailable"
                            )
                    if not ok:
                        break
            except Exception as exc:
                logger.exception("Failed to save connection secrets")
                ok = False
                # A secure-storage write that never answered is not a refusal:
                # the daemon may well have completed it (a vault CLI round trip
                # outran the RPC). Saying "rejected" there sends the user to
                # re-save a password that is already stored.
                from .api.errors import ErrorCode, SshPilotError

                if isinstance(exc, SshPilotError) and exc.code in {
                    ErrorCode.MUTATION_AMBIGUOUS,
                    ErrorCode.TRANSPORT_TIMEOUT,
                }:
                    self._save_meta_error = _(
                        "The connection settings were saved, but secure storage "
                        "did not answer in time. The password may have been "
                        "stored anyway — reopen the connection to check before "
                        "saving it again."
                    )
            GLib.idle_add(self._finish_secret_save, ok,
                          close_spinner, spinner, True, pipeline)

        def _after_config_saved(ok, mutation_result=None, meta_error=None):
            if mutation_result:
                self._save_mutation_result = mutation_result
            if meta_error:
                self._save_meta_error = meta_error
                self._finish_secret_save(
                    False, close_spinner, spinner, True, pipeline
                )
            elif ok:
                try:
                    delattr(self, '_save_meta_error')
                except AttributeError:
                    pass
                if mutation_result:
                    self._save_mutation_result = mutation_result
                threading.Thread(target=_worker, daemon=True).start()
            else:
                self._finish_secret_save(
                    False, close_spinner, spinner, False, pipeline
                )

        # Preserve the established save order: persist connection/config data first, then
        # its credentials. The private marker keeps update_connection from performing the
        # same secret I/O synchronously inside this signal emission.
        request = self.SaveRequest(_after_config_saved)
        self._active_save_request = pipeline
        self.emit('connection-saved', connection_data, metadata, secret_plan,
                  request)
        if not request.claimed:
            self._finish_secret_save(
                False, close_spinner, spinner, False, pipeline
            )

    def _finish_secret_save(self, ok, close_spinner, spinner,
                            settings_saved, pipeline=None):
        """Finish an asynchronous secret save on the GTK main thread."""
        if pipeline is not None and pipeline.cancelled:
            close_spinner()
            return False
        if pipeline is not None and self._active_save_request is pipeline:
            self._active_save_request = None
        def _after_closed(*_args):
            self._set_secret_save_busy(False)
            if ok:
                meta_error = getattr(self, '_save_meta_error', None)
                if meta_error:
                    self.show_error(meta_error)
                else:
                    self._clear_save_checkpoint()
                    self._close_after_save()
            elif getattr(self, '_save_meta_error', None):
                logger.warning(
                    "Connection secret save did not complete for %r: %s",
                    getattr(self.connection, 'nickname', ''),
                    self._save_meta_error,
                )
                self.show_error(self._save_meta_error)
            elif not settings_saved:
                logger.warning(
                    "Connection settings could not be saved for %r; secrets "
                    "were not written",
                    getattr(self.connection, 'nickname', ''),
                )
                self.show_error(_("The connection settings could not be saved."))
            else:
                # The worker reported a plain failure (no exception, so nothing
                # was logged there). Record it — the user is told to try again
                # and needs a log line to match that against.
                logger.warning(
                    "Secure storage rejected a password or passphrase for %r; "
                    "the connection settings were saved without it",
                    getattr(self.connection, 'nickname', ''),
                )
                self.show_error(_(
                    "The connection settings were saved, but secure storage rejected "
                    "a password or passphrase. Please try saving again."
                ))

        connected = False
        try:
            spinner.connect('closed', _after_closed)
            connected = True
        except Exception:
            pass
        close_spinner()
        if not connected:
            _after_closed()
        return False

    def _clear_save_checkpoint(self):
        """Forget resumable daemon stages after the entire save succeeds."""
        for name in ('_save_mutation_result', '_save_meta_error',
                     '_daemon_save_checkpoint', '_daemon_metadata_saved',
                     '_daemon_config_fingerprint', '_daemon_metadata_fingerprint',
                     '_resumable_save_active'):
            try:
                delattr(self, name)
            except AttributeError:
                pass

    def _needs_secret_unlock_before_save(self, secret_plan) -> bool:
        """True when saving would store or delete a secret — a host password or a key
        passphrase — and the selected session backend (Bitwarden/Vaultwarden) is locked
        or not signed in, so it should be unlocked before the secret I/O runs."""
        try:
            pw = secret_plan.get('password')
            has_secret_operation = bool(pw and str(pw).strip())
            # Clearing a stored password is a vault delete, which a locked
            # session backend silently skips — unlock for it too.
            has_secret_operation = has_secret_operation or bool(
                secret_plan.get('password_changed')
            )
            editor = getattr(self, 'key_editor', None)
            has_secret_operation = has_secret_operation or bool(
                editor is not None and editor.has_pending_passphrases()
            )
            if not has_secret_operation:
                return False
            state = self._secret_backend_state()
            return state is None or bool(state.needs_unlock or state.login_required)
        except Exception:
            return True

    def _secret_backend_state(self):
        """Read secret-backend metadata through the daemon-owned controller."""
        parent = getattr(self, 'parent_window', None)
        controller = getattr(parent, 'secrets_controller', None)
        if controller is None:
            return None
        return controller.load_state()

    def show_error(self, message, heading=None):
        """Show error message"""
        try:
            if hasattr(self, 'present'):
                self.present()
        except Exception:
            pass
        
        # Use the parent window as the transient parent for the error dialog
        parent_window = self.parent_window if hasattr(self, 'parent_window') else None
        dialog = Adw.MessageDialog.new(
            parent_window,
            heading or _("Error"),
            message
        )
        dialog.add_response("ok", _("OK"))
        dialog.set_default_response("ok")
        dialog.set_close_response("ok")
        dialog.present()

    def show_daemon_editor_load_error(self, on_retry=None):
        """Explain a terminal daemon snapshot load failure.

        The form stays empty and Save stays disabled, so present a clear
        dialog offering ``_Retry`` (re-run the load via ``on_retry``) and
        ``_Close`` (leave the editor as-is).  When ``on_retry`` is None only
        ``_Close`` is offered (e.g. an unrepairable populate failure).
        """
        try:
            if hasattr(self, 'present'):
                self.present()
        except Exception:
            pass
        parent_window = getattr(self, 'parent_window', None)
        if callable(on_retry):
            msg = _("The connection could not be loaded from the service. "
                    "You can retry or close the editor.")
        else:
            msg = _("The connection could not be loaded from the service. "
                    "Please close the editor and try again.")
        dialog = Adw.MessageDialog.new(
            parent_window,
            _("Could not load connection"),
            msg,
        )
        if callable(on_retry):
            dialog.add_response("retry", _("_Retry"))
            try:
                dialog.set_response_appearance("retry", Adw.ResponseAppearance.SUGGESTED)
            except Exception:
                pass
        dialog.add_response("close", _("_Close"))
        dialog.set_default_response("close")
        dialog.set_close_response("close")

        def _on_response(_dialog, response):
            if response == "retry" and callable(on_retry):
                on_retry()
            elif response == "close":
                self.close()

        dialog.connect("response", _on_response)
        dialog.present()
