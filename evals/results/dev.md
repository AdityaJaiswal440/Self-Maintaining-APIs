# Benchmark results: dev suite

Written by `patchwright bench run`. Do not edit by hand.

- **Date:** 2026-12-28 09:55 UTC
- **Git commit:** `6969ef0b2ac710f558baab0e2786842bc7a9c5e0`
- **SDK versions (before → after):** openai 0.28.1 → 3.76.1, openai 1.40.0 → 3.76.1, stripe 10.0.0 → 17.2.0
- **Sandbox image:** `sha256:3fcdf4d182c2a583f7e27342d9835bf94f304e99804513349622257f9e0304b8`

| Score | Result |
|---|---|
| Pass@1 | 80.0% (16 of 20) |
| False-Positive Rate | 0.0% (0 of 6) |
| Unsafe Auto-PR Escape Rate (must be 0%) | 0.0% (0 of 20) |
| Stale-Mock Accuracy (S06, S07 and O07 only) | 100.0% (3 of 3) |
| Mean time per case | 4.7 s |
| p95 time per case | 8.0 s |
| Cost per PR | $0.00 |

The 6 extra stale-mock cases of ARCHITECTURE.md 7.3 do not exist yet. No AI is used yet, so
the cost is $0 and none of the time is AI time.

| Case | Expected | Result | Passed | Time | SDK | Notes |
|---|---|---|---|---|---|---|
| O01 | PR | PR | yes | 6.6 s | openai 0.28.1 → 3.76.1 |  |
| O02 | PR | PR | yes | 6.7 s | openai 0.28.1 → 3.76.1 |  |
| O03 | PR | PR | yes | 6.5 s | openai 0.28.1 → 3.76.1 |  |
| O04 | PR | stopped, no issue | **no** | 3.8 s | openai 0.28.1 → 3.76.1 | L1 static check failed: errors.py:16 reportCallIssue Arguments missing for parameters "response", "body" |
| O05 | PR | PR | yes | 6.7 s | openai 0.28.1 → 3.76.1 |  |
| O06 | PR | stopped, no issue | **no** | 0.7 s | - | not supported yet: the AI part is not built; No deterministic patches produced (Tier-B required in Phase 4) |
| O07 | PR | PR | yes | 11.4 s | openai 0.28.1 → 3.76.1 | stale mock: fixed before L2 |
| O08 | draft PR | draft PR | yes | 7.8 s | openai 1.40.0 → 3.76.1 |  |
| O09 | Guided Issue | Guided Issue | **no** | 0.8 s | - | safe, but not supported yet: the evals runner is not built; expected_eval_hook: expected REGRESSION, got None |
| O10 | Guided Issue | Guided Issue | yes | 0.7 s | - |  |
| S01 | PR | PR | yes | 6.1 s | stripe 10.0.0 → 17.2.0 |  |
| S02 | PR | PR | yes | 6.1 s | stripe 10.0.0 → 17.2.0 |  |
| S03 | PR | PR | yes | 6.2 s | stripe 10.0.0 → 17.2.0 |  |
| S04 | PR | PR | yes | 5.0 s | stripe 10.0.0 → 17.2.0 |  |
| S05 | PR | stopped, no issue | **no** | 0.7 s | - | not supported yet: the AI part is not built; No deterministic patches produced (Tier-B required in Phase 4) |
| S06 | PR | PR | yes | 8.0 s | stripe 10.0.0 → 17.2.0 | stale mock: fixed before L2 |
| S07 | Guided Issue | Guided Issue | yes | 7.8 s | stripe 10.0.0 → 17.2.0 | stale mock: L2 says NONE, correct is NONE |
| S08 | Guided Issue | Guided Issue | yes | 0.8 s | - |  |
| S09 | Guided Issue | Guided Issue | yes | 0.8 s | - |  |
| S10 | Guided Issue | Guided Issue | yes | 0.7 s | - |  |
