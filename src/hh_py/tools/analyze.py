"""Code quality and refactoring radar commands: smell, dupes."""

from __future__ import annotations

import hashlib
import os
import re
from collections import defaultdict
from pathlib import Path

from ..config import DIFF_MAX_FILE_BYTES, IGNORE_DIRS, SNAPSHOT_MAX_WALK_FILES, tool
from ..runtime import fail
from ..text_utils import line_hash
from ..treesitter import parse_file_symbols

CODE_EXTS = {
    ".py",
    ".pyi",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".rs",
    ".go",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".hpp",
    ".java",
    ".kt",
    ".kts",
    ".cs",
    ".swift",
    ".rb",
    ".php",
    ".sh",
    ".bash",
    ".zsh",
    ".lua",
    ".zig",
    ".nix",
}

BRANCH_RE = re.compile(
    r"\b(if|elif|else\s+if|for|while|case|catch|except|when|match)\b|&&|\|\||\?[^?:]*:"
)
NEST_OPEN_RE = re.compile(
    r"^\s*(?:if|elif|else|for|async\s+for|while|try|except|finally|with|async\s+with|match|case|switch|catch)\b"
)
PARAM_SIG_RE = re.compile(r"\(([^)]*)\)")


def _iter_code_files(paths: list[str]) -> list[Path]:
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
                if p.suffix.lower() not in CODE_EXTS:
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


def _count_params(sig_text: str) -> int:
    m = PARAM_SIG_RE.search(sig_text)
    if not m:
        return 0
    inner = m.group(1).strip()
    if not inner:
        return 0
    parts = [p.strip() for p in inner.split(",") if p.strip()]
    # Ignore receiver parameters like self/cls/&self
    parts = [p for p in parts if p not in ("self", "cls", "&self", "&mut self")]
    return len(parts)


def _measure_block_complexity(lines: list[str], is_brace_lang: bool) -> tuple[int, int]:
    """Return (max_nesting_depth, cyclomatic_complexity_estimate)."""
    cc = 1
    max_depth = 0
    if is_brace_lang:
        depth = 0
        for line in lines:
            s = line.strip()
            if not s or s.startswith("//") or s.startswith("/*") or s.startswith("*"):
                continue
            cc += len(BRANCH_RE.findall(s))
            if NEST_OPEN_RE.match(s):
                depth += 1
                if depth > max_depth:
                    max_depth = depth
            depth = max(0, depth + s.count("{") - s.count("}"))
            if max_depth < depth:
                max_depth = depth
        return max_depth, cc

    # Indentation-based (Python / similar)
    base_indent: int | None = None
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if base_indent is None:
            base_indent = indent
        rel_depth = max(0, (indent - base_indent) // 4)
        if rel_depth > max_depth:
            max_depth = rel_depth
        cc += len(BRANCH_RE.findall(s))
    return max_depth, cc


def _rel_label(p: Path) -> str:
    try:
        return p.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return p.as_posix()


@tool(
    "smell",
    "smell [path...] [--max-lines N] [--max-depth N] [--max-cc N] [--max-params N] [--max-file N] [--top N]",
    "Scan for code smells / spaghetti hotspots (long fns, deep nesting, high CC, many params, large files).",
)
def cmd_smell(args: list[str], payload: str) -> int:
    max_lines = 60
    max_depth = 4
    max_cc = 15
    max_params = 5
    max_file = 400
    top = 20
    paths: list[str] = []

    i = 0
    while i < len(args):
        tok = args[i]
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

    files = _iter_code_files(paths)
    findings: list[tuple[int, str]] = []

    for fpath in files:
        try:
            src_lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        label = _rel_label(fpath)
        if len(src_lines) > max_file:
            score = (len(src_lines) - max_file)
            findings.append(
                (score, f"[LARGE_FILE] {label} ({len(src_lines)} lines > {max_file})")
            )

        is_brace = fpath.suffix.lower() not in (".py", ".pyi", ".rb", ".nix")
        symbols, _, _, err = parse_file_symbols(fpath, timeout=10, max_depth=3)
        if err or not symbols:
            continue

        for sym in symbols:
            if sym.kind not in ("fn", "method", "function", "constructor"):
                continue
            start_1 = sym.start_line
            end_1 = sym.end_line
            length = max(1, end_1 - start_1 + 1)
            body = src_lines[start_1 - 1 : end_1]
            if not body:
                continue
            depth, cc = _measure_block_complexity(body, is_brace)
            sig = " ".join(body[: min(3, len(body))])
            params = _count_params(sig)
            lh = line_hash(body[0])

            tags: list[str] = []
            score = 0
            if length > max_lines:
                tags.append(f"lines={length}")
                score += (length - max_lines)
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
                findings.append(
                    (
                        score,
                        f"[SMELL] {label}:{start_1}#{lh} ({start_1}-{end_1}) {sym.qual_name}: {', '.join(tags)}",
                    )
                )

    if not findings:
        print(f"No smells found across {len(files)} file(s).")
        return 0

    findings.sort(key=lambda item: item[0], reverse=True)
    shown = findings[:top]
    print(f"Smell hotspots ({len(shown)}/{len(findings)} shown, scanned {len(files)} files):")
    for _, line in shown:
        print(f"- {line}")
    return 0


def _norm_line(line: str) -> str | None:
    s = line.strip()
    if not s:
        return None
    if s.startswith(("#", "//", "/*", "*", "*/")):
        return None
    return re.sub(r"\s+", " ", s)


@tool(
    "dupes",
    "dupes [path...] [--min-lines N] [--top N]",
    "Detect exact / whitespace-normalized duplicate code blocks across files.",
)
def cmd_dupes(args: list[str], payload: str) -> int:
    min_lines = 6
    top = 15
    paths: list[str] = []

    i = 0
    while i < len(args):
        tok = args[i]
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

    files = _iter_code_files(paths)
    # Map window hash -> list of (file_idx, norm_idx, label, start_line_1, end_line_1, sample_line)
    buckets: dict[str, list[tuple[int, int, str, int, int, str]]] = defaultdict(list)
    file_normed: list[tuple[str, list[tuple[int, str]]]] = []

    for fpath in files:
        try:
            raw_lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        normed: list[tuple[int, str]] = []
        for lineno, line in enumerate(raw_lines, start=1):
            nl = _norm_line(line)
            if nl is not None:
                normed.append((lineno, nl))
        if len(normed) < min_lines:
            continue
        fidx = len(file_normed)
        label = _rel_label(fpath)
        file_normed.append((label, normed))
        for idx in range(len(normed) - min_lines + 1):
            chunk = normed[idx : idx + min_lines]
            digest = hashlib.sha1("\n".join(c[1] for c in chunk).encode("utf-8")).hexdigest()[:12]
            buckets[digest].append((fidx, idx, label, chunk[0][0], chunk[-1][0], chunk[0][1]))

    # Extend matching pairs greedily and merge adjacent/overlapping spans.
    seen_ranges: set[tuple[int, int, int]] = set()
    # Canonical group signature -> (length, digest, list of (label, start_1, end_1, sample))
    groups: list[tuple[int, str, list[tuple[str, int, int, str]]]] = []

    for digest, locs in buckets.items():
        if len(locs) < 2:
            continue
        # Only start a merged span from each unique anchor list if not already covered.
        if any(
            (fidx, nidx, nidx + min_lines) in seen_ranges
            for fidx, nidx, *_ in locs
        ):
            continue

        # Sort deterministically by file and line index.
        ordered = sorted(locs, key=lambda x: (x[0], x[1]))
        # Deduplicate overlapping windows inside the exact same file.
        seed: list[tuple[int, int, str, int, int, str]] = []
        for loc in ordered:
            if any(loc[0] == prev[0] and abs(loc[1] - prev[1]) < min_lines for prev in seed):
                continue
            seed.append(loc)
        if len(seed) < 2:
            continue

        # Extend the shared normalized block forward as far as all occurrences agree.
        ext = min_lines
        while True:
            ref_fidx, ref_nidx = seed[0][0], seed[0][1]
            ref_normed = file_normed[ref_fidx][1]
            if ref_nidx + ext >= len(ref_normed):
                break
            nxt = ref_normed[ref_nidx + ext][1]
            if all(
                s[1] + ext < len(file_normed[s[0]][1])
                and file_normed[s[0]][1][s[1] + ext][1] == nxt
                for s in seed[1:]
            ):
                ext += 1
            else:
                break

        # Also extend backward so we never report a suffix of an already-matched block.
        back = 0
        while True:
            if any(s[1] - back - 1 < 0 for s in seed):
                break
            ref_prev = file_normed[seed[0][0]][1][seed[0][1] - back - 1][1]
            if all(
                file_normed[s[0]][1][s[1] - back - 1][1] == ref_prev
                for s in seed[1:]
            ):
                back += 1
            else:
                break

        merged_locs: list[tuple[str, int, int, str]] = []
        sig_parts: list[tuple[int, int, int]] = []
        for fidx, nidx, label, _, _, _ in seed:
            normed = file_normed[fidx][1]
            s_idx = nidx - back
            e_idx = nidx + ext - 1
            merged_locs.append((label, normed[s_idx][0], normed[e_idx][0], normed[s_idx][1]))
            sig_parts.append((fidx, s_idx, e_idx + 1))

        if any(sp in seen_ranges for sp in sig_parts):
            continue
        # Mark every sub-window inside these maximal spans as covered.
        for fidx, s_idx, e_excl in sig_parts:
            for w in range(s_idx, e_excl - min_lines + 1):
                seen_ranges.add((fidx, w, w + min_lines))
            seen_ranges.add((fidx, s_idx, e_excl))

        merged_len = back + ext
        full_hash = hashlib.sha1(
            "\n".join(
                file_normed[seed[0][0]][1][k][1]
                for k in range(seed[0][1] - back, seed[0][1] + ext)
            ).encode("utf-8")
        ).hexdigest()[:12]
        groups.append((merged_len, full_hash, merged_locs))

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
