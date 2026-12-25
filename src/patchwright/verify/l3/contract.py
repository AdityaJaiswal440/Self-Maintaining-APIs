"""L3 contract, TypedDict, OpenAPI schema, and recorded-HTTP verification (Section 6.5)."""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

from patchwright.schemas import (
    ChangeSpec,
    ContractCheck,
    PatchPlan,
)
from patchwright.verify.l3.calls import (
    _collect_patched_probes,
    _load_source_files,
    _name_positional_arguments,
    _probe_input,
)
from patchwright.verify.l3.common import L3Result, make_check
from patchwright.verify.l3.payload import _may_miss_required, _validate_payload_against_schema
from patchwright.verify.l3.recordings import _validate_recorded_requests
from patchwright.verify.l3.repo_checks import (
    _missing_client_checks,
    _response_checks,
    _rewrite_checks,
    leftover_checks,
)

_ISO_PIN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:\.[A-Za-z0-9_-]+)?$")

_PROBE_SCRIPT = Path(__file__).with_name("probe_script.py")


def run_l3(
    *,
    spec: ChangeSpec,
    plan: PatchPlan,
    patched_repo: Path,
    target_python: Path,
    recorded_requests: list[dict[str, Any]] | None = None,
    sandbox_live_runner: Callable[[ChangeSpec, Path], list[ContractCheck]] | None = None,
) -> L3Result:
    """
    Execute L3 verification:
      1. SDK inspect.signature + Unpack[TypedDict] validation inside target-venv
      2. OpenAPI request_body_schema validation via jsonschema
      3. Recorded HTTP payload validation (if captured)
      4. Optional live sandbox runner (off by default)
    """
    files = _load_source_files(patched_repo)
    probes, pin_checks, missing, matched = _collect_patched_probes(patched_repo, spec, plan, files)
    checks: list[ContractCheck] = _response_checks(spec, matched, files)
    checks += _missing_client_checks(plan, patched_repo)
    checks += _rewrite_checks(spec, plan, patched_repo, matched)
    checks += leftover_checks(spec, patched_repo, files, matched, plan=plan)
    uncovered: list[str] = [c.call_id for c in checks]
    warnings: list[str] = []

    # Validate API version pins deterministically
    for pin_item in pin_checks:
        cid = pin_item["call_id"]
        val = str(pin_item["value"])
        if pin_item["is_lit"] and _ISO_PIN_RE.match(val):
            try:
                date.fromisoformat(val.split(".")[0])
                checks.append(
                    make_check(
                        cid, f"Valid ISO API version pin {pin_item['source']}={val}", ok=True
                    )
                )
            except ValueError as exc:
                checks.append(make_check(cid, f"Invalid API version pin date {val!r}: {exc}"))
                uncovered.append(cid)
        else:
            checks.append(
                make_check(cid, f"Dynamic or unparseable version pin at {pin_item['source']}")
            )
            uncovered.append(cid)

    # Probe callable signatures & TypedDicts in target-venv
    probe_results_by_id: dict[str, dict[str, Any]] = {}
    if probes:
        proc = subprocess.run(
            [str(target_python), "-c", _PROBE_SCRIPT.read_text(encoding="utf-8")],
            input=json.dumps([_probe_input(probe) for probe in probes]),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"L3 target-venv probe failed: {proc.stderr.strip()}")
        for row in json.loads(proc.stdout):
            probe_results_by_id[row["call_id"]] = row
        for probe in probes:
            row = probe_results_by_id.get(probe["call_id"], {})
            _name_positional_arguments(probe, row.get("positional_names", []))

    recorded = list(recorded_requests or [])
    checks += _validate_recorded_requests(recorded, spec)

    for probe in probes:
        key, cid = probe["call_id"], probe["planned_id"]
        if probe["kind"] == "attribute_exists":
            row = probe_results_by_id.get(key)
            ok = bool(row and row["sig_ok"])
            detail = row["sig_detail"] if row else f"Missing probe result for {cid}"
            checks.append(make_check(cid, detail, ok=ok))
            if not ok:
                uncovered.append(cid)
            continue

        row = probe_results_by_id.get(key)
        if row is None:
            checks.append(make_check(cid, "No target-venv probe output"))
            uncovered.append(cid)
            continue

        sig_ok = bool(row["sig_ok"])
        checks.append(make_check(cid, row["sig_detail"], ok=sig_ok))

        td_ok = row["td_ok"]
        if td_ok is not None:
            checks.append(
                make_check(cid, row["td_detail"], method="typed_dict_params", ok=bool(td_ok))
            )

        schema_check: ContractCheck | None = None
        if not probe.get("is_pin_ctor") and not probe.get("is_ctor"):
            schema_check = _validate_payload_against_schema(
                cid, probe["payload"], spec, probe["params_keys"]
            )
            if schema_check is not None:
                checks.append(schema_check)

        # Coverage rule (Section 6.5 step 5):
        # - Every check that ran for cid must pass.
        # - If **kwargs (has_var_kw) is present, VAR_KEYWORD bind alone never counts:
        #   require typed_dict_params==True or openapi_request==True.
        call_failed = (
            not sig_ok
            or (td_ok is False)
            or (schema_check is not None and not schema_check.ok)
            or probe["has_unresolved"]
            or _may_miss_required(probe, spec)
        )
        if row["has_var_kw"]:
            non_trivial_ok = (td_ok is True) or (schema_check is not None and schema_check.ok)
        else:
            non_trivial_ok = (
                sig_ok or (td_ok is True) or (schema_check is not None and schema_check.ok)
            )

        if call_failed or not non_trivial_ok:
            uncovered.append(cid)

    if sandbox_live_runner is not None:
        live_checks = sandbox_live_runner(spec, patched_repo)
        checks.extend(live_checks)
        for lc in live_checks:
            if not lc.ok and lc.call_id not in uncovered:
                uncovered.append(lc.call_id)

    # Every planned call site must have been matched to a real post-patch call. One that was not
    # is a call the patch lost or changed into something L3 cannot see: fail closed.
    for planned_cid, reason in missing.items():
        checks.append(make_check(planned_cid, reason))
        uncovered.append(planned_cid)
        warnings.append(f"Call site {planned_cid} produced no post-patch L3 probe: {reason}")

    # Fail closed if no L3 checks exist at all
    if not checks:
        warnings.append("No L3 contract checks executed; failing closed.")
        uncovered.extend(cid for cid in plan.call_ids if cid not in uncovered)

    dedup_uncovered = list(dict.fromkeys(uncovered))
    return L3Result(
        checks=checks,
        uncovered_call_ids=dedup_uncovered,
        recorded_http_count=len(recorded),
        warnings=warnings,
    )
