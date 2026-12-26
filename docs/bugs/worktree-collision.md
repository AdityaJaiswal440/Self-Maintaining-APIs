# Bug: two runs on the same repo and spec share one worktree folder

**Where:** `worktree_session()` in `src/patchwright/delivery/git_ops.py`

**Status:** fixed on `feature/l3-hardening` via a non-blocking per-repo/spec worktree lock (`fcntl.flock`) in `worktree_session()` so concurrent runs fail fast with `GitDeliveryError` instead of deleting each other's worktree.

## What goes wrong

The worktree path is always `<repo>/.patchwright/wt/<spec_id>` and the branch is always
`self-maintain/<vendor>/<spec_id>`. Nothing in either name belongs to one run. If two runs overlap:

- The second run finds the folder, assumes it is left over, and deletes it while the first run is
  still using it (`if wt_path.exists(): git worktree remove --force`).
- When the first run ends, its cleanup deletes the folder the second run is now using.

Verification then reads files that are missing or not the ones the run patched. In our tests this
ended in a crash, a false L2 failure or a wrong Guided Issue. We have not seen a wrong PASS, but
nothing rules it out if the two runs start from different commits.

## Steps to reproduce

Run from the Patchwright folder, with Docker running and the `patchwright-sandbox:1` image built.

```bash
T=$(mktemp -d); SPEC=$(cat evals/fixtures/dev/S06/spec_id)
cp -R evals/fixtures/dev/S06/repo "$T/repo"
echo ".patchwright/" > "$T/repo/.gitignore"
git -C "$T/repo" init -q -b main
git -C "$T/repo" add .
git -C "$T/repo" -c user.name=t -c user.email=t@example.com commit -qm base

run() { .venv/bin/patchwright run --repo "$T/repo" --registry registry/index.json \
  --specs "$SPEC" --dry-run --full-verify --runs-dir "$T/runs$1"; }

# Case A: the second run starts while the first is verifying
run 1 & sleep 4; run 2; wait
```

**Expected:** both runs say `Full dry-run verified (PASS)`. Each does when it runs alone.

**Actual:** run 1 says PASS and run 2 fails, although the migration is fine. Run 1 deleted run 2's
worktree. How run 2 fails depends on what it was doing at that moment. We saw:

- It stops at L2 and prints nothing. `runs2/*/state.jsonl` ends with `L2 verification failed`.
- `L3 blocked Auto-PR; Guided Issue written to ...`, with the reason `The plan's diff does not fit
  payments.py in exactly one place`.
- `GitDeliveryError: git worktree add failed: Preparing worktree (resetting branch ...)`.

It failed every time we tried. The timing depends on the machine, so change the `sleep` if both
runs pass.

```bash
# Case B: both start at the same moment
run 3 & run 4; wait
```

**Actual:** one run crashes with `GitDeliveryError: git worktree add failed`, followed by
`cannot lock ref 'refs/heads/self-maintain/stripe/...'` or `cannot force update the branch`. We
have also seen `Unified diff apply failed ... cannot change to '.../.patchwright/wt/<spec_id>'`.

Without the `.gitignore` line, case A usually stops earlier with `Working tree is dirty`, because
the first run's worktree shows up as an untracked folder. That hides the bug but does not fix it.

## Possible fixes

- Put the run id in the folder name and in the temporary branch name, or
- take a lock per repo and spec, and stop the second run with a clear message.

A leftover folder should only be deleted if no other run is using it.

## Workaround

Start only one run at a time per repo.
