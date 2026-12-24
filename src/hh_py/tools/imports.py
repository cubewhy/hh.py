"""Fast import insertion command: import <path> <statement...>."""

from __future__ import annotations

import re
from pathlib import Path

from ..config import tool
from ..langs import get_lang_for_path
from ..log import HUMAN
from ..runtime import fail
from ..text_utils import line_hash, read_lines

_IMPORT_LINE_RE: dict[str, re.Pattern[str]] = {
    "python": re.compile(r"^\s*(?:import\s+|from\s+\S+\s+import\s+)"),
    "kotlin": re.compile(r"^\s*import\s+"),
    "java": re.compile(r"^\s*import\s+(?:static\s+)?"),
    "rust": re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+"),
    "javascript": re.compile(r"^\s*import\s+|^\s*(?:const|let|var)\s+.*=\s*require\("),
    "typescript": re.compile(r"^\s*import\s+|^\s*(?:const|let|var)\s+.*=\s*require\("),
    "go": re.compile(r"^\s*import\s+"),
    "c": re.compile(r"^\s*#\s*include\s+"),
    "cpp": re.compile(r"^\s*#\s*include\s+"),
    "csharp": re.compile(r"^\s*using\s+"),
    "swift": re.compile(r"^\s*import\s+"),
    "ruby": re.compile(r"^\s*require(?:_relative)?\s+"),
    "php": re.compile(r"^\s*use\s+"),
}

_HEADER_PREFIX_RE = re.compile(
    r"^\s*(?:#!|package\s+|from\s+__future__\s+import\s+|#pragma\s+once)"
)


def _norm_stmt(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip()).rstrip(";")


def _find_insert_index(lines: list[str], lang_name: str | None) -> tuple[int, bool]:
    """Return (0-based insert index, whether an existing import block was found)."""
    imp_re = _IMPORT_LINE_RE.get(lang_name or "")
    last_import = -1
    last_header = -1
    in_py_doc = False
    py_doc_delim = ""

    for idx, raw in enumerate(lines):
        s = raw.strip()
        if not s:
            continue

        if lang_name == "python":
            if in_py_doc:
                if py_doc_delim in s:
                    in_py_doc = False
                    last_header = idx
                continue
            if idx == 0 or last_header == idx - 1 or all(not l.strip() for l in lines[:idx]):
                if s.startswith(('"""', "'''")):
                    delim = s[:3]
                    if s.count(delim) >= 2 and len(s) > 3:
                        last_header = idx
                        continue
                    in_py_doc = True
                    py_doc_delim = delim
                    continue

        if _HEADER_PREFIX_RE.match(s):
            last_header = idx
            continue

        if imp_re and imp_re.match(s):
            last_import = idx
            continue

        if last_import >= 0:
            break

        # Skip leading comments before imports
        if s.startswith(("#", "//", "/*", "*")):
            last_header = idx
            continue
        break

    if last_import >= 0:
        return last_import + 1
    if last_header >= 0:
        return last_header + 1
    return 0


@tool(
    "import",
    "import <path> <stmt1> [stmt2 ...]",
    "Insert import/use/include statement(s) at the top import block with automatic deduplication.",
)
def cmd_import(args: list[str], payload: str) -> int:
    if not args:
        return fail("Usage: import <path> <stmt1> [stmt2 ...] (or heredoc of statements)")

    path_str = args[0]
    stmts = [s.strip() for s in args[1:] if s.strip()]
    if payload:
        stmts.extend(line.strip() for line in payload.splitlines() if line.strip())
    if not stmts:
        return fail("ERROR: no import statements provided.")

    try:
        p, lines = read_lines(path_str)
    except FileNotFoundError as err:
        return fail(str(err))

    old_text = "".join(lines)
    lang = get_lang_for_path(p)
    lang_name = lang.name if lang else None

    existing = {_norm_stmt(line) for line in lines if line.strip()}
    to_add: list[str] = []
    skipped = 0
    for stmt in stmts:
        norm = _norm_stmt(stmt)
        if not norm or norm in existing:
            skipped += 1
            continue
        existing.add(norm)
        to_add.append(stmt + "\n")

    if not to_add:
        print(f"OK: no new imports needed for {p} ({skipped} already present).")
        return 0

    insert_at = _find_insert_index(lines, lang_name)
    new_lines = lines[:insert_at] + to_add + lines[insert_at:]
    new_text = "".join(new_lines)
    p.write_text(new_text, encoding="utf-8")

    HUMAN.record_change(str(p), "modified", old_text, new_text, tool_name="import")
    start_1 = max(1, insert_at)
    end_1 = min(len(new_lines), insert_at + len(to_add) + 1)
    ctx = "".join(
        f"{ln:>4}#{line_hash(new_lines[ln - 1])}| {new_lines[ln - 1]}"
        for ln in range(start_1, end_1 + 1)
    )
    print(f"OK: added {len(to_add)} import(s) to {p} ({skipped} skipped).")
    print(f"{p}:{start_1}-{end_1} (total {len(new_lines)})")
    print(ctx, end="")
    return 0
