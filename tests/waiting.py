"""How tests wait: for a condition, never for a fixed time.

- ``wait_until``: something should happen, on another thread or process.
- ``pump_until``: the same, while GTK's main loop runs.
- ``assert_never``: something must *not* happen. A slow machine can only make
  this check weaker, never make it fail.

The limit is only there to end a hung test, so it is generous and costs
nothing when the test passes. On failure the message quotes the condition.
Rules: ``docs/development/testing.md``.
"""
import inspect
# Taken now, so that a test replacing time.sleep or time.monotonic for the app
# does not change how the test itself waits.
from time import monotonic, sleep

WAIT_SECONDS = 60


def _describe(condition) -> str:
    """The condition's own source and place, e.g. ``lambda: done (test_x.py:12)``."""
    code = getattr(condition, "__code__", None)
    if code is None:
        return repr(condition)
    try:
        source = " ".join("".join(inspect.getsourcelines(condition)[0]).split())
    except (OSError, TypeError):
        source = code.co_name
    return f"{source[:300]} ({code.co_filename}:{code.co_firstlineno})"


def _fail(condition, what, seconds):
    __tracebackhide__ = True
    what = what() if callable(what) else what
    raise AssertionError(
        f"not true after {seconds:g} s: {_describe(condition)}" + (f"; {what}" if what else "")
    )


def wait_until(condition, what="", *, seconds=WAIT_SECONDS, interval=0.01):
    """Return ``condition()`` as soon as it is true; fail after ``seconds``.

    ``what`` adds to the failure message: text, or a function called then.
    """
    __tracebackhide__ = True
    deadline = monotonic() + seconds
    while True:
        result = condition()
        if result:
            return result
        if monotonic() >= deadline:
            _fail(condition, what, seconds)
        sleep(interval)


def assert_never(condition, what="", *, seconds):
    """Fail if ``condition()`` becomes true within ``seconds``."""
    __tracebackhide__ = True
    deadline = monotonic() + seconds
    while True:
        last = monotonic() >= deadline
        if condition():
            raise AssertionError(
                f"must stay false: {_describe(condition)}" + (f"; {what}" if what else "")
            )
        if last:
            return
        sleep(0.01)


def _iterate(context):
    """One wake-up of the main loop, at most about 10 ms long.

    The wake-up has the lowest priority: one at the default priority runs
    ahead of GTK's redraw and can starve it.
    """
    from gi.repository import GLib

    source = GLib.timeout_source_new(10)
    source.set_priority(GLib.PRIORITY_LOW)
    source.set_callback(lambda *_: GLib.SOURCE_REMOVE)
    source.attach(context)
    try:
        context.iteration(True)
        # Whatever is ready too, but not forever: an animation always has more.
        limit = monotonic() + 0.05
        while context.pending() and monotonic() < limit:
            context.iteration(False)
    finally:
        source.destroy()


def pump_until(condition, what="", *, seconds=WAIT_SECONDS):
    """``wait_until`` for GTK tests: the main loop keeps running meanwhile."""
    __tracebackhide__ = True
    from gi.repository import GLib

    context = GLib.MainContext.default()
    deadline = monotonic() + seconds
    while True:
        _iterate(context)
        result = condition()
        if result:
            return result
        if monotonic() >= deadline:
            _fail(condition, what, seconds)


def pump_for(seconds):
    """Run the main loop for a fixed time.

    Only before checking that nothing happened. For something that should
    happen use ``pump_until``.
    """
    from gi.repository import GLib

    context = GLib.MainContext.default()
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        _iterate(context)
