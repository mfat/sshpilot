"""What the main window opens with, as offered on Settings › General.

Three choices over two stored settings: ``app-startup-behavior`` keeps its four
values, and restoring the previous or a saved session is one choice with a
list beside it. Whether the sidebar shows is a setting of its own.
"""

STARTUP_BEHAVIOR_KEY = 'app-startup-behavior'
STARTUP_SESSION_KEY = 'app-startup-session-name'
HIDE_SIDEBAR_KEY = 'ui.sidebar_hide_on_startup'

START_PAGE, TERMINAL, RESTORE = 'welcome', 'terminal', 'restore'
STARTUP_CHOICES = (START_PAGE, TERMINAL, RESTORE)
_RESTORING = ('previous-session', 'saved-session')


def _write(config, key, value) -> None:
    if config.get_setting(key, None) != value:
        config.set_setting(key, value)


def startup_choice(config) -> str:
    behavior = config.get_setting(STARTUP_BEHAVIOR_KEY, START_PAGE)
    if behavior in _RESTORING:
        return RESTORE
    return TERMINAL if behavior == TERMINAL else START_PAGE


def choose_startup(config, choice: str) -> None:
    """Store *choice*. Restoring starts with the previous session."""
    if choice != startup_choice(config):
        _write(config, STARTUP_BEHAVIOR_KEY,
               'previous-session' if choice == RESTORE else choice)


def startup_session_index(config, names) -> int:
    """The restored session's place in a list of the previous session followed
    by *names*. A deleted one is the previous session, as at startup."""
    if config.get_setting(STARTUP_BEHAVIOR_KEY, START_PAGE) != 'saved-session' or not names:
        return 0
    name = config.get_setting(STARTUP_SESSION_KEY, '') or names[0]
    return names.index(name) + 1 if name in names else 0


def choose_startup_session(config, names, index: int) -> None:
    if index == startup_session_index(config, names):
        return
    if index > 0:
        _write(config, STARTUP_SESSION_KEY, names[index - 1])
    _write(config, STARTUP_BEHAVIOR_KEY, 'saved-session' if index > 0 else 'previous-session')
