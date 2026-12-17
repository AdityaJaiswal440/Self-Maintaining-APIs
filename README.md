# Self-Maintaining APIs

**A neutral, verification-first API maintenance system that turns upstream vendor API changes into version-scoped, blast-radius-gated, multi-layer-verified Pull Requests — before production integrations break.**

> Built in response to Y Combinator's Fall 2026 Request for Startups: [**"Self-Maintaining APIs"**](https://www.ycombinator.com/rfs#self-maintaining-apis) by Harsha Gaddipati.

![status](https://img.shields.io/badge/status-active%20development-amber)
![python](https://img.shields.io/badge/python-3.12%2B-blue)
![stack](https://img.shields.io/badge/stack-FastAPI%20%2B%20Pydantic-009688)

---

## Why This Exists

Across API ecosystems, lifecycle communication between upstream providers and downstream consumers is broken:
- Breaking changes ship with minimal visibility, and changelogs rarely get read until production breaks.
- Useful capabilities launch quietly and go un-adopted.
- At enterprise scale (e.g., AWS), unnoticed external API and package changes account for significant avoidable service downtime.

Agentic coding tools normalized automated PR workflows, proving codebase write-access is no longer the primary blocker. **The missing layer is accuracy, blast-radius judgment, and contract-level verification** connecting upstream API diffs to downstream customer repositories.

---

## Distribution Architecture: Hybrid Model (Model C)

Pure vendor bots create adoption friction and incentive misalignment; pure third-party scrapers suffer from fragile changelog parsing. This project targets a **Hybrid Architecture (Model C)**:

| Dimension | Model A: Per-Provider Bot | Model B: Neutral Scraper | **Model C: Hybrid (Target)** |
|---|---|---|---|
| **Mechanism** | Vendor-owned bot per API | Single neutral bot scraping docs | **Neutral customer-side runtime + Vendor-published `ChangeSpec` registry** |
| **Upstream Accuracy** | High | Low / fragile | **High** (authoritative OpenAPI/SDK diffs) |
| **Adoption & Trust** | Low (10+ write-access bots) | High (single integration) | **High** (single CI/App integration + zero external code retention) |
| **Incentive Alignment** | Skewed toward aggressive deprecations | Aligned with customer uptime | **Aligned with both stability and safe migration velocity** |

---

## Core System Architecture (6 Subsystems)

Moving beyond a naive single-file LLM wrapper requires six deterministic and agentic subsystems:

```text
  Upstream Specs (OpenAPI / SDK Diffs / Sunset Headers)
                         │
                         ▼
  ┌──────────────────────────────────────────────────────┐
  │ 1. Normalized ChangeSpec Contract                    │
  │    Symbol/endpoint deltas, semver & pinned-version   │
  │    bounds, mandatory_breaking vs. optional_feature   │
  └──────────────────────┬───────────────────────────────┘
                         ▼
  ┌──────────────────────────────────────────────────────┐
  │ 2. Context-Aware Usage & Version Discovery           │
  │    Cross-file wrappers, aliases, raw HTTP, lockfiles │
  │    & pinned API-version headers (avoid false alarms) │
  └──────────────────────┬───────────────────────────────┘
                         ▼
  ┌──────────────────────────────────────────────────────┐
  │ 3. Blast-Radius Classifier                           │
  │    • Deterministic delta ──▶ Batched Auto-PR         │
  │    • Cross-boundary/protocol shift ──▶ Guided Issue  │
  └──────────────────────┬───────────────────────────────┘
                         ▼
  ┌──────────────────────────────────────────────────────┐
  │ 4. Semantic Patch Synthesis                          │
  │    CST/AST diff-scoped edits + coordinated updates   │
  │    across wrappers, types, and test fixtures         │
  └──────────────────────┬───────────────────────────────┘
                         ▼
  ┌──────────────────────────────────────────────────────┐
  │ 5. Multi-Layer Verification Pipeline (Core Moat)     │
  │    Gate 1: Static (AST, linter, mypy/pyright/tsc)    │
  │    Gate 2: Behavioral (CI tests + stale-mock triage) │
  │    Gate 3: Contract / Sandbox (OpenAPI / replay)     │
  └──────────────────────┬───────────────────────────────┘
                         ▼
  ┌──────────────────────────────────────────────────────┐
  │ 6. Security, Privacy & Delivery Hygiene              │
  │    Customer-side CI / ZDR execution, 1 coherent PR   │
  │    per logical migration, passive feature digests    │
  └──────────────────────────────────────────────────────┘
```

### Engineering Safeguards Against Production Failure Modes

- **The "Mocked CI" Illusion:** Test suites often mock external APIs using static fixtures from the *old* contract. Verification must distinguish true logic regressions from stale mock assertions (e.g., mocks expecting a removed `source=` parameter) and cross-check serialized payloads against updated OpenAPI schemas or vendor sandboxes.
- **Cross-Boundary Migration Gating:** Backend-only rewriting fails for protocol-level transitions (e.g., Stripe `Charges → PaymentIntents`, which requires frontend tokenization changes and webhook `requires_action` / 3DS handling). High blast-radius changes suppress auto-PRs and open a **Guided Migration Issue / Draft** with full call-site traces instead.
- **Anti-Fatigue PR Hygiene:** Outage-preventing breaking changes trigger batched auto-PRs (one coherent PR per logical migration, never one PR per call site); non-breaking feature launches are separated into opt-in digests.
- **LLM Wedge Paradox:** Deterministic updates like retired model IDs or parameter renames are safe auto-PR candidates, while behavior-altering model swaps require task-level eval gates.

---

## Current Repository Status

> **Current stage:** Clean project scaffold initialized from scratch (`v0.1.0`). Core typed schemas, FastAPI entrypoint, configuration loader, and pipeline stage interfaces are in place; subsystem implementations are being built iteratively.

### Project Structure

```text
Self-Maintaining-APIs/
├── backend/
│   ├── __init__.py
│   ├── app.py               # FastAPI service (/health, /)
│   ├── config.py            # Environment & runtime settings
│   └── pipeline/
│       ├── __init__.py
│       ├── models.py        # Pydantic schemas (ChangelogEntry, ChangeRecord, CallSite, PatchPlan, PullRequestResult)
│       ├── detect.py        # Stage 1 interface: ChangeSpec / changelog extraction
│       ├── scan.py          # Stage 2 interface: AST & codebase impact analysis
│       ├── fix.py           # Stage 3 interface: Semantic patch synthesis
│       └── ship.py          # Stage 4 interface: Verification & PR automation
├── frontend/
│   └── index.html           # Dashboard UI placeholder
├── tests/
│   └── test_pipeline.py     # Scaffold unit tests
├── .env.example
├── .gitignore
├── requirements.txt
└── README.md
```

---

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env

uvicorn backend.app:app --reload
```

Run tests:

```bash
pytest
```

---

## Roadmap

- [ ] **ChangeSpec & Diff Engine:** Authoritative OpenAPI/SDK diff normalization with semver and pinned API-version applicability bounds.
- [ ] **Cross-File Python Discovery:** Resolve import aliases, internal service wrappers, raw HTTP clients, lockfiles, and pinned version headers.
- [ ] **Blast-Radius Router:** Deterministic classification separating Auto-PR migrations from Guided Migration Issues.
- [ ] **CST-Scoped Semantic Patcher:** Multi-file diff synthesis preserving comments, docstrings, and formatting alongside test fixture updates.
- [ ] **3-Gate Verification Runner:** Static checks (`ruff` / `mypy`), `pytest` with stale-mock detection, and OpenAPI/sandbox payload contract validation.
- [ ] **CI / GitHub App Delivery:** Batched PR generation with attached verification logs and zero external source-code retention.

---

## Acknowledgements

- Thesis inspired by Harsha Gaddipati's Y Combinator RFS: [**Self-Maintaining APIs**](https://www.ycombinator.com/rfs#self-maintaining-apis).
