"""Port-forwarding rule management for ConnectionDialog.

Extracted verbatim from connection_dialog.py as a mixin to shrink that
god-object. ConnectionDialog inherits this mixin, so ``self`` stays identical and
the move is a pure cut-and-paste with no logic changes. These methods build and
manage the port-forwarding rule list and its editor/info windows (load/add/edit/
delete rules, the rule editor, the per-type defaults, and the listening-ports
info dialog). They never open an SSH connection; ``get_port_checker`` only
inspects local listening ports.
"""

import logging

try:
    from gi.repository import Gtk, Adw, Pango
except (ImportError, AttributeError):  # pragma: no cover - used in tests without GTK
    class _DummyGIMeta(type):
        def __getattr__(cls, name):
            value = _DummyGIMeta(name, (object,), {})
            setattr(cls, name, value)
            return value

        def __call__(cls, *args, **kwargs):
            return object()

    class Gtk(metaclass=_DummyGIMeta):
        pass

    class Adw(metaclass=_DummyGIMeta):
        pass

    class Pango(metaclass=_DummyGIMeta):
        pass

from gettext import gettext as _

from .port_utils import get_port_checker

logger = logging.getLogger(__name__)


def _format_forwarding_validation_error(message: str) -> str:
    """Localize stable frontend validation copy, preserving unknown details."""
    if message == "Listen port must be a number":
        return _("Listen port must be a number")
    if message == "Listen port must be between 1 and 65535":
        return _("Listen port must be between 1 and 65535")
    if message == "Destination host is required":
        return _("Destination host is required")
    if message == "An address cannot contain spaces, quotes, $ or %":
        return _("An address cannot contain spaces, quotes, $ or %")
    if message == "Remote port must be a number":
        return _("Remote port must be a number")
    if message == "Remote port must be between 1 and 65535":
        return _("Remote port must be between 1 and 65535")
    prefix = "Unsupported forwarding type: "
    if message.startswith(prefix):
        return _("Unsupported forwarding type: {type}").format(
            type=message[len(prefix):]
        )
    return message


#: The rule editor's Type choices, by position in its combo row.
_RULE_TYPES = ('local', 'remote', 'dynamic', 'remote_socks')
_REMOTE_SOCKS_INDEX = 3


def _is_remote_socks(rule):
    """A remote rule with no destination: OpenSSH's one-argument
    RemoteForward, a SOCKS proxy on the server (how the formatter writes it)."""
    return bool(rule.get('socks')) or not (
        rule.get('local_host') or rule.get('local_port')
    )


class ConnectionDialogPortForwardingMixin:
    def _load_forwarding_rule_draft(self, connection):
        """Replace the dialog's forwarding draft without sharing mutable rules.

        A local editor may hold the application's live Connection object.
        Forward edits must remain private until the connection is saved, and a
        subsequent snapshot with no forwards must clear the previous rows.
        """
        self.forwarding_rules = [
            dict(rule) for rule in (getattr(connection, 'forwarding_rules', None) or [])
        ]
        self.load_port_forwarding_rules()
        remember = getattr(self, '_remember_saved_forwards', None)
        if callable(remember):
            remember()

    def load_port_forwarding_rules(self):
        """Load port forwarding rules from the connection and update UI"""
        if not hasattr(self, 'rules_list') or not hasattr(self, 'forwarding_rules'):
            return

        # Clear existing rules UI
        while self.rules_list.get_first_child():
            self.rules_list.remove(self.rules_list.get_first_child())

        kept = getattr(self, '_kept_forwards', ())
        if getattr(self, '_forwards_cleared', False):
            warning = Gtk.Label(
                label=_("Port forwarding is turned off by ClearAllForwardings."),
                xalign=0, wrap=True,
            )
            warning.add_css_class("warning")
            self.rules_list.append(warning)

        # Show placeholder if no rules
        if not self.forwarding_rules and not kept:
            self.rules_list.append(self.placeholder)
            return

        # Hide placeholder since we have rules
        if self.placeholder.get_parent():
            self.placeholder.unparent()

        # One card for all rules, a separator between rows. The size group
        # gives every row the same left side, so the arrows
        # line up down the list.
        from sshpilot.forward_rule_row import build_forward_rule_row, describe_forward

        server_name = self._forwarding_server_name()
        side_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("card")
        shown = 0
        for rule in self.forwarding_rules:
            view = describe_forward(rule)
            if view is None:
                continue
            if shown:
                card.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            card.append(build_forward_rule_row(
                view,
                server_name,
                on_edit=lambda r=rule: self.on_edit_forwarding_rule_clicked(None, r),
                on_delete=lambda r=rule: self.on_delete_forwarding_rule_clicked(None, r),
                side_group=side_group,
                enabled=rule.get("enabled", True),
                on_enabled_changed=lambda enabled, r=rule: self._set_forwarding_rule_enabled(r, enabled),
            ))
            shown += 1
        # The host's own rules this list cannot edit (port 0, sockets):
        # read-only, and kept as written when the connection is saved.
        for item in kept:
            if shown:
                card.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            card.append(self._read_only_forward_entry(
                item, server_name, side_group, _("Edit in the SSH config file"),
            ))
            shown += 1
        if shown:
            self.rules_list.append(card)
        else:
            # Every rule is of a kind the list cannot draw.
            self.rules_list.append(self.placeholder)

        # Show the rules list
        self.rules_list.show()

    def _set_forwarding_rule_enabled(self, rule, enabled):
        rule['enabled'] = bool(enabled)
        self.load_port_forwarding_rules()
        self._autosave_forwarding_changes()

    def _watch_forwarding_server_name(self):
        """Redraw the rules when the alias or host they name changes."""
        for attr in ('nickname_row', 'hostname_row'):
            row = getattr(self, attr, None)
            if row is None:
                continue
            try:
                row.connect('changed', self._on_forwarding_server_name_changed)
            except Exception:
                logger.debug("Cannot watch %s for the forward rules", attr, exc_info=True)

    def _on_forwarding_server_name_changed(self, *_args):
        if getattr(self, 'forwarding_rules', None):
            self.load_port_forwarding_rules()

    def _forwarding_server_name(self):
        """The name the rule list gives the server: the connection's alias,
        else its host, else a plain word while both fields are empty."""
        for attr in ('nickname_row', 'hostname_row'):
            row = getattr(self, attr, None)
            try:
                text = (row.get_text() or '').strip() if row is not None else ''
            except Exception:
                text = ''
            if text:
                return text
        return _("Server")

    def on_delete_forwarding_rule_clicked(self, button, rule):
        """Handle delete port forwarding rule button click"""
        if not hasattr(self, 'forwarding_rules'):
            return

        # Remove the rule from the list
        # Only the clicked row: an identical rule is another row.
        self.forwarding_rules = [r for r in self.forwarding_rules if r is not rule]

        # Reload the rules UI
        self.load_port_forwarding_rules()
        self._autosave_forwarding_changes()

        logger.info(f"Deleted port forwarding rule: {rule}")

    def on_edit_forwarding_rule_clicked(self, button, rule):
        """Handle edit port forwarding rule button click"""
        logger.info(f"Edit port forwarding rule clicked: {rule}")
        self._open_rule_editor(existing_rule=rule)

    def on_add_forwarding_rule_clicked(self, button):
        """Handle add port forwarding rule button click"""
        logger.info("Add port forwarding rule clicked")
        self._open_rule_editor(existing_rule=None)

    def on_view_port_info_clicked(self, button):
        """Handle view port info button click"""
        self._show_port_info_dialog()

    def _open_rule_editor(self, existing_rule=None):
        """Open an Adw.Window to add/edit a forwarding rule."""
        # Create Adw.Window
        dialog = Adw.Window()
        dialog.set_title(_("Port Forwarding Rule Editor"))
        dialog.set_default_size(500, -1)  # 500px width, auto height
        dialog.set_modal(True)
        dialog.set_transient_for(self)

        # Create content box
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)

        # Type selector
        type_model = Gtk.StringList()
        type_model.append(_("Local"))
        type_model.append(_("Remote"))
        type_model.append(_("Dynamic"))
        # A remote listener that is a SOCKS proxy (one-argument RemoteForward)
        # is its own choice: an empty or invalid destination on a Remote rule
        # is an error, never silently a proxy.
        type_model.append(_("Remote SOCKS"))
        type_row = Adw.ComboRow()
        type_row.set_title(_("Type"))
        type_row.set_model(type_model)

        listen_addr_row = Adw.EntryRow(title=_("Bind address (optional)"))
        listen_addr_row.set_tooltip_text(_("Leave blank to use SSH configuration."))
        listen_port_row = Adw.EntryRow()
        listen_port_row.set_title(_("Local port"))
        try:
            lpe2 = listen_port_row.get_child()
            if lpe2 and hasattr(lpe2, 'set_input_purpose'):
                lpe2.set_input_purpose(Gtk.InputPurpose.DIGITS)
            if lpe2 and hasattr(lpe2, 'set_max_length'):
                lpe2.set_max_length(5)
        except Exception:
            pass

        remote_host_row = Adw.EntryRow(title=_("Host"))
        remote_port_row = Adw.EntryRow()
        remote_port_row.set_title(_("Port"))
        try:
            rpe2 = remote_port_row.get_child()
            if rpe2 and hasattr(rpe2, 'set_input_purpose'):
                rpe2.set_input_purpose(Gtk.InputPurpose.DIGITS)
            if rpe2 and hasattr(rpe2, 'set_max_length'):
                rpe2.set_max_length(5)
        except Exception:
            pass

        # Pack rows
        group = Adw.PreferencesGroup()
        group.add(type_row)
        group.add(listen_addr_row)
        group.add(listen_port_row)
        group.add(remote_host_row)
        group.add(remote_port_row)
        box.append(group)

        # Create header bar with buttons
        header_bar = Adw.HeaderBar()
        header_bar.set_show_end_title_buttons(True)

        # Add buttons to header bar
        cancel_button = Gtk.Button(label=_("Cancel"))
        cancel_button.add_css_class("flat")
        header_bar.pack_start(cancel_button)

        save_button = Gtk.Button(label=_("Save"))
        save_button.add_css_class("suggested-action")
        header_bar.pack_end(save_button)

        # Create main container
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        main_box.append(header_bar)
        main_box.append(box)

        # Set content for Adw.Window
        dialog.set_content(main_box)

        # Populate when editing
        if existing_rule:
            t = existing_rule.get('type', 'local')
            selected = {'local': 0, 'remote': 1, 'dynamic': 2}.get(t, 0)
            if t == 'remote' and _is_remote_socks(existing_rule):
                selected = _REMOTE_SOCKS_INDEX
            type_row.set_selected(selected)
            listen_addr_row.set_text(str(existing_rule.get('listen_addr', 'localhost')))
            try:
                listen_port_row.set_text(str(int(existing_rule.get('listen_port', 0) or 0)))
            except Exception:
                listen_port_row.set_text(str(existing_rule.get('listen_port', '')))
            if t == 'remote':
                # For remote rules, the destination is local_host/local_port.
                # A single-argument (SOCKS) rule has no destination — leave the
                # fields blank so it round-trips as SOCKS instead of being forced
                # into a localhost destination on save.
                if _is_remote_socks(existing_rule):
                    remote_host_row.set_text('')
                    remote_port_row.set_text('')
                else:
                    remote_host_row.set_text(str(existing_rule.get('local_host', 'localhost')))
                    try:
                        remote_port_row.set_text(str(int(existing_rule.get('local_port', 0) or 0)))
                    except Exception:
                        remote_port_row.set_text(str(existing_rule.get('local_port', '')))
            else:
                remote_host_row.set_text(str(existing_rule.get('remote_host', 'localhost')))
                try:
                    remote_port_row.set_text(str(int(existing_rule.get('remote_port', 0) or 0)))
                except Exception:
                    remote_port_row.set_text(str(existing_rule.get('remote_port', '')))
        else:
            type_row.set_selected(0)
            # The shared defaults are applied by _sync_visibility below.

        # Avoid shadowing translation function '_' by using a local alias
        t = _
        previous_type_idx = type_row.get_selected()
        def _sync_visibility(*args, opening=False):
            nonlocal previous_type_idx
            idx = type_row.get_selected()
            # Apply label set per type
            if idx == 0:
                # Local
                listen_addr_row.set_visible(True)
                listen_addr_row.set_title(t("Bind address (optional)"))
                listen_port_row.set_title(t("Local Port"))
                remote_host_row.set_visible(True)
                remote_host_row.set_title(t("Target Host"))
                remote_port_row.set_visible(True)
                remote_port_row.set_title(t("Target Port"))
            elif idx in (1, _REMOTE_SOCKS_INDEX):
                # Remote (a SOCKS listener has no destination)
                listen_addr_row.set_visible(True)
                listen_addr_row.set_title(t("Remote host (optional)"))
                listen_port_row.set_title(t("Remote port"))
                remote_host_row.set_visible(idx == 1)
                remote_host_row.set_title(t("Destination host"))
                remote_port_row.set_visible(idx == 1)
                remote_port_row.set_title(t("Destination port"))
            else:
                # Dynamic
                listen_addr_row.set_visible(True)
                listen_addr_row.set_title(t("Bind address (optional)"))
                listen_port_row.set_title(t("Local port"))
                remote_host_row.set_visible(False)
                remote_port_row.set_visible(False)
            # Type defaults are for a new rule or a change of type. Opening
            # an existing rule shows it as authored: "LocalForward 8080
            # localhost:80" has no bind address (GatewayPorts decides), and
            # filling in localhost would pin it to loopback on save.
            if not (opening and existing_rule):
                self._apply_rule_editor_defaults_for_type(
                    idx,
                    listen_addr_row,
                    listen_port_row,
                    remote_host_row,
                    remote_port_row,
                    previous_type_idx,
                )
            previous_type_idx = idx
        type_row.connect('notify::selected', _sync_visibility)
        _sync_visibility(opening=True)

        # Handle button clicks
        def _on_cancel_clicked(button):
            dialog.destroy()

        def _on_save_clicked(button):
            self._finish_rule_editor_save(
                dialog, existing_rule, type_row, listen_addr_row,
                listen_port_row, remote_host_row, remote_port_row,
            )

        cancel_button.connect('clicked', _on_cancel_clicked)
        save_button.connect('clicked', _on_save_clicked)

        # Show the window
        dialog.present()

    def _finish_rule_editor_save(
        self, editor, existing_rule, type_row, listen_addr_row,
        listen_port_row, remote_host_row, remote_port_row,
    ):
        """Dismiss the nested editor only when its rule was accepted."""
        if self._save_rule_from_editor(
            existing_rule, type_row, listen_addr_row, listen_port_row,
            remote_host_row, remote_port_row,
        ):
            editor.destroy()

    def _save_rule_from_editor(self, existing_rule, type_row, listen_addr_row, listen_port_row, remote_host_row, remote_port_row):
        from sshpilot.core.forwards import validate_forwarding_rule

        idx = type_row.get_selected()
        rtype = _RULE_TYPES[idx] if 0 <= idx < len(_RULE_TYPES) else 'local'
        listen_addr = listen_addr_row.get_text().strip()
        try:
            listen_port = int((listen_port_row.get_text() or '0').strip() or '0')
        except Exception:
            listen_port = 0

        rule = {
            'type': rtype,
            'enabled': existing_rule.get('enabled', True) if existing_rule else True,
            # An empty bind address is written without one, so GatewayPorts
            # decides (loopback by default), as for "ssh -L 8080:host:80".
            # New rules start with "localhost" filled in; a field the user
            # leaves or makes empty is not turned into it.
            'listen_addr': listen_addr,
            'listen_port': listen_port,
        }
        dest_host = remote_host_row.get_text().strip()
        try:
            dest_port = int((remote_port_row.get_text() or '0').strip() or '0')
        except Exception:
            dest_port = 0
        if rtype in ('local', 'remote') and not dest_host:
            # A fixed destination needs its host; an empty one is not
            # filled in as localhost, nor read as a SOCKS proxy.
            self.show_error(_format_forwarding_validation_error("Destination host is required"))
            return False
        if rtype == 'local':
            rule['remote_host'] = dest_host
            rule['remote_port'] = dest_port
        elif rtype == 'remote':
            rule['local_host'] = dest_host
            rule['local_port'] = dest_port
        elif rtype == 'remote_socks':
            rule['type'] = 'remote'
            rule['socks'] = True

        errors = validate_forwarding_rule(rule)
        if errors:
            self.show_error(_format_forwarding_validation_error(errors[0].message))
            return False

        # Saving configuration does not open a listener. An occupied port may
        # belong to this connection; OpenSSH checks it at launch time.

        if not hasattr(self, 'forwarding_rules') or self.forwarding_rules is None:
            self.forwarding_rules = []

        # The edited row by identity: an equal rule elsewhere in the list
        # is another row and stays as it is.
        idx_existing = next(
            (i for i, r in enumerate(self.forwarding_rules) if r is existing_rule),
            None,
        ) if existing_rule is not None else None
        if idx_existing is not None:
            self.forwarding_rules[idx_existing] = rule
        else:
            self.forwarding_rules.append(rule)

        self.load_port_forwarding_rules()
        self._autosave_forwarding_changes()
        return True

    def _apply_rule_editor_defaults_for_type(
        self,
        idx,
        listen_addr_row,
        listen_port_row,
        remote_host_row,
        remote_port_row,
        previous_idx=None,
    ):
        """Apply defaults for rule editor fields based on selected forwarding type."""
        from sshpilot.core.forwards import forwarding_rule_defaults

        try:
            if idx == _REMOTE_SOCKS_INDEX:
                # A remote listener without a destination: the Remote
                # defaults for the listener, nothing seeded to forward to.
                defaults = forwarding_rule_defaults('remote')
                if previous_idx is not None and previous_idx != idx:
                    if previous_idx != 1:
                        listen_addr_row.set_text(defaults['listen_address'])
                    previous_type = _RULE_TYPES[previous_idx].replace('remote_socks', 'remote')
                    previous_port = str(forwarding_rule_defaults(previous_type)['listen_port'])
                    if listen_port_row.get_text().strip() == previous_port:
                        listen_port_row.set_text(str(defaults['listen_port']))
                try:
                    if int((listen_port_row.get_text() or '0').strip() or '0') == 0:
                        listen_port_row.set_text(str(defaults['listen_port']))
                except Exception:
                    listen_port_row.set_text(str(defaults['listen_port']))
                return
            rtype = _RULE_TYPES[idx]
            defaults = forwarding_rule_defaults(rtype)
            default_listen = str(defaults.get('listen_port') or 8080)
            if previous_idx is not None and previous_idx != idx:
                previous_type = _RULE_TYPES[previous_idx].replace('remote_socks', 'remote')
                previous_port = str(forwarding_rule_defaults(previous_type)['listen_port'])
                if listen_port_row.get_text().strip() == previous_port:
                    listen_port_row.set_text(default_listen)
            if idx == 0:  # Local
                if not listen_addr_row.get_text().strip():
                    listen_addr_row.set_text(defaults['listen_address'])
                try:
                    if int((listen_port_row.get_text() or '0').strip() or '0') == 0:
                        listen_port_row.set_text(default_listen)
                except Exception:
                    listen_port_row.set_text(default_listen)

                # When switching from Remote to Local, always reset the local
                # target host to localhost instead of carrying remote destination.
                if previous_idx == 1:
                    remote_host_row.set_text(defaults['remote_host'])
                elif not remote_host_row.get_text().strip():
                    remote_host_row.set_text(defaults['remote_host'])

                try:
                    if int((remote_port_row.get_text() or '0').strip() or '0') == 0:
                        remote_port_row.set_text(str(defaults['remote_port']))
                except Exception:
                    remote_port_row.set_text(str(defaults['remote_port']))
            elif idx == 1:  # Remote
                # The bind address is on the REMOTE host and is optional — keep it
                # empty by default. On a real switch into Remote, clear whatever a
                # previous type seeded so it starts blank; on the initial load of
                # an existing rule leave the populated value untouched.
                if previous_idx is not None and previous_idx != idx:
                    listen_addr_row.set_text(defaults['listen_address'])
                try:
                    if int((listen_port_row.get_text() or '0').strip() or '0') == 0:
                        listen_port_row.set_text(default_listen)
                except Exception:
                    listen_port_row.set_text(default_listen)
                # Only seed a destination when the user actively switches into
                # Remote from another type; on the initial load we leave it as-is
                # so an existing single-argument (SOCKS) rule keeps its blank
                # destination instead of being silently turned into a forward.
                if previous_idx is not None and previous_idx != idx:
                    if not remote_host_row.get_text().strip():
                        remote_host_row.set_text(defaults['remote_host'])
                    try:
                        if int((remote_port_row.get_text() or '0').strip() or '0') == 0:
                            remote_port_row.set_text(str(defaults['remote_port']))
                    except Exception:
                        remote_port_row.set_text(str(defaults['remote_port']))
            else:  # Dynamic
                if not listen_addr_row.get_text().strip():
                    listen_addr_row.set_text(defaults['listen_address'])
                try:
                    if int((listen_port_row.get_text() or '0').strip() or '0') == 0:
                        listen_port_row.set_text(default_listen)
                except Exception:
                    listen_port_row.set_text(default_listen)
        except Exception:
            pass

    def _show_port_info_dialog(self):
        """Show a window with current port information"""
        # Create Adw.Window
        parent_win = self.get_transient_for() if hasattr(self, 'get_transient_for') else None
        dialog = Adw.Window()
        dialog.set_title(_("Port Information"))
        dialog.set_default_size(600, 400)
        dialog.set_modal(True)
        if parent_win:
            dialog.set_transient_for(parent_win)

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=12,
            margin_bottom=12,
            margin_start=12,
            margin_end=12
        )

        # Header with refresh button
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        header_label = Gtk.Label()
        header_label.set_markup(f"<b>{_('Currently Listening Ports')}</b>")
        header_label.set_halign(Gtk.Align.START)
        header_label.set_hexpand(True)
        header_box.append(header_label)

        from sshpilot import icon_utils
        refresh_button = Gtk.Button()
        icon_utils.set_button_icon(refresh_button, "view-refresh-symbolic")
        refresh_button.set_tooltip_text(_("Refresh port information"))
        header_box.append(refresh_button)

        box.append(header_box)

        # Scrolled window for port list
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)

        # Port list
        port_list = Gtk.ListBox()
        port_list.set_selection_mode(Gtk.SelectionMode.NONE)
        port_list.add_css_class("boxed-list")
        scrolled.set_child(port_list)

        box.append(scrolled)

        def refresh_port_info():
            """Refresh the port information display"""
            # Clear existing items
            while row := port_list.get_first_child():
                port_list.remove(row)

            try:
                port_checker = get_port_checker()
                ports = port_checker.get_listening_ports(refresh=True)

                if not ports:
                    # Show empty state
                    empty_row = Adw.ActionRow()
                    empty_row.set_title(_("No listening ports found"))
                    empty_row.set_subtitle(_("All ports appear to be available"))
                    port_list.append(empty_row)
                    return

                # Sort ports by port number
                ports.sort(key=lambda p: p.port)

                for port_info in ports:
                    row = Adw.ActionRow()

                    # Title: Port and protocol
                    title = f"{_('Port')} {port_info.port}/{port_info.protocol.upper()}"
                    if port_info.address != "0.0.0.0":
                        title += f" ({port_info.address})"
                    row.set_title(title)

                    # Subtitle: Process information
                    if port_info.process_name and port_info.pid:
                        subtitle = f"{port_info.process_name} (PID: {port_info.pid})"
                    elif port_info.process_name:
                        subtitle = port_info.process_name
                    elif port_info.pid:
                        subtitle = f"PID: {port_info.pid}"
                    else:
                        subtitle = _("Unknown process")

                    row.set_subtitle(subtitle)

                    # Add icon based on port type
                    from sshpilot import icon_utils
                    if port_info.port < 1024:
                        icon = icon_utils.new_image_from_icon_name("security-high-symbolic")
                        icon.set_tooltip_text(_("System port (requires root)"))
                    else:
                        icon = icon_utils.new_image_from_icon_name("network-transmit-receive-symbolic")

                    row.add_prefix(icon)
                    port_list.append(row)

            except Exception as e:
                logger.error(f"Error refreshing port info: {e}")
                error_row = Adw.ActionRow()
                error_row.set_title(_("Error loading port information"))
                error_row.set_subtitle(str(e))
                port_list.append(error_row)

        # Connect refresh button
        refresh_button.connect("clicked", lambda *_: refresh_port_info())

        # Create header bar with window controls
        header_bar = Adw.HeaderBar()
        header_bar.set_show_end_title_buttons(True)

        # Create main container
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        main_box.append(header_bar)
        main_box.append(box)

        # Set content for Adw.Window
        dialog.set_content(main_box)

        # Load initial data
        refresh_port_info()

        # Ensure dialog closes when the window controller is activated
        dialog.connect("close-request", lambda *_: dialog.destroy())

        # Show the window
        dialog.present()

    def _autosave_forwarding_changes(self):
        """The rules changed. Nothing is saved here (that happens on Save);
        OpenSSH is asked again about the form, as for any other field."""
        refresh = getattr(self, "_schedule_effective_refresh", None)
        if callable(refresh):
            refresh()
        check = getattr(self, "_check_dropped_forwards", None)
        if callable(check):
            check()

    # -- what OpenSSH opens besides the rules above ---------------------------

    def _forward_origin_text(self, item):
        """Where a forward is set, as the Extra Options page's chips say it:
        "line 12 (Host *)", Settings ▸ SSH Options. The files a line of the
        edited file includes are not resolved per forward."""
        from .gtk import advanced_config_messages as messages

        if item.origin == "forced":
            return messages.forced_source()
        if item.origin in ("host", "block") and item.line:
            return messages.where("", item.line, item.block)
        return _("Included or system-wide file")

    def _show_forward_answer(self, forwards, answer=None):
        """Show what OpenSSH's answer says about forwarding.

        *forwards* is a :class:`ForwardAnswer` (None when OpenSSH could not
        say: nothing is shown rather than a stale list). Inherited rules go
        to their own group; the host's own rules the list cannot edit and
        a ClearAllForwardings warning go to the rule list. (The switches
        get their marks with every other row: OVERRIDABLE_ROWS.)
        """
        inherited = () if forwards is None else forwards.inherited
        kept = () if forwards is None else forwards.kept
        cleared = bool(forwards is not None and forwards.cleared)
        if (kept, cleared) != (
            getattr(self, "_kept_forwards", ()), getattr(self, "_forwards_cleared", False)
        ):
            self._kept_forwards, self._forwards_cleared = kept, cleared
            self.load_port_forwarding_rules()
        group = getattr(self, "other_forwards_group", None)
        box = getattr(self, "other_forwards_list", None)
        if group is not None and box is not None:
            shown = (inherited, self._forwarding_server_name())
            if shown != getattr(self, "_other_forwards_shown", None):
                self._other_forwards_shown = shown
                self._fill_inherited_forwards(box, inherited)
            group.set_visible(bool(inherited))

    def _read_only_forward_entry(self, item, server_name, side_group, tooltip=""):
        """One rule that is not edited here, with its source chip: drawn like
        the others when the rows know its form, else as written."""
        from sshpilot.advanced_config_widgets import ensure_shared_css, show_verdict, verdict_pill
        from sshpilot.connection_dialog_forward_answer import forward_rule
        from sshpilot.forward_rule_row import build_forward_rule_row, describe_forward
        from sshpilot.ssh_config_answer import LineVerdict
        from .gtk import advanced_config_messages as messages

        ensure_shared_css()
        where = self._forward_origin_text(item)
        # Clickable as a source is in Advanced Configuration's Effective
        # view: its line opens there, in a window of its own; a Settings
        # one opens Settings ▸ SSH Options. An included file's line is not
        # known per forward: that chip is plain.
        if item.origin == "forced":
            target = (messages.SETTINGS_LINK, item.keyword)
            hint = messages.open_settings_text()
        elif item.origin in ("host", "block") and item.line:
            target = (getattr(self, "_effective_file", "") or "", item.line)
            hint = messages.show_line_hint()
        else:
            target, hint = None, ""
        chip = verdict_pill(self._reveal_config_line)
        # Forwards accumulate: blue, as Accumulated lines are; Settings purple.
        show_verdict(chip, LineVerdict(
            tag=where,
            style=messages.source_style(forced=item.origin == "forced", accumulated=True),
            tooltip="\n".join(t for t in (where, tooltip, hint) if t),
            target=target,
        ))
        # A source too long for the row (a path) is cut at its start, keeping
        # the line and block, and is whole in the tooltip.
        chip.set_ellipsize(Pango.EllipsizeMode.START)
        # The chip goes under the rule, not beside it: beside, it takes the
        # width the two sides of the strip need.
        entry = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        rule = forward_rule(item)
        view = describe_forward(rule) if rule is not None else None
        if view is not None:
            entry.append(build_forward_rule_row(
                view, server_name, None, None, side_group=side_group,
            ))
        else:
            # A socket or another form the rows do not draw: as written.
            written = Gtk.Label(label=item.directive, xalign=0, wrap=True, selectable=True)
            written.add_css_class("monospace")
            written.add_css_class("forward-rule")
            entry.append(written)
        chip.set_halign(Gtk.Align.START)
        chip.set_margin_start(14)  # the row's own left padding
        chip.set_margin_bottom(10)
        entry.append(chip)
        return entry

    def _fill_inherited_forwards(self, box, inherited):
        while box.get_first_child():
            box.remove(box.get_first_child())
        if not inherited:
            return
        server_name = self._forwarding_server_name()
        side_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("card")
        for index, item in enumerate(inherited):
            if index:
                card.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
            card.append(self._read_only_forward_entry(item, server_name, side_group))
        box.append(card)
