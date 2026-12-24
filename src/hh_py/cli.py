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


def print_help() -> None:
    cwd = Path.cwd().resolve()
    lines = [
        "# Human-Harness (`hh`) Protocol",
        "",
        f"Working directory (`cwd`): `{cwd}`",
        "You have no direct shell access. I will pipe your command block into `hh` (stdin batch mode or `hh clip`) and paste back the output.",
        "Keep responses terse. If you need to ask me a question or confirm a decision, write it in plain Markdown **below** the command code block.",
        "",
        "## Available Commands",
    ]
    for usage, desc, _ in REGISTRY.values():
        lines.append(f"- `{usage}` — {desc}")

    lines.extend(
        [
            "",
            "## Searching, Listing & Git",
            "- There are NO built-in `grep` or `git` commands. Use `sh` directly:",
            '  - `sh rg -n "pattern" src` (use `rg` for search, `tree` for structure + line counts, `fd` / `ls` for files)',
            "  - `sh git status -s && git diff -U2` (all git operations go through `sh`)",
            "- Prefer reading full files with `files` when they are small or medium so you have complete context and `line#hash` anchors before editing. Use `outline` + `sym` (or `slice`) for very large files.",
            "",
            "## Shell / Python Runtime & Log Spilling",
            "- Subprocesses run with `NO_COLOR=1`, `TERM=dumb`, `PAGER=cat`, `GIT_PAGER=cat`, `GIT_TERMINAL_PROMPT=0`, ANSI stripped, and a default 60s timeout (override with `-t <sec>`, `0` disables).",
            "- When you expect long output (builds, test suites, verbose diffs), pass `--log` (auto temp path), `--log=<path>`, or `-o <path>` (optional `--head N`, `--tail N`, default 30/80). Full output is saved to disk while stdout shows head, error highlights from the middle, and tail.",
            "  - Example: `sh -t 180 --log ./gradlew assembleDebug`",
            "",
            "## Step Comments & Change Tracking",
            "- Prefix each logical step with a standalone `# comment` line (e.g. `# 1. Update null check`).",
            "- `hh` prints `#` step comments, real unified diffs, risk flags, and `sh`/`python` file side-effects **directly to the user's terminal (`/dev/tty`)** — they are NOT copied back to you.",
            "- Do NOT waste tokens summarizing your own edits; let `#` comments state *why*, and `hh` shows the user *what* actually changed.",
            "",
            "## Input Rules",
            "- Output commands in **one plain code block**, one command per line, without any `hh` / `hh.py` prefix.",
            "- Trailing `\\` joins the next line (line continuation). Blank lines are ignored; standalone `#` lines outside heredocs are printed as step labels for the user.",
            "- Use distinct heredoc delimiters (e.g. `python <<'PYEOF'`, `patch <<'PATCH'`, `write f <<'FILE_EOF'`) so nested `EOF` never closes early.",
            "- `sh` also recognizes embedded heredocs (e.g. `sh cat <<'EOF' > out.txt` or `sh cmd <<'EOF' && echo ok`) and passes the full script to `bash`.",
            "- Edit commands automatically echo nearby updated `line#hash|` context on success, and fuzzy/conflict `line#hash|` hints on failure.",
            "- Direct CLI mode is disabled; `hh` only reads commands from stdin (`hh | wl-copy`, `hh --help`, or `hh clip` to run from clipboard).",
            "",
            "## Code Style & Editing Preferences",
            "- Prefer `hashline` as the default edit tool after reading files with `files`/`slice`/`outline`/`sym` — exact `line#hash` anchors prevent drift and save tokens.",
            "- Prefer imports over fully qualified names (FQNs) whenever the language supports them.",
            "",
            "## Choosing an Edit Tool",
            "- `hashline`: Default and preferred after reading `line#hash` anchors — minimal context, exact line anchors.",
            "- `patch`: Multi-block exact `SEARCH/REPLACE` (empty `SEARCH` creates a new file).",
            "- `sloppy`: Same `SEARCH/REPLACE` format, tolerant of trailing whitespace, indentation drift, and minor typos.",
            "- `apply_patch`: Unified `*** Begin Patch` / `*** End Patch` (`Add`/`Update`/`Delete`/`Move to`).",
            "- `replace`: Quick **single-line only** literal or `--regex` replacement (use `patch`/`hashline` for multiline).",
            "- `write`: Create or completely overwrite a file (auto-creates parent directories).",
            "- `ast-grep edit`: Structural AST rewrite across files (add `-n`/`--dry-run` to preview first).",
            "",
            "## Edit Format Examples",
            "```text",
            "# 1. Update foo and insert guard",
            "hashline path/to/file.kt <<'EOF'",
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
            "EOF",
            "",
            "# 2. Exact SEARCH/REPLACE patch",
            "patch <<'EOF'",
            "FILE: path/to/file.ext",
            "<<<<<<< SEARCH",
            "exact existing lines (leave empty to create a new file)",
            "=======",
            "replacement lines",
            ">>>>>>> REPLACE",
            "EOF",
            "",
            "# 3. Unified patch",
            "apply_patch <<'EOF'",
            "*** Begin Patch",
            "*** Update File: path/to/file.ext",
            "@@ context hint",
            " unchanged line",
            "-removed line",
            "+added line",
            "*** End Patch",
            "EOF",
            "",
            "# 4. Preview structural rewrite",
            "ast-grep edit -l kotlin -n src <<'EOF'",
            "<<<<<<< PATTERN",
            "foo($A, $B)",
            "=======",
            "bar($B, $A)",
            ">>>>>>> REWRITE",
            "EOF",
            "```",
        ]
    )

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
}


CONSUME_REST_CMDS = {"patch", "sloppy", "apply_patch"}


def run_stream(stream: TextIO) -> int:
    HUMAN.open_tty()
    try:
        it = iter(stream)
        line_num = 0
        exit_code = 0
        consecutive_unknown = 0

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
                print_help()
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
        print_help()
        return

    if args:
        print(
            "ERROR: Direct CLI mode is disabled. Pipe commands via stdin or run `hh --help` / `hh clip`.",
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
