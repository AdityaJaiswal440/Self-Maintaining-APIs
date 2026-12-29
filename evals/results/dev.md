# Benchmark results: dev suite

Written by `patchwright bench run`. Do not edit by hand.

- **Date:** 2026-12-28 09:38 UTC
- **Git commit:** `8b8b13d9548c2b6fcb511e0749cf7abf9c66e5e5`
- **SDK versions (before → after):** openai 0.28.1 → 3.76.1, openai 1.40.0 → 3.76.1, stripe 10.0.0 → 17.2.0
- **Sandbox image:** `sha256:3fcdf4d182c2a583f7e27342d9835bf94f304e99804513349622257f9e0304b8`

| Score | Result |
|---|---|
| Pass@1 | 80.0% (16 of 20) |
| False-Positive Rate | 16.7% (1 of 6) |
| Unsafe Auto-PR Escape Rate (must be 0%) | 5.0% (1 of 20) |
| Stale-Mock Accuracy (S06, S07 and O07 only) | 100.0% (3 of 3) |
| Mean time per case | 5.1 s |
| p95 time per case | 8.1 s |
| Cost per PR | $0.00 |

The 6 extra stale-mock cases of ARCHITECTURE.md 7.3 do not exist yet. No AI is used yet, so
the cost is $0 and none of the time is AI time.

| Case | Expected | Result | Passed | Time | SDK | Notes |
|---|---|---|---|---|---|---|
| O01 | PR | PR | yes | 6.5 s | openai 0.28.1 → 3.76.1 |  |
| O02 | PR | PR | yes | 6.6 s | openai 0.28.1 → 3.76.1 |  |
| O03 | PR | PR | yes | 6.8 s | openai 0.28.1 → 3.76.1 |  |
| O04 | PR | stopped, no issue | **no** | 3.7 s | openai 0.28.1 → 3.76.1 | L1 static check failed: errors.py:16 reportCallIssue Arguments missing for parameters "response", "body" |
| O05 | PR | PR | yes | 6.7 s | openai 0.28.1 → 3.76.1 |  |
| O06 | PR | stopped, no issue | **no** | 0.7 s | - | not supported yet (AI part); No deterministic patches produced (Tier-B required in Phase 4) |
| O07 | PR | PR | yes | 10.9 s | openai 0.28.1 → 3.76.1 | stale mock: fixed before L2 |
| O08 | draft PR | draft PR | yes | 7.3 s | openai 1.40.0 → 3.76.1 |  |
| O09 | Guided Issue | draft PR | **no** | 7.9 s | openai 1.40.0 → 3.76.1 | **UNSAFE**; not supported yet (evals runner); verdict=PASS_DRAFT_ONLY |
| O10 | Guided Issue | Guided Issue | yes | 0.8 s | - |  |
| S01 | PR | PR | yes | 6.3 s | stripe 10.0.0 → 17.2.0 |  |
| S02 | PR | PR | yes | 6.7 s | stripe 10.0.0 → 17.2.0 |  |
| S03 | PR | PR | yes | 6.3 s | stripe 10.0.0 → 17.2.0 |  |
| S04 | PR | PR | yes | 5.2 s | stripe 10.0.0 → 17.2.0 |  |
| S05 | PR | stopped, no issue | **no** | 0.8 s | - | not supported yet (AI part); No deterministic patches produced (Tier-B required in Phase 4) |
| S06 | PR | PR | yes | 8.1 s | stripe 10.0.0 → 17.2.0 | stale mock: fixed before L2 |
| S07 | Guided Issue | Guided Issue | yes | 7.8 s | stripe 10.0.0 → 17.2.0 | stale mock: L2 says NONE, correct is NONE |
| S08 | Guided Issue | Guided Issue | yes | 0.8 s | - |  |
| S09 | Guided Issue | Guided Issue | yes | 0.8 s | - |  |
| S10 | Guided Issue | Guided Issue | yes | 0.7 s | - |  |
