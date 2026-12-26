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

## CI and macOS

- Run the affected tests locally before pushing. Review all failed jobs and logs, fix related failures together and rerun those cases. Report untested platforms and skips.
- Routine pushes already avoid macOS runners. For native changes, run relevant tests such as `tests/test_macos_menubar.py` and use **Actions → Build macOS PyInstaller Bundle → Run workflow** on the working branch for packaged daemon, PTY and GUI smoke checks. Use a branch for development builds because tag runs can attach artifacts to releases.
- Use the existing Release workflow and its default macOS checks. A skipped Mac job on a normal push gives no evidence about the packaged app.
- Keep the literal push ignore lists readable by `scripts/check-release-ci.sh`. Documentation-only changes can reuse earlier green checks. Generated API artifacts still require validation. Run `tests/test_release_ci.py` after changing these filters.
