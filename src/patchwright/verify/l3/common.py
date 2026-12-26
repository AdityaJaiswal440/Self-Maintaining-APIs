"""What every L3 check uses: the result, one finding, and the SDK client classes."""

from __future__ import annotations

from pydantic import Field

from patchwright.schemas import (
    ContractCheck,
    Strict,
)

_CLIENT_CTORS: dict[str, str] = {
    "openai.OpenAI": "openai.OpenAI",
    "openai.AsyncOpenAI": "openai.AsyncOpenAI",
    "stripe.StripeClient": "stripe.StripeClient",
}


class L3Result(Strict):
    """Aggregated L3 verification checks and uncovered call IDs."""

    checks: list[ContractCheck] = Field(default_factory=list)
    uncovered_call_ids: list[str] = Field(default_factory=list)
    recorded_http_count: int = 0
    warnings: list[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.uncovered_call_ids and all(c.ok for c in self.checks)


def make_check(
    call_id: str, detail: str, *, method: str = "sdk_signature", ok: bool = False
) -> ContractCheck:
    """One L3 finding. Fails unless told otherwise."""
    return ContractCheck(call_id=call_id, method=method, ok=ok, detail=detail)  # type: ignore[arg-type]
