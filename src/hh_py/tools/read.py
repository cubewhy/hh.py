"""Read-only inspection commands: files, slice, outline, sym."""

from __future__ import annotations

import re
import sys
from difflib import SequenceMatcher
from pathlib import Path

from ..config import DEFAULT_TIMEOUT, Symbol, tool
from ..log import HUMAN
from ..runtime import fail, parse_timeout_value, print_block, split_cli_args
from ..text_utils import line_hash, read_lines
from ..treesitter import SHORT_KIND, parse_file_symbols, symbol_matches


@tool(
    "files",
    "files <path1> [path2 ...]",
    "Dump full files with line#hash prefixes for `hashline` edits.",
)
def cmd_files(args: list[str], _payload: str) -> int:
    if not args:
        return fail("Usage: files <path1> [path2 ...]")
    rc = 0
    for arg in args:
        try:
            p, lines = read_lines(arg)
        except FileNotFoundError as err:
            rc = fail(str(err))
            continue
        HUMAN.read_op(f"files {p} ({len(lines)} lines)")
        numbered = "".join(
            f"{i:>4}#{line_hash(line)}| {line}" for i, line in enumerate(lines, 1)
        )
        print_block(f"{p} ({len(lines)} lines)", numbered)
    return rc


@tool(
    "slice",
    "slice <path:start-end> [...]",
    "Read line ranges (1-indexed, inclusive) with line#hash prefixes.",
)
def cmd_slice(args: list[str], _payload: str) -> int:
    if not args:
        return fail("Usage: slice <path:start-end> [path2:s-e ...]")
    rc = 0
    for spec in args:
        m = re.fullmatch(r"(.+):(\d+)-(\d+)", spec)
        if not m:
            rc = fail(f"ERROR: invalid slice '{spec}', expected path:start-end")
            continue
        path_str, s_str, e_str = m.groups()
        try:
            p, lines = read_lines(path_str)
        except FileNotFoundError as err:
            rc = fail(str(err))
            continue
        start = max(1, int(s_str))
        end = min(len(lines), int(e_str))
        if start > len(lines) or start > end:
            rc = fail(
                f"ERROR: range {start}-{end} out of bounds for {p} ({len(lines)} lines)"
            )
            continue
        HUMAN.read_op(f"slice {p}:{start}-{end}")
        body = "".join(
            f"{i:>4}#{line_hash(lines[i - 1])}| {lines[i - 1]}"
            for i in range(start, end + 1)
        )
        print_block(f"{p}:{start}-{end} (total {len(lines)})", body)
    return rc


@tool(
    "outline",
    "outline [-d DEPTH] [-l LANG|--scope SCOPE] [-t SEC] <path1> [path2 ...]",
    "Print symbol skeleton with start#hash..end#hash ranges via tree-sitter CLI.",
)
def cmd_outline(args: list[str], _payload: str) -> int:
    max_depth = 3
    scope: str | None = None
    timeout: float | None = DEFAULT_TIMEOUT
    paths: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            paths.extend(args[i + 1 :])
            break
        if tok in ("-d", "--depth"):
            if i + 1 >= len(args):
                return fail(f"ERROR: missing value for {tok}.")
            try:
                max_depth = max(0, int(args[i + 1]))
            except ValueError:
                return fail(f"ERROR: invalid depth '{args[i + 1]}'.")
            i += 2
        elif tok in ("-l", "--lang", "--scope"):
            if i + 1 >= len(args):
                return fail(f"ERROR: missing value for {tok}.")
            scope = args[i + 1]
            i += 2
        elif tok in ("-t", "--timeout"):
            if i + 1 >= len(args):
                return fail(f"ERROR: missing value for {tok}.")
            try:
                timeout = parse_timeout_value(args[i + 1])
            except ValueError:
                return fail(f"ERROR: invalid timeout '{args[i + 1]}'.")
            i += 2
        else:
            paths.append(tok)
            i += 1

    if not paths:
        return fail(
            "Usage: outline [-d DEPTH] [-l LANG|--scope SCOPE] [-t SEC] <path1> [path2 ...]"
        )

    rc = 0
    for path_str in paths:
        p = Path(path_str)
        symbols, src_lines, has_errs, err = parse_file_symbols(
            p, scope=scope, timeout=timeout, max_depth=max_depth
        )
        if err:
            rc = fail(err)
            continue
        HUMAN.read_op(f"outline {p} ({len(symbols)} symbols)")
        if not symbols:
            note = " (parse errors)" if has_errs else ""
            print_block(
                f"{p} ({len(src_lines)} lines{note})",
                "(no symbols found; use slice or files)",
            )
            continue
        rows: list[str] = []
        for sym in symbols:
            sh = line_hash(src_lines[sym.start_line - 1])
            eh = line_hash(src_lines[sym.end_line - 1])
            indent = "  " * sym.depth
            rows.append(
                f"{sym.start_line:>4}#{sh}..{sym.end_line:<4}#{eh}  "
                f"{indent}{sym.kind} {sym.name}  | {sym.signature}"
            )
        note = ", parse errors" if has_errs else ""
        print_block(
            f"{p} outline ({len(symbols)} symbols, {len(src_lines)} lines{note})",
            "\n".join(rows),
        )
    return rc


@tool(
    "sym",
    "sym [-l LANG|--scope SCOPE] [-t SEC] <path> <name1> [name2 ...]",
    "Dump full definition(s) of symbol(s) with line#hash prefixes via tree-sitter CLI.",
)
def cmd_sym(args: list[str], _payload: str) -> int:
    scope: str | None = None
    timeout: float | None = DEFAULT_TIMEOUT
    pos: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            pos.extend(args[i + 1 :])
            break
        if tok in ("-l", "--lang", "--scope"):
            if i + 1 >= len(args):
                return fail(f"ERROR: missing value for {tok}.")
            scope = args[i + 1]
            i += 2
        elif tok in ("-t", "--timeout"):
            if i + 1 >= len(args):
                return fail(f"ERROR: missing value for {tok}.")
            try:
                timeout = parse_timeout_value(args[i + 1])
            except ValueError:
                return fail(f"ERROR: invalid timeout '{args[i + 1]}'.")
            i += 2
        else:
            pos.append(tok)
            i += 1

    if len(pos) < 2:
        return fail(
            "Usage: sym [-l LANG|--scope SCOPE] [-t SEC] <path> <name1> [name2 ...]"
        )

    p = Path(pos[0])
    names = pos[1:]
    symbols, src_lines, has_errs, err = parse_file_symbols(
        p, scope=scope, timeout=timeout, max_depth=99
    )
    if err:
        return fail(err)

    rc = 0
    for q in names:
        hits = [s for s in symbols if symbol_matches(s, q)]
        if not hits:
            rc = fail(f"ERROR: symbol '{q}' not found in '{p}'.")
            ql = q.lower()
            near = [
                s
                for s in symbols
                if ql in s.name.lower() or ql in s.qual_name.lower()
            ]
            if not near:
                scored = sorted(
                    (
                        (SequenceMatcher(None, ql, s.name.lower()).ratio(), s)
                        for s in symbols
                    ),
                    key=lambda x: x[0],
                    reverse=True,
                )
                near = [s for r, s in scored if r >= 0.45][:10]
            if near:
                hint = "\n".join(
                    f"  {s.kind} {s.qual_name} ({s.start_line}-{s.end_line})"
                    for s in near[:15]
                )
                print_block(f"hint: similar symbols in {p}", hint, stream=sys.stderr)
            continue

        HUMAN.read_op(f"sym {p} {q} ({len(hits)} hit(s))")
        cap = 5
        for sym in hits[:cap]:
            body = "".join(
                f"{ln:>4}#{line_hash(src_lines[ln - 1])}| {src_lines[ln - 1]}"
                for ln in range(sym.start_line, sym.end_line + 1)
            )
            note = ", parse errors" if has_errs else ""
            print_block(
                f"{p}:{sym.start_line}-{sym.end_line} "
                f"({sym.kind} {sym.qual_name}, total {len(src_lines)}{note})",
                body,
            )
        if len(hits) > cap:
            print(
                f"... ({len(hits) - cap} more matches for '{q}' in '{p}'; qualify with Parent.name)",
                file=sys.stderr,
            )
    return rc
