"""Git-compatible unified diff generation and hunk application preserving EOL/EOF."""

from __future__ import annotations

import difflib
import re

_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def split_lines_keepends(text: str) -> list[str]:
    """Split text strictly on LF boundaries, preserving CRLF and missing EOF newlines."""
    if not text:
        return []
    return re.findall(r"[^\n]*\n|[^\n]+", text)


def unified_diff_git(rel_path: str, before: str, after: str) -> str:
    """Return a git-apply-compatible unified diff, handling missing EOF newlines and CRLF."""
    if before == after:
        return ""
    a_lines = split_lines_keepends(before)
    b_lines = split_lines_keepends(after)
    out: list[str] = []
    for idx, line in enumerate(
        difflib.unified_diff(
            a_lines,
            b_lines,
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
        )
    ):
        if idx >= 2 and not line.startswith("@@") and not line.endswith("\n"):
            out.append(f"{line}\n\\ No newline at end of file\n")
        else:
            out.append(line)
    return "".join(out)


def apply_unified_diff_text(original: str, hunks: list[str]) -> str:
    """Apply unified diff text to `original`, preserving CRLF and missing EOF newlines."""
    diff_text = "".join(hunks)
    if not diff_text.strip():
        return original
    parsed: list[tuple[int, list[str], list[str]]] = []
    old_left = new_left = 0
    old_block: list[str] = []
    new_block: list[str] = []
    old_start = 0
    in_hunk = False
    last_side = ""

    def _flush_hunk() -> None:
        nonlocal in_hunk, old_block, new_block, last_side
        if in_hunk:
            parsed.append((old_start, old_block, new_block))
            old_block, new_block = [], []
            in_hunk = False
            last_side = ""

    for raw in split_lines_keepends(diff_text):
        if raw.startswith("\\"):
            if last_side in {"old", "both"} and old_block:
                old_block[-1] = old_block[-1].removesuffix("\n")
            if last_side in {"new", "both"} and new_block:
                new_block[-1] = new_block[-1].removesuffix("\n")
            last_side = ""
            continue
        if old_left or new_left:
            marker = raw[0]
            content = raw[1:]
            if marker == " ":
                old_block.append(content)
                new_block.append(content)
                old_left -= 1
                new_left -= 1
                last_side = "both"
            elif marker == "-":
                old_block.append(content)
                old_left -= 1
                last_side = "old"
            elif marker == "+":
                new_block.append(content)
                new_left -= 1
                last_side = "new"
            else:
                raise ValueError(f"Unexpected diff line marker: {raw!r}")
        elif header := _HUNK_HEADER.match(raw):
            _flush_hunk()
            old_left, new_left = (int(header[i] if header[i] is not None else 1) for i in (2, 4))
            old_start = int(header[1]) + (old_left == 0)
            in_hunk = True

    if old_left or new_left:
        raise ValueError("Incomplete unified diff hunk")
    _flush_hunk()

    lines = split_lines_keepends(original)
    for start, expected_old, replacement_new in reversed(parsed):
        idx = start - 1
        if lines[idx : idx + len(expected_old)] != expected_old:
            raise ValueError(f"Hunk mismatch at line {start}")
        lines[idx : idx + len(expected_old)] = replacement_new
    return "".join(lines)
