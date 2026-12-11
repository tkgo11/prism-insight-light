# PRISM v13 — merge gate evidence

2026-12-12. Verdict: CI audit checklist complete; MERGE BLOCKED.

Audited candidate SHA: `277bfc9a773eba231432ebf36354d5560aed017f`. All four verdicts share [Tests run 48812168855](https://github.com/tkgo11/prism-insight-light/actions/runs/48812168855), recorded as completed/success in p2-log.md (blob 165fb9d6f3175a981e50e5361d890f702fd4f373).

| Unit | Verdict | Evidence |
| --- | --- | --- |
| A-001 | PASS, related replay, CI-backed | Linux job 150078160815; regression wrapper invokes replay.test.mjs |
| A-002 | PASS, related checkpoint-tree, CI-backed | Linux job 150078160815; regression wrapper invokes checkpoint-tree.test.mjs |
| A-003 | PASS, whole-repo Linux, CI-backed | [Full pytest suite](https://github.com/tkgo11/prism-insight-light/actions/runs/48812168855/job/150078160815), Run all tests and static smoke success |
| A-004 | PASS, Windows runtime smoke, CI-backed | [Windows runtime smoke](https://github.com/tkgo11/prism-insight-light/actions/runs/48812168855/job/150078160181), cross-platform runtime tests success |

Offline commands underlying the plan: `node --test .automation/prism-v9-candidate/tests/replay.test.mjs`; `node --test .automation/prism-v9-candidate/tests/checkpoint-tree.test.mjs`; `python scripts/run_offline_pytest.py -q tests/test_candidate_node_regressions.py tests/test_fastapi_telemetry_compat.py`. Linux full job uses `python scripts/run_offline_pytest.py -q`; Windows uses the offline smoke script. These are recorded CI-backed verdicts, not four independent executions or independent code reviews. No separate local execution, exact counts or per-suite logs retrieved. Later documentation commits are not the audited SHA.

## PR and human decisions

[PR #43](https://github.com/tkgo11/prism-insight-light/pull/43) read-only snapshot: open, draft=true, merged=false, mergeable=false (CONFLICTING per task; connector exposes only boolean), head `e5f3955b4f308cab9cc5b5b9cfe5a7e1aa4be47c`, base main `d0a4d420bdd199a576a447788c704053b6550067`. Candidate is a separate branch. Human must decide conflict resolution and candidate integration, obtain fresh exact-result CI, independent related and whole-repository reviews, required approvals and branch policy verification, and resolve outstanding external findings. Authoritative broker order/fill attribution, cross-channel reservations, lost-response recovery, partial/cancel/remaining reconciliation and stop activation remain unproven. PR's Nov 30 independent review found blockers; the CI checklist does not supersede that financial gate. No broker access or orders, no deployment, no merge, no changes to main or PR #43.
