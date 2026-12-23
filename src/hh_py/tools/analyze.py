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
    # Map window hash -> list of (label, start_line_1, end_line_1, sample_line)
    buckets: dict[str, list[tuple[str, int, int, str]]] = defaultdict(list)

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
        label = _rel_label(fpath)
        for idx in range(len(normed) - min_lines + 1):
            chunk = normed[idx : idx + min_lines]
            digest = hashlib.sha1("\n".join(c[1] for c in chunk).encode("utf-8")).hexdigest()[:12]
            buckets[digest].append((label, chunk[0][0], chunk[-1][0], chunk[0][1]))

    groups = []
    seen_pairs: set[tuple[tuple[str, int], ...]] = set()
    for digest, locs in buckets.items():
        if len(locs) < 2:
            continue
        # Deduplicate overlapping windows from the exact same file & adjacent lines
        deduped: list[tuple[str, int, int, str]] = []
        for loc in locs:
            if any(
                loc[0] == prev[0] and abs(loc[1] - prev[1]) < min_lines
                for prev in deduped
            ):
                continue
            deduped.append(loc)
        if len(deduped) < 2:
            continue
        key = tuple(sorted((d[0], d[1]) for d in deduped))
        if key in seen_pairs:
            continue
        seen_pairs.add(key)
        groups.append((len(deduped), digest, deduped))

    if not groups:
        print(f"No duplicate blocks (>= {min_lines} non-blank lines) found across {len(files)} file(s).")
        return 0

    groups.sort(key=lambda g: g[0], reverse=True)
    shown = groups[:top]
    print(f"Duplicate blocks ({len(shown)}/{len(groups)} groups, min={min_lines} lines, scanned {len(files)} files):")
    for count, digest, locs in shown:
        preview = locs[0][3][:72]
        loc_str = ", ".join(f"{l}:{s}-{e}" for l, s, e, _ in locs)
        print(f"- [{count}x #{digest}] {loc_str}")
        print(f"  e.g. `{preview}`")
    return 0
