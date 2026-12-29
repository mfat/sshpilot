"""Tells that a forward which was turned off, changed or deleted stays on.

Mixin of ConnectionDialog. With connection sharing the shared connection keeps
a forward until it ends, also after its rule is gone. The daemon is asked when
such a rule changes, and again when the dialog is returned to: whether the
forward is really on, and who keeps the connection open. Nothing is stopped.

It is not asked at intervals: each question counts as use of the shared
connection, and would keep it open.
"""

import logging

try:
    from gi.repository import Adw
except (ImportError, AttributeError):  # pragma: no cover - used in tests without GTK
    Adw = None

logger = logging.getLogger(__name__)


def _listens(rule):
    """(type, address, port), as the checker's answers name a forward."""
    try:
        port = int(rule.get('listen_port') or 0)
    except (TypeError, ValueError):
        port = 0
    address = str(rule.get('listen_addr') or '').strip().strip('[]').casefold()
    return str(rule.get('type') or 'local'), address, port


def _leads(rule):
    return tuple(str(rule.get(key) or '') for key in (
        'remote_host', 'remote_port', 'local_host', 'local_port'))


def _in_use(rules):
    return {(_listens(rule), _leads(rule)) for rule in rules or () if rule.get('enabled', True)}


class ConnectionDialogForwardStaysMixin:
    def _remember_saved_forwards(self):
        """The rules as saved: what a later change is a change of."""
        self._saved_forwards = _in_use(self.forwarding_rules)
        self._forward_stays_text = ''
        self._check_dropped_forwards()

    def _dropped_forwards(self):
        """The saved forwards that Save would no longer open."""
        saved = getattr(self, '_saved_forwards', None)
        if not saved:                       # none, or the rules are not loaded yet
            return set()
        return {listens for listens, _to in saved - _in_use(self.forwarding_rules)}

    def _check_dropped_forwards(self, *_args):
        """Ask whether one of them is on; the banner follows the answer."""
        self._forward_stays_asked = asked = object()
        dropped = self._dropped_forwards()
        window = getattr(self, 'parent_window', None)
        client = getattr(window, 'client', None)
        bridge = getattr(window, 'client_bridge', None)
        if (not dropped or not getattr(self, 'is_editing', False) or bridge is None
                or not callable(getattr(client, 'get_shared_login', None))):
            self._show_forward_stays('')
            return
        from .api.connection_identity import connection_id_for
        from .api.models.operations import CheckTerminalForwardsRequest, TerminalForwardState

        connection = self.connection
        try:
            connection_id = connection_id_for(connection)
        except Exception:
            self._show_forward_stays('')
            return

        def ask():
            login = client.get_shared_login(connection_id)
            if not login.open:
                return login, False
            found = client.check_terminal_forwards(
                CheckTerminalForwardsRequest(connection_id, login.terminals))
            return login, any(
                item.state is TerminalForwardState.ON
                and (item.type.value, item.bind_host.casefold(), item.bind_port) in dropped
                for item in found)

        def answered(answer):
            if self._forward_stays_asked is not asked:
                return                      # the rules have changed since
            login, stays = answer
            if not stays:
                self._show_forward_stays('')
                return
            from .gtk.forward_stays_messages import forwards_stay_text
            from .shared_login_users import features_using_login

            self._show_forward_stays(forwards_stay_text(
                login, features_using_login(window, connection, login)))

        def failed(error):
            logger.debug("Could not tell whether a changed forward is on: %s", error)
            if self._forward_stays_asked is asked:
                self._show_forward_stays('')

        try:
            bridge.submit(ask, on_success=answered, on_error=failed)
        except Exception as error:
            failed(error)

    def _forget_dropped_forwards(self, *_args):
        self._forward_stays_asked = None    # an answer on its way is not for us
        return False

    def _on_dialog_active_changed(self, *_args):
        # A terminal may have been closed, or opened, in the meantime.
        if self.is_active() and self._dropped_forwards():
            self._check_dropped_forwards()

    def _show_forward_stays(self, text):
        self._forward_stays_text = text
        self._sync_forward_stays_banner()

    def _sync_forward_stays_banner(self):
        """Above the page, so that it is seen wherever the list is scrolled
        to; and only with the page it is about."""
        text = getattr(self, '_forward_stays_text', '')
        shown = bool(text) and getattr(self, '_selected_page_name', None) == 'forwarding'
        banner = getattr(self, '_forward_stays_banner', None)
        if banner is None:
            if not shown:
                return
            banner = Adw.Banner(use_markup=False)
            self._forward_stays_banner = banner
            self.content_mount.prepend(banner)
        if text:
            banner.set_title(text)
        banner.set_revealed(shown)
