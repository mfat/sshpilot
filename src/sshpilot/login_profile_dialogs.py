"""Login profile UI: management window, editor, and assignment dialogs.

All daemon calls go through :class:`LoginProfileController` on a worker
thread (:func:`run_async`); results are delivered on the GTK thread. The
dialogs never touch SSH config, secrets, or connection state directly.
"""

from __future__ import annotations

import logging
import os
import threading
from gettext import gettext as _, ngettext
from typing import Callable, Dict, List, Mapping, Optional, Sequence

from gi.repository import Adw, GLib, Gtk

from sshpilot.api.models.login_profiles import (
    LoginProfileLinkMode,
    LoginProfileSettings,
    LoginProfileSummary,
)
from sshpilot.key_sources import KeySourcesMixin
from sshpilot.gtk.login_profile_controller import (
    CHOICE_CUSTOM,
    CHOICE_INHERIT,
    KeyPassphraseStorageError,
    LoginProfileController,
    LoginProfileSecretError,
    ProfileChoice,
    affected_items,
    current_choice_index,
    default_group_members_to_link,
    profile_choices,
    settings_from_values,
    unapplied_connections,
)
from sshpilot.gtk.login_profile_messages import (
    extra_option_has_own_setting,
    format_changes_inline,
    format_login_profile_error,
    format_preview,
    format_update_replacement,
    profile_summary_line,
)

logger = logging.getLogger(__name__)

_ADD_KEYS_VALUES = ("", "yes", "no", "ask", "confirm")
_ADD_KEYS_LABELS = (_("Default"), _("Yes"), _("No"), _("Ask"), _("Confirm"))


def error_text(error: BaseException) -> str:
    return format_login_profile_error(error)


def run_async(
    operation: Callable[[], object],
    on_success: Callable[[object], None],
    on_error: Callable[[BaseException], None],
) -> None:
    """Run a blocking controller call off the GTK thread."""

    def _worker():
        try:
            result = operation()
        except BaseException as exc:  # noqa: BLE001 - delivered to the UI
            failure = exc  # ``exc`` is unbound after the except block
            GLib.idle_add(lambda: (on_error(failure), False)[1])
            return
        GLib.idle_add(lambda: (on_success(result), False)[1])

    threading.Thread(target=_worker, daemon=True, name="login-profiles").start()


def _string_list(items: Sequence[str]) -> Gtk.StringList:
    model = Gtk.StringList()
    for item in items:
        model.append(item)
    return model


def _dialog_frame(title: str, confirm_label: str) -> tuple:
    """An ``Adw.Dialog`` with Cancel/confirm header and a preferences page."""
    dialog = Adw.Dialog()
    dialog.set_title(title)
    dialog.set_content_width(520)
    dialog.set_content_height(620)
    toolbar = Adw.ToolbarView()
    header = Adw.HeaderBar()
    header.set_show_end_title_buttons(False)
    header.set_show_start_title_buttons(False)
    cancel = Gtk.Button(label=_("Cancel"))
    cancel.connect("clicked", lambda *_a: dialog.close())
    header.pack_start(cancel)
    confirm = Gtk.Button(label=confirm_label)
    confirm.add_css_class("suggested-action")
    header.pack_end(confirm)
    toolbar.add_top_bar(header)
    banner = Adw.Banner()
    banner.set_use_markup(False)
    banner.set_revealed(False)
    toolbar.add_top_bar(banner)
    page = Adw.PreferencesPage()
    toolbar.set_content(page)
    dialog.set_child(toolbar)
    return dialog, page, confirm, banner


def _plain(row):
    """*row* with its title and subtitle shown as written: they carry names
    and paths, and markup parsing blanks one with an ``&`` or ``<``."""
    row.set_use_markup(False)
    return row


def _show_error(banner: Adw.Banner, error: BaseException) -> None:
    banner.set_title(error_text(error))
    banner.set_revealed(True)


# ---------------------------------------------------------------------------
# Editor window host (shared key/certificate sources)
# ---------------------------------------------------------------------------

def find_main_window(widget: Optional[Gtk.Widget]):
    """The application main window (``client`` + ``key_manager``) above *widget*."""
    window = widget.get_root() if widget is not None and hasattr(widget, "get_root") else None
    seen = set()
    while window is not None and id(window) not in seen:
        seen.add(id(window))
        if getattr(window, "client", None) is not None:
            return window
        getter = getattr(window, "get_transient_for", None)
        window = getter() if callable(getter) else None
    return None


class _ProfileEditorWindow(Adw.Window, KeySourcesMixin):
    """Modal window hosting the profile form.

    A real window (like ``ConnectionDialog``) so the shared key chooser, file
    browsing and Flatpak import confirmation stack above it correctly.
    """

    def __init__(self, parent_window) -> None:
        super().__init__()
        self.parent_window = parent_window
        self.set_modal(True)
        self.set_default_size(560, 720)
        self._banner: Optional[Adw.Banner] = None
        try:
            from .shortcut_utils import install_esc_to_close

            install_esc_to_close(self)
        except Exception:
            logger.debug("Escape-to-close unavailable", exc_info=True)

    def show_error(self, message: str) -> None:
        if self._banner is not None:
            self._banner.set_title(str(message))
            self._banner.set_revealed(True)


def _editor_frame(window: _ProfileEditorWindow, title: str) -> tuple:
    window.set_title(title)
    toolbar = Adw.ToolbarView()
    header = Adw.HeaderBar()
    header.set_show_end_title_buttons(False)
    header.set_show_start_title_buttons(False)
    cancel = Gtk.Button(label=_("Cancel"))
    cancel.connect("clicked", lambda *_a: window.close())
    header.pack_start(cancel)
    save = Gtk.Button(label=_("Save"))
    save.add_css_class("suggested-action")
    header.pack_end(save)
    toolbar.add_top_bar(header)
    banner = Adw.Banner()
    banner.set_use_markup(False)
    banner.set_revealed(False)
    toolbar.add_top_bar(banner)
    window._banner = banner
    page = Adw.PreferencesPage()
    toolbar.set_content(page)
    window.set_content(toolbar)
    return page, save, banner


# ---------------------------------------------------------------------------
# Profile editor
# ---------------------------------------------------------------------------

class LoginProfileEditor:
    """Form for one profile.

    ``on_submit(settings, password, sudo, passphrase_ops, done)``:
    ``password``/``sudo`` are secret edits (``None`` keeps the stored secret,
    ``""`` clears it, any other value replaces it); ``passphrase_ops`` are the
    key passphrase changes from the shared key editor, as
    ``FileListEditor.pending_passphrase_operations`` returns them. ``done(error)``
    re-enables the form (and shows ``error``) or closes it when ``error`` is
    ``None``.

    Keys and certificates use the connection dialog's own ``FileListEditor``
    and key chooser (disk and agent keys, browse, Flatpak import, per-key
    passphrases), so both editors behave identically.
    """

    def __init__(
        self,
        *,
        profile: Optional[LoginProfileSummary] = None,
        initial: Optional[LoginProfileSettings] = None,
        on_submit: Callable[..., None],
        parent_window=None,
    ) -> None:
        from .connection_dialog import FileListEditor

        self.profile = profile
        self.parent_window = parent_window
        settings = profile.settings if profile is not None else initial
        if settings is None:
            settings = LoginProfileSettings(name=_("New profile"))
        self._on_submit = on_submit
        title = _("Edit Login Profile") if profile else _("New Login Profile")
        self.dialog = _ProfileEditorWindow(parent_window)
        page, self._save, self._banner = _editor_frame(self.dialog, title)
        self._save.connect("clicked", self._on_save_clicked)

        general = Adw.PreferencesGroup(title=_("Profile"))
        self.name_row = Adw.EntryRow(title=_("Name"))
        self.name_row.set_text(settings.name)
        general.add(self.name_row)
        self.username_row = Adw.EntryRow(title=_("Username"))
        self.username_row.set_text(settings.username)
        general.add(self.username_row)
        page.add(general)

        # The authentication order and switches, as in the connection dialog;
        # they are lines of the profile's options.
        from .connection_dialog_auth import AuthPolicy, AuthPolicyGroup, split_policy_lines

        policy_lines, other_extra = split_policy_lines(settings.extra_ssh_config)
        self.auth_policy = AuthPolicyGroup.create(lambda: None, profile=True)
        self.auth_policy.load(AuthPolicy.from_lines(policy_lines))
        page.add(self.auth_policy.group)

        window = self.dialog
        key_manager = getattr(parent_window, "key_manager", None)
        # As in the connection editor: the identity files, the certificates
        # and IdentitiesOnly, each its own setting (no key selection mode).
        self.key_editor = FileListEditor(
            title=_("Identity files"),
            empty_placeholder=_("No identity files set by this profile."),
            with_passphrase=True,
            parent_window=parent_window,
            add_actions=[{
                "icon": "plus-large-symbolic",
                "label": _("Add"),
                "chooser": lambda editor: window._open_key_chooser(editor),
            }],
            add_at_bottom=True,
            reorderable=True,
            verify=(
                (lambda path, secret: key_manager.verify_key_passphrase(
                    os.path.expanduser(path), secret))
                if key_manager is not None else None
            ),
        )
        self.key_editor.set_description(_("Keys SSH offers (IdentityFile)"))
        self.key_editor.set_paths(list(settings.identity_files))
        page.add(self.key_editor)
        self.cert_editor = FileListEditor(
            title=_("Certificates"),
            add_actions=[
                {"icon": "plus-large-symbolic", "label": _("Add"),
                 "discover": window._discover_certs, "browse": window._browse_cert},
            ],
            add_at_bottom=True,
            with_passphrase=False,
            parent_window=parent_window,
        )
        self.cert_editor.set_paths(list(settings.certificate_files))
        page.add(self.cert_editor)

        key_handling = Adw.PreferencesGroup(title=_("Key handling"))
        # Not set / Yes / No: unset leaves each connection's IdentitiesOnly.
        self.identities_only_row = Adw.ComboRow(
            title=_("Only offer listed identities"),
            model=_string_list((_("Not set"), _("Yes"), _("No"))),
        )
        self.identities_only_row.set_subtitle("IdentitiesOnly")
        self.identities_only_row.set_selected(
            0 if settings.identities_only is None
            else (1 if settings.identities_only else 2)
        )
        key_handling.add(self.identities_only_row)
        value = settings.add_keys_to_agent
        # A lifetime ("1h", "confirm 30m") is listed as written, so the row
        # says what the profile sets and Default can clear it.
        self._add_keys_values = list(_ADD_KEYS_VALUES)
        labels = list(_ADD_KEYS_LABELS)
        if value not in self._add_keys_values:
            self._add_keys_values.append(value)
            labels.append(value)
        self.add_keys_row = Adw.ComboRow(
            title=_("Add keys to agent"), model=_string_list(labels)
        )
        self.add_keys_row.set_selected(self._add_keys_values.index(value))
        key_handling.add(self.add_keys_row)
        page.add(key_handling)

        agent = Adw.PreferencesGroup(title=_("Agent and hardware keys"))
        self.identity_agent_row = Adw.EntryRow(title="IdentityAgent")
        self.identity_agent_row.set_text(settings.identity_agent)
        agent.add(self.identity_agent_row)
        self.pkcs11_row = Adw.EntryRow(title=_("PKCS#11 provider"))
        self.pkcs11_row.set_text(settings.pkcs11_provider)
        agent.add(self.pkcs11_row)
        self.sk_row = Adw.EntryRow(title=_("FIDO security key provider"))
        self.sk_row.set_text(settings.security_key_provider)
        agent.add(self.sk_row)
        # Not set / Yes / No: unset leaves each connection's ForwardAgent.
        self.forward_agent_row = Adw.ComboRow(
            title=_("Forward agent"),
            model=_string_list((_("Not set"), _("Yes"), _("No"))),
        )
        self.forward_agent_row.set_selected(
            0 if settings.forward_agent is None else (1 if settings.forward_agent else 2)
        )
        self.forward_agent_row.connect("notify::selected", self._sync_visibility)
        agent.add(self.forward_agent_row)
        self.forward_target_row = Adw.EntryRow(title=_("Agent socket to forward (optional)"))
        self.forward_target_row.set_text(settings.forward_agent_target)
        agent.add(self.forward_target_row)
        page.add(agent)

        secrets = Adw.PreferencesGroup(
            title=_("Secrets"),
            description=_("Stored in your secure storage and shared by every "
                          "connection using this profile."),
        )
        self.password_row = Adw.PasswordEntryRow(title=_("Login password"))
        secrets.add(self.password_row)
        self.clear_password_row = Adw.SwitchRow(title=_("Remove stored login password"))
        self.clear_password_row.set_visible(bool(profile and profile.has_password))
        secrets.add(self.clear_password_row)
        self.sudo_row = Adw.PasswordEntryRow(title=_("Sudo password"))
        secrets.add(self.sudo_row)
        self.clear_sudo_row = Adw.SwitchRow(title=_("Remove stored sudo password"))
        self.clear_sudo_row.set_visible(bool(profile and profile.has_sudo_password))
        secrets.add(self.clear_sudo_row)
        if profile is not None:
            if profile.has_password:
                self.password_row.set_title(_("Login password (stored — type to replace)"))
            if profile.has_sudo_password:
                self.sudo_row.set_title(_("Sudo password (stored — type to replace)"))
        page.add(secrets)

        routing = Adw.PreferencesGroup(
            title=_("Routing"),
            description=_("Optional SSH path settings used before authentication."),
        )
        self.proxy_command_row = Adw.EntryRow(title=_("Proxy command"))
        self.proxy_command_row.set_text(settings.proxy_command)
        self.proxy_command_row.set_tooltip_text(
            _("Runs locally to relay the connection, e.g. ssh -W %h:%p bastion. A ProxyCommand executes a local command — only keep values you trust.")
        )
        routing.add(self.proxy_command_row)
        page.add(routing)

        extra = Adw.PreferencesGroup(
            title=_("Extra SSH options"),
            description=_("One directive per line, e.g. ServerAliveInterval 30. "
                          "They replace the same directives of linked connections."),
        )
        self.extra_view = Gtk.TextView()
        self.extra_view.set_monospace(True)
        self.extra_view.set_wrap_mode(Gtk.WrapMode.NONE)
        self.extra_view.set_size_request(-1, 90)
        self.extra_view.get_buffer().set_text(other_extra)
        frame = Gtk.Frame()
        frame.set_child(self.extra_view)
        extra.add(frame)
        page.add(extra)
        self._sync_visibility()

    def present(self, parent: Gtk.Widget) -> None:
        root = parent.get_root() if parent is not None and hasattr(parent, "get_root") else None
        if isinstance(root, Gtk.Window):
            self.dialog.set_transient_for(root)
        self.dialog.present()

    def _sync_visibility(self, *_args) -> None:
        self.forward_target_row.set_visible(self.forward_agent_row.get_selected() == 1)

    def values(self) -> Dict[str, object]:
        from .connection_dialog_auth import join_extra

        buffer = self.extra_view.get_buffer()
        extra = join_extra(
            buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False),
            self.auth_policy.policy.to_lines(),
        )
        selected = self.add_keys_row.get_selected()
        add_keys = (
            self._add_keys_values[selected]
            if selected < len(self._add_keys_values) else ""
        )
        return {
            "name": self.name_row.get_text(),
            "username": self.username_row.get_text(),
            "key_select_mode": None,
            "identities_only": {0: None, 1: True, 2: False}.get(
                self.identities_only_row.get_selected()
            ),
            "identity_files": list(self.key_editor.get_paths()),
            "certificate_files": list(self.cert_editor.get_paths()),
            "identity_agent": self.identity_agent_row.get_text(),
            "add_keys_to_agent": add_keys,
            "pkcs11_provider": self.pkcs11_row.get_text(),
            "security_key_provider": self.sk_row.get_text(),
            "forward_agent": {0: None, 1: True, 2: False}.get(
                self.forward_agent_row.get_selected()
            ),
            "forward_agent_target": self.forward_target_row.get_text(),
            "proxy_command": self.proxy_command_row.get_text(),
            "extra_ssh_config": extra,
        }

    @staticmethod
    def _secret_edit(entry: Adw.PasswordEntryRow, clear: Adw.SwitchRow) -> Optional[str]:
        if clear.get_visible() and clear.get_active():
            return ""
        text = entry.get_text()
        return text if text else None

    def _on_save_clicked(self, *_args) -> None:
        if not self.name_row.get_text().strip():
            self._banner.set_title(_("Enter a name for the login profile."))
            self._banner.set_revealed(True)
            return
        buffer = self.extra_view.get_buffer()
        refused = extra_option_has_own_setting(
            buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
        )
        if refused:
            # As the connection editor's Advanced tab: one owner per option.
            self._banner.set_title(refused)
            self._banner.set_revealed(True)
            return
        try:
            settings = settings_from_values(self.values())
        except (TypeError, ValueError) as error:
            _show_error(self._banner, error)
            return
        passphrase_ops = self.key_editor.pending_passphrase_operations()
        if passphrase_ops is None:
            self.dialog.show_error(_("Please correct the invalid key passphrase."))
            return
        self._banner.set_revealed(False)
        self._save.set_sensitive(False)

        def _done(error: Optional[BaseException] = None) -> None:
            if error is None:
                self.dialog.close()
                return
            self._save.set_sensitive(True)
            _show_error(self._banner, error)

        self._on_submit(
            settings,
            self._secret_edit(self.password_row, self.clear_password_row),
            self._secret_edit(self.sudo_row, self.clear_sudo_row),
            list(passphrase_ops),
            _done,
        )


def persist_key_passphrases(parent_window, operations) -> None:
    """Store/delete key passphrases exactly like the connection dialog does.

    Blocking; call off the GTK thread. Passphrases are keyed by key path, so
    they are shared with every connection that uses the key.
    """
    if not operations:
        return
    key_manager = getattr(parent_window, "key_manager", None)
    client = getattr(parent_window, "client", None)
    for action, path, value in operations:
        if action == "store":
            if key_manager is None:
                raise KeyPassphraseStorageError("Key passphrase storage is unavailable")
            secret = bytearray(value.encode("utf-8"))
            try:
                ok = key_manager.store_key_passphrase(path, secret)
            finally:
                secret[:] = b"\0" * len(secret)
                secret.clear()
        else:
            if client is None:
                raise KeyPassphraseStorageError("Key passphrase storage is unavailable")
            from .api.models.connections import DeleteKeyPassphraseRequest

            ok = client.delete_key_passphrase(DeleteKeyPassphraseRequest(key_path=path))
        if not ok:
            raise KeyPassphraseStorageError("The key passphrase could not be stored")


def open_profile_editor(
    parent: Gtk.Widget,
    controller: LoginProfileController,
    *,
    profile: Optional[LoginProfileSummary] = None,
    initial: Optional[LoginProfileSettings] = None,
    on_saved: Optional[Callable[[LoginProfileSummary], None]] = None,
    parent_window=None,
) -> LoginProfileEditor:
    """Create or edit a profile through the daemon."""
    if parent_window is None:
        parent_window = find_main_window(parent)

    # After a create, later saves from the same form must update that
    # profile (e.g. retrying a password the backend rejected).
    state = {"profile": profile}

    def _submit(settings, password, sudo, passphrase_ops, done):
        current = state["profile"]

        def operation():
            if current is None:
                summary = controller.create(settings, password=password, sudo_password=sudo)
            else:
                summary = controller.update(
                    current.id,
                    settings,
                    expected_revision=None if current is not profile else current.revision,
                    password=password,
                    sudo_password=sudo,
                )
            try:
                persist_key_passphrases(parent_window, passphrase_ops)
            except Exception as error:
                raise LoginProfileSecretError(summary, error) from error
            return summary

        def _ok(summary):
            done(None)
            report_unapplied(parent, controller, (summary.id,))
            if on_saved is not None:
                on_saved(summary)

        def _failed(error):
            saved = getattr(error, "summary", None)
            if saved is not None:
                state["profile"] = saved
                if on_saved is not None:
                    on_saved(saved)
            done(error)

        if current is None:
            run_async(operation, _ok, _failed)
            return

        # An edit that starts setting a field replaces the value each linked
        # connection held there: ask first, in one summary.
        def _previewed(preview):
            text = format_update_replacement(preview)
            if not text:
                run_async(operation, _ok, _failed)
                return
            confirm_update_replacement(
                editor.dialog, text, format_preview(preview.replaced),
                on_confirm=lambda: run_async(operation, _ok, _failed),
                on_cancel=lambda: editor._save.set_sensitive(True),
            )

        run_async(
            lambda: controller.preview_update(current.id, settings),
            _previewed,
            _failed,
        )

    editor = LoginProfileEditor(
        profile=profile, initial=initial, on_submit=_submit, parent_window=parent_window
    )
    editor.present(parent)
    return editor


# ---------------------------------------------------------------------------
# Confirmation helpers
# ---------------------------------------------------------------------------

def confirm_preview(
    parent: Gtk.Widget,
    previews,
    on_confirm: Callable[[], None],
    *,
    heading: Optional[str] = None,
) -> None:
    """Show the Host-block changes an assignment makes; skip when there are none."""
    text = format_preview(previews)
    if not text:
        on_confirm()
        return
    alert = Adw.AlertDialog(
        heading=heading or _("Replace connection settings?"),
        body=_("The login profile will replace these settings:") + "\n\n" + text,
    )
    alert.add_response("cancel", _("Cancel"))
    alert.add_response("apply", _("Apply Profile"))
    alert.set_response_appearance("apply", Adw.ResponseAppearance.SUGGESTED)
    alert.set_default_response("apply")
    alert.set_close_response("cancel")

    def _response(_dialog, response):
        if response == "apply":
            on_confirm()

    alert.connect("response", _response)
    alert.present(parent)


def confirm_update_replacement(
    parent: Gtk.Widget,
    text: str,
    details: str,
    *,
    on_confirm: Callable[[], None],
    on_cancel: Callable[[], None],
) -> None:
    """Ask before a profile edit replaces linked connections' own values."""
    alert = Adw.AlertDialog(heading=_("Replace user-set values?"), body=text)
    if details:
        expander = Gtk.Expander(label=_("Show connections"))
        label = Gtk.Label(label=details, xalign=0, wrap=True, selectable=True)
        label.add_css_class("dim-label")
        expander.set_child(label)
        alert.set_extra_child(expander)
    alert.add_response("cancel", _("Cancel"))
    alert.add_response("apply", _("Apply"))
    alert.set_response_appearance("apply", Adw.ResponseAppearance.DESTRUCTIVE)
    alert.set_default_response("cancel")
    alert.set_close_response("cancel")

    def _response(_dialog, response):
        if response == "apply":
            on_confirm()
        else:
            on_cancel()

    alert.connect("response", _response)
    alert.present(parent)


def report_unapplied(parent: Gtk.Widget, controller, profile_ids) -> None:
    """Say which connections a saved profile could not be written to."""
    failed = unapplied_connections(controller.snapshot, profile_ids)
    if not failed:
        return
    alert = Adw.AlertDialog(
        heading=_("Profile not applied everywhere"),
        body=_("The profile could not be written to these connections. They "
               "keep their current settings: {connections}").format(
                   connections=", ".join(failed)),
    )
    alert.add_response("ok", _("OK"))
    alert.present(parent)


def show_error_alert(parent: Gtk.Widget, heading: str, error: BaseException) -> None:
    alert = Adw.AlertDialog(heading=heading, body=error_text(error))
    alert.add_response("ok", _("OK"))
    alert.present(parent)


# ---------------------------------------------------------------------------
# Assignment (bulk connections) and group profile dialogs
# ---------------------------------------------------------------------------

def show_assign_dialog(
    parent: Gtk.Widget,
    controller: LoginProfileController,
    connection_ids: Sequence[str],
    *,
    on_done: Optional[Callable[[], None]] = None,
) -> None:
    """Pick a profile for one or more connections, preview, then assign."""
    snapshot = controller.snapshot
    if snapshot is None:
        run_async(
            controller.refresh,
            lambda _s: show_assign_dialog(parent, controller, connection_ids, on_done=on_done),
            lambda error: show_error_alert(parent, _("Login profiles unavailable"), error),
        )
        return
    choices = profile_choices(
        snapshot, include_inherit=False, custom_label=_("Don't use a profile")
    )
    # "Inherit from group" is offered unconditionally here: each connection
    # resolves its own primary group's profile.
    choices = choices[:1] + (
        ProfileChoice(CHOICE_INHERIT, _("Inherit from group")),
    ) + choices[1:]
    count = len(connection_ids)
    dialog, page, apply_button, banner = _dialog_frame(
        _("Assign Login Profile"), _("Apply")
    )
    dialog.set_content_height(320)
    group = Adw.PreferencesGroup(
        description=GLib.markup_escape_text(
            ngettext(
                "Applies to {count} connection.", "Applies to {count} connections.", count
            ).format(count=count)
            if count > 1 else connection_ids[0]
        )
    )
    combo = Adw.ComboRow(title=_("Login profile"), model=_string_list([c.label for c in choices]))
    if count == 1:
        combo.set_selected(current_choice_index(choices, snapshot, connection_ids[0]))
    group.add(combo)
    page.add(group)

    def _apply(*_args):
        choice = choices[combo.get_selected()]
        apply_button.set_sensitive(False)

        def _assign():
            run_async(
                lambda: controller.assign(connection_ids, choice.mode, choice.profile_id),
                lambda _r: (dialog.close(), on_done() if on_done else None),
                lambda error: (apply_button.set_sensitive(True), _show_error(banner, error)),
            )

        if choice.kind == CHOICE_CUSTOM:
            _assign()
            return

        def _previewed(previews):
            apply_button.set_sensitive(True)
            confirm_preview(dialog, previews, lambda: (apply_button.set_sensitive(False), _assign()))

        run_async(
            lambda: controller.preview(connection_ids, choice.mode, choice.profile_id),
            _previewed,
            lambda error: (apply_button.set_sensitive(True), _show_error(banner, error)),
        )

    apply_button.connect("clicked", _apply)
    dialog.present(parent)


def show_group_profile_dialog(
    parent: Gtk.Widget,
    controller: LoginProfileController,
    group_id: str,
    group_name: str,
    member_ids: Sequence[str],
    *,
    nested_ids: Sequence[str] = (),
    on_done: Optional[Callable[[], None]] = None,
) -> None:
    """Assign or clear a group's profile and choose which members inherit it.

    *nested_ids*: those of *member_ids* that are in groups below this one.
    """
    snapshot = controller.snapshot
    if snapshot is None:
        run_async(
            controller.refresh,
            lambda _s: show_group_profile_dialog(
                parent, controller, group_id, group_name, member_ids,
                nested_ids=nested_ids, on_done=on_done
            ),
            lambda error: show_error_alert(parent, _("Login profiles unavailable"), error),
        )
        return
    profiles = list(snapshot.profiles)
    labels = [_("None")] + [p.name for p in profiles]
    dialog, page, apply_button, banner = _dialog_frame(
        _("Group Login Profile"), _("Apply")
    )
    top = Adw.PreferencesGroup(
        title=GLib.markup_escape_text(group_name),
        description=_("Connections in this group, and in nested groups without "
                      "their own profile, can inherit it."),
    )
    combo = Adw.ComboRow(title=_("Login profile"), model=_string_list(labels))
    current = snapshot.group_profile_id(group_id)
    for index, profile in enumerate(profiles, start=1):
        if profile.id == current:
            combo.set_selected(index)
    top.add(combo)
    page.add(top)

    members = Adw.PreferencesGroup(
        title=_("Members that inherit the profile"),
        description=_("Members with their own explicit profile are unchecked by default."),
    )
    preselected = set(default_group_members_to_link(
        snapshot, member_ids, group_id, nested_ids
    ))
    checks: Dict[str, Adw.ActionRow] = {}
    for cid in member_ids:
        row = _plain(Adw.ActionRow())
        row.set_title(cid)
        check = Gtk.CheckButton()
        check.set_active(cid in preselected)
        row.add_prefix(check)
        row.set_activatable_widget(check)
        link = snapshot.link_for(cid)
        if link is not None and link.mode is LoginProfileLinkMode.EXPLICIT:
            explicit = snapshot.profile(link.profile_id)
            row.set_subtitle(
                _("Uses profile “{name}”").format(name=explicit.name if explicit else "?")
            )
        members.add(row)
        checks[cid] = (row, check)
    if member_ids:
        page.add(members)

    def _refresh_previews(*_args):
        index = combo.get_selected()
        if index == 0 or not member_ids:
            return
        profile = profiles[index - 1]

        def _show(previews):
            for preview in previews:
                entry = checks.get(preview.connection_id)
                if entry is None or not preview.changes:
                    continue
                link = snapshot.link_for(preview.connection_id)
                if link is not None and link.mode is LoginProfileLinkMode.EXPLICIT:
                    continue  # keeps its own profile; the note says which
                entry[0].set_subtitle(format_changes_inline(preview.changes))

        run_async(
            lambda: controller.preview(member_ids, LoginProfileLinkMode.EXPLICIT, profile.id),
            _show,
            lambda error: logger.debug("Group profile preview failed: %s", error),
        )

    combo.connect("notify::selected", _refresh_previews)
    _refresh_previews()

    def _apply(*_args):
        index = combo.get_selected()
        profile_id = profiles[index - 1].id if index > 0 else None
        link = [cid for cid, (_row, check) in checks.items() if check.get_active()]
        unlink = [
            cid for cid in member_ids
            if cid not in link
            and (current_link := snapshot.link_for(cid)) is not None
            and current_link.mode is LoginProfileLinkMode.INHERIT
        ]
        apply_button.set_sensitive(False)
        run_async(
            lambda: controller.set_group_profile(
                group_id, profile_id, link if profile_id else (),
                unlink,
            ),
            lambda _r: (
                dialog.close(),
                on_done() if on_done else None,
                report_unapplied(parent, controller, (profile_id,)),
            ),
            lambda error: (apply_button.set_sensitive(True), _show_error(banner, error)),
        )

    apply_button.connect("clicked", _apply)
    dialog.present(parent)


# ---------------------------------------------------------------------------
# Delete with reassignment
# ---------------------------------------------------------------------------

def show_delete_dialog(
    parent: Gtk.Widget,
    controller: LoginProfileController,
    profile: LoginProfileSummary,
    group_names: Mapping[str, str],
    *,
    on_done: Optional[Callable[[object], None]] = None,
) -> None:
    snapshot = controller.snapshot
    items = affected_items(snapshot, profile.id, group_names) if snapshot else ()

    def _delete(targets):
        run_async(
            lambda: controller.delete(profile.id, targets),
            lambda result: on_done(result) if on_done else None,
            lambda error: show_error_alert(parent, _("Could not delete the profile"), error),
        )

    if not items:
        alert = Adw.AlertDialog(
            heading=_("Delete “{name}”?").format(name=profile.name),
            body=_("No connection or group uses this profile. Its stored "
                   "passwords are deleted too."),
        )
        alert.add_response("cancel", _("Cancel"))
        alert.add_response("delete", _("Delete"))
        alert.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_close_response("cancel")
        alert.connect(
            "response", lambda _d, response: _delete({}) if response == "delete" else None
        )
        alert.present(parent)
        return

    dialog, page, delete_button, banner = _dialog_frame(
        _("Delete “{name}”").format(name=profile.name), _("Delete")
    )
    delete_button.remove_css_class("suggested-action")
    delete_button.add_css_class("destructive-action")
    intro = Adw.PreferencesGroup(
        description=_("These connections and groups use the profile. Choose what "
                      "each should use instead. Detached connections keep their "
                      "current settings."),
    )
    page.add(intro)

    state = {"targets": []}  # list of (label, profile_id or None)
    all_row = Adw.ComboRow(title=_("Apply to all"))
    intro.add(all_row)
    new_row = Adw.ButtonRow(title=_("New Profile…")) if hasattr(Adw, "ButtonRow") else None
    rows_group = Adw.PreferencesGroup(title=_("Affected"))
    page.add(rows_group)
    rows: Dict[str, Adw.ComboRow] = {}
    for item in items:
        row = _plain(Adw.ComboRow())
        row.set_title(item.label)
        row.set_subtitle(_("Group") if item.is_group else _("Connection"))
        rows_group.add(row)
        rows[item.key] = row

    def _rebuild_targets(select_id: Optional[str] = None):
        current = controller.snapshot
        targets = [(_("Detach (keep current values)"), None)] + [
            (p.name, p.id) for p in (current.profiles if current else ())
            if p.id != profile.id
        ]
        state["targets"] = targets
        labels = [label for label, _pid in targets]
        all_row.set_model(_string_list(labels))
        for row in rows.values():
            previous = row.get_selected()
            row.set_model(_string_list(labels))
            row.set_selected(previous if previous < len(labels) else 0)
        if select_id is not None:
            for index, (_label, pid) in enumerate(targets):
                if pid == select_id:
                    all_row.set_selected(index)

    def _apply_all(*_args):
        for row in rows.values():
            row.set_selected(all_row.get_selected())

    all_row.connect("notify::selected", _apply_all)
    _rebuild_targets()

    def _new_profile(*_args):
        open_profile_editor(
            dialog,
            controller,
            on_saved=lambda summary: _rebuild_targets(select_id=summary.id),
        )

    if new_row is not None:
        new_row.connect("activated", _new_profile)
        intro.add(new_row)
    else:
        button = Gtk.Button(label=_("New Profile…"))
        button.connect("clicked", _new_profile)
        intro.set_header_suffix(button)

    def _confirm(*_args):
        targets = {
            key: state["targets"][row.get_selected()][1] for key, row in rows.items()
        }
        delete_button.set_sensitive(False)
        run_async(
            lambda: controller.delete(profile.id, targets),
            lambda result: (
                dialog.close(),
                on_done(result) if on_done else None,
                report_unapplied(
                    parent, controller, [pid for pid in targets.values() if pid]
                ),
            ),
            lambda error: (delete_button.set_sensitive(True), _show_error(banner, error)),
        )

    delete_button.connect("clicked", _confirm)
    dialog.present(parent)


# ---------------------------------------------------------------------------
# Management window
# ---------------------------------------------------------------------------

class LoginProfilesWindow(Adw.Window):
    """Lists login profiles with their usage; create, edit, delete."""

    def __init__(
        self,
        parent: Gtk.Window,
        controller: LoginProfileController,
        *,
        group_names: Callable[[], Mapping[str, str]] = dict,
    ) -> None:
        super().__init__()
        self._controller = controller
        self._group_names = group_names
        self.set_title(_("Login Profiles"))
        self.set_default_size(560, 560)
        self.set_transient_for(parent)
        self.set_modal(False)
        try:
            from .shortcut_utils import install_esc_to_close

            install_esc_to_close(self)
        except Exception:
            logger.debug("Escape-to-close unavailable", exc_info=True)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        new_button = Gtk.Button(icon_name="list-add-symbolic")
        new_button.set_tooltip_text(_("New Login Profile"))
        new_button.connect("clicked", self._on_new)
        header.pack_start(new_button)
        toolbar.add_top_bar(header)
        self.toast_overlay = Adw.ToastOverlay()
        self._stack = Gtk.Stack()
        self._empty = Adw.StatusPage(
            title=_("No Login Profiles"),
            description=_("A login profile bundles a username, keys and passwords. "
                          "Assign it to connections or groups to reuse it."),
        )
        from sshpilot.icon_utils import new_paintable_from_icon_name

        # The bundled login profile icon, as on the connection dialog's buttons.
        icon = new_paintable_from_icon_name("system-users-symbolic", 128)
        if icon is not None:
            self._empty.set_paintable(icon)
        else:
            self._empty.set_icon_name("system-users-symbolic")
        create = Gtk.Button(label=_("New Login Profile"))
        create.add_css_class("pill")
        create.add_css_class("suggested-action")
        create.set_halign(Gtk.Align.CENTER)
        create.connect("clicked", self._on_new)
        self._empty.set_child(create)
        self._page = Adw.PreferencesPage()
        self._group = Adw.PreferencesGroup()
        self._page.add(self._group)
        self._rows: List[Gtk.Widget] = []
        # Blank until the first snapshot, so a non-empty list never flashes
        # the empty page first.
        self._stack.add_named(Gtk.Box(), "loading")
        self._stack.add_named(self._empty, "empty")
        self._stack.add_named(self._page, "list")
        self.toast_overlay.set_child(self._stack)
        toolbar.set_content(self.toast_overlay)
        self.set_content(toolbar)
        if controller.snapshot is not None:
            self._render(controller.snapshot)
        self.reload()

    def _toast(self, message: str) -> None:
        toast = Adw.Toast.new(message)
        toast.set_use_markup(False)
        toast.set_timeout(4)
        self.toast_overlay.add_toast(toast)

    def reload(self) -> None:
        run_async(
            self._controller.refresh,
            lambda snapshot: self._render(snapshot),
            lambda error: self._toast(error_text(error)),
        )

    def _render(self, snapshot) -> None:
        for row in self._rows:
            self._group.remove(row)
        self._rows = []
        if not snapshot.available:
            self._toast(_("Login profiles are unavailable: their file could not be read."))
        self._stack.set_visible_child_name("list" if snapshot.profiles else "empty")
        for profile in snapshot.profiles:
            row = _plain(Adw.ActionRow())
            row.set_title(profile.name)
            usage = "{} · {}".format(
                ngettext("{n} connection", "{n} connections", profile.connection_count).format(
                    n=profile.connection_count
                ),
                ngettext("{n} group", "{n} groups", profile.group_count).format(
                    n=profile.group_count
                ),
            )
            waiting = len(unapplied_connections(snapshot, (profile.id,)))
            if waiting:
                usage += " · " + ngettext(
                    "not applied to {n} connection",
                    "not applied to {n} connections",
                    waiting,
                ).format(n=waiting)
            row.set_subtitle(f"{profile_summary_line(profile)}\n{usage}")
            row.set_subtitle_lines(2)
            edit = Gtk.Button(icon_name="document-edit-symbolic")
            edit.set_tooltip_text(_("Edit"))
            edit.add_css_class("flat")
            edit.set_valign(Gtk.Align.CENTER)
            edit.connect("clicked", lambda *_a, p=profile: self._on_edit(p))
            delete = Gtk.Button(icon_name="user-trash-symbolic")
            delete.set_tooltip_text(_("Delete"))
            delete.add_css_class("flat")
            delete.set_valign(Gtk.Align.CENTER)
            delete.connect("clicked", lambda *_a, p=profile: self._on_delete(p))
            row.add_suffix(edit)
            row.add_suffix(delete)
            row.set_activatable_widget(edit)
            self._group.add(row)
            self._rows.append(row)

    def _on_new(self, *_args) -> None:
        open_profile_editor(self, self._controller, on_saved=lambda _s: self.reload())

    def _on_edit(self, profile: LoginProfileSummary) -> None:
        open_profile_editor(
            self, self._controller, profile=profile, on_saved=lambda _s: self.reload()
        )

    def _on_delete(self, profile: LoginProfileSummary) -> None:
        def _done(result):
            self.reload()
            detached = getattr(result, "detached", ())
            if detached:
                self._toast(
                    ngettext(
                        "{count} connection was detached and kept its settings.",
                        "{count} connections were detached and kept their settings.",
                        len(detached),
                    ).format(count=len(detached))
                )

        show_delete_dialog(
            self, self._controller, profile, self._group_names(), on_done=_done
        )
