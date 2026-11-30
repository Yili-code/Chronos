# Task calendar reflow and deadline ordering

Updated 2026-11-30 14:59 +08:00. Worktree branch `codex/calendar-replan-batch`, based on `59fbe858`.

- The Telegram task list already sorted open tasks by deadline. Natural-language sort requests now render the existing list locally.
- Verified Chronos bookings can be moved in one reviewed batch. The planner retains locked, external and unplaceable events, saves original timestamps, and uses the existing Calendar reconciliation path.
- Booked-task conflict replies now show the relevant agenda and selectable alternatives. Batch additions with known durations enter the existing booking queue.
- Final focused run on task, intent, booking and calendar modules passed 625 tests. An earlier checkpoint that included the system suite passed 687 tests. Both used test doubles for external services.
- Current planning horizon is seven days. Existing bookings that cannot be safely moved retain their originals. Missing duration is reported. Calendar reflow has a pre-approval cancel and retry recovery. There is no post-approval Calendar undo in the existing task edit command.
- The topic branch is prepared for PR checks. Production release evidence must be recorded separately after verification.
