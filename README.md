# Self-Maintaining APIs

An automated API-maintenance pipeline built from scratch that monitors vendor API changes (changelogs / specs), locates affected call sites across a codebase, generates minimal verified patches, and opens pull requests before integrations break in production.

## Planned Architecture

The pipeline is structured into four modular stages:

1. **Detect (`backend/pipeline/detect.py`)** — Ingest vendor changelogs or OpenAPI diffs and extract structured change records (`ChangeRecord`).
2. **Scan (`backend/pipeline/scan.py`)** — Recursively analyze target repositories via AST/pattern matching to locate affected call sites (`CallSite`).
3. **Fix (`backend/pipeline/fix.py`)** — Generate targeted minimal patches (`PatchPlan`) and unified diffs without rewriting unrelated code.
4. **Ship (`backend/pipeline/ship.py`)** — Apply patches safely, validate checks, and open pull requests (`PullRequestResult`).

## Project Structure

```text
Self-Maintaining-APIs/
├── backend/
│   ├── __init__.py
│   ├── app.py               # FastAPI entrypoint
│   ├── config.py            # Environment & settings loader
│   └── pipeline/
│       ├── __init__.py
│       ├── models.py        # Typed schemas shared across stages
│       ├── detect.py        # Stage 1: Change detection
│       ├── scan.py          # Stage 2: Codebase impact analysis
│       ├── fix.py           # Stage 3: Patch generation
│       └── ship.py          # Stage 4: Git / PR automation
├── frontend/
│   └── index.html           # Pipeline dashboard UI (WIP)
├── tests/
│   └── test_pipeline.py     # Unit tests
├── .env.example
├── .gitignore
├── requirements.txt
└── README.md
```

## Quickstart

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

## Acknowledgements

- Inspired by Y Combinator's RFS on [Self-Maintaining APIs](https://www.ycombinator.com/rfs#self-maintaining-apis).
