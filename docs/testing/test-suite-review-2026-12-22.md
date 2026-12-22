# Why SSH Pilot tests keep breaking

Review of 22 December 2026 through `8f8f82d8d` on main. The history search covered 1,934 non-merge commits touching tests since 1 August, with selected earlier fixes for context. I inspected representative fixes and checked the current code. This is a review, with no test or application changes.

**First priority for test reliability is to make missing tests visible.** The default GUI run missed 55 cases locally. One failed when explicitly selected. The recurring cause of noisy failures is waiting for one event and asserting something that happens later. Increasing the timeout alone leaves that mistake in place.

## Status

All seven findings were checked by running them and then fixed on 22 December 2026. The text below describes the code before the fixes.

1. The four files were split or renamed so that directory runs collect them, and CI runs all 55 cases. `tests/architecture/test_gui_test_assignment.py` rejects a GUI test where it is not collected and a GUI file that has neither a CI job nor a reason in `tests/gui_local_only.txt`. `scripts/check_gui_report.py` replaces the minimum counts: every test function of every named file has to be in the report. 58 GUI files still have no CI job; the list names them.
2. `tests/conftest.py` refuses GUI tests outside an isolated environment. The stale commands were also in `CONTRIBUTING.md`, `docs/api/maintenance.md` and 23 test files.
3. Containers carry the id of the run that started them. A run removes its own and those of runs that are gone.
4. The waits observe the event itself. Two more clients whose short limit covered the handshake were fixed too.
5. Neither import replacement was needed; both are gone.
6. The jump host button is clicked in a test. The editor's Save button and the authentication order's Reset had the same false claim of coverage.
7. An expected failure is now strict, so a test that starts to pass on Windows fails the run. Eight CI runs decided which: 44 entries passed in all of them; 32 of those need the right to create symbolic links and are ordinary tests where it is granted. The key tests use portable paths and passed on a Windows 10 machine. 248 expected failures remain, and `tests/test_windows_exceptions.py` stops the list from growing unnoticed.

## High priority

### 1. GUI discovery silently drops tests

`tests/conftest.py:213–242` filters filenames before marker selection. This protects real GTK from unsafe imports during collection. Outside `tests/gui/`, directory discovery accepts names starting with `test_gui`. Explicit paths bypass this filter. CI maintains additional hand-selected lists.

I compared collected node IDs through the isolated launcher. Directory collection found 903 GUI cases locally. Explicitly naming the files below selected 55 additional cases, with zero overlap.

| File under tests/ | Additional cases | Explicit workflow selection |
| --- | ---: | --- |
| test_protocol_dialog_scope.py | 37 | gui-contracts.yml line 104 |
| test_sidebar_paned_gui.py | 15 | None found |
| test_sidebar_popup_gui.py | 2 | None found |
| test_connection_dialog_fixes.py | 1 | None found |

Commit `cebddbc81` restored those 37 protocol cases to CI after a stale page list escaped detection for weeks. The local default still misses them. The remaining 18 also lack explicit workflow selection. Counts depend on installed backends. The local directory run skipped the gtkghostty module.

**Repair** — Move real-GTK tests from mixed files into discoverable modules, rename the two sidebar files, and update explicit workflow paths. Preserve the safe import filter. Add a headless check for GUI markers outside discoverable paths. Compare collected IDs against the expected job assignment, with reasons for intentionally local cases. The minimum counts at `.github/workflows/gui-contracts.yml:114–128` allow unrelated additions to mask losses.

### 2. Developer-facing instructions still bypass isolation

`pytest.ini:11–12` and `tests/_gui_harness.py:5–10` recommend direct commands that bypass the launcher added in `ede89ed52`. The harness itself only checks the opt-in flag, GTK and a display. The incident record at `docs/development/testing.md:32–50` describes windows opening on the desktop and access to the real keyring. The home sandbox added in `b3907b6d6` and `7dd943757` does not isolate the session bus.

**Repair** — Replace the stale examples with `scripts/run-gui-tests.sh`. Have the launcher and dedicated CI environments identify their isolated sessions. Reject unsafe local activation before GUI collection. Verify rejection in a subprocess with a synthetic environment.

### 3. Integration cleanup can destroy another run's live fixture

`f1ff27162` added orphan sweeps. `6b04f2b57` fixed runtime switching and controller cleanup within one xdist invocation. Two independent invocations sharing a runtime still have no ownership boundary.

`tests/conftest.py:261–270,277–318` calls cleanup without a name restriction at serial startup and controller shutdown. `tests/fixtures/temporary_openssh.py:126–181,467` lists all matching names, including running containers, and force-removes them. Random suffixes prevent collisions but do not establish ownership. With a simulated runtime returning two runs' names plus an unrelated name, cleanup requested force removal of both matching names. No real containers were touched.

**Repair** — Give each invocation an owner ID shared by its workers. Limit normal cleanup to owned fixtures. Reap abandoned fixtures separately after checking owner liveness, including detached handoffs. Test two active owners and one abandoned owner. The focused cleanup test already uses `only_names` at `tests/integration/test_temporary_openssh_fixture.py:363–380`.

## Recurring sources of intermittent failures

### 4. Assertions outrun the event they claim to observe

- **Observed GUI failure.** The 55 explicitly selected cases produced 54 passes and one failure. At `tests/test_sidebar_paned_gui.py:225–230`, the callback history was `[False]` instead of `[True, False]`. The case passed three times alone. The test resizes after the flag changes. In `src/sshpilot/sidebar_paned.py:331–347`, notification runs later and drops obsolete states. Wait for both the collapsed flag and the first callback before resizing, as the adjacent test does at line 203. Make the wait helper fail with observed state on expiry.
- **Reproduced with injected latency.** The key test at `tests/api/test_daemon_client_keys.py:347–383` passed normally. A temporary probe delayed the scripted server's first response by 120 ms. The 50 ms limit failed on `system.handshake` before `keys.generate`. The constructor's default connect budget and ordinary request timeout both derive from the test setting (`src/sshpilot/api/daemon_client.py:760–767,3684–3735,3789–3799`). A larger connect timeout alone leaves the handshake exposed. Establish the session under a generous budget, then constrain the ordinary request budget for the operation under test. Keep the delayed response and the timeout-selection assertion.
- **Similar risk by inspection.** `tests/daemon/test_ssh_readiness_runtime.py:380–395` sleeps 500 ms for a 300 ms timer. It never delays registration to prove the claimed ordering. Hold registration pending, observe timer arming at acknowledgement and wait for expiry with a bounded event.

The earlier fixes tell the same story. `5af970abb` separated attachment from RUNNING, `0a0558840` exposed handshake latency, and `140a9f803` separated child invocation from cleanup. Apply the existing recipes in `docs/development/testing.md:15–30`. Commit `d13ff3525` is a good model for performance tests because it counts protocol round trips directly.

### 5. Per-worker state survives the test that changed it

`fd4486a87` reproduced pairs that failed only together. `3b0071f1f` restored parent package bindings along with module entries. `a3b962862` and `a0db8e88b` fixed logger and environment leaks. Work stealing changes which test inherits the state.

Two remaining examples were confirmed with temporary probes.

- `tests/test_terminal_discovery.py:9–20` purges three modules before each test without restoring them. A previously imported TerminalWidget differed from the reimported class. Collection-time references can now disagree with later imports and patches. A focused 287-test terminal run passed, so this is a confirmed identity change with no downstream failure reproduced.
- `tests/test_file_manager_pane_controls_imports.py:28–54` left an unhashable SimpleNamespace under paramiko after teardown when the module was initially absent. `d49393bb7` fixed that exact object type for libsecret after it broke Hypothesis on one distribution. I did not reproduce a Hypothesis failure here.

**Repair** — Remove unnecessary import replacement. Where required, restore the affected entries and package attributes with fixture teardown, or isolate fresh imports in a subprocess. Verify identity after teardown and run affected pairs in both orders on one worker. Avoid blanket registry resets. Commit `fd4486a87` records that approach increasing failures.

## Where green results overstate coverage

### 6. A handler test can satisfy a button coverage check

`50502aa0c` found real defects by pressing editor buttons. The guard at `tests/test_gui_connection_editor_buttons.py:393–415` accepts a filename that exists for “Remove this jump host”. That file calls the handler directly (`tests/test_connection_dialog_route.py:76–94`). Disconnecting the clicked signal at `src/sshpilot/route_strip.py:317–326` would leave both checks intact. The missing behavior is delivery through the button, deferred callback and correct hop index.

This echoes `1c62e8eae`, where an SCP fake stayed green through a deadlock, and `b9d483be1`, where a permissive stub masked a missing method. **Repair** — Keep the handler tests. Add a real two-hop click test that verifies the intended hop disappears. Check that disconnecting the signal makes it fail. Prefer explicit fake interfaces for behavior that a test asserts.

### 7. Windows exceptions hide unrelated failures

`tests/windows_posix_only.txt` lists 368 distinct non-strict expected failures and 13 whole modules excluded from directory collection. All 368 IDs matched local headless collection. Of those, 101 carry a “reviewed by sample” reason. `tests/conftest.py:181–210,245–258` accepts failures regardless of their cause, and unexpected passes do not fail the job.

For example, lines 281–293 exempt 13 key-manager tests for POSIX paths. A shared fake constructs /daemon/keys paths at `tests/test_key_manager_daemon.py:29–51`, even for checks about error propagation and passphrase exclusion at lines 207–223. A different assertion failure there would still be expected on Windows. `ae9a98af0` removed 14 passing entries and `51a1d27c0` removed nine more after a home-directory fix. The latest fixture correction, `8f8f82d8d`, also illustrates why local and remote path conventions need separate builders.

**Repair** — Start with that shared fake and verify its callers on Windows. Separate genuinely platform-specific behavior from portable assertions. Report new exceptions and unexpected passes by node ID. Use strict expectations for confirmed deterministic defects and capability checks for machine-dependent cases. No Windows run was performed for this review.

## Reproduction and limits

Run from the checkout with the GUI-capable interpreter. These are the two collection comparisons and the grouped run used here.

```bash
export PYTHON=/usr/bin/python3
files=(tests/test_sidebar_popup_gui.py tests/test_sidebar_paned_gui.py
       tests/test_protocol_dialog_scope.py tests/test_connection_dialog_fixes.py)
scripts/run-gui-tests.sh -- --collect-only -q tests
scripts/run-gui-tests.sh -- --collect-only -q "${files[@]}"
scripts/run-gui-tests.sh -- -q "${files[@]}"
```

The project virtual environment lacked dbus, so GUI checks used system Python through the isolated launcher. Headless collection selected 14,531 of 15,203 cases with the default markers and one process. That was collection only. Focused runs and temporary probes support the findings above. I did not run the full suite, live container integration, Windows or hosted CI. Commit counts measure history searched, not the number of failures.
