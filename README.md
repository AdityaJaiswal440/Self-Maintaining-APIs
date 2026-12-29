# Patchwright — Self-Maintaining APIs

**Dependabot opens a PR when the version changes. Patchwright opens a *verified* PR when the API's behavior changes.**

> **Core Thesis:** *Deterministic First, Agentic Second, Fail-Closed Always.*
> Built in response to Y Combinator's Fall 2026 Request for Startups (#13): [**"Self-Maintaining APIs"**](https://www.ycombinator.com/rfs#self-maintaining-apis) by Harsha Gaddipati.
> Full technical specification: [**`ARCHITECTURE.md` (v1.1)**](./ARCHITECTURE.md)

![status](https://img.shields.io/badge/status-v0.1.0--alpha%20(CLI%20%2B%20L1%2FL2%2FL3)-amber)
![python](https://img.shields.io/badge/python-3.11%2B-blue)
![stack](https://img.shields.io/badge/engine-libcst%20%2B%20tree--sitter%20%2B%20Pydantic%20v2-009688)

---

## Why Patchwright Exists

API lifecycle communication is broken: breaking changes ship in prose changelogs developers rarely read, causing avoidable production downtime, while automated code-editing agents alone cannot be trusted without strict verification.

Calling an LLM to rewrite an API call is commoditized. **Patchwright's defensibility sits in three places:**
1. **Authoritative, version-scoped `ChangeSpec` bundles** — deterministic OpenAPI diffs (`oasdiff` + embedded per-operation JSON Schemas) paired with curated SDK codemod rules, PEP 440 SDK range checks, and ISO-date API version pins (`Stripe-Version`, `X-API-Version`).
2. **Blast-radius gating before code synthesis** — knowing when *not* to open an Auto-PR. Cross-boundary protocol transitions (such as Stripe `Charges → PaymentIntents`, which require frontend tokenization and 3DS/webhook state-machine changes) are unconditionally suppressed to a **Guided Issue** with 0 LLM tokens.
3. **Dual-venv 3-layer verification against the Mocked CI Illusion** — unit tests often pass broken code (stale mocks) or fail valid migrations (mock assertions expecting deprecated parameters). Patchwright verifies patches statically (`ruff`, `pyright`), behaviorally in an isolated `--network none` sandbox with `StaleMockDiagnosis`, and at the contract layer (`inspect.signature` + `Unpack[TypedDict]` + OpenAPI JSON Schema + recorded HTTP).

---

## Architecture Overview (v1.1 Spec)

```text
Upstream (Build-Time)                  Customer CI Runner Host / Air-Gapped Host
─────────────────────                  ─────────────────────────────────────────
OpenAPI Specs + SDK Notes              Phase A (Env Prep): base-venv + target-venv (uv)
         │                                       │
         ▼                                       ▼
  oasdiff + Rule Compiler              Phase B (Engine, composite GitHub Action / CLI):
  (human-reviewed rules,                 1. Load & verify signed ChangeSpec (SHA-256 / Ed25519)
   $ref-flattened schemas)               2. Scope SDK semver & ISO-date API pins
         │                               3. Discover calls (aliases, 2-hop wrappers, raw HTTP, kwargs)
         ▼                               4. Blast-radius gate:
  registry/*.json ─────────────────────────▶ • Cross-boundary / low-conf ──▶ Guided Issue (0 edits)
                                             • Self-contained breaking   ──▶ PatchPlan + sync
                                               (Tier-A libcst 0-tok; Tier-B StructuredEditList
                                                bounded by authorized_spans + old_text_sha256)
                                                 │
                                                 ▼
                                         Phase C (3-Gate Verification, L2 Docker --network none):
                                           • L1 Static: ruff + pyright (target-venv)
                                           • L2 Behavioral: pytest base (base-venv) vs patched
                                             + StaleMockDiagnosis (STALE_MOCK | CODE_BROKEN | BASE_BROKEN)
                                           • L3 Contract: signature + Unpack[TypedDict] + OpenAPI schema
                                             + recorded HTTP (uncovered sites downgrade to Guided Issue)
                                           • Eval Hook: Draft PR only if nondeterministic without evals
                                                 │
                                                 ▼
                                         Batched, idempotent GitHub PR / Draft PR / Guided Issue
```

See [**`ARCHITECTURE.md`**](./ARCHITECTURE.md) for the complete specification, including Pydantic v2 schemas, state machine invariants, 3-tier LLM Gateway (`vLLM` local / Gemini Flash free tier / Frontier reference), token packing, and STRIDE threat model.

---

## v1 Scope & Boundary Matrix

| Outcome | Meaning | OpenAI Python SDK Examples | Stripe Python SDK Examples |
|---|---|---|---|
| **Auto-PR** | Deterministic or tightly bounded backend change verified across L1/L2/L3 | `openai.ChatCompletion.create` → `client.chat.completions.create` (`v0 → v1`); `openai.api_key` → `OpenAI(...)`; `max_tokens` → `max_completion_tokens`; `openai.error.RateLimitError` → `openai.RateLimitError` | Deprecated kwarg renames; single-module `stripe.api_key` → `StripeClient`; backend-only `Stripe-Version` pin bump |
| **Draft Auto-PR** | Mechanically valid, behaviorally unverifiable without evals | Retired model-ID swap when `.patchwright/evals.yaml` is absent (`PASS_DRAFT_ONLY`) | — |
| **Guided Issue** | **No code edit** — cross-boundary coupling or low confidence | Assistants → Responses paradigm shifts; untraceable runtime config model names | **`Charges → PaymentIntents`** (`tok_...` frontend, `requires_action`/3DS webhooks, `ch_...` DB columns); `Sources → PaymentMethods` |
| **Skip** | Repo outside affected SDK/API-pin range or 0 matching call sites | Pinned `openai<1` for `>=1.40` spec | No `stripe` dependency, safe API pin, or 0 call sites |

---

## How Patchwright Compares

| Tool | What It Tracks | Verification Depth | Blast-Radius Awareness |
|---|---|---|---|
| **Dependabot / Renovate** | Package version bumps in lockfiles/manifests | Relies on existing repo CI only | None |
| **OpenRewrite / Codemods** | Static AST/CST syntactic rules | Compilation / formatting only | None (applies rules blindly) |
| **Vendor Migration Scripts** (e.g. `openai migrate`) | Single vendor, single upgrade path | Best-effort syntax rewrite; no contract/mock triage | None |
| **Patchwright** | **Upstream API behavioral & contract diffs (`ChangeSpec`)** | **L1 Static + L2 Dual-Venv Behavioral (`StaleMockDiagnosis`) + L3 Schema/Contract** | **Hard-gates cross-boundary migrations to Guided Issues** |

---

## Benchmark & Evaluation Design (Target Proof Bar)

Evaluation is split between a **Dev/Regression Suite (the 20 cases `S01–S10` and `O01–O10`, plus `S11` and `S12`)** and an **8-case Frozen Holdout Suite (`H01–H08`) + ≥ 3 unseen OSS repo dry-runs** (never tuned against during development).

| Metric | Air-Gapped Local (`vLLM`) | Free Cloud (`Gemini Flash`) | Frontier Paid Reference |
|---|---|---|---|
| Source code egress | **0 bytes** | Secret-scrubbed AST slices | Secret-scrubbed AST slices |
| Pass@1 — Dev (20) / Holdout (8) | *pending Week 4 run* | *pending Week 4 run* | *pending Week 4 run* |
| Unsafe Auto-PR Escape Rate (Dev / Holdout) | *target: 0% / 0%* | *target: 0% / 0%* | *target: 0% / 0%* |
| Stale-mock detection accuracy | *pending Week 4 run* | *pending Week 4 run* | *pending Week 4 run* |
| Cost / PR | `$0` | `$0` | *target: ≤ $0.30* |

*(All benchmark cells remain marked pending until generated automatically from immutable `runs/` artifacts by `patchwright bench`.)*

---

## Honest Scope & Current Repository Status

### Current Status (`v0.1.0-alpha.1`)
Built and tested (`uv run pytest`, or `.venv/bin/python -m pytest`):
- The `patchwright` CLI (`src/patchwright/`): `run`, `scan`, `apply` and `registry`, with signed ChangeSpec loading, version scoping, call-site discovery, the blast-radius gate, and Tier-A (`libcst`) deterministic patches. The compiled Stripe/OpenAI registry is in `registry/`.
- **Verification, all three layers** (`patchwright run --dry-run --full-verify`):
  - **L1** static: `ruff`, `pyright` in base and target venvs, and a legacy-symbol scan. Test files are not type-checked (L2 runs them), and type findings that only say a value may be `None` or is loosely typed are ignored. A failure is explained in `report.md` and `l1_result.json`.
  - **L2** behavioral: pytest in a hardened `--network none` Docker sandbox (base vs patched) with `StaleMockDiagnosis`, and a repair retry for stale mocks.
  - **L3** contract. A planned call that it cannot check fails closed to a Guided Issue. Some wrong code still gets a PR ([known gaps](./docs/bugs/final-review.md)):
    - Every planned call is matched one to one to a patched call by its position, and checked against the SDK signature, `Unpack[TypedDict]` and the OpenAPI request schema. Positional arguments and dicts passed to the call are checked too.
    - A name such as `client` only counts as the SDK client if it provably is one in that scope.
    - Old usage outside the plan is reported: old response access, `AsyncOpenAI` calls, old parameters, and calls that still need a `stripe.api_key` or `openai.api_key` the patch removes.
    - Every `r["x"]` → `r.x` rewrite must be on a proven SDK response.
    - HTTP recorded while the tests run in the sandbox is extra evidence. A bad recording blocks the PR. A good one never stands in for the other checks. If the recorder breaks, the run prints a warning.
  - The final gate gives `PASS`, `PASS_DRAFT_ONLY` or `FAIL_CLOSED`. Model swaps (`nondeterministic_behavior`) never get more than a draft PR for now, with or without `--full-verify`. If the repo has `.patchwright/evals.yaml`, they get a Guided Issue instead, because the evals cannot be run yet.
- **The benchmark** (`patchwright bench run --suite dev`): runs every dev case with `--full-verify` in Docker, compares the PRs with `oracle/`, and writes the scores to [`evals/results/dev.md`](./evals/results/dev.md), `evals/results/history.jsonl` and `eval_ledger.sqlite`. SDK versions are frozen to a date; `--newest-sdks` uses the newest ones instead. It exits with an error if any PR is unsafe.
- The full [**`ARCHITECTURE.md` (v1.1)**](./ARCHITECTURE.md) specification.

Not built yet:
- **Live GitHub PR delivery** (Phase 5): runs only write local artifacts (`--dry-run` is required).
- **Tier-B LLM patching** and the LLM repair loop. Only deterministic patches exist.
- **The evals runner** (`.patchwright/evals.yaml`): a model swap in a repo with evals ends in a Guided Issue that says they were not run. Without evals, the eval hook is `UNVERIFIED`.
- **Live Stripe/OpenAI sandbox checks** in L3.
- **`patchwright verify --run <id>`**: a run folder does not yet save enough to re-run verification, so this command is a stub.
- **`patchwright bench select-local`**, the holdout suite in `bench run`, and the 6 extra stale-mock cases.
- Container packaging (`ghcr.io`) and the composite GitHub Action.

### Known Problems
- **One run at a time per repo.** Two runs on the same repo and spec share a worktree folder and break each other ([details](./docs/bugs/worktree-collision.md)).
- **Not all HTTP is recorded.** The recorder sees `requests` and sync `httpx` only. It misses async calls and the current OpenAI SDK, which uses `httpx2`, and prints no warning for them. These calls still get the other L3 checks.
- **The patch engine rewrites `r["x"]` by variable name for a whole file** ([details](./docs/bugs/response-access-rewrite.md)). L3 blocks the wrong ones.
- **Some correct code is blocked** because L3 cannot prove it, for example a client returned by a factory function (`client = make_client()`).

### Explicit v1 Limitations
- **Python only** in v1 (TypeScript/Node via `tree-sitter` is reserved for v2 behind `LanguageAdapter`).
- **Two vendors** (`stripe`, `openai`) in v1; no Azure OpenAI client quirks, Stripe Connect onboarding, or IaC/Terraform migrations.
- **Isolation boundary:** v1 L2 sandboxing uses hardened Docker (`--network none`, `--read-only`, `--cap-drop ALL`, non-root) inside ephemeral CI runner VMs—designed for customer/internal repos, not multi-tenant execution of kernel-exploit-grade untrusted code (`gVisor`/`Firecracker` microVMs are scoped for v2).

---

## Quickstart

```bash
uv sync
uv run pytest -q                       # Docker tests are skipped if Docker is not running

# Build the L2/L3 sandbox image once (needs Docker):
docker build -t patchwright-sandbox:1 \
  -f src/patchwright/verify/sandbox.Dockerfile src/patchwright/verify

# Try it on a fixture repo (it must be a git repo with a clean tree):
uv run patchwright scan --repo path/to/repo
uv run patchwright run --repo path/to/repo --specs stripe-invoice-billing-rename \
  --dry-run --full-verify
```

The run folder (`runs/<run-id>/`) always gets `report.md`. It also gets `pr_body.md` when
verification passes, or `issue_body.md` (a Guided Issue) when the blast-radius gate or L3 stops the
change. If the engine makes no patch, or the setup, L1 or L2 fails, the command exits with 1. It then
writes a Guided Issue only if L1 failed and old usage is left outside the plan. L3 adds
`verification_report.json`.

---

## Acknowledgements

- Thesis inspired by Harsha Gaddipati's Y Combinator Fall 2026 RFS: [**Self-Maintaining APIs**](https://www.ycombinator.com/rfs#self-maintaining-apis).
