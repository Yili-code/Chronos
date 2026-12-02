# Task calendar reflow and deadline ordering

Updated 2026-11-30 14:59 +08:00. Worktree branch `codex/calendar-replan-batch`, based on `59fbe858`.

- The Telegram task list already sorted open tasks by deadline. Natural-language sort requests now render the existing list locally.
- Verified Chronos bookings can be moved in one reviewed batch. The planner retains locked, external and unplaceable events, saves original timestamps, and uses the existing Calendar reconciliation path.
- Booked-task conflict replies now show the relevant agenda and selectable alternatives. Batch additions with known durations enter the existing booking queue.
- Final focused run on task, intent, booking and calendar modules passed 625 tests. An earlier checkpoint that included the system suite passed 687 tests. Both used test doubles for external services.
- Current planning horizon is seven days. Existing bookings that cannot be safely moved retain their originals. Missing duration is reported. Calendar reflow has a pre-approval cancel and retry recovery. There is no post-approval Calendar undo in the existing task edit command.
- The topic branch is prepared for PR checks. Production release evidence must be recorded separately after verification.

## Release continuation

Updated 2026-12-02 (Asia/Taipei).

- PR #190 initially exposed an existing exact-slot workflow using a different review format. The fix limits batch snapshots to the batch workflow. Conflict replies preserve the original booking and do not trigger a scheduler tick on duplicate delivery.
- PR CI run 46371239775 passed Python 3.11, Python 3.12, and the extension. Local full Python suite passed 4,769 tests. A subsequent 134-test regression run covered batch pagination and Telegram replies. Final CI is required on the updated PR head and the merged revision.
- The continued release keeps the full local test requirement for shared routing, storage, and fixture changes. L0–L3 guidance applies within that requirement.
- Production preflight verified the previous release at 100% traffic with readiness and liveness. No production Calendar mutation was used.
