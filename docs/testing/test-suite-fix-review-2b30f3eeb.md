# Follow-up review of the test suite fixes

Reviewed `2b30f3eeb` against the [seven original findings](test-suite-review-2026-12-22.md). All seven received changes. The original sidebar failure and handshake timeout passed their reproductions. Three gaps remain.

**Status:** all three were reproduced and fixed. A failed owner lookup is now "unknown" and judged by age. The assignment check works per test, and CI runs the five tests it had missed. `tests/gui_ci_cases.txt` lists every expected case with its parameters, and the modified report is a regression test. The text below describes the code before the fixes.

## 1. High priority — an unreadable live owner is treated as dead

In `tests/fixtures/container_owner.py:25–35,52–58`, a permission error or malformed process record yields the same missing start time as an exited process. Comparing that value with the label produces False. At `tests/fixtures/temporary_openssh.py:177–184` this authorizes immediate removal of an ordinary fixture, even if it was just created.

I generated an owner for the running process and checked fresh labels. With normal reads, the fixture was retained. With a simulated PermissionError reading the process record, the same fixture was classified as abandoned. No containers were removed.

Distinguish a confirmed exit or PID reuse from an inconclusive lookup. Preserve unknown status on read and parse errors. Add a simulated runtime test requiring a fresh live fixture to survive a failed lookup alongside the existing dead-owner and PID-reuse cases.

## 2. Medium priority — five GUI tests disappear from the assignment check

`tests/architecture/test_gui_test_assignment.py:37–43` records file paths and discards selectors. The commands at `.github/workflows/test-environment.yml:122,250` each select one test. The guard credits both entire modules. These five locally collected cases have no corresponding selection in the reviewed workflows or entry in the local-only inventory.

| Module under tests/gui/ | Cases outside the selection |
| --- | --- |
| test_phase14_terminal_integration.py | test_terminal_output_visible_in_vte, test_terminal_input_verified, test_terminal_resize_verified |
| test_broadcast_and_snippet_delivery.py | test_broadcast_waits_for_a_large_paste, test_a_password_prompt_is_not_a_target |

Retain explicit selectors when deriving assignments. For partially scheduled modules, require an assignment or a documented local-only reason for each remaining case. Add a guard test with two cases and a workflow selecting only one.

## 3. Medium priority — dropped parameter cases still pass the report check

`scripts/check_gui_report.py:34–45` removes the parameter suffix and stores one entry per function. I removed `test_each_protocol_shows_only_its_pages[ssh-pages0]` from a copy of the passing JUnit report and updated its count. The checker returned zero problems. It does catch explicit skips and missing whole functions.

Compare the report with the expected parameterized IDs for the job. For required protocol and backend combinations, maintain a separate expectation so a case removed from the parameter source is also detected. Keep the modified report as a regression scenario.

## What passed

- **254 headless tests** with three workers, covering the assignment, GUI isolation, container ownership, Windows inventory, key, timeout, readiness and import changes.
- **58 isolated GUI tests** through `scripts/run-gui-tests.sh`, including all 55 previously missed cases plus jump-host removal, Save and the editor button guard. The original report passed the checker. Directory discovery selected all 55 among 960 local cases. The gtkghostty module skipped because the backend was unavailable.
- **Three targeted probes** repeated the earlier 120 ms handshake delay and checked terminal class identity and the Paramiko module entry after teardown. All passed.
- **Windows inventory** now has 246 strict and two machine-dependent non-strict expected failures, 32 symlink-dependent cases and 13 module exclusions. Strictness detects unexpected passes. A different failure in an expected-failure test can still be hidden.

This review used local Linux runs and simulations. I did not run the full suite, live container integration, Windows or hosted CI. No application or test files were changed.
