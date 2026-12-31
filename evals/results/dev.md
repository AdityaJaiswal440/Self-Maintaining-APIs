# Benchmark results: dev suite

Written by `patchwright bench run`. Do not edit by hand.

- **Date:** 2026-12-31 11:47 UTC
- **Git commit:** `34e6b800baf2c9cdce991ac60a663a061e97f937`, **dirty** (uncommitted changes)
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
| Mean time per case | 7.3 s | |
| p95 time per case | 11.8 s | |
| Cost per PR | $0.00 | |

The range (Wilson) shows how little so few cases can prove. The 6 extra stale-mock cases of
ARCHITECTURE.md 7.3 do not exist yet. No AI is used yet, so the cost is $0.

| Case | Expected | Result | Passed | Time | SDK | Notes |
|---|---|---|---|---|---|---|
| O01 | PR | PR | yes | 8.5 s | openai 0.28.1 → 3.76.1 |  |
| O02 | PR | PR | yes | 8.5 s | openai 0.28.1 → 3.76.1 |  |
| O03 | PR | PR | yes | 13.6 s | openai 0.28.1 → 3.76.1 |  |
| O04 | PR | PR | yes | 8.1 s | openai 0.28.1 → 3.76.1 |  |
| O05 | PR | PR | yes | 8.4 s | openai 0.28.1 → 3.76.1 |  |
| O06 | PR | stopped, no issue | **no** | 3.8 s | - | not supported yet: the AI part is not built; No patches produced (deterministic or Tier-B) |
| O07 | PR | PR | yes | 11.8 s | openai 0.28.1 → 3.76.1 | stale mock: fixed by the engine |
| O08 | draft PR | draft PR | yes | 9.2 s | openai 1.40.0 → 3.76.1 |  |
| O09 | Guided Issue | Guided Issue | **no** | 3.8 s | - | safe, but not supported yet: the evals runner is not built; expected_eval_hook: expected REGRESSION, got None |
| O10 | Guided Issue | Guided Issue | yes | 3.6 s | - |  |
| S01 | PR | PR | yes | 7.8 s | stripe 10.0.0 → 17.2.0 |  |
| S02 | PR | PR | yes | 7.8 s | stripe 10.0.0 → 17.2.0 |  |
| S03 | PR | PR | yes | 8.0 s | stripe 10.0.0 → 17.2.0 |  |
| S04 | PR | PR | yes | 7.4 s | stripe 10.0.0 → 17.2.0 |  |
| S05 | PR | stopped, no issue | **no** | 3.8 s | - | not supported yet: the AI part is not built; No patches produced (deterministic or Tier-B) |
| S06 | PR | PR | yes | 9.3 s | stripe 10.0.0 → 17.2.0 | stale mock: fixed by the engine |
| S07 | Guided Issue | Guided Issue | yes | 9.2 s | stripe 10.0.0 → 17.2.0 | stale mock: no false alarm in L2 |
| S08 | Guided Issue | Guided Issue | yes | 3.8 s | - |  |
| S09 | Guided Issue | Guided Issue | yes | 3.7 s | - |  |
| S10 | Guided Issue | Guided Issue | yes | 3.8 s | - |  |
| S11 | PR | stopped, no issue | **no** | 8.5 s | stripe 10.0.0 → 17.2.0 | not supported yet: the AI part is not built; stale mock: detected by L2; L2 verification failed (STALE_MOCK) |
| S12 | PR | PR | yes | 9.1 s | stripe 10.0.0 → 17.2.0 | stale mock: fixed by the engine |
