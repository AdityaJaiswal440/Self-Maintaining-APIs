"""Unit tests for Tier-B context packer and 5 mandatory guardrails."""

from __future__ import annotations

import json
from pathlib import Path

from patchwright.patch.context_packer import line_slice_text, pack_tier_b_context, sha256_text
from patchwright.patch.tier_b_llm import validate_structured_edits
from patchwright.registry.loader import load_specs_from_registry
from patchwright.schemas.models import (
    AuthorizedSpan,
    CallSiteEvidence,
    PatchPlan,
    PatchRole,
    Span,
    StructuredEdit,
)


def _sample_file(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    src = (
        "def helper():\n"
        "    return 1\n\n"
        "def migrate_me(x):\n"
        "    return x + 1\n"
    )
    (repo / "app.py").write_text(src, encoding="utf-8")
    slice_4_5 = line_slice_text(src, 4, 5)
    return repo, src, sha256_text(slice_4_5)


def test_validate_structured_edits_accepts_valid_and_rejects_all_five_gates(tmp_path: Path) -> None:
    repo, _src, valid_sha = _sample_file(tmp_path)
    rejected_dir = tmp_path / "runs" / "r1" / "rejected_patches"
    auth = [
        AuthorizedSpan(
            file="app.py",
            start_line=4,
            end_line=5,
            role=PatchRole.CALL_SITE,
            source_reason="test",
        )
    ]

    # Gate 1: hash mismatch
    bad_hash = StructuredEdit(
        file="app.py",
        start_line=4,
        end_line=5,
        old_text_sha256="0" * 64,
        new_text="def migrate_me(x):\n    return x + 2\n",
        reason="bad hash",
        role=PatchRole.CALL_SITE,
    )
    # Gate 2: overlap (with a valid edit at lines 4-5)
    good_edit = StructuredEdit(
        file="app.py",
        start_line=4,
        end_line=5,
        old_text_sha256=valid_sha,
        new_text="def migrate_me(x):\n    return x + 2\n",
        reason="valid",
        role=PatchRole.CALL_SITE,
    )
    overlap_edit = StructuredEdit(
        file="app.py",
        start_line=5,
        end_line=5,
        old_text_sha256=valid_sha,
        new_text="    return x + 3\n",
        reason="overlap",
        role=PatchRole.CALL_SITE,
    )
    # Gate 3: unauthorized span (lines 1-2)
    unauth_edit = StructuredEdit(
        file="app.py",
        start_line=1,
        end_line=2,
        old_text_sha256=valid_sha,
        new_text="def helper():\n    return 99\n",
        reason="unauth",
        role=PatchRole.CALL_SITE,
    )

    acc1, rej1 = validate_structured_edits(
        repo_root=repo,
        edits=[bad_hash, unauth_edit],
        authorized_spans=auth,
        rejected_dir=rejected_dir,
    )
    assert not acc1
    assert {r.gate for r in rej1} == {"gate1_hash_mismatch", "gate3_unauthorized_span"}

    acc2, rej2 = validate_structured_edits(
        repo_root=repo,
        edits=[good_edit, overlap_edit],
        authorized_spans=auth,
        rejected_dir=rejected_dir,
    )
    assert len(acc2) == 1
    assert [r.gate for r in rej2] == ["gate2_overlap"]

    # Gate 4: syntax error
    bad_syntax = StructuredEdit(
        file="app.py",
        start_line=4,
        end_line=5,
        old_text_sha256=valid_sha,
        new_text="def migrate_me(:\n    return x\n",
        reason="syntax",
        role=PatchRole.CALL_SITE,
    )
    acc4, rej4 = validate_structured_edits(
        repo_root=repo, edits=[bad_syntax], authorized_spans=auth
    )
    assert not acc4
    assert [r.gate for r in rej4] == ["gate4_syntax_error"]

    # Gate 5: forbidden new import/call (subprocess / eval)
    bad_sec = StructuredEdit(
        file="app.py",
        start_line=4,
        end_line=5,
        old_text_sha256=valid_sha,
        new_text="import subprocess\ndef migrate_me(x):\n    return eval(str(x))\n",
        reason="security",
        role=PatchRole.CALL_SITE,
    )
    acc5, rej5 = validate_structured_edits(
        repo_root=repo, edits=[bad_sec], authorized_spans=auth
    )
    assert not acc5
    assert [r.gate for r in rej5] == ["gate5_security_diff"]

    logged = [
        json.loads(line)
        for line in (rejected_dir / "rejected_edits.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(logged) == 3


def test_context_packer_prunes_priorities_5_4_3_when_tight(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text(
        "import openai\n\ndef f():\n    return openai.ChatCompletion.create(model='gpt-4', messages=[])\n",
        encoding="utf-8",
    )
    (repo / "test_app.py").write_text(
        "def test_f():\n" + ("    x = 1\n" * 60),
        encoding="utf-8",
    )
    spec = load_specs_from_registry(
        Path("registry/index.json"), spec_ids=["openai-v1-chat-completions"]
    )[0]
    auth = [
        AuthorizedSpan(
            file="app.py", start_line=3, end_line=4, role=PatchRole.CALL_SITE, source_reason="call"
        ),
        AuthorizedSpan(
            file="test_app.py",
            start_line=1,
            end_line=61,
            role=PatchRole.TEST_MOCK,
            source_reason="stale_mock",
        ),
    ]
    plan = PatchPlan(
        plan_id="p1",
        spec_id=spec.spec_id,
        call_ids=["c1"],
        authorized_spans=auth,
        token_budget_in=0,
        token_budget_out=0,
    )
    site = CallSiteEvidence(
        call_id="c1",
        span=Span(file="app.py", start_line=4, start_col=11, end_line=4, end_col=60),
        symbol_path="openai.ChatCompletion.create",
        raw_symbol_text="openai.ChatCompletion.create",
        confidence=0.9,
        rule_ids=["oai-001"],
    )
    packed = pack_tier_b_context(
        repo_root=repo,
        spec=spec,
        plan=plan,
        residual_sites=[site],
        max_in_tokens=600,
    )
    assert 5 in packed.pruned_priorities
    assert all(sp.role != PatchRole.TEST_MOCK for sp in packed.active_spans)
