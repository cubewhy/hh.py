"""Hashline formatting, file EOL helpers, context echoing, and patch parsing."""

from __future__ import annotations

import hashlib
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path

from .config import FILE_HEADER_RE
from .log import HUMAN
from .runtime import fail, print_block


def line_hash(text: str) -> str:
    norm = text.rstrip("\r\n")
    return hashlib.blake2b(norm.encode("utf-8"), digest_size=2).hexdigest()[:3]


def read_lines(path_str: str) -> tuple[Path, list[str]]:
    p = Path(path_str)
    if not p.is_file():
        raise FileNotFoundError(f"ERROR: '{path_str}' is not a readable file.")
    text = p.read_text(encoding="utf-8", errors="replace")
    return p, text.splitlines(keepends=True)


def read_text_with_eol(p: Path) -> tuple[str, str]:
    raw = p.read_text(encoding="utf-8", newline="")
    eol = "\r\n" if "\r\n" in raw else "\n"
    return raw.replace("\r\n", "\n"), eol


def write_text_with_eol(p: Path, text: str, eol: str) -> None:
    out = text.replace("\n", "\r\n") if eol == "\r\n" else text
    p.write_text(out, encoding="utf-8", newline="")


def merge_windows(
    ranges: list[tuple[int, int]], total_lines: int, ctx: int = 2
) -> list[tuple[int, int]]:
    if total_lines <= 0 or not ranges:
        return []
    expanded = sorted((max(1, s - ctx), min(total_lines, e + ctx)) for s, e in ranges)
    merged: list[tuple[int, int]] = [expanded[0]]
    for lo, hi in expanded[1:]:
        if lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def format_hash_lines(
    lines: list[str], lo: int, hi: int, *, max_lines: int = 40
) -> str:
    lo = max(1, lo)
    hi = min(len(lines), hi)
    if lo > hi:
        return "(empty)"
    count = hi - lo + 1
    if count <= max_lines:
        return "".join(
            f"{i:>4}#{line_hash(lines[i - 1])}| {lines[i - 1]}"
            for i in range(lo, hi + 1)
        )
    edge = max(6, max_lines // 4)
    head = "".join(
        f"{i:>4}#{line_hash(lines[i - 1])}| {lines[i - 1]}"
        for i in range(lo, lo + edge)
    )
    tail = "".join(
        f"{i:>4}#{line_hash(lines[i - 1])}| {lines[i - 1]}"
        for i in range(hi - edge + 1, hi + 1)
    )
    omitted = count - 2 * edge
    return f"{head}... ({omitted} lines omitted) ...\n{tail}"


def echo_edit_context(
    path: Path,
    ranges: list[tuple[int, int]],
    *,
    ctx: int = 2,
    max_windows: int = 5,
    max_lines: int = 40,
) -> None:
    try:
        _, lines = read_lines(str(path))
    except FileNotFoundError:
        return
    if not lines:
        return
    merged = merge_windows(ranges, len(lines), ctx=ctx)
    if not merged:
        return
    shown = merged[:max_windows]
    chunks: list[str] = []
    for idx, (lo, hi) in enumerate(shown):
        if idx > 0:
            chunks.append("...\n")
        chunks.append(format_hash_lines(lines, lo, hi, max_lines=max_lines))
    if len(merged) > max_windows:
        chunks.append(f"... ({len(merged) - max_windows} more region(s) omitted)\n")
    span_label = ", ".join(f"{lo}-{hi}" for lo, hi in shown)
    print_block(
        f"{path}:{span_label} (updated context, total {len(lines)})",
        "".join(chunks),
    )


def find_best_hint(
    f_lines: list[str], s_lines: list[str], min_ratio: float = 0.40
) -> tuple[int, int, float] | None:
    if not f_lines or not s_lines:
        return None
    f_strip = [ln.strip() for ln in f_lines]
    win = min(len(s_lines), len(f_lines))
    max_start = len(f_lines) - win

    pos_map: dict[str, list[int]] = {}
    for idx, ln in enumerate(f_strip):
        if ln:
            pos_map.setdefault(ln, []).append(idx)

    candidates: set[int] = set()
    for offset, ln in enumerate(s_lines):
        key = ln.strip()
        if key in pos_map:
            for idx in pos_map[key]:
                for shift in (0, -1, 1):
                    start = idx - offset + shift
                    if 0 <= start <= max_start:
                        candidates.add(start)

    if not candidates:
        if max_start <= 300:
            candidates = set(range(max_start + 1))
        else:
            tokens = {
                t for ln in s_lines for t in re.findall(r"[A-Za-z_]\w{2,}", ln)
            }
            if not tokens:
                return None
            scored_tok: list[tuple[int, int]] = []
            for idx, ln in enumerate(f_strip):
                if not ln:
                    continue
                hits = sum(1 for t in tokens if t in ln)
                if hits:
                    scored_tok.append((hits, idx))
            scored_tok.sort(reverse=True)
            for _, idx in scored_tok[:60]:
                candidates.add(max(0, min(max_start, idx)))

    if not candidates:
        return None

    target = "\n".join(ln.strip() for ln in s_lines)
    best: tuple[float, int] | None = None
    for start in candidates:
        window_text = "\n".join(f_strip[start : start + win])
        ratio = SequenceMatcher(None, target, window_text).ratio()
        if best is None or ratio > best[0]:
            best = (ratio, start)
    if best is None or best[0] < min_ratio:
        return None
    return best[1] + 1, best[1] + win, best[0]


def echo_fuzzy_hint(
    path: Path, f_lines: list[str], s_lines: list[str], *, ctx: int = 3
) -> None:
    hint = find_best_hint(f_lines, s_lines)
    if hint is None:
        return
    start_1, end_1, ratio = hint
    lo = max(1, start_1 - ctx)
    hi = min(len(f_lines), end_1 + ctx)
    with_nl = [ln if ln.endswith("\n") else f"{ln}\n" for ln in f_lines]
    print_block(
        f"hint: closest match in {path}:{lo}-{hi} (similarity {ratio:.2f}, total {len(f_lines)})",
        format_hash_lines(with_nl, lo, hi, max_lines=30),
        stream=sys.stderr,
    )


def echo_line_list(
    path: Path, f_lines: list[str], line_nums: list[int], *, label: str, limit: int = 8
) -> None:
    shown = line_nums[:limit]
    rows: list[str] = []
    for ln in shown:
        if 1 <= ln <= len(f_lines):
            text = f_lines[ln - 1].rstrip("\r\n")
            rows.append(f"{ln:>4}#{line_hash(text)}| {text}\n")
    if len(line_nums) > limit:
        rows.append(f"... ({len(line_nums) - limit} more match(es))\n")
    if rows:
        print_block(f"hint: {label} in {path}", "".join(rows), stream=sys.stderr)


def find_occurrence_lines(content: str, needle: str, limit: int = 12) -> list[int]:
    out: list[int] = []
    pos = 0
    while len(out) < limit:
        idx = content.find(needle, pos)
        if idx == -1:
            break
        out.append(content[:idx].count("\n") + 1)
        pos = idx + max(1, len(needle))
    return out


def parse_patch_blocks(raw: str) -> tuple[list[tuple[str, str, str]], str | None]:
    lines = raw.replace("\r\n", "\n").splitlines()
    blocks: list[tuple[str, str, str]] = []
    state = "idle"
    path_str = ""
    search_lines: list[str] = []
    replace_lines: list[str] = []

    for line in lines:
        if state == "idle":
            m = FILE_HEADER_RE.match(line)
            if m:
                path_str = m.group(1)
                state = "expect_search"
        elif state == "expect_search":
            if line.rstrip() == "<<<<<<< SEARCH":
                search_lines = []
                state = "in_search"
            elif line.strip():
                m = FILE_HEADER_RE.match(line)
                if m:
                    path_str = m.group(1)
                else:
                    state = "idle"
        elif state == "in_search":
            if line.rstrip() == "=======":
                replace_lines = []
                state = "in_replace"
            else:
                search_lines.append(line)
        elif state == "in_replace":
            if line.rstrip() == ">>>>>>> REPLACE":
                blocks.append(
                    (path_str, "\n".join(search_lines), "\n".join(replace_lines))
                )
                state = "idle"
            else:
                replace_lines.append(line)

    if state in ("in_search", "in_replace"):
        return [], f"ERROR: unterminated SEARCH/REPLACE block for '{path_str}'."
    return blocks, None


def create_new_file(path_str: str, content: str, idx: int, *, tool_name: str) -> int:
    p = Path(path_str)
    p.parent.mkdir(parents=True, exist_ok=True)
    new_text = content if (content == "" or content.endswith("\n")) else f"{content}\n"
    p.write_text(new_text, encoding="utf-8")
    print(f"OK [block {idx}]: created {path_str}")
    HUMAN.record_change(path_str, "created", None, new_text, tool_name=tool_name)
    return 0


def reindent_replace(
    matched_lines: list[str], search_lines: list[str], replace_lines: list[str]
) -> list[str]:
    m_first = next((ln for ln in matched_lines if ln.strip()), None)
    s_first = next((ln for ln in search_lines if ln.strip()), None)
    if m_first is None or s_first is None:
        return replace_lines
    m_indent = m_first[: len(m_first) - len(m_first.lstrip(" \t"))]
    s_indent = s_first[: len(s_first) - len(s_first.lstrip(" \t"))]
    if m_indent == s_indent:
        return replace_lines
    out: list[str] = []
    for ln in replace_lines:
        if not ln.strip():
            out.append("")
        elif ln.startswith(s_indent):
            out.append(m_indent + ln[len(s_indent) :])
        else:
            out.append(ln)
    return out
