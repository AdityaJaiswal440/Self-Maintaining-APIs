"""Match planned call sites to the calls found in patched files (Section 6.5, L3 coverage rule).

A planned call ID is an opaque hash of the call's position BEFORE patching. To verify it, L3
finds the post-patch call that replaced it, using the file, the symbol and the position. Patches
move lines, so positions are translated with the diff hunks the plan already carries. The match is
one to one, and whenever it is unclear the site is reported as unmatched, never guessed.
"""

from __future__ import annotations

import ast
import itertools
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NamedTuple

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

    @property
    def order(self) -> tuple[int, int, int, int]:
        """Reading order; of two calls that start together, the enclosing one comes first."""
        end_line = getattr(self.node, "end_lineno", None) or self.line
        end_col = getattr(self.node, "end_col_offset", None) or self.col
        return self.line, self.col, -end_line, -end_col


@dataclass(frozen=True)
class PlannedSite:
    """One planned call ID plus what its post-patch form must look like."""

    call_id: str
    file: str
    start_line: int
    start_col: int
    end_line: int
    end_col: int
    accepts: Callable[[Occurrence], bool]

    @property
    def order(self) -> tuple[int, int, int, int]:
        return self.start_line, self.start_col, -self.end_line, -self.end_col


class _Hunk(NamedTuple):
    old_start: int
    new_start: int
    lines: list[tuple[str, str]]  # (marker, text with its line ending)

    @property
    def old(self) -> list[str]:
        return [text for marker, text in self.lines if marker != "+"]

    @property
    def new(self) -> list[str | None]:
        """New side of the hunk; None for an added line.

        Added lines are not compared with the file: one may since have been changed, and that is
        exactly what L3 exists to notice. The unchanged lines around them detect real drift.
        """
        return [None if marker == "+" else text for marker, text in self.lines if marker != "-"]


@dataclass(frozen=True)
class LineMap:
    """How the lines of the original file moved, read from the plan's diff."""

    hunks: list[_Hunk]
    shift: int  # lines added above every hunk after the plan was applied
    lines: list[str]  # the patched file, with the blank lines exactly where the plan put them
    numbers: list[int]  # for each of `lines`, its real line number in the patched file

    def window(self, start: int, end: int) -> tuple[int, int]:
        """Patched-file line range that the original lines `start..end` ended up in."""
        low_start, high_start = self._lookup(start)
        low_end, high_end = self._lookup(end)
        return self._real(min(low_start, low_end)), self._real(max(high_start, high_end))

    def _real(self, line: int) -> int:
        return self.numbers[line - 1] if 1 <= line <= len(self.numbers) else line

    def _lookup(self, line: int) -> tuple[int, int]:
        offset = 0
        for hunk in self.hunks:
            if line < hunk.old_start:
                break
            old, new = hunk.old_start, hunk.new_start
            for changed, run in itertools.groupby(hunk.lines, key=lambda entry: entry[0] != " "):
                markers = [marker for marker, _ in run]
                removed = len(markers) if not changed else markers.count("-")
                added = len(markers) if not changed else markers.count("+")
                if old <= line < old + removed:
                    if not changed:
                        return (new + line - old + self.shift,) * 2
                    return new + self.shift, new + max(added - 1, 0) + self.shift
                old, new = old + removed, new + added
            offset = new - old
        return line + offset + self.shift, line + offset + self.shift

    def original_text(self) -> str:
        """The file before the plan. Its lines are `shift` below the plan's line numbers."""
        lines = list(self.lines)
        for hunk in reversed(self.hunks):
            start = hunk.new_start - 1 + self.shift
            lines[start : start + len(hunk.new)] = [text.rstrip("\r\n") for text in hunk.old]
        return "\n".join(lines) + "\n"


def build_line_map(hunks: list[str], patched_text: str) -> LineMap | None:
    """Read the plan's unified diff. None if it does not fit exactly one place in the file."""
    lines = patched_text.splitlines()
    if len(lines) != len(patched_text.removesuffix("\n").split("\n")):
        return None  # form feeds etc.: the diff and the parser would count lines differently
    parsed = _parse_hunks("".join(hunks))
    if not parsed:
        return None
    here = list(range(1, len(lines) + 1))
    if _fits(parsed, lines, 0):
        return LineMap(parsed, 0, lines, here)
    first, last = parsed[0], parsed[-1]
    lowest, highest = 1 - first.new_start, len(lines) + 1 - last.new_start - len(last.new)
    shifts = [shift for shift in range(lowest, highest + 1) if _fits(parsed, lines, shift)]
    if shifts:
        return LineMap(parsed, shifts[0], lines, here) if len(shifts) == 1 else None
    return _fit_despite_blank_lines(parsed[0], lines) if len(parsed) == 1 else None


def _fit_despite_blank_lines(hunk: _Hunk, lines: list[str]) -> LineMap | None:
    """Like above for a single hunk in which only blank lines were added or removed since."""
    new_side = [(marker, text.strip()) for marker, text in hunk.lines if marker != "-"]
    wanted = [None if marker == "+" else text for marker, text in new_side if text]
    solid = [number for number, line in enumerate(lines, start=1) if line.strip()]
    fits = [
        start
        for start in range(len(solid) - len(wanted) + 1)
        if all(
            text is None or text == lines[number - 1].strip()
            for text, number in zip(wanted, solid[start:], strict=False)
        )
    ]
    if len(fits) != 1 or not wanted:
        return None
    used = solid[fits[0] : fits[0] + len(wanted)]
    numbers = list(range(1, used[0]))
    shift = len(numbers) + 1 - hunk.new_start
    laid_out = lines[: used[0] - 1]
    remaining = iter(used)
    for _, text in new_side:
        number = next(remaining) if text else 0
        numbers.append(number or (numbers[-1] if numbers else 1))
        laid_out.append(lines[number - 1] if number else "")
    laid_out += lines[used[-1] :]
    numbers += range(used[-1] + 1, len(lines) + 1)
    return LineMap([hunk], shift, laid_out, numbers)


def _fits(hunks: list[_Hunk], lines: list[str], shift: int) -> bool:
    for hunk in hunks:
        start = hunk.new_start - 1 + shift
        actual = lines[start : start + len(hunk.new)] if start >= 0 else []
        if len(actual) != len(hunk.new) or any(
            text is not None and text.rstrip("\r\n") != line
            for text, line in zip(hunk.new, actual, strict=True)
        ):
            return False
    return True


def _parse_hunks(diff: str) -> list[_Hunk] | None:
    hunks: list[_Hunk] = []
    old_left = new_left = 0
    for raw in diff.splitlines(keepends=True):
        if old_left or new_left:
            marker = raw[0]
            if marker not in " +-":
                return None
            old_left -= marker != "+"
            new_left -= marker != "-"
            if min(old_left, new_left) < 0:
                return None
            hunks[-1].lines.append((marker, raw[1:]))
        elif header := _HUNK_HEADER.match(raw):
            old_left, new_left = (int(header[i] if header[i] is not None else 1) for i in (2, 4))
            # A zero length range names the line BEFORE the change.
            hunks.append(
                _Hunk(int(header[1]) + (old_left == 0), int(header[3]) + (new_left == 0), [])
            )
        elif hunks or not raw.startswith(("---", "+++")):
            return None
    return None if old_left or new_left else hunks


def match_sites(
    sites: list[PlannedSite],
    originals: dict[str, list[Occurrence]],
    patched: dict[str, list[Occurrence]],
    line_maps: dict[str, LineMap | None],
) -> tuple[dict[str, Occurrence], dict[str, str]]:
    """Return (call_id -> its post-patch occurrence, call_id -> why it could not be matched).

    `originals` are the calls that already had the new form BEFORE patching, with the plan's line
    numbers. Sites that ended up in the same lines are matched together: reading in order, the
    planned sites and the unplanned calls between them must pair off exactly with what the
    patched file has there. Anything missing, extra or out of order leaves the group unmatched.
    """
    matched: dict[str, Occurrence] = {}
    unmatched: dict[str, str] = {}
    for file in sorted({site.file for site in sites}):
        own = [site for site in sites if site.file == file]
        line_map = line_maps.get(file)
        if line_map is None:
            for site in own:
                unmatched[site.call_id] = (
                    f"The plan's diff does not fit {file} in exactly one place, so the planned "
                    f"call site at line {site.start_line} cannot be located"
                )
            continue
        for low, high, group in _groups(own, line_map):
            reason = _pair(group, low, high, originals, patched, line_map, matched)
            if reason:
                unmatched.update({site.call_id: reason for site in group})
    return matched, unmatched


def _pair(
    group: list[PlannedSite],
    low: int,
    high: int,
    originals: dict[str, list[Occurrence]],
    patched: dict[str, list[Occurrence]],
    line_map: LineMap,
    matched: dict[str, Occurrence],
) -> str | None:
    """Pair a group's sites with the calls on patched lines low..high, or say why not."""
    file = group[0].file
    planned_at = {(site.start_line, site.start_col) for site in group}
    ends = {site.order for site in group}

    def acceptable(occ: Occurrence) -> bool:
        return any(site.accepts(occ) for site in group)

    def is_planned(occ: Occurrence) -> bool:
        if occ.kind == "call":
            return occ.order in ends
        return (occ.line, occ.col) in planned_at

    unplanned = [
        occ
        for occ in originals.get(file, [])
        if acceptable(occ)
        and not is_planned(occ)
        and low <= line_map.window(occ.line, occ.line)[0] <= high
    ]
    before = sorted([*group, *unplanned], key=lambda item: item.order)
    after = sorted(
        (occ for occ in patched.get(file, []) if low <= occ.line <= high and acceptable(occ)),
        key=lambda occ: occ.order,
    )
    where = f"{file} (near lines {low}-{high})"
    if len(before) != len(after):
        return (
            f"{len(group)} planned and {len(unplanned)} unplanned call(s) do not match the "
            f"{len(after)} patched call(s) one to one in {where}"
        )
    pairs = {}
    for item, occ in zip(before, after, strict=True):
        if isinstance(item, PlannedSite):
            if not item.accepts(occ):
                return f"No post-patch call matches the planned call site {file}:{item.start_line}"
            pairs[item.call_id] = occ
        elif not _same_code(item, occ):
            return f"A call that was not planned changed in {where}; cannot tell the calls apart"
    matched.update(pairs)
    return None


def _same_code(one: Occurrence, other: Occurrence) -> bool:
    return (
        one.node is not None
        and other.node is not None
        and ast.dump(one.node) == ast.dump(other.node)
    )


def _groups(
    sites: list[PlannedSite], line_map: LineMap
) -> list[tuple[int, int, list[PlannedSite]]]:
    """Sites whose patched line ranges overlap, with the lines they cover together."""
    groups: list[tuple[int, int, list[PlannedSite]]] = []
    windows = [(*line_map.window(site.start_line, site.end_line), site) for site in sites]
    for low, high, site in sorted(windows, key=lambda window: window[:2]):
        if groups and low <= groups[-1][1]:
            first, last, members = groups[-1]
            groups[-1] = (first, max(last, high), [*members, site])
        else:
            groups.append((low, high, [site]))
    return groups
