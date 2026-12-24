"""Code quality and refactoring radar commands: smell, dupes."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..config import DIFF_MAX_FILE_BYTES, IGNORE_DIRS, SNAPSHOT_MAX_WALK_FILES, TSNode, tool
from ..langs import LangSpec, all_code_exts, get_lang_for_path
from ..runtime import fail
from ..text_utils import line_hash
from ..treesitter import (
    CALLABLE_KINDS,
    collect_symbols,
    parse_file_ast,
    slice_node_text,
    ts_line_span,
)


def _git_changed_files() -> list[Path] | None:
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "-uall"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    exts = all_code_exts()
    out: list[Path] = []
    seen: set[Path] = set()
    for raw in proc.stdout.splitlines():
        if len(raw) < 4:
            continue
        entry = raw[3:].strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip()
        if entry.startswith('"') and entry.endswith('"'):
            entry = entry[1:-1]
        p = Path(entry)
        if not p.is_file() or p.suffix.lower() not in exts:
            continue
        try:
            if p.stat().st_size > DIFF_MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        rp = p.resolve()
        if rp not in seen:
            seen.add(rp)
            out.append(p)
    return out


def _iter_code_files(paths: list[str], changed_only: bool = False) -> list[Path]:
    if changed_only:
        changed = _git_changed_files()
        if changed is not None:
            if not paths:
                return changed
            prefixes = [Path(p).resolve() for p in paths]
            return [
                f
                for f in changed
                if any(f.resolve() == pref or pref in f.resolve().parents for pref in prefixes)
            ]

    exts = all_code_exts()
    targets = [Path(p) for p in paths] if paths else [Path(".")]
    found: list[Path] = []
    seen: set[Path] = set()
    for t in targets:
        if t.is_file():
            rp = t.resolve()
            if rp not in seen:
                seen.add(rp)
                found.append(t)
            continue
        if not t.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(t):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
            base = Path(dirpath)
            for fname in sorted(filenames):
                if len(found) >= SNAPSHOT_MAX_WALK_FILES:
                    return found
                p = base / fname
                if p.suffix.lower() not in exts:
                    continue
                try:
                    if p.stat().st_size > DIFF_MAX_FILE_BYTES:
                        continue
                except OSError:
                    continue
                rp = p.resolve()
                if rp not in seen:
                    seen.add(rp)
                    found.append(p)
    return found


def _rel_label(p: Path) -> str:
    try:
        return p.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return p.as_posix()


def _index_callable_nodes(roots: list[TSNode]) -> dict[tuple[int, int], TSNode]:
    mapping: dict[tuple[int, int], TSNode] = {}

    def walk(nodes: list[TSNode]) -> None:
        for node in nodes:
            if node.kind in CALLABLE_KINDS:
                span = ts_line_span(node)
                mapping.setdefault(span, node)
            walk(node.children)

    walk(roots)
    return mapping


def _split_top_level(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch in "([{<":
            depth += 1
        elif ch in ")]}>" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            item = "".join(buf).strip()
            if item:
                parts.append(item)
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _count_ast_params(node: TSNode, raw_lines: list[bytes], lang: LangSpec) -> int:
    if not lang.param_containers:
        return 0
    for child in node.children:
        if child.kind in lang.param_containers:
            text = slice_node_text(raw_lines, child).strip()
            if text.startswith("(") and text.endswith(")"):
                text = text[1:-1].strip()
            if not text:
                return 0
            parts = [
                p for p in _split_top_level(text)
                if p not in lang.param_ignore and p not in ("*", "/")
            ]
            return len(parts)
    return 0


def _measure_ast_complexity(node: TSNode, lang: LangSpec) -> tuple[int, int]:
    """Return (max_nesting_depth, cyclomatic_complexity) directly from AST nodes."""
    cc = 1
    max_depth = 0

    def walk(cur: TSNode, depth: int) -> None:
        nonlocal cc, max_depth
        next_depth = depth
        if cur is not node:
            if cur.kind in lang.branch_nodes:
                cc += 1
            if cur.kind in lang.nest_nodes:
                next_depth = depth + 1
                if next_depth > max_depth:
                    max_depth = next_depth
        for ch in cur.children:
            if ch is not cur and ch.kind in CALLABLE_KINDS:
                # Nested functions are scored on their own entry rather than inflating parent.
                continue
            walk(ch, next_depth)

    walk(node, 0)
    return max_depth, cc


def _scan_file_smells(
    fpath: Path,
    max_lines: int,
    max_depth: int,
    max_cc: int,
    max_params: int,
    max_file: int,
) -> list[tuple[int, str]]:
    lang = get_lang_for_path(fpath)
    if lang is None:
        return []
    try:
        src_lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []

    out: list[tuple[int, str]] = []
    label = _rel_label(fpath)
    if len(src_lines) > max_file:
        out.append(
            (
                len(src_lines) - max_file,
                f"[LARGE_FILE] {label} ({len(src_lines)} lines > {max_file})",
            )
        )
    if len(src_lines) < 3:
        return out

    roots, raw_lines, full_src_lines, _, err = parse_file_ast(fpath, timeout=10)
    if err or not roots:
        return out

    symbols = []
    collect_symbols(roots, raw_lines, full_src_lines, symbols, max_depth=3)
    node_map = _index_callable_nodes(roots)

    for sym in symbols:
        if sym.kind not in ("fn", "method", "function", "constructor", "ctor"):
            continue
        start_1, end_1 = sym.start_line, sym.end_line
        length = max(1, end_1 - start_1 + 1)
        if start_1 - 1 >= len(src_lines):
            continue
        node = node_map.get((start_1, end_1))
        if node is None:
            continue

        depth, cc = _measure_ast_complexity(node, lang)
        params = _count_ast_params(node, raw_lines, lang)
        lh = line_hash(src_lines[start_1 - 1])

        tags: list[str] = []
        score = 0
        if length > max_lines:
            tags.append(f"lines={length}")
            score += length - max_lines
        if depth > max_depth:
            tags.append(f"depth={depth}")
            score += (depth - max_depth) * 15
        if cc > max_cc:
            tags.append(f"cc={cc}")
            score += (cc - max_cc) * 6
        if params > max_params:
            tags.append(f"params={params}")
            score += (params - max_params) * 8

        if tags:
            out.append(
                (
                    score,
                    f"[SMELL] {label}:{start_1}#{lh} ({start_1}-{end_1}) {sym.qual_name}: {', '.join(tags)}",
                )
            )
    return out


@tool(
    "smell",
    "smell [path...] [--changed] [--max-lines N] [--max-depth N] [--max-cc N] [--max-params N] [--max-file N] [--top N]",
    "Scan for code smells / spaghetti hotspots using tree-sitter AST metrics and LANG_REGISTRY.",
)
def cmd_smell(args: list[str], payload: str) -> int:
    max_lines = 60
    max_depth = 4
    max_cc = 15
    max_params = 5
    max_file = 400
    top = 20
    changed_only = False
    paths: list[str] = []

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--changed":
            changed_only = True
            i += 1
            continue
        if tok in ("--max-lines", "--max-depth", "--max-cc", "--max-params", "--max-file", "--top"):
            if i + 1 >= len(args):
                fail(f"ERROR: {tok} requires an integer value.")
                return 1
            try:
                val = int(args[i + 1])
            except ValueError:
                fail(f"ERROR: {tok} expects an integer, got '{args[i + 1]}'.")
                return 1
            if tok == "--max-lines":
                max_lines = val
            elif tok == "--max-depth":
                max_depth = val
            elif tok == "--max-cc":
                max_cc = val
            elif tok == "--max-params":
                max_params = val
            elif tok == "--max-file":
                max_file = val
            elif tok == "--top":
                top = val
            i += 2
            continue
        paths.append(tok)
        i += 1

    files = _iter_code_files(paths, changed_only=changed_only)
    if not files:
        print("No matching files to scan.")
        return 0

    findings: list[tuple[int, str]] = []
    if len(files) == 1:
        findings.extend(
            _scan_file_smells(files[0], max_lines, max_depth, max_cc, max_params, max_file)
        )
    else:
        workers = min(8, os.cpu_count() or 4, len(files))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [
                pool.submit(
                    _scan_file_smells, f, max_lines, max_depth, max_cc, max_params, max_file
                )
                for f in files
            ]
            for fut in futures:
                findings.extend(fut.result())

    if not findings:
        print(f"No smells found across {len(files)} file(s).")
        return 0

    findings.sort(key=lambda item: item[0], reverse=True)
    shown = findings[:top]
    print(f"Smell hotspots ({len(shown)}/{len(findings)} shown, scanned {len(files)} files):")
    for _, line in shown:
        print(f"- {line}")
    return 0


def _norm_line(line: str, lang: LangSpec | None) -> str | None:
    s = line.strip()
    if not s:
        return None
    if lang is not None:
        if any(s.startswith(p) for p in lang.line_comments):
            return None
        if any(s.startswith(p) for p in lang.block_comments):
            return None
    return re.sub(r"\s+", " ", s)


def _find_dup_groups(
    file_normed: list[tuple[str, list[tuple[int, str]]]],
    buckets: dict[tuple[int, ...], list[tuple[int, int]]],
    min_lines: int,
) -> list[tuple[int, str, list[tuple[str, int, int, str]]]]:
    seen_ranges: set[tuple[int, int, int]] = set()
    groups: list[tuple[int, str, list[tuple[str, int, int, str]]]] = []

    for locs in buckets.values():
        if len(locs) < 2:
            continue
        if any((fidx, nidx, nidx + min_lines) in seen_ranges for fidx, nidx in locs):
            continue

        ordered = sorted(locs)
        ref_fidx, ref_nidx = ordered[0]
        ref_slice = [t[1] for t in file_normed[ref_fidx][1][ref_nidx : ref_nidx + min_lines]]
        seed: list[tuple[int, int]] = []
        for fidx, nidx in ordered:
            if any(fidx == pf and abs(nidx - pn) < min_lines for pf, pn in seed):
                continue
            cand = [t[1] for t in file_normed[fidx][1][nidx : nidx + min_lines]]
            if cand == ref_slice:
                seed.append((fidx, nidx))
        if len(seed) < 2:
            continue

        ext = min_lines
        ref_normed = file_normed[seed[0][0]][1]
        while seed[0][1] + ext < len(ref_normed):
            nxt = ref_normed[seed[0][1] + ext][1]
            if all(
                sn + ext < len(file_normed[sf][1])
                and file_normed[sf][1][sn + ext][1] == nxt
                for sf, sn in seed[1:]
            ):
                ext += 1
            else:
                break

        back = 0
        while not any(sn - back - 1 < 0 for _, sn in seed):
            ref_prev = ref_normed[seed[0][1] - back - 1][1]
            if all(
                file_normed[sf][1][sn - back - 1][1] == ref_prev
                for sf, sn in seed[1:]
            ):
                back += 1
            else:
                break

        merged_locs: list[tuple[str, int, int, str]] = []
        sig_parts: list[tuple[int, int, int]] = []
        for fidx, nidx in seed:
            label, normed = file_normed[fidx]
            s_idx = nidx - back
            e_idx = nidx + ext - 1
            merged_locs.append((label, normed[s_idx][0], normed[e_idx][0], normed[s_idx][1]))
            sig_parts.append((fidx, s_idx, e_idx + 1))

        if any(sp in seen_ranges for sp in sig_parts):
            continue
        for fidx, s_idx, e_excl in sig_parts:
            for w in range(s_idx, e_excl - min_lines + 1):
                seen_ranges.add((fidx, w, w + min_lines))
            seen_ranges.add((fidx, s_idx, e_excl))

        merged_len = back + ext
        full_hash = hashlib.sha1(
            "\n".join(
                ref_normed[k][1] for k in range(seed[0][1] - back, seed[0][1] + ext)
            ).encode("utf-8")
        ).hexdigest()[:12]
        groups.append((merged_len, full_hash, merged_locs))
    return groups


@tool(
    "dupes",
    "dupes [path...] [--changed] [--min-lines N] [--top N]",
    "Detect exact / whitespace-normalized duplicate code blocks across files.",
)
def cmd_dupes(args: list[str], payload: str) -> int:
    min_lines = 6
    top = 15
    changed_only = False
    paths: list[str] = []

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--changed":
            changed_only = True
            i += 1
            continue
        if tok in ("--min-lines", "--top"):
            if i + 1 >= len(args):
                fail(f"ERROR: {tok} requires an integer value.")
                return 1
            try:
                val = int(args[i + 1])
            except ValueError:
                fail(f"ERROR: {tok} expects an integer, got '{args[i + 1]}'.")
                return 1
            if tok == "--min-lines":
                min_lines = max(3, val)
            else:
                top = max(1, val)
            i += 2
            continue
        paths.append(tok)
        i += 1

    files = _iter_code_files(paths, changed_only=changed_only)
    if not files:
        print("No matching files to scan.")
        return 0

    buckets: dict[tuple[int, ...], list[tuple[int, int]]] = defaultdict(list)
    file_normed: list[tuple[str, list[tuple[int, str]]]] = []

    for fpath in files:
        lang = get_lang_for_path(fpath)
        try:
            raw_lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        normed: list[tuple[int, str]] = []
        line_hashes: list[int] = []
        for lineno, line in enumerate(raw_lines, start=1):
            nl = _norm_line(line, lang)
            if nl is not None:
                normed.append((lineno, nl))
                line_hashes.append(hash(nl))
        if len(normed) < min_lines:
            continue
        fidx = len(file_normed)
        file_normed.append((_rel_label(fpath), normed))
        for idx in range(len(line_hashes) - min_lines + 1):
            key = tuple(line_hashes[idx : idx + min_lines])
            buckets[key].append((fidx, idx))

    groups = _find_dup_groups(file_normed, buckets, min_lines)
    if not groups:
        print(f"No duplicate blocks (>= {min_lines} non-blank lines) found across {len(files)} file(s).")
        return 0

    groups.sort(key=lambda g: (len(g[2]) * g[0], g[0]), reverse=True)
    shown = groups[:top]
    print(f"Duplicate blocks ({len(shown)}/{len(groups)} groups, min={min_lines} lines, scanned {len(files)} files):")
    for span_len, digest, locs in shown:
        preview = locs[0][3][:72]
        loc_str = ", ".join(f"{l}:{s}-{e}" for l, s, e, _ in locs)
        print(f"- [{len(locs)}x {span_len}L #{digest}] {loc_str}")
        print(f"  e.g. `{preview}`")
    return 0
