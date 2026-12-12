"""The update banner's steps: Update, downloading, Restart to Update."""

from __future__ import annotations

import logging
import threading
from gettext import gettext as _

from gi.repository import GLib

from .. import self_update

logger = logging.getLogger(__name__)

AVAILABLE = "available"
DOWNLOADING = "downloading"
READY = "ready"
INSTALLING = "installing"
FAILED = "failed"


class UpdateFlow:
    """Drives one window's update banner on the GTK thread.

    Downloading and file work run on worker threads and report back through
    the main loop. *open_download_page* is the way out when the app cannot
    update itself, or an update failed.
    """

    def __init__(self, window, open_download_page) -> None:
        self._window = window
        self._open_download_page = open_download_page
        self._kind = self_update.install_kind()
        self._state = AVAILABLE
        self._version = ""
        self._update = None
        self._cancel = None

    @property
    def busy(self) -> bool:
        """Whether a found update must not reset the banner."""
        return self._state in (DOWNLOADING, READY, INSTALLING)

    def offer(self, version: str) -> None:
        """Show *version* as available, unless it is already on its way."""
        if not self.busy:
            self._version = version
            self._state = AVAILABLE
        self._refresh()

    def clicked(self) -> None:
        if self._state == AVAILABLE and self._kind is not None:
            self._start_download()
        elif self._state in (AVAILABLE, FAILED):
            self._open_download_page()
        elif self._state == DOWNLOADING:
            self.cancel()
        elif self._state == READY:
            self._install()

    def cancel(self) -> None:
        """Stop a running download; anything else stays as it is."""
        if self._state == DOWNLOADING:
            self._cancel.set()
            self._cancel = None
            self._state = AVAILABLE
            self._refresh()

    # --- steps -------------------------------------------------------------

    def _start_download(self) -> None:
        cancel = self._cancel = threading.Event()
        self._state = DOWNLOADING
        self._refresh(0)
        kind = self._kind

        def progress(percent):
            GLib.idle_add(self._on_progress, cancel, percent)

        def work():
            try:
                update = self_update.prepare(kind, progress, cancel)
            except self_update.UpdateCancelled:
                return
            except Exception as exc:
                logger.error("Update download failed: %s", exc)
                GLib.idle_add(self._on_downloaded, cancel, None)
            else:
                GLib.idle_add(self._on_downloaded, cancel, update)

        threading.Thread(target=work, name="update-download", daemon=True).start()

    def _on_progress(self, cancel, percent) -> bool:
        if cancel is self._cancel:
            self._refresh(percent)
        return False

    def _on_downloaded(self, cancel, update) -> bool:
        if cancel is not self._cancel:  # cancelled, or another one started
            return False
        self._cancel = None
        self._update = update
        if update is None:
            self._state = FAILED
        else:
            self._version = update.version
            self._state = READY
        self._refresh()
        return False

    def _install(self) -> None:
        update = self._update
        self._state = INSTALLING
        self._refresh()

        def work():
            try:
                self_update.stage(update)
            except Exception as exc:
                logger.error("Update could not be put in place: %s", exc)
                GLib.idle_add(self._on_staged, False)
            else:
                GLib.idle_add(self._on_staged, True)

        threading.Thread(target=work, name="update-stage", daemon=True).start()

    def _on_staged(self, staged: bool) -> bool:
        # Back to READY before quitting: the quit may be called off.
        self._state = READY if staged else FAILED
        self._refresh()
        if staged:
            self_update.request_restart(self._update)
            # Asks about open terminals and transfers like any quit.
            self._window.get_application().quit()
        return False

    # --- wording -------------------------------------------------------------

    def _refresh(self, percent: int = 0) -> None:
        banner = self._window.update_banner
        progress = self._window.update_progress_bar
        progress.set_visible(self._state == DOWNLOADING)
        progress.set_fraction(percent / 100)
        sensitive = True
        if self._state == DOWNLOADING:
            title = _("Downloading SSH Pilot {version}: {percent}%").format(
                version=self._version, percent=percent
            )
            button = _("Cancel")
        elif self._state in (READY, INSTALLING):
            title = _("SSH Pilot {version} is ready to install").format(
                version=self._version
            )
            button = _("Restart to Update")
            sensitive = self._state == READY
        elif self._state == FAILED:
            title = _("Could not update SSH Pilot")
            button = _("Download")
        else:
            title = _("SSH Pilot {version} is available!").format(
                version=self._version
            )
            button = _("Update") if self._kind is not None else _("Download")
        banner.set_title(title)
        banner.set_button_label(button)
        banner.set_sensitive(sensitive)
