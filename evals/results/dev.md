# Benchmark results: dev suite

Written by `patchwright bench run`. Do not edit by hand.

- **Date:** 2026-12-29 12:30 UTC
- **Git commit:** `1cbf452a533df70126651cdf5bde2329a97a4c4e`
- **SDKs:** frozen, only versions up to 2026-12-28
- **SDK versions (before → after):** openai 0.28.1 → 3.76.1, openai 1.40.0 → 3.76.1, stripe 10.0.0 → 17.2.0
- **Sandbox image:** `sha256:50ca4a998b9de8b38d0b12a472619244194205cba11d89541882068430adcee1`

| Score | Result | 95% range |
|---|---|---|
| Pass@1 | 77.3% (17 of 22) | 56.6% to 89.9% |
| Right PRs, out of all PRs opened | 100.0% (12 of 12) | 75.7% to 100.0% |
| Fixed, out of all cases that expect a PR | 75.0% (12 of 16) | 50.5% to 89.8% |
| Refused, out of all cases that expect no PR | 100.0% (6 of 6) | 61.0% to 100.0% |
| Unsafe Auto-PR Escape Rate (must be 0%) | 0.0% (0 of 22) | 0.0% to 14.9% |
| False-Positive Rate | 0.0% (0 of 6) | |
| Stale mocks fixed by the engine | 75.0% (3 of 4) | |
| Stale mocks detected by L2, if the engine left them | 100.0% (1 of 1) | |
| Mean time per case | 4.5 s | |
| p95 time per case | 7.5 s | |
| Cost per PR | $0.00 | |

The range (Wilson) shows how little so few cases can prove. The 6 extra stale-mock cases of
ARCHITECTURE.md 7.3 do not exist yet. No AI is used yet, so the cost is $0.

| Case | Expected | Result | Passed | Time | SDK | Notes |
|---|---|---|---|---|---|---|
| O01 | PR | PR | yes | 5.8 s | openai 0.28.1 → 3.76.1 |  |
| O02 | PR | PR | yes | 5.7 s | openai 0.28.1 → 3.76.1 |  |
| O03 | PR | PR | yes | 5.8 s | openai 0.28.1 → 3.76.1 |  |
| O04 | PR | stopped, no issue | **no** | 4.3 s | openai 0.28.1 → 3.76.1 | L1 static check failed: errors.py:16 reportCallIssue Arguments missing for parameters "response", "body" |
| O05 | PR | PR | yes | 6.1 s | openai 0.28.1 → 3.76.1 |  |
| O06 | PR | stopped, no issue | **no** | 0.8 s | - | not supported yet: the AI part is not built; No deterministic patches produced (Tier-B required in Phase 4) |
| O07 | PR | PR | yes | 9.6 s | openai 0.28.1 → 3.76.1 | stale mock: fixed by the engine |
| O08 | draft PR | draft PR | yes | 7.5 s | openai 1.40.0 → 3.76.1 |  |
| O09 | Guided Issue | Guided Issue | **no** | 0.7 s | - | safe, but not supported yet: the evals runner is not built; expected_eval_hook: expected REGRESSION, got None |
| O10 | Guided Issue | Guided Issue | yes | 0.7 s | - |  |
| S01 | PR | PR | yes | 5.9 s | stripe 10.0.0 → 17.2.0 |  |
| S02 | PR | PR | yes | 5.9 s | stripe 10.0.0 → 17.2.0 |  |
| S03 | PR | PR | yes | 5.6 s | stripe 10.0.0 → 17.2.0 |  |
| S04 | PR | PR | yes | 5.5 s | stripe 10.0.0 → 17.2.0 |  |
| S05 | PR | stopped, no issue | **no** | 0.7 s | - | not supported yet: the AI part is not built; No deterministic patches produced (Tier-B required in Phase 4) |
| S06 | PR | PR | yes | 7.0 s | stripe 10.0.0 → 17.2.0 | stale mock: fixed by the engine |
| S07 | Guided Issue | Guided Issue | yes | 6.9 s | stripe 10.0.0 → 17.2.0 | stale mock: no false alarm in L2 |
| S08 | Guided Issue | Guided Issue | yes | 0.7 s | - |  |
| S09 | Guided Issue | Guided Issue | yes | 0.7 s | - |  |
| S10 | Guided Issue | Guided Issue | yes | 0.7 s | - |  |
| S11 | PR | stopped, no issue | **no** | 5.7 s | stripe 10.0.0 → 17.2.0 | not supported yet: the AI part is not built; stale mock: detected by L2; L2 verification failed (STALE_MOCK) |
| S12 | PR | PR | yes | 6.9 s | stripe 10.0.0 → 17.2.0 | stale mock: fixed by the engine |
