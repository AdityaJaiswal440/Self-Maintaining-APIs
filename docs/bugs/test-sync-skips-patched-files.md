# The mock sync skips test files that the engine has already patched

**Where:** `apply_proactive_test_sync` in `src/patchwright/patch/sync.py`, line 183
(`rel in existing_patch_files`).

**Status:** fixed on `fix/l2-mock-repair` in `apply_proactive_test_sync` (`src/patchwright/patch/sync.py`).
Previously `sync.py` skipped files in `existing_patch_files`, which dev case S12 exposed.

## What goes wrong

A test file can need two changes:

1. It calls the SDK directly, so the engine patches it like any other file.
2. It also checks a mock with an old name, for example `assert_called_with(source=...)`.

After the first change the file is in the plan. The sync skips every file in the plan, so the mock
check keeps the old name and the test fails after the migration.

## Effect

| Command | Result |
|---|---|
| `run --full-verify` | right: L2 finds the stale mock and repairs it, and `run` puts the repair into the pull request |
| `run` without `--full-verify`, and `apply` | wrong: L2 does not run, so the diff still contains the stale mock |

Before the branch `fix/l2-mock-repair`, `run --full-verify` was wrong too. The pull request said
`STALE_MOCK_RESOLVED`, but the repair was missing.

## Suggestion

Do not skip these files. Run the sync on the text that the engine has already patched, and put both
changes into one patch for the file. L3 needs one diff per file to find the calls again.
