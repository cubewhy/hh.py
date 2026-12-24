"""Read-only inspection commands: files, slice, hash, outline, sym, tree, pack."""

from __future__ import annotations

import re
import sys
from difflib import SequenceMatcher
from pathlib import Path

from ..config import DEFAULT_TIMEOUT, IGNORE_DIRS, tool
from ..log import HUMAN
from ..runtime import fail, parse_timeout_value, print_block
from ..text_utils import line_hash, read_lines
from ..treesitter import parse_file_symbols, symbol_matches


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


def _parse_line_spec(spec: str, total: int) -> tuple[list[int] | None, str | None]:
    selected: set[int] = set()
    for part in spec.split(","):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            return None, f"invalid line spec '{part}'"
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else start
        if end < start:
            return None, f"range end precedes start in '{part}'"
        if start < 1 or end > total:
            return None, f"range {start}-{end} out of bounds (total {total} lines)"
        selected.update(range(start, end + 1))
    return sorted(selected), None


@tool(
    "hash",
    "hash <path[:line|start-end[,...]]> [...]",
    "Batch-print line#hash anchors for specific line(s), ranges, or whole files.",
)
def cmd_hash(args: list[str], _payload: str) -> int:
    if not args:
        return fail("Usage: hash <path[:line|start-end[,...]]> [...]")
    rc = 0
    for arg in args:
        m = re.fullmatch(r"(.+):(\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)", arg)
        if m:
            path_str, line_spec = m.groups()
        else:
            path_str, line_spec = arg, None
        try:
            p, lines = read_lines(path_str)
        except FileNotFoundError as err:
            rc = fail(str(err))
            continue
        if line_spec is None:
            nums = list(range(1, len(lines) + 1))
            header = f"{p} ({len(lines)} lines)"
            op_label = f"hash {p} ({len(lines)} lines)"
        else:
            nums, err_msg = _parse_line_spec(line_spec, len(lines))
            if err_msg or nums is None:
                rc = fail(f"ERROR [{arg}]: {err_msg}")
                continue
            header = f"{p}:{line_spec} ({len(nums)} line(s), total {len(lines)})"
            op_label = f"hash {p}:{line_spec}"
        HUMAN.read_op(op_label)
        body = "".join(
            f"{i:>4}#{line_hash(lines[i - 1])}| {lines[i - 1]}" for i in nums
        )
        print_block(header, body)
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
                s for s in symbols if ql in s.name.lower() or ql in s.qual_name.lower()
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


def _count_file_lines(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return "unreadable"
    if b"\x00" in data[:8192]:
        return "binary"
    if not data:
        return "0"
    return str(data.count(b"\n") + (0 if data.endswith(b"\n") else 1))


def _render_tree(
    root: Path,
    prefix: str,
    depth: int,
    max_depth: int | None,
    show_all: bool,
    out: list[str],
    stats: list[int],
) -> None:
    try:
        entries = sorted(
            root.iterdir(),
            key=lambda e: (not e.is_dir(), e.name.lower()),
        )
    except OSError as err:
        out.append(f"{prefix}└── [error: {err.strerror}]")
        return

    visible: list[Path] = []
    for entry in entries:
        if not show_all and entry.name.startswith("."):
            continue
        if not show_all and entry.is_dir() and entry.name in IGNORE_DIRS:
            continue
        visible.append(entry)

    for idx, entry in enumerate(visible):
        is_last = idx == len(visible) - 1
        connector = "└── " if is_last else "├── "
        if entry.is_symlink():
            try:
                target = entry.readlink()
            except OSError:
                target = Path("?")
            out.append(f"{prefix}{connector}{entry.name} -> {target}")
            continue
        if entry.is_dir():
            stats[0] += 1
            out.append(f"{prefix}{connector}{entry.name}/")
            if max_depth is None or depth < max_depth:
                ext = "    " if is_last else "│   "
                _render_tree(
                    entry, prefix + ext, depth + 1, max_depth, show_all, out, stats
                )
        else:
            count = _count_file_lines(entry)
            stats[1] += 1
            if count.isdigit():
                stats[2] += int(count)
                suffix = f" ({count} lines)"
            else:
                suffix = f" ({count})"
            out.append(f"{prefix}{connector}{entry.name}{suffix}")


@tool(
    "tree",
    "tree [-d DEPTH] [-a|--all] [path...]",
    "Print directory tree with per-file line counts (skips dotfiles and IGNORE_DIRS by default).",
)
def cmd_tree(args: list[str], _payload: str) -> int:
    max_depth: int | None = None
    show_all = False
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
                max_depth = max(1, int(args[i + 1]))
            except ValueError:
                return fail(f"ERROR: invalid depth '{args[i + 1]}'.")
            i += 2
        elif tok in ("-a", "--all"):
            show_all = True
            i += 1
        else:
            paths.append(tok)
            i += 1

    targets = paths or ["."]
    rc = 0
    for target in targets:
        root = Path(target)
        if not root.exists():
            rc = fail(f"ERROR: path not found: {target}")
            continue
        if root.is_file():
            count = _count_file_lines(root)
            HUMAN.read_op(f"tree {target}")
            print_block(f"{target} ({count} lines)", target)
            continue
        out = [f"{target.rstrip('/') or '.'}/"]
        stats = [0, 0, 0]  # dirs, files, lines
        _render_tree(root, "", 1, max_depth, show_all, out, stats)
        summary = f"{stats[0]} dirs, {stats[1]} files, {stats[2]} lines"
        HUMAN.read_op(f"tree {target} ({summary})")
        print_block(f"{target} ({summary})", "\n".join(out))
    return rc


def _collect_pack_files(target: Path, show_all: bool) -> list[Path]:
    if target.is_file():
        return [target]
    files: list[Path] = []
    for entry in sorted(
        target.iterdir(),
        key=lambda e: (not e.is_dir(), e.name.lower()),
    ):
        if not show_all and entry.name.startswith("."):
            continue
        if not show_all and entry.is_dir() and entry.name in IGNORE_DIRS:
            continue
        if entry.is_symlink():
            continue
        if entry.is_dir():
            files.extend(_collect_pack_files(entry, show_all))
        elif entry.is_file():
            files.append(entry)
    return files


@tool(
    "pack",
    "pack [-a|--all] [--hash] [--changed] [path...]",
    "Dump full files cleanly (no line#hash noise unless --hash is passed); skips dotfiles, IGNORE_DIRS, and binaries.",
)
def cmd_pack(args: list[str], _payload: str) -> int:
    from ..snapshot import git_changed_files

    show_all = False
    with_hash = False
    changed_only = False
    paths: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            paths.extend(args[i + 1 :])
            break
        if tok in ("-a", "--all"):
            show_all = True
            i += 1
        elif tok == "--hash":
            with_hash = True
            i += 1
        elif tok == "--changed":
            changed_only = True
            i += 1
        else:
            paths.append(tok)
            i += 1

    collected: list[Path] = []
    rc = 0
    if changed_only:
        changed = git_changed_files()
        if changed is None:
            return fail("ERROR: --changed requires a git repository.")
        if paths:
            prefixes = [Path(p).resolve() for p in paths]
            collected = [
                f
                for f in changed
                if any(f.resolve() == pref or pref in f.resolve().parents for pref in prefixes)
            ]
        else:
            collected = changed
    else:
        targets = paths or ["."]
        for target in targets:
            root = Path(target)
            if not root.exists():
                rc = fail(f"ERROR: path not found: {target}")
                continue
            collected.extend(_collect_pack_files(root, show_all))
    total_files = 0
    total_lines = 0
    for p in collected:
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines(keepends=True)
        total_files += 1
        total_lines += len(lines)
        if with_hash:
            body = "".join(
                f"{idx:>4}#{line_hash(ln)}| {ln}" for idx, ln in enumerate(lines, 1)
            )
        else:
            body = text
        print_block(f"{p} ({len(lines)} lines)", body)

    HUMAN.read_op(f"pack ({total_files} files, {total_lines} lines)")
    return rc
