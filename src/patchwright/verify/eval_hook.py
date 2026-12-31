"""Non-determinism behavioral evaluation hook for `.patchwright/evals.yaml` (Section 6.5)."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic import BaseModel, Field

from patchwright.llm.gateway import LLMGateway
from patchwright.schemas.models import ChangeSpec, EvalHookResult, RuleKind

EVALS_REL_PATH = Path(".patchwright/evals.yaml")

ModelRunnerFn = Callable[[str, list[dict[str, str]]], str]


class _JudgeVerdict(BaseModel):
    passed: bool
    reason: str = ""


class EvalCaseSpec(BaseModel):
    name: str
    messages: list[dict[str, str]]
    checks: list[dict[str, Any]] = Field(default_factory=list)


def _extract_model_pair(spec: ChangeSpec) -> tuple[str | None, str | None]:
    for rule in spec.deterministic_codemod_rule:
        if rule.kind == RuleKind.REPLACE_LITERAL and rule.kwarg_map:
            old_m, new_m = next(iter(rule.kwarg_map.items()))
            return old_m, new_m
    return None, None


def _default_openai_runner(model: str, messages: list[dict[str, str]]) -> str:
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set")
    resp = httpx.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={"model": model, "messages": messages, "temperature": 0},
        timeout=30.0,
    )
    resp.raise_for_status()
    data = resp.json()
    return str(data["choices"][0]["message"]["content"])


def _evaluate_checks(
    output: str,
    checks: list[dict[str, Any]],
    *,
    gateway: LLMGateway | None = None,
) -> tuple[bool, list[str]]:
    failures: list[str] = []
    for chk in checks:
        if chk.get("json_valid"):
            try:
                json.loads(output)
            except json.JSONDecodeError as exc:
                failures.append(f"json_valid failed: {exc}")
        if "regex" in chk:
            pattern = str(chk["regex"])
            if re.search(pattern, output) is None:
                failures.append(f"regex {pattern!r} did not match {output!r}")
        if "max_len" in chk:
            limit = int(chk["max_len"])
            if len(output) > limit:
                failures.append(f"len={len(output)} > max_len={limit}")
        if "contains" in chk:
            needle = str(chk["contains"])
            if needle not in output:
                failures.append(f"missing substring {needle!r}")
        if "judge" in chk:
            rubric = str(chk["judge"])
            if gateway is None:
                failures.append("judge check requested without configured LLMGateway")
            else:
                verdict = gateway.structured(
                    system="Grade whether the model output satisfies the rubric. Return passed + reason.",
                    user=json.dumps({"rubric": rubric, "output": output}),
                    schema=_JudgeVerdict,
                    max_in_tokens=4_000,
                    max_out_tokens=200,
                )
                if not verdict.passed:
                    failures.append(f"judge rejected: {verdict.reason}")
    return len(failures) == 0, failures


def run_eval_hook(
    *,
    repo_root: Path,
    spec: ChangeSpec,
    model_runner: ModelRunnerFn | None = None,
    gateway: LLMGateway | None = None,
) -> EvalHookResult:
    """
    Execute `.patchwright/evals.yaml` old-model vs new-model checks when
    `spec.nondeterministic_behavior` is True.
    """
    if not spec.nondeterministic_behavior:
        return EvalHookResult(status="NOT_APPLICABLE")

    evals_path = repo_root / EVALS_REL_PATH
    if not evals_path.is_file():
        return EvalHookResult(
            status="UNVERIFIED",
            notes="nondeterministic_behavior=True with no .patchwright/evals.yaml; Draft PR only.",
        )

    raw_cases = yaml.safe_load(evals_path.read_text(encoding="utf-8"))
    if not isinstance(raw_cases, list) or not raw_cases:
        return EvalHookResult(
            status="UNVERIFIED",
            notes=".patchwright/evals.yaml is empty or invalid.",
        )

    old_model, new_model = _extract_model_pair(spec)
    if not new_model:
        return EvalHookResult(
            status="UNVERIFIED",
            notes="Spec does not declare a target model pair for eval comparison.",
        )

    runner = model_runner
    if runner is None:
        if not os.environ.get("OPENAI_API_KEY", "").strip():
            return EvalHookResult(
                status="UNVERIFIED",
                notes="Customer OPENAI_API_KEY missing; cannot execute .patchwright/evals.yaml.",
            )
        runner = _default_openai_runner

    cases = [EvalCaseSpec.model_validate(item) for item in raw_cases]
    regressions: list[str] = []
    for case in cases:
        new_out = runner(new_model, case.messages)
        new_ok, new_errs = _evaluate_checks(new_out, case.checks, gateway=gateway)
        if old_model:
            old_out = runner(old_model, case.messages)
            old_ok, _ = _evaluate_checks(old_out, case.checks, gateway=gateway)
        else:
            old_ok = True

        if not new_ok and old_ok:
            regressions.append(f"{case.name}: old passed, new failed ({'; '.join(new_errs)})")
        elif not new_ok:
            regressions.append(f"{case.name}: failed ({'; '.join(new_errs)})")

    if regressions:
        return EvalHookResult(
            status="REGRESSION",
            cases_run=len(cases),
            notes="; ".join(regressions),
        )

    return EvalHookResult(
        status="PASSED",
        cases_run=len(cases),
        notes=f"All {len(cases)} behavioral eval case(s) passed for {new_model}.",
    )
