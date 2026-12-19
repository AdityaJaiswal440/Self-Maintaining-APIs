"""Shared builders for the verification tests."""

from pathlib import Path

from patchwright.schemas.models import ChangeSpec, FilePatch, MigrationResult, PatchPlan

RULE = {
    "rule_id": "oa-001",
    "kind": "rename_attr_path",
    "match_symbol": "openai.ChatCompletion.create",
    "new_symbol": "client.chat.completions.create",
}


def make_spec() -> ChangeSpec:
    return ChangeSpec(
        spec_id="openai-v1",
        vendor="openai",
        sdk_package="openai",
        title="t",
        severity="mandatory_breaking",
        affected_sdk_range="<1.0.0",
        target_sdk_range=">=1.0.0",
        deterministic_codemod_rule=[RULE],
    )


def make_migration(tmp_path: Path, files: tuple[str, ...] = ("chat.py",)) -> MigrationResult:
    base, patched = tmp_path / "base", tmp_path / "patched"
    base.mkdir()
    patched.mkdir()
    for name in ("a.py", "b.py", "chat.py"):
        (patched / name).write_text("")
    patches = [
        FilePatch(file=f, kind="libcst_transform", role="call_site", tier="A_deterministic")
        for f in files
    ]
    plan = PatchPlan(
        plan_id="p",
        spec_id="openai-v1",
        call_ids=["c"],
        patches=patches,
        token_budget_in=0,
        token_budget_out=0,
    )
    return MigrationResult(base_repo=base, patched_repo=patched, spec=make_spec(), plan=plan)
