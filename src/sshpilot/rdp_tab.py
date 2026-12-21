"""Embedded RDP tab: a remote desktop inside an sshPilot tab (gtk4-frdp).

The connection runs in the gtk4-frdp widget, which owns its FreeRDP session
on a thread of its own; this module only presents it. The saved password is
fetched from the daemon through the protected ``reveal_connection_password``
path (binary secret frames) right before connecting, handed to the widget's
write-only ``password`` property, and wiped. Where the tab is used instead of
FreeRDP's window is decided in ``rdp_view_policy``.
"""

from __future__ import annotations

import logging
import os
import threading
from gettext import gettext as _
from typing import Any, Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

from .connection_model import ConnectionState  # noqa: E402
from .rdp_failure import RdpFailureKind, classify_failure  # noqa: E402
from .rdp_view_policy import (  # noqa: E402
    OPTIONAL_TAB_OPTIONS,
    CERT_ACCEPT_AND_STORE,
    CERT_ACCEPT_ONCE,
    CERT_REJECT,
    automatic_certificate_answer,
    display_properties,
    host_and_port,
)

logger = logging.getLogger(__name__)

_GTKFRDP_NAMESPACE = "GtkFrdp"
_GTKFRDP_VERSION = "4.0"
_available: Optional[bool] = None


def _bundled_libdir() -> str:
    """The private gtk4-frdp to load, or '' to rely on GI's own search path.

    Meson installs (deb, rpm, Arch, Flatpak) record where theirs went. A run
    from a checkout uses the one scripts/build-rdp-tab.sh builds.
    """

    try:
        from .build_config import RDP_TAB_LIBDIR as libdir
    except ImportError:  # checkout or pip install: no Meson install
        checkout = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        libdir = os.path.join(checkout, "build", "rdp-tab", "lib", "sshpilot")
    return libdir if libdir and os.path.isdir(libdir) else ""


_BUNDLED_LIBRARY = "libgtk4-frdp-4.0.so.0"


def _use_bundled_gtk4_frdp(libdir: str) -> None:
    """Put the packaged gtk4-frdp ahead of any system copy in GI's paths.

    Raises OSError when the library cannot load -- FreeRDP 3 or GTK missing or
    too old, since the packages only recommend them.
    """

    from .private_gi import use_private_libdir

    use_private_libdir(libdir, [_BUNDLED_LIBRARY])


def embedded_rdp_available() -> bool:
    """Whether gtk4-frdp (GtkFrdp-4.0) can be loaded. Cached."""

    global _available
    if _available is None:
        libdir = _bundled_libdir()
        try:
            if libdir:
                _use_bundled_gtk4_frdp(libdir)
            gi.require_version(_GTKFRDP_NAMESPACE, _GTKFRDP_VERSION)
            from gi.repository import GtkFrdp

            GtkFrdp.Display.__gtype__  # noqa: B018
            _available = True
        except Exception as error:  # ImportError, ValueError, GLib/RuntimeError
            logger.info("gtk4-frdp (GtkFrdp-%s) not usable (%s); RDP opens in FreeRDP's window",
                        _GTKFRDP_VERSION, error)
            _available = False
    return _available


def embedded_rdp_supported_options() -> frozenset:
    """The ``OPTIONAL_TAB_OPTIONS`` keys the loaded gtk4-frdp honours.

    A gtk4-frdp older than 0.3 lacks their properties. In a Flatpak the
    shared folder stays with FreeRDP's window, which runs on the host: the
    sandbox can read only ``~/.ssh``, so the tab could not share the folder.
    """

    if not embedded_rdp_available():
        return frozenset()
    from gi.repository import GtkFrdp

    from .platform.detect import is_flatpak

    supported = {key for key, prop in OPTIONAL_TAB_OPTIONS.items()
                 if GtkFrdp.Display.find_property(prop) is not None}
    if is_flatpak():
        supported.discard("shared_folder")
    return frozenset(supported)


class RdpTab(Gtk.Box):
    """A tab showing one RDP connection."""

    #: Makes each connect attempt's pre-connect scope unique.
    _scope_counter = 0

    def __init__(
        self,
        window: Any,
        connection: Any,
        data: dict,
        *,
        open_in_window: Callable[[Any], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        #: The RdpWindow holding this tab once moved out of the main window.
        self.detached_window = None
        self.connection = connection
        # Full settings from the daemon (rdp_view_policy.connection_data_from_details).
        self.data = dict(data)
        self._open_in_window = open_in_window
        self._display = None
        self._connected = False
        self._closing = False
        self._last_error: Optional[str] = None
        self._failure_kind = RdpFailureKind.OTHER
        #: Whether FreeRDP reported the failure on its authentication signal
        #: (which also carries connection failures; see ``rdp_failure``).
        self._failure_was_authentication = False
        #: A typed password to store once the session comes up.
        self._pending_password: Optional[str] = None

        self._overlay = Gtk.Overlay(hexpand=True, vexpand=True)
        self.append(self._overlay)

        self._status = Adw.StatusPage(hexpand=True, vexpand=True)
        self._status.add_css_class("background")
        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        self._reconnect_button = Gtk.Button(label=_("Reconnect"))
        self._reconnect_button.add_css_class("pill")
        self._reconnect_button.add_css_class("suggested-action")
        self._reconnect_button.connect("clicked", lambda *_a: self.connect_session())
        #: Shown only when a typed password could still get the session up.
        self._password_button = Gtk.Button(label=_("Enter Password…"))
        self._password_button.add_css_class("pill")
        self._password_button.set_visible(False)
        self._password_button.connect("clicked", lambda *_a: self._enter_password())
        self._window_button = Gtk.Button(label=_("Open in FreeRDP Window"))
        self._window_button.add_css_class("pill")
        self._window_button.connect("clicked", self._on_open_in_window)
        buttons.append(self._reconnect_button)
        buttons.append(self._password_button)
        buttons.append(self._window_button)
        self._status.set_child(buttons)
        self._overlay.add_overlay(self._status)

    # ---- public ---------------------------------------------------------

    def connect_session(self) -> None:
        """Connect (or reconnect). Fetches the saved password first."""

        self._closing = False
        self._pending_password = None
        self._show_status(
            "network-transmit-receive-symbolic",
            _("Connecting…"),
            self._target_text(),
            buttons=False,
        )
        self._report_status(ConnectionState.CONNECTING, "Connecting")
        self._run_pre_connect(lambda: self._reveal_password(self._start))

    def restart_session(self, connection: Any, data: dict) -> None:
        """Replace the session with one using the settings just saved."""

        old, self._display = self._display, None
        self._connected = False
        if old is not None:
            # No longer this tab's display, so its signals are ignored.
            self._overlay.set_child(None)
            try:
                old.close()
            except Exception:
                logger.debug("Closing the RDP display failed", exc_info=True)
        was_fullscreen = self.data.get("display_mode") == "fullscreen"
        self.connection = connection
        self.data = dict(data)
        # "Full screen" put the window there on connect; another mode saved
        # for the tab in front takes it back out.
        if (was_fullscreen and self.data.get("display_mode") != "fullscreen"
                and self._shown_in_main_window()):
            controller = getattr(self.window, "fullscreen_controller", None)
            if controller is not None and controller.active:
                controller.exit()
        self.connect_session()

    def close_session(self) -> None:
        """End the session; used when the tab closes."""

        self._closing = True
        self._connected = False
        # A session the user closed reports nothing, as for a closed SSH tab.
        self._report_status(None)
        if self._display is not None:
            try:
                self._display.close()
            except Exception:
                logger.debug("Closing the RDP display failed", exc_info=True)

    @property
    def connected(self) -> bool:
        return self._connected

    # ---- sidebar status -------------------------------------------------

    def _report_status(self, state: Optional[ConnectionState], reason: str = "") -> None:
        """Tell the sidebar how this tab's session is doing.

        The session runs in this process, so the daemon-fed status store
        never hears of it; without this the host showed no indicator while a
        remote desktop was open.
        """

        store = getattr(self.window, "connection_runtime_status", None)
        setter = getattr(store, "set_local_status", None)
        if not callable(setter):
            return
        try:
            from .api.connection_identity import connection_id_for
            from .gtk.connection_runtime_status import ConnectionRuntimeStatus

            status = None if state is None else ConnectionRuntimeStatus(state, reason)
            setter(f"rdp-tab-{id(self):x}", connection_id_for(self.connection), status)
        except Exception:
            logger.debug("Could not report the RDP tab's status", exc_info=True)

    # ---- connection -----------------------------------------------------

    def _target_text(self) -> str:
        host, port = host_and_port(dict(self.data))
        host = host or str(getattr(self.connection, "hostname", "") or "")
        return f"{host}:{port}" if port != 3389 else host

    def _run_pre_connect(self, then: Callable[[], None]) -> None:
        """Run the connection's pre-connection steps in the daemon, then *then*.

        The tab connects from here, not through a daemon launch, so without
        this a connection's Wake-on-LAN, port knock or pre-connect command
        would be skipped. The daemon's notices show on this tab's status page
        while it runs; a failure also raises the app's usual toast.
        """

        client = getattr(self.window, "client", None)
        ready = getattr(self.window, "_daemon_ready", None)
        if client is None or not callable(getattr(client, "run_pre_connect", None)) \
                or not (callable(ready) and ready()):
            then()
            return

        RdpTab._scope_counter += 1
        scope_id = f"rdp-tab-{id(self):x}-{RdpTab._scope_counter}"
        app = Gtk.Application.get_default()
        register = getattr(app, "register_pre_command_status", None)
        unregister = getattr(app, "unregister_pre_command_status", None)
        if callable(register):
            register(scope_id, self._on_pre_connect_status)
        connection = self.connection

        def worker() -> None:
            proceed = True
            try:
                from .api.connection_identity import connection_id_for

                proceed = client.run_pre_connect(connection_id_for(connection), scope_id)
            except Exception:
                # An optional step must never strand a connection: an older
                # daemon without the request, or any fault, just connects.
                logger.debug("Pre-connect step unavailable for the RDP tab", exc_info=True)
            GLib.idle_add(lambda: (finish(proceed), False)[1])

        def finish(proceed: bool) -> None:
            if callable(unregister):
                unregister(scope_id)
            if self._closing:
                return
            if proceed:
                self._on_pre_connect_status(None)
                then()
                return
            # The connection is gated on its pre-connect step and the step
            # failed; the toast says which and why.
            self._show_status("dialog-error-symbolic", _("Could Not Connect"),
                              self._target_text())
            self._report_status(ConnectionState.FAILED, _("Could Not Connect"))

        threading.Thread(target=worker, name="rdp-pre-connect", daemon=True).start()

    def _on_pre_connect_status(self, text: Optional[str]) -> None:
        """The daemon's running line ("Waking the host…"), or back to connecting."""

        if self._closing or self._connected:
            return
        self._show_status("network-transmit-receive-symbolic",
                          text or _("Connecting…"), self._target_text(), buttons=False)

    def _reveal_password(self, then: Callable[[Optional[str]], None]) -> None:
        """Fetch the saved password off the UI thread (``None`` if none)."""

        client = getattr(self.window, "client", None)
        ready = getattr(self.window, "_daemon_ready", None)
        if client is None or not callable(getattr(client, "reveal_connection_password", None)) \
                or not (callable(ready) and ready()):
            then(None)
            return

        connection = self.connection

        def worker() -> None:
            value: Optional[str] = None
            try:
                from .api.connection_identity import connection_id_for

                secret = client.reveal_connection_password(connection_id_for(connection))
                try:
                    value = secret.decode("utf-8") or None
                finally:
                    secret[:] = b"\0" * len(secret)
                    secret.clear()
            except Exception:
                # No saved password, or no secret backend: the server asks.
                logger.debug("No saved RDP password available", exc_info=True)
            GLib.idle_add(lambda: (then(value), False)[1])

        threading.Thread(target=worker, name="rdp-password", daemon=True).start()

    def _start(self, password: Optional[str]) -> None:
        if self._closing:
            return
        gi.require_version(_GTKFRDP_NAMESPACE, _GTKFRDP_VERSION)
        from gi.repository import GtkFrdp

        data = dict(self.data)
        host, port = host_and_port(data)
        host = host or str(getattr(self.connection, "hostname", "") or "")

        if self._display is not None:
            self._display.close()
            self._overlay.set_child(None)
            self._display = None

        from .rdp_logging import install_native_log_capture

        install_native_log_capture()
        display = GtkFrdp.Display()
        for name, value in display_properties(data, embedded_rdp_supported_options()).items():
            display.set_property(name.replace("_", "-"), value)
        username = str(data.get("username") or "").strip()
        domain = str(data.get("domain") or "").strip()
        if username:
            display.props.username = username
        if domain:
            display.props.domain = domain
        if password:
            display.props.password = password  # write-only; not kept here

        display.connect("rdp-connected", self._on_connected)
        display.connect("rdp-disconnected", self._on_disconnected)
        display.connect("rdp-error", self._on_error)
        display.connect("rdp-auth-failure", self._on_auth_failure)
        display.connect("rdp-needs-certificate-verification", self._on_certificate, False)
        display.connect("rdp-needs-certificate-change-verification",
                        self._on_changed_certificate)
        display.connect("rdp-needs-authentication", self._on_authentication)

        self._display = display
        self._connected = False
        self._last_error: Optional[str] = None
        self._failure_kind = RdpFailureKind.OTHER
        self._failure_was_authentication = False
        self._password_button.set_visible(False)
        self._overlay.set_child(display)
        logger.info("RDP connecting to %s (domain=%s, password supplied=%s)",
                    self._target_text(), domain or "(none)", bool(password))
        display.open_host(host, port)

    # ---- widget signals ---------------------------------------------------

    def _on_connected(self, display) -> None:
        if display is not self._display:
            return
        self._connected = True
        logger.info("RDP connected to %s (display %sx%s)", self._target_text(),
                    display.get_width(), display.get_height())
        self._password_button.set_visible(False)
        self._report_status(ConnectionState.CONNECTED, "Connected")
        # The start page's Recent list, as for a terminal that connects.
        manager = getattr(self.window, "terminal_manager", None)
        if manager is not None and callable(getattr(manager, "record_last_used", None)):
            manager.record_last_used(self.connection)
        pending, self._pending_password = self._pending_password, None
        if pending:
            # Only a password that actually worked is worth keeping.
            self._store_password(pending)
        self._status.set_visible(False)
        # A slow connection may finish after the user switched or detached tabs.
        if self.data.get("display_mode") == "fullscreen" and self._shown_in_main_window():
            self.window.fullscreen_controller.enter()
        display.grab_focus()

    def _shown_in_main_window(self) -> bool:
        """Whether this tab is the one in front of the main window."""
        if self.detached_window is not None:
            return False
        page = self.window.tab_view.get_selected_page()
        return page is not None and page.get_child() is self

    def _on_error(self, display, message: str) -> None:
        self._record_failure(display, message, authentication=False)

    def _on_auth_failure(self, display, message: str) -> None:
        self._record_failure(display, message, authentication=True)

    def _record_failure(self, display, message: str, *, authentication: bool) -> None:
        """Keep FreeRDP's sentence, what it means, and which signal said it."""

        if display is not self._display or self._closing:
            return
        self._last_error = message
        self._failure_kind = classify_failure(message)
        self._failure_was_authentication = authentication
        logger.warning(
            "RDP connection to %s failed (%s): %s",
            self._target_text(),
            "authentication" if authentication else "error",
            message,
        )

    def _on_disconnected(self, display) -> None:
        if display is not self._display or self._closing:
            return
        was_connected = self._connected
        logger.info("RDP disconnected from %s (established=%s)",
                    self._target_text(), was_connected)
        self._connected = False
        self._pending_password = None
        if self._last_error:
            title, description = self._failure_status(was_connected)
            self._show_status("dialog-error-symbolic", title, description)
            self._password_button.set_visible(self._can_retry_password(was_connected))
            # Like an SSH tab: a session that was up and went down is
            # "Disconnected"; one that never came up failed, and says why.
            if was_connected:
                self._report_status(ConnectionState.DISCONNECTED, description)
            else:
                self._report_status(ConnectionState.FAILED, description)
        else:
            self._password_button.set_visible(False)
            self._show_status("network-offline-symbolic", _("Disconnected"),
                              _("The remote session ended."))
            self._report_status(ConnectionState.DISCONNECTED, _("The remote session ended."))

    def _failure_status(self, was_connected: bool) -> tuple[str, str]:
        """The status page's title and description for FreeRDP's sentence.

        FreeRDP's text stays as the diagnostic; the title and the first line
        say what it means, so a refused logon is not shown as a plain
        connection failure (and the other way round).
        """

        target = self._target_text()
        detail = self._last_error or ""
        if not was_connected:
            if self._failure_kind is RdpFailureKind.AUTHENTICATION:
                return (
                    _("Authentication Failed"),
                    _("The server rejected the logon for {target}.").format(target=target)
                    + "\n\n" + detail,
                )
            if self._failure_kind is RdpFailureKind.UNREACHABLE:
                # FreeRDP reports "The connection failed." for a host that is
                # off *and* for a logon the server refused by closing the
                # connection: the sentence does not say which (rdp_failure).
                return (
                    _("Could Not Connect"),
                    _("Could not connect to {target}: the host may be unreachable, or the "
                      "user name and password may have been rejected.").format(target=target)
                    + "\n\n" + detail,
                )
            if self._failure_kind is RdpFailureKind.CANCELLED:
                return (
                    _("Connection Cancelled"),
                    _("The connection to {target} was cancelled.").format(target=target),
                )
        return (_("Connection Lost") if was_connected else _("Could Not Connect"), detail)

    def _can_retry_password(self, was_connected: bool) -> bool:
        """Whether a typed password could still get this session up.

        gtk4-frdp 0.2.2 reports a refused logon on the authentication signal,
        but FreeRDP drops the first error when a server refuses one by closing
        the connection (see ``rdp_failure``), leaving a plain connection
        failure. Both kinds are worth a password prompt.
        """

        if was_connected or self._failure_kind is RdpFailureKind.CANCELLED:
            return False
        return (self._failure_was_authentication
                or self._failure_kind in (RdpFailureKind.AUTHENTICATION,
                                          RdpFailureKind.UNREACHABLE))

    def _show_status(self, icon: str, title: str, description: str, *, buttons: bool = True) -> None:
        self._status.set_icon_name(icon)
        self._status.set_title(title)
        self._status.set_description(GLib.markup_escape_text(description or ""))
        self._status.get_child().set_visible(buttons)
        self._status.set_visible(True)

    def _on_open_in_window(self, _button) -> None:
        self.close_session()
        self._open_in_window(self.connection)

    def _enter_password(self) -> None:
        """Ask for a password after FreeRDP refused the saved one."""

        self._closing = False
        dialog = Adw.AlertDialog(
            heading=_("Enter Password"),
            body=_("Enter the password for {host}.").format(host=self._target_text()),
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        password = Gtk.PasswordEntry(placeholder_text=_("Password"), show_peek_icon=True,
                                     activates_default=True)
        save = Gtk.CheckButton(label=_("Save this password on the connection"))
        save.set_active(True)
        box.append(password)
        box.append(save)
        dialog.set_extra_child(box)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("connect", _("Connect"))
        dialog.set_response_appearance("connect", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("connect")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response: str) -> None:
            value = password.get_text()
            if response != "connect" or not value:
                return
            # Stored once the session comes up, so a typo is never saved.
            self._pending_password = value if save.get_active() else None
            self._show_status("network-transmit-receive-symbolic", _("Connecting…"),
                              self._target_text(), buttons=False)
            self._run_pre_connect(lambda: self._start(value))

        dialog.connect("response", on_response)
        dialog.present(self)

    def _store_password(self, password: str) -> None:
        """Save a corrected password on the connection, off the UI thread."""

        client = getattr(self.window, "client", None)
        ready = getattr(self.window, "_daemon_ready", None)
        if client is None or not callable(getattr(client, "store_connection_password", None)) \
                or not (callable(ready) and ready()):
            return
        connection = self.connection

        def worker() -> None:
            try:
                from .api.connection_identity import connection_id_for
                from .api.models.connections import StoreConnectionPasswordRequest

                client.store_connection_password(StoreConnectionPasswordRequest(
                    connection_id=connection_id_for(connection), password=password))
            except Exception:
                logger.warning("Could not save the new RDP password", exc_info=True)

        threading.Thread(target=worker, name="rdp-store-password", daemon=True).start()

    # ---- prompts -----------------------------------------------------------

    def _certificate_policy(self) -> str:
        return str(dict(self.data).get("cert_policy") or "prompt")

    def _on_certificate(self, display, host, port, common_name, subject, issuer,
                        fingerprint, flags, changed=False, old=None) -> None:
        automatic = automatic_certificate_answer(self._certificate_policy(), changed=changed)
        finish = (display.certificate_change_verify_ex_finish if changed
                  else display.certificate_verify_ex_finish)
        if automatic is not None:
            finish(automatic)
            return

        if changed:
            heading = _("Server Certificate Changed")
            body = _("The certificate of {host} is different from the one accepted before. "
                     "This can mean the server was reinstalled, or that someone is "
                     "intercepting the connection.").format(host=host)
        else:
            heading = _("Unknown Server Certificate")
            body = _("The identity of {host} cannot be verified. Check the "
                     "fingerprint before you continue.").format(host=host)
        details = _("Common name: {name}\nIssuer: {issuer}\nFingerprint: {fingerprint}").format(
            name=common_name, issuer=issuer, fingerprint=fingerprint)

        dialog = Adw.AlertDialog(heading=heading, body=f"{body}\n\n{details}")
        dialog.add_response("reject", _("Cancel"))
        dialog.add_response("once", _("Accept Once"))
        dialog.add_response("store", _("Accept and Remember"))
        dialog.set_response_appearance(
            "store", Adw.ResponseAppearance.DESTRUCTIVE if changed else Adw.ResponseAppearance.SUGGESTED)
        dialog.set_close_response("reject")
        dialog.set_default_response("reject" if changed else "store")
        answers = {"reject": CERT_REJECT, "once": CERT_ACCEPT_ONCE, "store": CERT_ACCEPT_AND_STORE}
        # The session thread waits for the answer; the UI keeps running.
        dialog.connect("response", lambda _d, response: finish(answers.get(response, CERT_REJECT)))
        dialog.present(self)

    def _on_changed_certificate(self, display, host, port, common_name, subject, issuer,
                                fingerprint, old_subject, old_issuer, old_fingerprint,
                                flags) -> None:
        self._on_certificate(display, host, port, common_name, subject, issuer,
                             fingerprint, flags, changed=True)

    def _on_authentication(self, display) -> None:
        data = dict(self.data)
        dialog = Adw.AlertDialog(heading=_("Log In"),
                                 body=_("Enter your credentials for {host}.").format(
                                     host=self._target_text()))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        user = Gtk.Entry(text=str(data.get("username") or ""), placeholder_text=_("Username"),
                         activates_default=True)
        domain = Gtk.Entry(text=str(data.get("domain") or ""), placeholder_text=_("Domain"),
                           activates_default=True)
        password = Gtk.PasswordEntry(placeholder_text=_("Password"), show_peek_icon=True,
                                     activates_default=True)
        for entry in (user, domain, password):
            box.append(entry)
        dialog.set_extra_child(box)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("login", _("Log In"))
        dialog.set_response_appearance("login", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("login")
        dialog.set_close_response("cancel")

        def on_response(_dialog, response: str) -> None:
            if response == "login":
                display.authenticate_finish(user.get_text(), password.get_text(),
                                            domain.get_text())
            else:
                display.authenticate_finish(None, None, None)  # cancels

        dialog.connect("response", on_response)
        dialog.present(self)
        if user.get_text():
            password.grab_focus()
