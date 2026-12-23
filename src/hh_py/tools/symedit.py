"""Symbol-level structural editing tools: delete (rm-block) and move."""

from __future__ import annotations

from pathlib import Path

from ..config import Symbol, tool
from ..runtime import HUMAN, fail
from ..text_utils import echo_edit_context, read_text_with_eol, write_text_with_eol
from ..treesitter import parse_file_symbols, symbol_matches


def _parse_common_flags(
    args: list[str],
) -> tuple[list[str], int | None, bool, str | None, str | None, str | None]:
    pos: list[str] = []
    line_no: int | None = None
    dry_run = False
    scope: str | None = None
    after: str | None = None
    before: str | None = None
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in ("-n", "--dry-run"):
            dry_run = True
            i += 1
        elif tok in ("--line", "--scope", "--after", "--before"):
            if i + 1 >= len(args):
                raise ValueError(f"ERROR: {tok} requires a value.")
            val = args[i + 1]
            if tok == "--line":
                try:
                    line_no = int(val)
                except ValueError:
                    raise ValueError(f"ERROR: --line expects an integer, got '{val}'.")
            elif tok == "--scope":
                scope = val
            elif tok == "--after":
                after = val
            else:
                before = val
            i += 2
        else:
            pos.append(tok)
            i += 1
    return pos, line_no, dry_run, scope, after, before


def _select_symbol(
    symbols: list[Symbol],
    query: str | None,
    line_no: int | None,
    path: Path,
) -> tuple[Symbol | None, str | None]:
    candidates = symbols
    if query:
        candidates = [s for s in candidates if symbol_matches(s, query)]
    if line_no is not None:
        containing = [s for s in candidates if s.start_line <= line_no <= s.end_line]
        if containing:
            containing.sort(key=lambda s: (s.end_line - s.start_line, -s.depth))
            return containing[0], None
        return None, f"ERROR: no matching symbol contains line {line_no} in '{path}'."
    if not candidates:
        return None, f"ERROR: symbol '{query}' not found in '{path}'."
    if len(candidates) > 1:
        hints = ", ".join(
            f"{s.qual_name}:{s.start_line}-{s.end_line}" for s in candidates[:5]
        )
        return (
            None,
            f"ERROR: symbol '{query}' is ambiguous in '{path}': {hints} (pass --line N).",
        )
    return candidates[0], None


def _remove_span(lines: list[str], start_1: int, end_1: int) -> list[str]:
    lo = max(0, start_1 - 1)
    hi = min(len(lines), end_1)
    updated = lines[:lo] + lines[hi:]
    # Trim one redundant blank line created at the deletion seam.
    if (
        0 < lo < len(updated)
        and updated[lo].strip() == ""
        and updated[lo - 1].strip() == ""
    ):
        del updated[lo]
    return updated


def _run_delete(args: list[str], *, tool_name: str) -> int:
    try:
        pos, line_no, dry_run, scope, _, _ = _parse_common_flags(args)
    except ValueError as err:
        return fail(str(err))
    if not pos or len(pos) > 2:
        return fail(
            f"Usage: {tool_name} <path> [symbol] [--line N] [--scope S] [--dry-run]"
        )
    path = Path(pos[0])
    query = pos[1] if len(pos) == 2 else None
    if query is None and line_no is None:
        return fail(f"ERROR: provide a symbol name or --line N.")

    symbols, _, _, err = parse_file_symbols(path, scope=scope, max_depth=5)
    if err:
        return fail(err)
    sym, sel_err = _select_symbol(symbols, query, line_no, path)
    if sel_err or sym is None:
        return fail(sel_err or "ERROR: symbol not found.")

    content, eol = read_text_with_eol(path)
    had_nl = content.endswith("\n")
    lines = content.splitlines()
    updated = _remove_span(lines, sym.start_line, sym.end_line)
    new_content = "\n".join(updated)
    if updated and had_nl:
        new_content += "\n"

    if dry_run:
        print(
            f"DRY-RUN: would delete {sym.kind} {sym.qual_name} "
            f"({path}:{sym.start_line}-{sym.end_line}, {sym.end_line - sym.start_line + 1} lines)"
        )
        return 0

    write_text_with_eol(path, new_content, eol)
    print(
        f"OK: deleted {sym.kind} {sym.qual_name} "
        f"({path}:{sym.start_line}-{sym.end_line})"
    )
    HUMAN.record_change(
        str(path),
        "modified",
        content,
        new_content,
        tool_name=tool_name,
        risk="DELETE",
    )
    if updated:
        anchor = min(sym.start_line, len(updated))
        echo_edit_context(path, [(anchor, anchor)])
    return 0


@tool(
    "delete",
    "delete <path> [symbol] [--line N] [--scope S] [--dry-run]",
    "Delete a symbol block (with attached attributes/decorators/comments) via tree-sitter.",
)
def cmd_delete(args: list[str], _payload: str) -> int:
    return _run_delete(args, tool_name="delete")


@tool(
    "rm-block",
    "rm-block <path> [symbol] [--line N] [--scope S] [--dry-run]",
    "Alias of `delete`: remove a symbol block via tree-sitter.",
)
def cmd_rm_block(args: list[str], _payload: str) -> int:
    return _run_delete(args, tool_name="rm-block")


@tool(
    "move",
    "move <src> <symbol> <dst> [--after <sym> | --before <sym>] [--line N] [--scope S] [--dry-run]",
    "Move a symbol block (with attached attributes/decorators/comments) within or across files.",
)
def cmd_move(args: list[str], _payload: str) -> int:
    try:
        pos, line_no, dry_run, scope, after, before = _parse_common_flags(args)
    except ValueError as err:
        return fail(str(err))
    if len(pos) != 3:
        return fail(
            "Usage: move <src> <symbol> <dst> [--after <sym> | --before <sym>] [--line N] [--scope S] [--dry-run]"
        )
    if after and before:
        return fail("ERROR: pass at most one of --after or --before.")

    src = Path(pos[0])
    query = pos[1]
    dst = Path(pos[2])
    same_file = src.resolve() == dst.resolve()

    src_syms, _, _, err = parse_file_symbols(src, scope=scope, max_depth=5)
    if err:
        return fail(err)
    sym, sel_err = _select_symbol(src_syms, query, line_no, src)
    if sel_err or sym is None:
        return fail(sel_err or "ERROR: source symbol not found.")

    src_content, src_eol = read_text_with_eol(src)
    src_had_nl = src_content.endswith("\n")
    src_lines = src_content.splitlines()
    block = src_lines[sym.start_line - 1 : sym.end_line]
    src_after = _remove_span(src_lines, sym.start_line, sym.end_line)

    if same_file:
        dst_lines = src_after
        dst_eol = src_eol
        dst_had_nl = src_had_nl
        dst_orig: str | None = src_content
        dst_syms = src_syms
        if after or before:
            anchor_q = after or before
            assert anchor_q is not None
            anc, anc_err = _select_symbol(dst_syms, anchor_q, None, dst)
            if anc_err or anc is None:
                return fail(anc_err or "ERROR: anchor symbol not found.")
            if anc.start_line == sym.start_line and anc.end_line == sym.end_line:
                return fail("ERROR: cannot move symbol relative to itself.")
            # Adjust anchor line after removing the source block.
            removed_len = len(src_lines) - len(src_after)
            anc_s = anc.start_line - (
                removed_len if anc.start_line > sym.end_line else 0
            )
            anc_e = anc.end_line - (removed_len if anc.end_line > sym.end_line else 0)
            ins_idx = anc_e if after else anc_s - 1
        else:
            ins_idx = len(dst_lines)
    else:
        if dst.exists():
            dst_orig, dst_eol = read_text_with_eol(dst)
            dst_had_nl = dst_orig.endswith("\n")
            dst_lines = dst_orig.splitlines()
            if after or before:
                dst_syms, _, _, d_err = parse_file_symbols(
                    dst, scope=scope, max_depth=5
                )
                if d_err:
                    return fail(d_err)
                anchor_q = after or before
                assert anchor_q is not None
                anc, anc_err = _select_symbol(dst_syms, anchor_q, None, dst)
                if anc_err or anc is None:
                    return fail(anc_err or "ERROR: anchor symbol not found.")
                ins_idx = anc.end_line if after else anc.start_line - 1
            else:
                ins_idx = len(dst_lines)
        else:
            if after or before:
                return fail(
                    f"ERROR: destination '{dst}' does not exist yet (cannot use --after/--before)."
                )
            dst_orig = None
            dst_eol = src_eol
            dst_had_nl = True
            dst_lines = []
            ins_idx = 0

    ins_idx = max(0, min(len(dst_lines), ins_idx))
    insert_chunk = list(block)
    if ins_idx > 0 and dst_lines[ins_idx - 1].strip() != "":
        insert_chunk = [""] + insert_chunk
    if ins_idx < len(dst_lines) and dst_lines[ins_idx].strip() != "":
        insert_chunk = insert_chunk + [""]
    dst_after = dst_lines[:ins_idx] + insert_chunk + dst_lines[ins_idx:]

    dst_text = "\n".join(dst_after)
    if dst_after and dst_had_nl:
        dst_text += "\n"

    if dry_run:
        target = f"{dst} (line {ins_idx + 1})"
        print(
            f"DRY-RUN: would move {sym.kind} {sym.qual_name} "
            f"from {src}:{sym.start_line}-{sym.end_line} -> {target}"
        )
        return 0

    if same_file:
        write_text_with_eol(src, dst_text, src_eol)
        print(f"OK: moved {sym.kind} {sym.qual_name} within {src}")
        HUMAN.record_change(
            str(src), "modified", src_content, dst_text, tool_name="move"
        )
        new_start = ins_idx + (2 if insert_chunk and insert_chunk[0] == "" else 1)
        echo_edit_context(src, [(new_start, new_start + len(block) - 1)])
        return 0

    src_text = "\n".join(src_after)
    if src_after and src_had_nl:
        src_text += "\n"
    dst.parent.mkdir(parents=True, exist_ok=True)
    write_text_with_eol(src, src_text, src_eol)
    write_text_with_eol(dst, dst_text, dst_eol)
    print(
        f"OK: moved {sym.kind} {sym.qual_name} ({src}:{sym.start_line}-{sym.end_line} -> {dst})"
    )
    HUMAN.record_change(str(src), "modified", src_content, src_text, tool_name="move")
    HUMAN.record_change(
        str(dst),
        "created" if dst_orig is None else "modified",
        dst_orig,
        dst_text,
        tool_name="move",
    )
    new_start = ins_idx + (2 if insert_chunk and insert_chunk[0] == "" else 1)
    echo_edit_context(dst, [(new_start, new_start + len(block) - 1)])
    return 0
