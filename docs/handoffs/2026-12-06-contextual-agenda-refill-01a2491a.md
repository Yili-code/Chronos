# Contextual agenda and bounded refill

Updated 2026-12-06 (Asia/Taipei). Branch codex/contextual-agenda-refill, baseline f875a424b8009cf1ef4719169884c3f7787c8054.

- The automatic morning push retained message IDs and rendered text without binding task or Event IDs. The /today reply route already bound rows but often depended on exact labels or the intent model. Whole-task completion offered manual removal of the unused future reservation, and verified booking moves did not notify the scheduler of released time.
- Morning delivery now stores per-page links and same-day context. Task references can resolve promptly from live Tasks and recent agenda evidence; other wording still uses the existing intent model with bounded context. Fixed or unlinked Calendar rows do not become mutation targets. Explicit replies keep stale-state checks.
- Completion commits the task before verified deletion or shortening of its old booking. Cancellation, booking edits and verified Calendar sync observations can trigger a refill. Local placement reuses the existing slot finder, work-hour protections, writer lease, booking and split operations, ETag checks, and daily budget. Candidate moves update the same Event ID. A request to leave the opening free suppresses the refill.
- Refill chooses one candidate per release, uses an existing estimate and queue/deadline signals, and avoids unresolved or protected plans. External reconciliation covers Chronos-tracked work bookings and uses the current Calendar sync cadence. This work excludes deployment, untracked Calendar activity automation, and multi-session source cancellation. Cancelling a reservation leaves the underlying task open.
- Initial full run surfaced changed intent-model expectations and test-fixture issues. The focused refill suite subsequently passed 28 cases across SQLite and Firestore. Full regression, Git publication and CI are pending. No production write was attempted.

- Local verification complete. The full Python run passed 4,874 tests, the two separately run morning-push webhook cases passed, all 21 extension tests passed, and 129 documentation links and the Git diff passed checks.
