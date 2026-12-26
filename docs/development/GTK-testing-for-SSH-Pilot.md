# GTK 4 testing for SSH Pilot coding agents

Use this guide when changing Python, PyGObject or libadwaita code in SSH Pilot. Read the checkout’s [testing guide](https://github.com/mfat/sshpilot/blob/main/docs/development/testing.md) first. Follow its current launch and isolation rules if the checkout differs from this guide.

## Choose the test that can catch the bug

Write down the user action, the expected result and the failure you need to reproduce. For a regression, run the new test against the unfixed behavior when feasible. Confirm it fails for the reported reason, then run it again after the fix.

| What could break? | Where to test | Evidence to assert |
| --- | --- | --- |
| Config parsing, command construction or validation | Targeted pytest unit test with temporary files | Exact emitted config, arguments or validation result |
| A dialog, action, tab, preference or signal | Real GTK via the [GUI harness](https://github.com/mfat/sshpilot/blob/main/tests/_gui_harness.py) | Visible state, identity of the affected page, number of dialogs and effects of confirming or cancelling |
| A control is missing, inaccessible or wired to the wrong action | [Dogtail end-to-end suite](https://github.com/mfat/sshpilot/blob/main/tests/e2e/README.md) in a dedicated graphical session | Locate by accessible role and name, activate through AT-SPI and check the resulting state |
| A particular mouse button or shortcut bypasses a check | A test that actually delivers that input on a supported display backend | Verify the input reached the intended control and the expected behavior followed. State any missing input coverage. |

**Example.** A keyboard paste test can pass while right-click paste bypasses the warning. For that report, use harmless multiline text and a disposable terminal. Trigger the reported right-click path. Check that the warning appears before any text reaches the terminal. Cancel and verify the input remains unchanged. Repeat and accept, then check that the payload arrived exactly once. Calling a paste handler directly covers only the handler.

## Keep tests reliable on busy runners

- Use [tests/waiting.py](https://github.com/mfat/sshpilot/blob/main/tests/waiting.py). Call `pump_until` for work that needs GTK’s main loop and `wait_until` for independent workers or processes. Use the default deadline unless timing is the subject of the test.
- Wait for an observable change. A completed frame proves layout and painting progressed. It says nothing about whether a password lookup finished. For a negative assertion, prefer checking at a known completion point.
- Keep GTK operations on the main thread. When testing a worker, control completion with an event or fake, let GTK process callbacks and release the worker during cleanup. Avoid fixed sleeps, arbitrary retries and machine-speed assertions.
- Restore changed settings and close windows, tabs and processes created by the test. Investigate new GTK, GLib or libadwaita diagnostics. Preserve failure evidence and redact sensitive values.

## Run from the repository root

These are examples for existing tests. Substitute the file relevant to the change.

```bash
python3 -m pytest -p no:hypothesispytest -q tests/test_secret_storage.py
scripts/run-gui-tests.sh tests/test_gui_tab_close.py
scripts/run-gui-tests.sh --display=wayland tests/test_gui_tab_close.py
scripts/run-gui-tests.sh --keyring=locked tests/gui/test_basic_app_functions.py
```

On Linux, use the [launcher](https://github.com/mfat/sshpilot/blob/main/scripts/run-gui-tests.sh) for in-process GUI tests. It isolates the display, home, runtime directory, session bus and keyring. Bare pytest, Xvfb alone and a new D-Bus session alone can expose the developer’s desktop or secrets. Never force isolation flags or set CI locally to bypass checks. The default mock keyring supports ordinary secret tests. Use `locked` or `none` for the corresponding failure paths. A mock run leaves real unlock prompts and the Flatpak portal unverified.

Dogtail runs separately and serially. Follow its README for session requirements and commands. If dialog fields or terminal text disappear from the accessible tree, check window focus and the recorded skip reason before increasing timeouts.

Place new in-process GUI tests under `tests/gui/` or name them `test_gui_*.py`. Register them with the appropriate CI job or document a justified local-only exception per the testing guide. Report the exact commands, pass/fail/skip counts, display and keyring mode, and any behavior still unverified.

## Read these upstream examples when designing a test

1. [libadwaita’s tab tests](https://github.com/GNOME/libadwaita/blob/main/tests/test-tab-view.c#L780-L855) check the page set before and after deferred closure, rejection and acceptance. Compare [SSH Pilot’s bulk-close tests](https://github.com/mfat/sshpilot/blob/main/tests/test_gui_tab_close.py) for the application-level confirmation and surviving tab. Translate the assertions into pytest.
2. [PyGObject’s GTK tests](https://github.com/GNOME/pygobject/blob/main/tests/test_overrides_gtk.py#L37-L80) show how a widget is attached, realized and cleaned up. Check the GTK 4 branches. Reuse the project fixture for application tests.
3. [PyGObject threading](https://pygobject.gnome.org/guide/threading.html), [GLib main context iteration](https://docs.gtk.org/glib/method.MainContext.iteration.html) and [GTK frame synchronization](https://docs.gtk.org/gtk4/func.test_widget_wait_for_draw.html) explain what can progress during a wait.
4. [GTK accessibility](https://docs.gtk.org/gtk4/section-accessibility.html) defines roles, states and properties. [virt-manager’s Python UI tests](https://github.com/virt-manager/virt-manager/blob/main/tests/uitests/test_manager.py) illustrate action sequences and checks for sensitivity, checked state and text. Verify actual roles in SSH Pilot’s tree.
5. [PyGObject testing and CI](https://gnome.pages.gitlab.gnome.org/pygobject/guide/testing.html) covers headless Wayland using Mutter. SSH Pilot’s launcher supplies the application-specific isolation.
6. [GLib testing policy](https://github.com/GNOME/glib/blob/main/docs/testing.md) explains regression coverage and separating performance measurements from functional tests. Its framework requirements apply to GLib itself.
