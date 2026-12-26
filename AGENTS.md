# SSH Pilot

## GTK testing

Before writing or changing GTK tests, read the [testing guide](docs/development/testing.md)
and the [GTK testing guide for coding agents](docs/development/GTK-testing-for-SSH-Pilot.md).
Use the existing test harnesses and consult the linked upstream examples when
designing a test.

- Run in-process GUI tests on Linux through `scripts/run-gui-tests.sh` to isolate
  the desktop session and keyring. For Dogtail tests, follow the
  [end-to-end instructions](tests/e2e/README.md).
- Wait for observable state changes with the helpers in `tests/waiting.py`.
- For UI regressions, exercise the action that triggered the bug and verify the
  user-visible outcome. If the test cannot reproduce the original input path,
  report the gap along with any skipped tests.
