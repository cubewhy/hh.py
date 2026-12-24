"""CLI entry point, AGENTS.md loader, help contract, and stdin stream runner."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path

from . import tools as _tools  # noqa: F401
from .clip import run_clip
from .config import AGENTS_MAX_BYTES, FIRST_TOKEN_RE, HEREDOC_RE, REGISTRY
from .log import HUMAN
from .runtime import consume_first_token, fail, split_cli_args, unquote_token
from .tx import TX


def find_agents_files(start: Path) -> list[Path]:
    start = start.resolve()
    chain: list[Path] = []
    cur = start
    while True:
        chain.append(cur)
        if (cur / ".git").exists():
            break
        if cur.parent == cur:
            chain = [start]
            break
        cur = cur.parent
    found: list[Path] = []
    for directory in reversed(chain):
        candidate = directory / "AGENTS.md"
        if candidate.is_file():
            found.append(candidate)
    return found


CORE_HELP_CMDS = {"tree", "pack", "files", "hash", "hashline", "write", "import", "sh", "python"}


def print_help(full: bool = False) -> None:
    cwd = Path.cwd().resolve()
    lines = [
        "# Human-Harness (`hh`) Protocol",
        "",
        f"Working directory (`cwd`): `{cwd}`",
        "You have no direct shell access. I will pipe your command block into `hh` (stdin batch mode or `hh clip`) and paste back the output.",
        "Before editing, you may write a brief plan (2–5 lines) above the command block to keep invariants clear. Do not summarize edits after the block; put any questions in plain Markdown **below** it.",
        "",
        "## Workflow (Two-Phase)",
        "1. **Read full context first:** Run `tree` to see file line counts, then `pack --hash <path>` / `files <path...>` for files you plan to edit (use plain `pack <dir>` only for read-only reference).",
        "2. **Edit & verify:** Edit existing files with `hashline` using the exact `line#hash` anchors from the previous output (batch all edits for the same file into a single `hashline` call so pre-edit anchors stay valid; if you edit the same file again, use the newly echoed anchors; do NOT fall back to `patch` just to skip reading hashes; use `write` only for new files or full rewrites). Verify with `sh`/`python`.",
        "3. **Prefer imports over FQNs:** Never write verbose fully qualified names (e.g. `foo.bar.Baz`) inline when the language supports imports — use `import <path> \"...\"` to add the import cleanly.",
        "4. **Reuse before writing:** Check existing helpers, components, and registries in the repo before creating new ones — reuse or extend them instead of reinventing the wheel.",
        "5. **Smoke-test ephemerally:** Verify changes by running quick inline checks via `sh`/`python` heredocs (or temp files under `/tmp` that you delete) instead of writing disposable test files into the repo.",
        "",
        "## Available Commands" if full else "## Core Commands",
    ]
    for name, (usage, desc, _) in REGISTRY.items():
        if full or name in CORE_HELP_CMDS:
            lines.append(f"- `{usage}` — {desc}")
    if not full:
        extra = [name for name in REGISTRY if name not in CORE_HELP_CMDS]
        if extra:
            lines.append(
                f"- *More commands (run `hh --help-all` for usage/examples):* {', '.join(f'`{n}`' for n in extra)}"
            )

    common_tail = [
        "",
        "## Input Rules",
        "- Output commands in **one plain code block**, one command per line, without any `hh` / `hh.py` prefix.",
        "- Trailing `\\` joins the next line. Blank lines are ignored; standalone `#` lines outside heredocs are printed to the user's terminal as step labels.",
        "- Use distinct heredoc delimiters (e.g. `python <<'PYEOF'`, `write f <<'FILE_EOF'`, `hashline f <<'HASH_EOF'`) so nested `EOF` never closes early.",
        "- `sh` recognizes embedded heredocs (e.g. `sh cat <<'EOF' > out.txt`) and multiline quoted strings, passing the full script to `bash`.",
        "- Subprocesses run with `NO_COLOR=1`, `TERM=dumb`, `PAGER=cat`, `GIT_PAGER=cat`, `GIT_TERMINAL_PROMPT=0`, and a 60s timeout (`-t SEC`, `0` disables; use `--log` / `--head N` / `--tail N` for long output).",
        "- Edit commands echo nearby updated `line#hash|` context on success and conflict hints on failure.",
        "",
        "## Quick Edit Example (`hashline`)",
        "```text",
        "# 1. Update foo and insert guard",
        "hashline path/to/file.kt <<'HASH_EOF'",
        "REPLACE 12#a3f..14#b91",
        "new line 1",
        "new line 2",
        "END",
        "AFTER 20#c0d",
        "inserted line",
        "END",
        "BEFORE 1#f42",
        "// header",
        "END",
        "DELETE 30#7e1..32#90a",
        "HASH_EOF",
        "```",
    ]
    if full:
        common_tail.extend(
            [
                "",
                "## Extra Tool Guide",
                "- `outline` / `sym` / `slice`: Use for very large files when reading the full file is too expensive.",
                "- `patch`: Multi-block exact `SEARCH/REPLACE` (empty `SEARCH` creates a new file).",
                "- `sloppy`: Same `SEARCH/REPLACE` format, tolerant of whitespace/indentation drift.",
                "- `apply_patch`: Unified `*** Begin Patch` / `*** End Patch` (`Add`/`Update`/`Delete`/`Move to`).",
                "- `replace`: Quick **single-line only** literal or `--regex` replacement.",
                "- `ast-grep edit`: Structural AST rewrite across files (`-n`/`--dry-run` to preview).",
                "",
                "## Extra Format Examples",
                "```text",
                "# Exact SEARCH/REPLACE patch",
                "patch <<'PATCH'",
                "FILE: path/to/file.ext",
                "<<<<<<< SEARCH",
                "exact existing lines (leave empty to create a new file)",
                "=======",
                "replacement lines",
                ">>>>>>> REPLACE",
                "PATCH",
                "",
                "# Unified patch",
                "apply_patch <<'APATCH'",
                "*** Begin Patch",
                "*** Update File: path/to/file.ext",
                "@@ context hint",
                " unchanged line",
                "-removed line",
                "+added line",
                "*** End Patch",
                "APATCH",
                "",
                "# Preview structural rewrite",
                "ast-grep edit -l kotlin -n src <<'AST'",
                "<<<<<<< PATTERN",
                "foo($A,$B)",
                "=======",
                "bar($B,$A)",
                ">>>>>>> REWRITE",
                "AST",
                "```",
            ]
        )
    lines.extend(common_tail)

    agents_files = find_agents_files(cwd)
    for af in agents_files:
        raw = af.read_bytes()
        truncated = len(raw) > AGENTS_MAX_BYTES
        content = raw[:AGENTS_MAX_BYTES].decode("utf-8", errors="replace").rstrip()
        try:
            label = str(af.relative_to(cwd))
        except ValueError:
            label = str(af)
        lines.extend(["", f"## Project Instructions (`{label}`)", content])
        if truncated:
            lines.append(
                f"\n... (`{label}` truncated at {AGENTS_MAX_BYTES} bytes; use `slice` to read more)"
            )

    print("\n".join(lines))


def consume_heredoc(
    it: Iterator[str], delim: str, strip_tabs: bool, line_num: int
) -> tuple[str | None, int]:
    buf: list[str] = []
    while (next_line := next(it, None)) is not None:
        line_num += 1
        cmp_line = (next_line.lstrip("\t") if strip_tabs else next_line).rstrip("\r\n")
        if cmp_line == delim:
            return "".join(buf), line_num
        buf.append(next_line)
    fail(f"ERROR [line {line_num}]: unterminated heredoc '{delim}'.")
    return None, line_num



_EMBEDDED_HEREDOC_RE = re.compile(
    r"<<(-?)\s*(?:'([A-Za-z0-9_.-]+)'|\"([A-Za-z0-9_.-]+)\"|([A-Za-z_][A-Za-z0-9_-]*))"
)


def _has_line_continuation(text: str) -> bool:
    n = 0
    for ch in reversed(text):
        if ch == "\\":
            n += 1
        else:
            break
    return n % 2 == 1


def _read_logical_line(
    it: Iterator[str], first_line: str, line_num: int
) -> tuple[str, int]:
    parts: list[str] = []
    cur = first_line.rstrip("\r\n")
    while _has_line_continuation(cur):
        parts.append(cur[:-1])
        nxt = next(it, None)
        if nxt is None:
            return "".join(parts) + "\\", line_num
        line_num += 1
        cur = nxt.rstrip("\r\n")
    parts.append(cur)
    return "".join(parts), line_num

def _update_sh_quote_state(
    line: str, in_single: bool, in_double: bool
) -> tuple[bool, bool]:
    """Update bash single/double quote state across a single line."""
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "#":
            break
        i += 1
    return in_single, in_double


def _read_sh_quoted_lines(
    it: Iterator[str], initial: str, line_num: int
) -> tuple[str | None, int]:
    """Continue reading lines while single/double quotes remain open in `sh`."""
    in_single, in_double = _update_sh_quote_state(initial, False, False)
    if not (in_single or in_double):
        return initial, line_num
    parts = [initial]
    while in_single or in_double:
        nxt = next(it, None)
        if nxt is None:
            quote_char = "'" if in_single else '"'
            fail(f"ERROR [line {line_num}]: unterminated {quote_char} quote in 'sh'.")
            return None, line_num
        line_num += 1
        cur = nxt.rstrip("\r\n")
        if not in_single:
            while _has_line_continuation(cur):
                sub_next = next(it, None)
                if sub_next is None:
                    break
                line_num += 1
                cur = cur[:-1] + sub_next.rstrip("\r\n")
        parts.append(cur)
        in_single, in_double = _update_sh_quote_state(cur, in_single, in_double)
    return "\n".join(parts), line_num


def _find_sh_heredocs(line: str) -> list[tuple[str, bool]]:
    """Find unquoted heredoc delimiters in a shell command line."""
    found: list[tuple[str, bool]] = []
    i = 0
    in_single = False
    in_double = False
    n = len(line)
    while i < n:
        ch = line[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "#":
            break
        if ch == "<" and i + 1 < n and line[i + 1] == "<":
            if i + 2 < n and line[i + 2] == "<":
                i += 3  # here-string (<<<)
                continue
            m = _EMBEDDED_HEREDOC_RE.match(line, i)
            if m:
                strip_tabs = bool(m.group(1))
                delim = m.group(2) or m.group(3) or m.group(4)
                found.append((delim, strip_tabs))
                i = m.end()
                continue
        i += 1
    return found


def _consume_raw_heredoc(
    it: Iterator[str], delim: str, strip_tabs: bool, line_num: int
) -> tuple[str | None, int]:
    buf: list[str] = []
    while (next_line := next(it, None)) is not None:
        line_num += 1
        buf.append(next_line)
        cmp_line = (next_line.lstrip("\t") if strip_tabs else next_line).rstrip("\r\n")
        if cmp_line == delim:
            return "".join(buf), line_num
    fail(f"ERROR [line {line_num}]: unterminated heredoc '{delim}'.")
    return None, line_num

RAW_LINE_CMDS = {"sh", "python"}


HEREDOC_CMDS = {
    "write",
    "sh",
    "python",
    "ast-grep",
    "patch",
    "sloppy",
    "hashline",
    "apply_patch",
    "import",
}


CONSUME_REST_CMDS = {"patch", "sloppy", "apply_patch"}


def run_stream(stream: TextIO, *, save_undo: bool = True) -> int:
    HUMAN.open_tty()
    try:
        it = iter(stream)
        line_num = 0
        exit_code = 0
        consecutive_unknown = 0
        undo_saved = not save_undo

        while (raw_line := next(it, None)) is not None:
            line_num += 1
            stripped = raw_line.strip()
            if not stripped:
                continue

            if stripped.startswith("#"):
                if not stripped.startswith("#!"):
                    comment = re.sub(r"^#+\s*", "", stripped)
                    if comment:
                        HUMAN.step(comment)
                continue

            logical, line_num = _read_logical_line(it, raw_line, line_num)
            stripped = logical.strip()
            if not stripped:
                continue

            stripped = re.sub(r"^(?:\./)?hh(?:\.py)?\s+", "", stripped)
            heredoc_match = HEREDOC_RE.search(stripped)
            strip_tabs = False
            delim: str | None = None
            cmd_part = stripped
            sh_embedded = False

            m_raw = FIRST_TOKEN_RE.match(stripped)
            if m_raw and m_raw.group(1) == "sh":
                quoted_sh, line_num = _read_sh_quoted_lines(it, stripped, line_num)
                if quoted_sh is None:
                    return 1
                stripped = quoted_sh
                cmd_part = stripped
                heredoc_match = HEREDOC_RE.search(stripped)
                m_raw = FIRST_TOKEN_RE.match(stripped)
            if m_raw and m_raw.group(1) == "sh":
                raw_sh = m_raw.group(2) or ""
                sh_heredocs = _find_sh_heredocs(raw_sh)
                if sh_heredocs:
                    before_hd = (
                        stripped[: heredoc_match.start()].strip()
                        if heredoc_match
                        else ""
                    )
                    m_b = FIRST_TOKEN_RE.match(before_hd) if before_hd else None
                    before_args = (m_b.group(2) or "").strip() if m_b else ""
                    has_cmd = bool(
                        before_args
                        and not all(t.startswith("-") for t in before_args.split())
                    )
                    if not heredoc_match or has_cmd:
                        cmd = "sh"
                        sh_embedded = True
                        chunks = [raw_sh + "\n"]
                        for h_delim, h_strip in sh_heredocs:
                            body, line_num = _consume_raw_heredoc(
                                it, h_delim, h_strip, line_num
                            )
                            if body is None:
                                return 1
                            chunks.append(body)
                        raw_rest = "".join(chunks)

            if not sh_embedded:
                if heredoc_match:
                    strip_tabs = bool(heredoc_match.group(1))
                    delim = (
                        heredoc_match.group(2)
                        or heredoc_match.group(3)
                        or heredoc_match.group(4)
                    )
                    cmd_part = stripped[: heredoc_match.start()].strip()

                m = FIRST_TOKEN_RE.match(cmd_part)
                if not m:
                    continue
                cmd, raw_rest = m.group(1), m.group(2) or ""

            if cmd in ("-h", "--help", "help"):
                print_help(full=False)
                continue
            if cmd in ("--help-all", "help-all"):
                print_help(full=True)
                continue

            if cmd not in REGISTRY:
                consecutive_unknown += 1
                fail(
                    f"ERROR [line {line_num}]: unknown command '{cmd}'. Run `hh --help`."
                )
                if delim is not None:
                    _, line_num = consume_heredoc(it, delim, strip_tabs, line_num)
                exit_code = 1
                if consecutive_unknown >= 3:
                    fail(
                        "ABORTED: 3 consecutive unknown commands — likely an early-closed heredoc or unquoted multiline paste."
                    )
                    break
                continue
            consecutive_unknown = 0

            payload = ""
            if sh_embedded:
                pass
            elif delim is not None:
                if cmd not in HEREDOC_CMDS:
                    fail(
                        f"ERROR [line {line_num}]: heredoc is not supported for '{cmd}'."
                    )
                    _, line_num = consume_heredoc(it, delim, strip_tabs, line_num)
                    exit_code = 1
                    continue
                heredoc_body, line_num = consume_heredoc(
                    it, delim, strip_tabs, line_num
                )
                if heredoc_body is None:
                    return 1
                payload = heredoc_body
            elif cmd in CONSUME_REST_CMDS:
                payload = "".join(it)
                _, _, fn = REGISTRY[cmd]
                if fn([], payload) != 0:
                    exit_code = 1
                break
            elif cmd in ("write", "hashline"):
                fail(
                    f"ERROR [line {line_num}]: '{cmd}' requires a heredoc (e.g. `{cmd} <path> <<'EOF'`)."
                )
                exit_code = 1
                continue

            if cmd in RAW_LINE_CMDS:
                args = [raw_rest] if raw_rest else []
            else:
                parsed = split_cli_args(raw_rest, f"line {line_num}")
                if parsed is None:
                    exit_code = 1
                    continue
                args = parsed

            if not TX.active and cmd not in (
                "tree",
                "pack",
                "files",
                "slice",
                "outline",
                "sym",
                "smell",
                "dupes",
                "begin",
                "savepoint",
                "commit",
                "rollback",
            ):
                if not undo_saved:
                    from .tx import save_last_undo

                    save_last_undo(Path.cwd().resolve())
                    undo_saved = True

            _, _, fn = REGISTRY[cmd]
            if fn(args, payload) != 0:
                exit_code = 1

        if TX.active:
            print(
                f"WARNING: uncommitted transaction auto-rolled back at EOF -> {TX.rollback()}"
            )
        HUMAN.print_summary()
        return exit_code
    finally:
        HUMAN.close()


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)

    if args and args[0] == "clip":
        import io
        from contextlib import redirect_stdout

        def _get_help() -> str:
            buf = io.StringIO()
            with redirect_stdout(buf):
                print_help()
            return buf.getvalue()

        raise SystemExit(run_clip(args[1:], _get_help))

    if len(args) == 1 and args[0] in ("-h", "--help"):
        print_help(full=False)
        return
    if len(args) == 1 and args[0] == "--help-all":
        print_help(full=True)
        return

    if args and args[0] == "undo":
        from .tx import run_undo

        rc, msg = run_undo()
        print(msg, file=sys.stderr if rc != 0 else sys.stdout)
        raise SystemExit(rc)

    if args:
        print(
            "ERROR: Direct CLI mode is disabled. Pipe commands via stdin or run `hh --help` / `hh clip` / `hh undo`.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    if sys.stdin.isatty():
        print_help()
        return

    HUMAN.open_tty()
    try:
        rc = run_stream(sys.stdin)
    finally:
        HUMAN.print_summary()
        HUMAN.close()
    raise SystemExit(rc)
