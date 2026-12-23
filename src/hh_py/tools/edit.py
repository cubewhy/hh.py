"""File editing commands: write, patch, sloppy, replace, hashline, apply_patch."""

from __future__ import annotations

import re
import sys
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from ..config import HASH_RANGE_RE, HASH_REF_RE, NO_TEXT, tool
from ..log import HUMAN, read_text_for_diff
from ..runtime import (
    fail,
    print_block,
)
from ..text_utils import (
    create_new_file,
    echo_edit_context,
    echo_fuzzy_hint,
    echo_line_list,
    find_occurrence_lines,
    format_hash_lines,
    line_hash,
    parse_patch_blocks,
    read_text_with_eol,
    reindent_replace,
    write_text_with_eol,
)


@tool(
    "write",
    "write <path> <<'EOF' ...",
    "Overwrite file with heredoc body (creates parent dirs and file if missing).",
)
def cmd_write(args: list[str], payload: str) -> int:
    if len(args) != 1:
        return fail("Usage: write <path> <<'EOF' ... EOF")
    p = Path(args[0])
    if p.exists() and not p.is_file():
        return fail(f"ERROR: '{p}' exists and is not a regular file.")
    existed = p.exists()
    before_text: Any = read_text_for_diff(p) if existed else None
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(payload, encoding="utf-8")
    after_text = payload.replace("\r\n", "\n")
    action = "overwrote" if existed else "created"
    risk = ""
    if existed and before_text is not NO_TEXT and before_text != after_text:
        risk = "OVERWRITE"
    print(f"OK: {action} {p} ({len(payload.splitlines())} lines)")
    HUMAN.record_change(
        str(p),
        "modified" if existed else "created",
        before_text,
        after_text,
        tool_name="write",
        risk=risk,
    )
    return 0


@tool(
    "patch",
    "patch <<'EOF' ...",
    "Exact SEARCH/REPLACE blocks (empty SEARCH creates a new file; echoes context).",
)
def cmd_patch(_args: list[str], payload: str) -> int:
    blocks, err = parse_patch_blocks(payload)
    if err:
        return fail(err)
    if not blocks:
        return fail("ERROR: no valid SEARCH/REPLACE blocks found.")

    # Stage all changes in memory so a failing block leaves disk untouched.
    staged: dict[str, tuple[str, str, str]] = {}  # path_str -> (orig, new, eol)
    created: dict[str, str] = {}  # path_str -> content
    pending: list[
        tuple[int, str, str, tuple[int, int] | None]
    ] = []  # (idx, kind, path_str, range)
    failed = 0

    for idx, (path_str, search, replace) in enumerate(blocks, 1):
        p = Path(path_str)
        if path_str in created:
            if search == "":
                fail(f"FAIL [block {idx}]: '{path_str}' already staged for creation.")
                failed += 1
                continue
            cur = created[path_str]
            count = cur.count(search)
            if count != 1:
                fail(
                    f"FAIL [block {idx}]: SEARCH text matched {count} times in staged '{path_str}'."
                )
                failed += 1
                continue
            pos = cur.index(search)
            start_1 = cur[:pos].count("\n") + 1
            end_1 = start_1 + replace.count("\n")
            created[path_str] = cur.replace(search, replace, 1)
            pending.append((idx, "create", path_str, (start_1, end_1)))
            continue

        if not p.exists():
            if not search.strip():
                created[path_str] = replace
                pending.append((idx, "create", path_str, None))
                continue
            fail(
                f"FAIL [block {idx}]: '{path_str}' does not exist "
                "(use an empty SEARCH block to create a new file)."
            )
            failed += 1
            continue
        if not p.is_file():
            fail(f"FAIL [block {idx}]: '{path_str}' is not a regular file.")
            failed += 1
            continue
        if search == "":
            fail(
                f"FAIL [block {idx}]: '{path_str}' already exists. "
                "Refusing to overwrite with an empty SEARCH block."
            )
            failed += 1
            continue

        if path_str in staged:
            orig, content, eol = staged[path_str]
        else:
            orig, eol = read_text_with_eol(p)
            content = orig

        count = content.count(search)
        if count == 0:
            fail(f"FAIL [block {idx}]: SEARCH text not found in '{path_str}'.")
            echo_fuzzy_hint(p, content.splitlines(), search.splitlines())
            failed += 1
            continue
        if count > 1:
            fail(
                f"FAIL [block {idx}]: SEARCH text matched {count} times in '{path_str}'. Add more context."
            )
            echo_line_list(
                p,
                content.splitlines(),
                find_occurrence_lines(content, search),
                label=f"{count} matches",
            )
            failed += 1
            continue

        pos = content.index(search)
        start_1 = content[:pos].count("\n") + 1
        end_1 = start_1 + replace.count("\n")
        new_content = content.replace(search, replace, 1)
        staged[path_str] = (orig, new_content, eol)
        pending.append((idx, "modify", path_str, (start_1, end_1)))

    if failed:
        return fail(
            f"ABORTED: {failed}/{len(blocks)} patch block(s) failed; no files were modified."
        )

    written_creates: set[str] = set()
    for idx, kind, path_str, rng in pending:
        if kind == "create":
            if path_str not in written_creates:
                create_new_file(path_str, created[path_str], idx, tool_name="patch")
                written_creates.add(path_str)
            else:
                print(f"OK [block {idx}]: patched staged new file {path_str}")
        else:
            print(f"OK [block {idx}]: patched {path_str}")

    for path_str, (orig, new_content, eol) in staged.items():
        p = Path(path_str)
        write_text_with_eol(p, new_content, eol)
        HUMAN.record_change(path_str, "modified", orig, new_content, tool_name="patch")
        ranges = [
            rng
            for _, kind, ps, rng in pending
            if kind == "modify" and ps == path_str and rng is not None
        ]
        if ranges:
            echo_edit_context(p, ranges)
    return 0


def find_sloppy_span(
    f_lines: list[str], s_lines: list[str]
) -> tuple[int | None, int | None, str, bool, list[int]]:
    win = len(s_lines)
    if win == 0 or len(f_lines) < win:
        return None, None, "SEARCH block exceeds file length", False, []

    f_rtrim = [ln.rstrip() for ln in f_lines]
    s_rtrim = [ln.rstrip() for ln in s_lines]
    hits = [i for i in range(len(f_lines) - win + 1) if f_rtrim[i : i + win] == s_rtrim]
    if len(hits) == 1:
        return hits[0], hits[0] + win, "rtrim", False, []
    if len(hits) > 1:
        return (
            None,
            None,
            f"matched {len(hits)} times (rtrim); add more context",
            False,
            [h + 1 for h in hits],
        )

    f_strip = [ln.strip() for ln in f_lines]
    s_strip = [ln.strip() for ln in s_lines]
    hits = [i for i in range(len(f_lines) - win + 1) if f_strip[i : i + win] == s_strip]
    if len(hits) == 1:
        return hits[0], hits[0] + win, "indent-shift", True, []
    if len(hits) > 1:
        return (
            None,
            None,
            f"matched {len(hits)} times (whitespace-ignored); add more context",
            False,
            [h + 1 for h in hits],
        )

    pos_map: dict[str, list[int]] = {}
    for idx, ln in enumerate(f_strip):
        if ln:
            pos_map.setdefault(ln, []).append(idx)

    candidates: set[int] = set()
    max_start = len(f_lines) - win
    for offset, ln in enumerate(s_strip):
        if ln in pos_map:
            for idx in pos_map[ln]:
                start = idx - offset
                if 0 <= start <= max_start:
                    candidates.add(start)

    if not candidates:
        if max_start <= 200:
            candidates = set(range(max_start + 1))
        else:
            return None, None, "no similar region found", False, []

    target = "\n".join(s_strip)
    scored: list[tuple[float, int]] = []
    for start in candidates:
        window_text = "\n".join(f_strip[start : start + win])
        ratio = SequenceMatcher(None, target, window_text).ratio()
        scored.append((ratio, start))
    scored.sort(reverse=True)

    best_ratio, best_start = scored[0]
    second_ratio = max(
        (r for r, s in scored[1:] if abs(s - best_start) >= win),
        default=0.0,
    )
    if best_ratio < 0.85:
        return (
            None,
            None,
            f"best fuzzy match ratio too low ({best_ratio:.2f} < 0.85)",
            False,
            [],
        )
    if best_ratio - second_ratio < 0.05:
        return (
            None,
            None,
            f"ambiguous fuzzy match ({best_ratio:.2f} vs {second_ratio:.2f}); add more context",
            False,
            [],
        )
    return best_start, best_start + win, f"fuzzy {best_ratio:.2f}", True, []


@tool(
    "sloppy",
    "sloppy <<'EOF' ...",
    "Whitespace/indentation-tolerant & fuzzy SEARCH/REPLACE blocks (echoes context).",
)
def cmd_sloppy(_args: list[str], payload: str) -> int:
    blocks, err = parse_patch_blocks(payload)
    if err:
        return fail(err)
    if not blocks:
        return fail("ERROR: no valid SEARCH/REPLACE blocks found.")

    for idx, (path_str, search, replace) in enumerate(blocks, 1):
        p = Path(path_str)
        if not p.exists():
            if not search.strip():
                create_new_file(path_str, replace, idx, tool_name="sloppy")
                continue
            return fail(f"ERROR [block {idx}]: '{path_str}' does not exist.")
        if not p.is_file():
            return fail(f"ERROR [block {idx}]: '{path_str}' is not a regular file.")
        if search == "":
            return fail(
                f"ERROR [block {idx}]: '{path_str}' already exists. Refusing empty SEARCH."
            )

        content, eol = read_text_with_eol(p)
        count = content.count(search)
        if count == 1:
            pos = content.index(search)
            start_1 = content[:pos].count("\n") + 1
            end_1 = start_1 + replace.count("\n")
            new_content = content.replace(search, replace, 1)
            write_text_with_eol(p, new_content, eol)
            print(f"OK [block {idx}]: patched {path_str} (exact)")
            HUMAN.record_change(
                path_str, "modified", content, new_content, tool_name="sloppy"
            )
            echo_edit_context(p, [(start_1, end_1)])
            continue
        if count > 1:
            rc = fail(
                f"ERROR [block {idx}]: SEARCH matched {count} times in '{path_str}'."
            )
            echo_line_list(
                p,
                content.splitlines(),
                find_occurrence_lines(content, search),
                label=f"{count} matches",
            )
            return rc

        had_nl = content.endswith("\n")
        f_lines = content.splitlines()
        s_lines = search.splitlines()
        r_lines = replace.splitlines()

        start, end, mode, need_reindent, dup_lines = find_sloppy_span(f_lines, s_lines)
        if start is None or end is None:
            rc = fail(f"ERROR [block {idx}]: '{path_str}': {mode}.")
            if dup_lines:
                echo_line_list(p, f_lines, dup_lines, label="duplicate matches")
            else:
                echo_fuzzy_hint(p, f_lines, s_lines)
            return rc

        if need_reindent:
            r_lines = reindent_replace(f_lines[start:end], s_lines, r_lines)
        updated_lines = f_lines[:start] + r_lines + f_lines[end:]
        new_content = "\n".join(updated_lines)
        if updated_lines and (had_nl or end == len(f_lines)):
            new_content += "\n"
        write_text_with_eol(p, new_content, eol)
        start_1 = start + 1
        end_1 = start_1 + max(0, len(r_lines) - 1)
        risk = mode.upper() if mode.startswith("fuzzy") else mode
        print(f"OK [block {idx}]: patched {path_str} ({mode})")
        HUMAN.record_change(
            path_str,
            "modified",
            content,
            new_content,
            tool_name="sloppy",
            risk=risk,
        )
        echo_edit_context(p, [(start_1, end_1)])
    return 0


def _parse_replace_args(args: list[str]) -> tuple[bool, bool, list[str]]:
    replace_all = False
    use_regex = False
    pos: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            pos.extend(args[i + 1 :])
            break
        if tok in ("-a", "--all"):
            replace_all = True
            i += 1
        elif tok in ("-r", "--regex"):
            use_regex = True
            i += 1
        else:
            pos.extend(args[i:])
            break
    return replace_all, use_regex, pos


def _apply_regex_replace(
    p: Path,
    path_str: str,
    content: str,
    f_lines: list[str],
    old: str,
    new: str,
    replace_all: bool,
) -> tuple[str | None, int, list[tuple[int, int]]]:
    try:
        pattern = re.compile(old)
    except re.error as err:
        fail(f"ERROR: invalid regex '{old}': {err}")
        return None, 0, []
    matches = list(pattern.finditer(content))
    if not matches:
        fail(f"ERROR: regex /{old}/ not found in '{path_str}'.")
        return None, 0, []
    if len(matches) > 1 and not replace_all:
        fail(
            f"ERROR: regex /{old}/ matched {len(matches)} times in '{path_str}' "
            "(pass --all or tighten pattern)."
        )
        hit_lines = [content[: m.start()].count("\n") + 1 for m in matches]
        echo_line_list(p, f_lines, hit_lines, label=f"{len(matches)} regex matches")
        return None, 0, []
    parts: list[str] = []
    edited_ranges: list[tuple[int, int]] = []
    last = 0
    delta = 0
    try:
        for m in matches:
            rep = m.expand(new)
            parts.append(content[last : m.start()])
            parts.append(rep)
            start_1 = content[: m.start()].count("\n") + 1 + delta
            end_1 = start_1 + rep.count("\n")
            edited_ranges.append((start_1, end_1))
            delta += rep.count("\n") - m.group(0).count("\n")
            last = m.end()
    except re.error as err:
        fail(f"ERROR: invalid replacement template '{new}': {err}")
        return None, 0, []
    parts.append(content[last:])
    return "".join(parts), len(matches), edited_ranges


def _apply_literal_replace(
    p: Path,
    path_str: str,
    content: str,
    f_lines: list[str],
    old: str,
    new: str,
    replace_all: bool,
) -> tuple[str | None, int, list[tuple[int, int]]]:
    count = content.count(old)
    if count == 0:
        fail(f"ERROR: text not found in '{path_str}'.")
        echo_fuzzy_hint(p, f_lines, old.splitlines(), ctx=2)
        return None, 0, []
    if count > 1 and not replace_all:
        fail(
            f"ERROR: text matched {count} times in '{path_str}' "
            "(pass --all or add context)."
        )
        echo_line_list(
            p,
            f_lines,
            find_occurrence_lines(content, old),
            label=f"{count} matches",
        )
        return None, 0, []
    parts: list[str] = []
    edited_ranges: list[tuple[int, int]] = []
    last = 0
    delta = 0
    for _ in range(count) if replace_all else range(1):
        idx = content.find(old, last)
        parts.append(content[last:idx])
        parts.append(new)
        start_1 = content[:idx].count("\n") + 1 + delta
        end_1 = start_1 + new.count("\n")
        edited_ranges.append((start_1, end_1))
        delta += new.count("\n") - old.count("\n")
        last = idx + len(old)
    parts.append(content[last:])
    return "".join(parts), count, edited_ranges


@tool(
    "replace",
    "replace [-a|--all] [-r|--regex] <path> <old> <new>",
    "Quick inline single (or --all) literal/regex replacement (echoes context).",
)
def cmd_replace(args: list[str], _payload: str) -> int:
    replace_all, use_regex, pos = _parse_replace_args(args)
    if len(pos) != 3:
        return fail("Usage: replace [-a|--all] [-r|--regex] <path> <old> <new>")
    path_str, old, new = pos
    if not old:
        return fail("ERROR: <old> must not be empty.")
    p = Path(path_str)
    if not p.is_file():
        return fail(f"ERROR: '{path_str}' is not a readable file.")

    content, eol = read_text_with_eol(p)
    f_lines = content.splitlines()
    if use_regex:
        new_content, count, edited_ranges = _apply_regex_replace(
            p, path_str, content, f_lines, old, new, replace_all
        )
    else:
        new_content, count, edited_ranges = _apply_literal_replace(
            p, path_str, content, f_lines, old, new, replace_all
        )
    if new_content is None:
        return 1

    write_text_with_eol(p, new_content, eol)
    risk = f"BULK ({count} hits)" if (replace_all and count > 1) else ""
    print(f"OK: replaced {count} occurrence(s) in {path_str}")
    HUMAN.record_change(
        path_str,
        "modified",
        content,
        new_content,
        tool_name="replace",
        risk=risk,
    )
    echo_edit_context(p, edited_ranges, max_windows=3)
    return 0


def parse_hash_ref(
    path: Path, ref: str, lines: list[str]
) -> tuple[int | None, str | None]:
    m = HASH_REF_RE.fullmatch(ref)
    if not m:
        return None, f"invalid ref '{ref}', expected line#hash"
    lineno = int(m.group(1))
    given = m.group(2).lower()
    if lineno < 1 or lineno > len(lines):
        with_nl = [ln if ln.endswith("\n") else f"{ln}\n" for ln in lines]
        lo = max(1, len(lines) - 4)
        print_block(
            f"hint: tail of {path}:{lo}-{len(lines)} (total {len(lines)})",
            format_hash_lines(with_nl, lo, len(lines), max_lines=10),
            stream=sys.stderr,
        )
        return None, f"line {lineno} out of bounds (file has {len(lines)} lines)"
    actual = line_hash(lines[lineno - 1])
    if given != actual:
        with_nl = [ln if ln.endswith("\n") else f"{ln}\n" for ln in lines]
        lo = max(1, lineno - 4)
        hi = min(len(lines), lineno + 4)
        print_block(
            f"hint: current lines in {path}:{lo}-{hi} (total {len(lines)})",
            format_hash_lines(with_nl, lo, hi, max_lines=15),
            stream=sys.stderr,
        )
        # Look for lines matching the expected hash in case the line shifted.
        candidates = [
            idx
            for idx, ln in enumerate(lines, start=1)
            if idx != lineno and line_hash(ln) == given
        ]
        candidates.sort(key=lambda idx: abs(idx - lineno))
        shift_hint = ""
        if candidates:
            top = [f"{idx}#{given}" for idx in candidates[:3]]
            shift_hint = f"; matching #{given} moved to: {', '.join(top)}"
        return (
            None,
            f"hash mismatch at line {lineno}: expected #{given}, got {lineno}#{actual} ({lines[lineno - 1]!r}){shift_hint}",
        )
    return lineno, None


def _parse_hashline_edits(
    p: Path, payload: str, lines: list[str]
) -> tuple[list[tuple[int, int, list[str], int]] | None, str | None]:
    raw_lines = payload.replace("\r\n", "\n").splitlines()
    edits: list[tuple[int, int, list[str], int]] = []
    i = 0
    order = 0
    while i < len(raw_lines):
        header = raw_lines[i].strip()
        i += 1
        if not header or header.startswith("#"):
            continue
        parts = header.split(None, 1)
        if len(parts) != 2:
            return None, f"ERROR: invalid hashline directive '{header}'."
        op, spec = parts[0].upper(), parts[1].strip()
        m = HASH_RANGE_RE.fullmatch(spec)
        if not m:
            return None, f"ERROR: invalid line#hash spec '{spec}' in '{header}'."
        start_ln, err = parse_hash_ref(p, m.group(1), lines)
        if err or start_ln is None:
            return None, f"ERROR [{op} {spec}]: {err}"
        if m.group(2):
            end_ln, err = parse_hash_ref(p, m.group(2), lines)
            if err or end_ln is None:
                return None, f"ERROR [{op} {spec}]: {err}"
        else:
            end_ln = start_ln
        if end_ln < start_ln:
            return None, f"ERROR [{op} {spec}]: range end precedes start."

        if op == "DELETE":
            edits.append((start_ln - 1, end_ln, [], order))
            order += 1
            continue

        if op in ("AFTER", "BEFORE") and m.group(2):
            return None, f"ERROR [{op} {spec}]: {op} takes a single line#hash."
        if op not in ("REPLACE", "AFTER", "BEFORE"):
            return None, f"ERROR: unknown hashline op '{op}'."

        body: list[str] = []
        closed = False
        while i < len(raw_lines):
            if raw_lines[i].rstrip() == "END":
                i += 1
                closed = True
                break
            body.append(raw_lines[i])
            i += 1
        if not closed:
            return None, f"ERROR [{op} {spec}]: missing 'END' terminator."

        if op == "REPLACE":
            edits.append((start_ln - 1, end_ln, body, order))
        elif op == "BEFORE":
            edits.append((start_ln - 1, start_ln - 1, body, order))
        else:
            edits.append((start_ln, start_ln, body, order))
        order += 1

    if not edits:
        return None, "ERROR: no hashline operations found."

    edits.sort(key=lambda e: (e[0], e[1], e[3]))
    for prev, curr in zip(edits, edits[1:]):
        if prev[1] > curr[0]:
            return None, (
                f"ERROR: overlapping hashline edits near lines "
                f"{prev[0] + 1}-{prev[1]} and {curr[0] + 1}-{curr[1]}."
            )
    return edits, None


def _apply_hashline_edits(
    lines: list[str],
    edits: list[tuple[int, int, list[str], int]],
    had_nl: bool,
) -> tuple[str, list[tuple[int, int]]]:
    new_ranges: list[tuple[int, int]] = []
    delta = 0
    for lo, hi, body, _ in edits:
        n_start = lo + delta + 1
        n_end = n_start + max(0, len(body) - 1) if body else n_start
        new_ranges.append((n_start, n_end))
        delta += len(body) - (hi - lo)

    updated = list(lines)
    touched_eof = False
    for lo, hi, body, _ in reversed(edits):
        if hi == len(lines):
            touched_eof = True
        updated[lo:hi] = body

    new_content = "\n".join(updated)
    if updated and (had_nl or touched_eof):
        new_content += "\n"
    return new_content, new_ranges


@tool(
    "hashline",
    "hashline <path> <<'EOF' ...",
    "Edit by line#hash anchors (REPLACE / AFTER / BEFORE / DELETE; echoes context).",
)
def cmd_hashline(args: list[str], payload: str) -> int:
    if len(args) != 1:
        return fail("Usage: hashline <path> <<'EOF' ... EOF")
    p = Path(args[0])
    if not p.is_file():
        return fail(f"ERROR: '{p}' is not a readable file (use `write` for new files).")

    content, eol = read_text_with_eol(p)
    had_nl = content.endswith("\n")
    lines = content.splitlines()
    if not lines:
        return fail(f"ERROR: '{p}' is empty (use `write` to populate it).")

    edits, err = _parse_hashline_edits(p, payload, lines)
    if err or edits is None:
        return fail(err or "ERROR: failed to parse hashline edits.")

    new_content, new_ranges = _apply_hashline_edits(lines, edits, had_nl)
    write_text_with_eol(p, new_content, eol)
    print(f"OK: applied {len(edits)} hashline edit(s) to {p}")
    HUMAN.record_change(str(p), "modified", content, new_content, tool_name="hashline")
    echo_edit_context(p, new_ranges)
    return 0


def find_hunk_index(
    lines: list[str], old_lines: list[str], cursor: int, at_eof: bool, anchor: str
) -> tuple[int | None, str | None]:
    n = len(old_lines)
    if n == 0:
        if anchor:
            hits = [idx for idx in range(cursor, len(lines)) if anchor in lines[idx]]
            if len(hits) == 1:
                return hits[0] + 1, None
        return (len(lines) if at_eof else cursor), None

    if n > len(lines) - cursor:
        if at_eof:
            start = len(lines) - n
            if start >= 0 and lines[start:] == old_lines:
                return start, None
        return None, "hunk exceeds remaining file lines"

    if at_eof:
        end_pos = len(lines) - n
        if end_pos >= cursor and lines[end_pos:] == old_lines:
            return end_pos, None

    search_start = cursor
    if anchor:
        for idx in range(cursor, len(lines)):
            if anchor in lines[idx]:
                search_start = idx
                break

    for base in [search_start, cursor] if search_start != cursor else [cursor]:
        for idx in range(base, len(lines) - n + 1):
            if lines[idx : idx + n] == old_lines:
                return idx, None
        old_r = [ln.rstrip() for ln in old_lines]
        for idx in range(base, len(lines) - n + 1):
            if [ln.rstrip() for ln in lines[idx : idx + n]] == old_r:
                return idx, None
    return None, "hunk context not found"


def _parse_add_file(
    body: list[str], i: int, p: Path
) -> tuple[str | None, int, str | None]:
    new_lines: list[str] = []
    while i < len(body) and not body[i].startswith("*** "):
        ln = body[i]
        if not ln.startswith("+"):
            return None, i, f"ERROR [Add {p}]: expected '+' prefix, got {ln!r}."
        new_lines.append(ln[1:])
        i += 1
    text = ("\n".join(new_lines) + "\n") if new_lines else ""
    return text, i, None


def _parse_update_hunks(
    body: list[str], i: int, src: Path
) -> tuple[list[tuple[str, list[str], list[str], bool]] | None, int, str | None]:
    hunks: list[tuple[str, list[str], list[str], bool]] = []
    while i < len(body):
        if body[i].startswith("*** ") and body[i].strip() != "*** End of File":
            break
        if body[i].startswith("@@"):
            anchor = body[i][2:].strip()
            i += 1
        elif not body[i].strip():
            i += 1
            continue
        else:
            anchor = ""
        old_chunk: list[str] = []
        new_chunk: list[str] = []
        at_eof = False
        while i < len(body):
            ln = body[i]
            if ln.strip() == "*** End of File":
                at_eof = True
                i += 1
                break
            if ln.startswith("*** ") or ln.startswith("@@"):
                break
            i += 1
            if ln == "":
                old_chunk.append("")
                new_chunk.append("")
            elif ln[0] == " ":
                old_chunk.append(ln[1:])
                new_chunk.append(ln[1:])
            elif ln[0] == "-":
                old_chunk.append(ln[1:])
            elif ln[0] == "+":
                new_chunk.append(ln[1:])
            else:
                return None, i, f"ERROR [Update {src}]: invalid hunk line {ln!r}."
        hunks.append((anchor, old_chunk, new_chunk, at_eof))
    return hunks, i, None


def _apply_update_hunks(
    src: Path,
    lines: list[str],
    hunks: list[tuple[str, list[str], list[str], bool]],
) -> tuple[list[str] | None, list[tuple[int, int]]]:
    updated = list(lines)
    ranges: list[tuple[int, int]] = []
    cursor = 0
    for h_idx, (anchor, old_chunk, new_chunk, at_eof) in enumerate(hunks, 1):
        pos, err = find_hunk_index(updated, old_chunk, cursor, at_eof, anchor)
        if pos is None:
            fail(f"ERROR [Update {src} hunk {h_idx}]: {err}.")
            echo_fuzzy_hint(src, updated, old_chunk)
            return None, []
        updated[pos : pos + len(old_chunk)] = new_chunk
        r_start = pos + 1
        r_end = r_start + max(0, len(new_chunk) - 1)
        ranges.append((r_start, r_end))
        cursor = pos + len(new_chunk)
    return updated, ranges


def _commit_patch_ops(
    writes: list[
        tuple[Path, str, str, str, list[tuple[int, int]], Any, str, str | None]
    ],
    deletes: list[tuple[Path, Any, bool]],
) -> None:
    for p, text, eol, label, ranges, before_txt, action, moved_from in writes:
        p.parent.mkdir(parents=True, exist_ok=True)
        write_text_with_eol(p, text, eol)
        print(f"OK: {label}")
        HUMAN.record_change(
            str(p),
            action,
            before_txt,
            text,
            tool_name="apply_patch",
            risk="MOVE" if action == "moved" else "",
            moved_from=moved_from,
        )
        if ranges:
            echo_edit_context(p, ranges)
    for p, before_txt, report_del in deletes:
        if p.exists():
            p.unlink()
            print(f"OK: deleted {p}")
            if report_del:
                HUMAN.record_change(
                    str(p),
                    "deleted",
                    before_txt,
                    None,
                    tool_name="apply_patch",
                    risk="DELETE",
                )


@tool(
    "apply_patch",
    "apply_patch <<'EOF' ...",
    "Apply unified *** Begin Patch ... *** End Patch (Add/Update/Delete/Move; echoes context).",
)
def cmd_apply_patch(_args: list[str], payload: str) -> int:
    raw_lines = payload.replace("\r\n", "\n").splitlines()
    try:
        begin_idx = next(
            i for i, ln in enumerate(raw_lines) if ln.strip() == "*** Begin Patch"
        )
    except StopIteration:
        return fail("ERROR: missing '*** Begin Patch' marker.")
    try:
        end_idx = next(
            i
            for i in range(begin_idx + 1, len(raw_lines))
            if raw_lines[i].strip() == "*** End Patch"
        )
    except StopIteration:
        return fail("ERROR: missing '*** End Patch' marker.")

    body = raw_lines[begin_idx + 1 : end_idx]
    i = 0
    writes: list[
        tuple[Path, str, str, str, list[tuple[int, int]], Any, str, str | None]
    ] = []
    deletes: list[tuple[Path, Any, bool]] = []

    while i < len(body):
        line = body[i]
        i += 1
        if not line.strip():
            continue

        if line.startswith("*** Add File: "):
            p = Path(line[len("*** Add File: ") :].strip())
            if p.exists():
                return fail(f"ERROR: Add File target '{p}' already exists.")
            text, i, err = _parse_add_file(body, i, p)
            if err or text is None:
                return fail(err or f"ERROR [Add {p}]: failed to parse.")
            writes.append((p, text, "\n", f"added {p}", [], None, "created", None))
            continue

        if line.startswith("*** Delete File: "):
            p = Path(line[len("*** Delete File: ") :].strip())
            if not p.is_file():
                return fail(f"ERROR: Delete File target '{p}' does not exist.")
            deletes.append((p, read_text_for_diff(p), True))
            continue

        if line.startswith("*** Update File: "):
            src = Path(line[len("*** Update File: ") :].strip())
            if not src.is_file():
                return fail(f"ERROR: Update File target '{src}' does not exist.")
            dst = src
            if i < len(body) and body[i].startswith("*** Move to: "):
                dst = Path(body[i][len("*** Move to: ") :].strip())
                i += 1
                if dst != src and dst.exists():
                    return fail(f"ERROR: Move target '{dst}' already exists.")

            content, eol = read_text_with_eol(src)
            had_nl = content.endswith("\n")
            lines = content.splitlines()
            hunks, i, err = _parse_update_hunks(body, i, src)
            if err or hunks is None:
                return fail(err or f"ERROR [Update {src}]: failed to parse hunks.")
            if not hunks:
                return fail(f"ERROR [Update {src}]: no hunks found.")

            updated, ranges = _apply_update_hunks(src, lines, hunks)
            if updated is None:
                return 1

            new_text = "\n".join(updated)
            if updated and (had_nl or not lines):
                new_text += "\n"
            is_move = dst != src
            label = f"updated {src} -> {dst}" if is_move else f"updated {src}"
            writes.append(
                (
                    dst,
                    new_text,
                    eol,
                    label,
                    ranges,
                    content,
                    "moved" if is_move else "modified",
                    str(src) if is_move else None,
                )
            )
            if is_move:
                deletes.append((src, content, False))
            continue

        return fail(f"ERROR: unexpected directive '{line}'.")

    if not writes and not deletes:
        return fail("ERROR: empty patch.")

    _commit_patch_ops(writes, deletes)
    return 0
