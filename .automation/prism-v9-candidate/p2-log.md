# PHASE 2 — UPSTREAM COMPARE / OFFLINE REPAIR

PHASE 1 CLOSED 2026-12-09 (ci-verification-log.md 10 rows; last run 47755674443). Baseline 2026-12-10: candidate head 7e20ad6; upstream head e5f3955; head Tests 48259235809 success (Linux 3915 passed, Windows 247 passed); divergence 22 commits / 10 files, all inside .automation/prism-v9-candidate/**, tests/test_*, requirements.txt.

| unit | result | evidence | date |
| --- | --- | --- | --- |
| U-001 | RESOLVED_BY_PIN | telemetry-compat-005: run 47386768250 (110 failures) fixed by 575ce27; requirements.txt caps opentelemetry-api and opentelemetry-sdk >=1.45.3,<1.46.0; baseline 7e20ad6 Tests 48259235809 success; retain cap until FastAPI stops calling pre-1.46 logger API positionally (provided baseline evidence). | 2026-12-10 |
| U-002 | NODE-CI-RECORDED | Provided baseline evidence: 7e20ad6 Tests run 48259235809 success (Linux 3915 passed, Windows 247 passed); tests/test_candidate_node_regressions.py ran replay and checkpoint-tree suites; Node suite not run notes on items 003, 004 and 007-012 superseded. | 2026-12-11 |
| U-003 | PARITY-OK | queue.json blob e1dec5124554f7679cc544efd35ab05bc06fdb8a: all 12 checkpoints list only 6 unique paths under .automation/prism-v9-candidate/, tests/, or requirements.txt; upstream e5f3955 matches queue; queue scope only, actual full diff not independently rechecked. | 2026-12-11 |
| U-004 | ENGINE-SPEC-REPOINTED | 1aa0dd3e86af1ccd56258c8a65afdfc73f3f4725: evidence-artifact.mjs repointed engine-tests-v1 from absent maintenance-engine suite to tests/replay.test.mjs (blob 46397657a921a34fd6ab986f485dff24acb93ca1); all 11 actual test names in source order; validator rules unchanged; CI not yet verified. | 2026-12-11 |
