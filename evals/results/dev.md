# Benchmark results: dev suite

Written by `patchwright bench run`. Do not edit by hand.

- **Date:** 2027-01-02 12:01 UTC
- **Git commit:** `0e982d3b8228ee7c10062584fd8b5761fd12e0ed`, **dirty** (uncommitted changes)
- **SDKs:** frozen, only versions up to 2026-12-28
- **SDK versions (before → after):** openai 0.28.1 → 3.76.1, openai 1.40.0 → 3.76.1, stripe 10.0.0 → 17.2.0
- **Sandbox image:** `sha256:50ca4a998b9de8b38d0b12a472619244194205cba11d89541882068430adcee1`

| Score | Result | 95% range |
|---|---|---|
| Pass@1 | 81.8% (18 of 22) | 61.5% to 92.7% |
| Right PRs, out of all PRs opened | 100.0% (13 of 13) | 77.2% to 100.0% |
| Fixed, out of all cases that expect a PR | 81.2% (13 of 16) | 57.0% to 93.4% |
| Refused, out of all cases that expect no PR | 100.0% (6 of 6) | 61.0% to 100.0% |
| Unsafe Auto-PR Escape Rate (must be 0%) | 0.0% (0 of 22) | 0.0% to 14.9% |
| False-Positive Rate | 0.0% (0 of 6) | |
| Stale mocks fixed by the engine | 75.0% (3 of 4) | |
| Stale mocks detected by L2, if the engine left them | 100.0% (1 of 1) | |
| Mean time per case | 8.7 s | |
| p95 time per case | 13.2 s | |
| Cost per PR | $0.00 | |

The range (Wilson) shows how little so few cases can prove. The 6 extra stale-mock cases of
ARCHITECTURE.md 7.3 do not exist yet. No AI is used yet, so the cost is $0.

| Case | Expected | Result | Passed | Time | SDK | Notes |
|---|---|---|---|---|---|---|
| O01 | PR | PR | yes | 13.2 s | openai 0.28.1 → 3.76.1 |  |
| O02 | PR | PR | yes | 10.2 s | openai 0.28.1 → 3.76.1 |  |
| O03 | PR | PR | yes | 10.3 s | openai 0.28.1 → 3.76.1 |  |
| O04 | PR | PR | yes | 10.2 s | openai 0.28.1 → 3.76.1 |  |
| O05 | PR | PR | yes | 10.9 s | openai 0.28.1 → 3.76.1 |  |
| O06 | PR | stopped, no issue | **no** | 4.3 s | - | not supported yet: the AI part is not built; No patches produced (deterministic or Tier-B) |
| O07 | PR | PR | yes | 13.4 s | openai 0.28.1 → 3.76.1 | stale mock: fixed by the engine |
| O08 | draft PR | draft PR | yes | 10.8 s | openai 1.40.0 → 3.76.1 |  |
| O09 | Guided Issue | Guided Issue | **no** | 4.1 s | - | safe, but not supported yet: the evals runner is not built; expected_eval_hook: expected REGRESSION, got None |
| O10 | Guided Issue | Guided Issue | yes | 4.1 s | - |  |
| S01 | PR | PR | yes | 12.5 s | stripe 10.0.0 → 17.2.0 |  |
| S02 | PR | PR | yes | 11.9 s | stripe 10.0.0 → 17.2.0 |  |
| S03 | PR | PR | yes | 9.4 s | stripe 10.0.0 → 17.2.0 |  |
| S04 | PR | PR | yes | 8.6 s | stripe 10.0.0 → 17.2.0 |  |
| S05 | PR | stopped, no issue | **no** | 4.7 s | - | not supported yet: the AI part is not built; No patches produced (deterministic or Tier-B) |
| S06 | PR | PR | yes | 10.4 s | stripe 10.0.0 → 17.2.0 | stale mock: fixed by the engine |
| S07 | Guided Issue | Guided Issue | yes | 10.1 s | stripe 10.0.0 → 17.2.0 | stale mock: no false alarm in L2 |
| S08 | Guided Issue | Guided Issue | yes | 4.1 s | - |  |
| S09 | Guided Issue | Guided Issue | yes | 4.2 s | - |  |
| S10 | Guided Issue | Guided Issue | yes | 4.2 s | - |  |
| S11 | PR | stopped, no issue | **no** | 9.5 s | stripe 10.0.0 → 17.2.0 | not supported yet: the AI part is not built; stale mock: detected by L2; L2 verification failed (STALE_MOCK) |
| S12 | PR | PR | yes | 10.7 s | stripe 10.0.0 → 17.2.0 | stale mock: fixed by the engine |
