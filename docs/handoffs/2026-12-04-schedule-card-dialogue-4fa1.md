# Natural scheduling dialogue

- Updated 2026-12-04 Asia/Taipei. Branch: codex/schedule-card-dialogue. Base: 14116909b1baf142f81cf17022b2c09b9bacd019, verified against the remote main ref. Worktree: .worktrees/schedule-card-delivery. The original checkout remains on its historical evidence branch, with unrelated files preserved.
- Scope: schedule edit intent, planning-card text and follow-up routing, specific no-slot diagnostics, reuse of exact booking and split confirmation, cancellation of a verified future single booking, and queue priority for the bound task.
- Root cause: the proposal reply handler diverted every reply other than explicit completion to buttons, and the shared edit path rejected no_slot. Failure cards also lacked actual availability diagnostics.
- Decisions: availability questions use live Calendar and saved task/plan context without editing either. An explicit booking instruction authorizes only the target task. A short interval does not reduce the estimate. A split allocates the original total and checks constraints immediately before writes. A single confirmed booking persists explicit estimate changes with the booking receipt.
- Safety: retained deadline, protected hours, classes, conflicting Calendar activity and reservations, daily load, exact booking identity, and deterministic event IDs. Existing manual edit bindings take precedence. Calendar moves requiring separate review keep their existing flow. Existing booked multi-session cancellation still needs the exact sessions to be identified.
- Verification: running the full Python suite and focused SQLite/strict Firestore and Telegram mock cases. No real Calendar events or production deployment in scope. Commit, push and pull request pending full validation.

- Local evidence: 436 planning/nightly tests passed, including mocked split and button flows, and another 4 focused route cases passed after narrowing Telegram dispatch. Extension tests passed (21); documentation checked 129 local links, none missing. Final candidate includes defensive handling of legacy expired ranges and exact start precision. Full candidate suite is running.
- Isolation cleanup: automatic review denied recursive removal of the temporary archive used before the Git worktree was available. The archive remains local and the current implementation is in the delivery worktree.

- Final candidate verification: 4,815 Python tests passed, 21 Chrome extension tests passed, and documentation, compilation and diff checks passed. No real Calendar calls were used. Publish this isolated change through its PR and require all checks before merging. Production deployment is outside the current authorization.

- PR #196 opened at 2026-12-04T08:14:52+08:00 for dfe2e80. GitHub main advanced from 1411690 to 0241ef3, integrating Taiwanese reply copy. Resolved overlapping no-slot text and test expectations by keeping the new diagnostic details and the upstream Taiwanese heading, buttons and explicit completion text. Running full validation on the combined tree before updating the PR.

- Integrated candidate against 0241ef3 passed the full Python suite again (4,815 tests) and the focused planning, nightly and reply-voice slice (438 tests). Documentation checked 129 links with zero missing. Ready to update PR #196 and verify exact-head CI.
