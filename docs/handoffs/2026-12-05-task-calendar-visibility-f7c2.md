# Task list visibility and Calendar sync

Updated 2026-12-05 20:06 +08:00 (Asia/Taipei). Branch `codex/task-calendar-visibility` from `2f7dc8b`, verified against GitHub main.

- The Telegram task list filters verified execution dates in Asia/Taipei. Existing positions intentionally retain gaps so visibility changes cannot retarget positional edits or completion. Pins use real task IDs. Specialized planning, completion and agenda workflows still have access to open tasks.
- Learning bookings, rebuilt sessions and verified backward-plan step events reuse their saved event IDs and Chronos markers. Booking state remains authoritative for local writes. External changes update a display snapshot backed by a durable sync token, lease and retry schedule. Snapshots preserve the last complete feed on errors. Unknown dates and unverified links remain visible.
- The existing five-minute deadline tick checks the six-hour sync cadence. The Calendar operation is read-only, with no notifications or AI calls. Confirmed cancellations affect the task list without removing the booking or task history. Unexpanded recurring series remain visible when no single execution date is established.
- Seven focused tests passed using mocked Calendar and Telegram dependencies. The extension passed 21 tests, the document checker found no missing targets, and the diff check was clean. The Windows sandbox blocked asyncio loopback setup, so Python validation uses the approved local loopback run.
- Final full Python run passed 4,822 tests with one existing Starlette deprecation warning. Prepared for the topic branch and CI verification. Production Calendar data has not been modified.
