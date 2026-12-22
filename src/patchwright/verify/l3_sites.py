"""Match planned call sites to the calls found in patched files (Section 6.5, L3 coverage rule).

A planned call ID is an opaque hash of the call's position BEFORE patching. To verify it, L3
finds the post-patch call that replaced it, using the file, the symbol and the position. Patches
move lines, so positions are translated with the diff hunks the plan already carries. Whenever
the match is unclear the site is reported as unmatched, never guessed.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True, eq=False)
class Occurrence:
    """Something found in a patched file that a planned call site might have turned into.

    Compared by identity, so two calls with identical text stay two different occurrences.
    """

    file: str
    line: int
    col: int
    kind: str  # "call" | "ref" | "pin_assign" | "pin_dict"
    symbol: str
    data: Any  # the probe / pin dict built by the scanner
    node: ast.AST | None = None


@dataclass(frozen=True)
class PlannedSite:
    """One planned call ID plus what its post-patch form must look like."""

    call_id: str
    file: str
    start_line: int
    end_line: int
    accepts: Callable[[Occurrence], bool]


@dataclass
class LineMap:
    """Translates line numbers of the original file into line numbers of the patched file."""

    equal: dict[int, int] = field(default_factory=dict)
    changed: list[tuple[int, int, int, int]] = field(default_factory=list)  # old lo/hi, new lo/hi
    offsets: list[tuple[int, int]] = field(
        default_factory=list
    )  # (first old line after hunk, offset)

    def window(self, start: int, end: int) -> tuple[int, int]:
        """Patched-file line range that the original lines `start..end` ended up in."""
        low_start, high_start = self._lookup(start)
        low_end, high_end = self._lookup(end)
        return min(low_start, low_end), max(high_start, high_end)

    def _lookup(self, line: int) -> tuple[int, int]:
        if line in self.equal:
            return self.equal[line], self.equal[line]
        for old_low, old_high, new_low, new_high in self.changed:
            if old_low <= line <= old_high:
                return new_low, max(new_low, new_high)
        offset = 0
        for first_line_after, hunk_offset in self.offsets:
            if line >= first_line_after:
                offset = hunk_offset
        return line + offset, line + offset


def build_line_map(hunks: list[str], patched_lines: list[str]) -> LineMap | None:
    """Read the plan's unified diff. None if it is missing or its context does not fit the file."""
    text = "".join(hunks)
    if "@@" not in text:
        return None
    line_map = LineMap()
    old_next = new_next = 0
    run: list[int] | None = None  # [old_start, new_start, old_count, new_count]

    def flush() -> None:
        nonlocal run
        if run is not None:
            old_start, new_start, old_count, new_count = run
            line_map.changed.append(
                (old_start, old_start + old_count - 1, new_start, new_start + new_count - 1)
            )
            run = None

    def finish_hunk() -> None:
        flush()
        line_map.offsets.append((old_next, new_next - old_next))

    in_hunk = False
    for raw in text.splitlines():
        header = _HUNK_HEADER.match(raw)
        if header:
            if in_hunk:
                finish_hunk()
            in_hunk = True
            old_start, old_len = int(header[1]), int(header[2] if header[2] is not None else 1)
            new_start, new_len = int(header[3]), int(header[4] if header[4] is not None else 1)
            # A zero length range names the line BEFORE the change.
            old_next = old_start + (1 if old_len == 0 else 0)
            new_next = new_start + (1 if new_len == 0 else 0)
            continue
        if not in_hunk or not raw:
            continue
        marker, body = raw[0], raw[1:]
        if marker == " ":
            flush()
            if not _same_line(patched_lines, new_next, body):
                return None
            line_map.equal[old_next] = new_next
            old_next, new_next = old_next + 1, new_next + 1
        elif marker == "-":
            run = run or [old_next, new_next, 0, 0]
            run[2] += 1
            old_next += 1
        elif marker == "+":
            # Not compared with the file: a line the plan added may since have been changed, and
            # that is exactly what L3 exists to notice. Unchanged context lines detect real drift.
            run = run or [old_next, new_next, 0, 0]
            run[3] += 1
            new_next += 1
        else:
            return None
    if not in_hunk:
        return None
    finish_hunk()
    return line_map


def _same_line(lines: list[str], number: int, expected: str) -> bool:
    return 1 <= number <= len(lines) and lines[number - 1].rstrip("\r\n") == expected.rstrip("\r\n")


def match_sites(
    sites: list[PlannedSite],
    occurrences: dict[str, list[Occurrence]],
    line_maps: dict[str, LineMap | None],
) -> tuple[dict[str, list[Occurrence]], dict[str, str]]:
    """Return (call_id -> post-patch occurrences, call_id -> why it could not be matched).

    A site is matched to every acceptable occurrence inside its position window. If several sites
    compete for fewer occurrences than there are sites, nobody is matched: which one survived
    cannot be told apart.
    """
    candidates: dict[str, list[Occurrence]] = {}
    for site in sites:
        low, high = 1, 10**9
        line_map = line_maps.get(site.file)
        if line_map is not None:
            low, high = line_map.window(site.start_line, site.end_line)
        candidates[site.call_id] = [
            occ
            for occ in occurrences.get(site.file, [])
            if low <= occ.line <= high and site.accepts(occ)
        ]

    matched: dict[str, list[Occurrence]] = {}
    unmatched: dict[str, str] = {}
    for cluster in _clusters(sites, candidates):
        shared = {occ for site in cluster for occ in candidates[site.call_id]}
        for site in cluster:
            if not candidates[site.call_id]:
                unmatched[site.call_id] = _no_match_reason(site, line_maps.get(site.file))
            elif len(cluster) > len(shared):
                unmatched[site.call_id] = (
                    f"{len(cluster)} planned call sites in {site.file} compete for "
                    f"{len(shared)} patched call(s); cannot tell which one survived"
                )
            else:
                matched[site.call_id] = sorted(shared, key=lambda o: (o.line, o.col))
    return matched, unmatched


def _no_match_reason(site: PlannedSite, line_map: LineMap | None) -> str:
    where = f"{site.file}:{site.start_line}"
    if line_map is None:
        return f"No post-patch call matches the planned call site {where} (positions unavailable)"
    low, high = line_map.window(site.start_line, site.end_line)
    return f"No post-patch call matches the planned call site {where} (expected near lines {low}-{high})"


def _clusters(
    sites: list[PlannedSite], candidates: dict[str, list[Occurrence]]
) -> list[list[PlannedSite]]:
    """Group sites that compete for the same occurrences."""
    clusters: list[tuple[list[PlannedSite], set[Occurrence]]] = []
    for site in sites:
        own = set(candidates[site.call_id])
        merged_sites, merged_occ = [site], set(own)
        remaining = []
        for members, occs in clusters:
            if own & occs:
                merged_sites = [*members, *merged_sites]
                merged_occ |= occs
            else:
                remaining.append((members, occs))
        clusters = [*remaining, (merged_sites, merged_occ)]
    return [members for members, _ in clusters]
