"""Subprocess execution, ANSI stripping, CLI option parsing, and output formatting."""

from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import (
    ANSI_ESCAPE_RE,
    DEFAULT_HEAD_LINES,
    DEFAULT_TAIL_LINES,
    DEFAULT_TIMEOUT,
    ERROR_LINE_RE,
    FIRST_TOKEN_RE,
    RunOptions,
)
from .log import HUMAN


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


def build_subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("FORCE_COLOR", None)
    env.pop("CLICOLOR_FORCE", None)
    env.pop("COLORTERM", None)
    env.update(
        {
            "NO_COLOR": "1",
            "CLICOLOR": "0",
            "TERM": "dumb",
            "PAGER": "cat",
            "GIT_PAGER": "cat",
            "MANPAGER": "cat",
            "SYSTEMD_PAGER": "cat",
            "BAT_PAGER": "cat",
            "DELTA_PAGER": "cat",
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHONUNBUFFERED": "1",
        }
    )
    return env


def run_cmd(
    cmd: list[str],
    *,
    input_text: str | None = None,
    timeout: float | None = DEFAULT_TIMEOUT,
) -> tuple[int, str, str, bool]:
    """Run command in its own process group. Returns (rc, stdout, stderr, timed_out)."""
    eff_timeout = timeout if (timeout is not None and timeout > 0) else None
    stdin_src = subprocess.PIPE if input_text is not None else subprocess.DEVNULL
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=stdin_src,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            env=build_subprocess_env(),
            start_new_session=True,
        )
    except OSError as err:
        return 127, "", f"Failed to execute {cmd[0]}: {err}\n", False

    try:
        out, err = proc.communicate(input=input_text, timeout=eff_timeout)
        return proc.returncode, out or "", err or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        out, err = proc.communicate()
        return 124, out or "", err or "", True


def parse_timeout_value(raw: str) -> float | None:
    val = float(raw)
    return val if val > 0 else None


def print_block(
    title: str, body: str, lang: str = "", *, stream: TextIO | None = None
) -> None:
    out = sys.stdout if stream is None else stream
    print(title, file=out)
    print(f"```{lang}", file=out)
    print(body, end="" if body.endswith("\n") or body == "" else "\n", file=out)
    print("```\n", file=out)


def write_log_file(tag: str, content: str, explicit_path: str | None) -> Path:
    if explicit_path:
        lp = Path(explicit_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text(content, encoding="utf-8")
        return lp
    log_dir = Path(tempfile.gettempdir()) / "hh-logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{tag}-", suffix=".log", dir=log_dir)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    return Path(tmp_name)


def print_proc_result(
    title: str,
    rc: int,
    stdout: str,
    stderr: str,
    timed_out: bool,
    *,
    tag: str = "cmd",
    opts: RunOptions | None = None,
) -> tuple[int, str | None]:
    clean_out = strip_ansi(stdout)
    clean_err = strip_ansi(stderr)
    combined = clean_out
    if clean_err:
        if combined and not combined.endswith("\n"):
            combined += "\n"
        combined += "[stderr]\n" + clean_err
    if timed_out:
        t_label = f"{opts.timeout:g}s" if (opts and opts.timeout) else "limit"
        if combined and not combined.endswith("\n"):
            combined += "\n"
        combined += f"[TIMEOUT after {t_label}; killed process group]\n"

    saved_log: str | None = None
    if opts is not None and (opts.log_auto or opts.log_path is not None):
        lp = write_log_file(tag, combined, opts.log_path)
        saved_log = str(lp)
        all_lines = combined.splitlines()
        total = len(all_lines)
        if total > opts.head + opts.tail:
            head_part = all_lines[: opts.head]
            mid_start = opts.head
            mid_end = total - opts.tail
            middle = all_lines[mid_start:mid_end]
            tail_part = all_lines[mid_end:] if opts.tail > 0 else []

            highlights: list[str] = []
            seen: set[str] = set()
            for idx, ln in enumerate(middle, start=mid_start + 1):
                if ERROR_LINE_RE.search(ln):
                    clipped = ln.strip()[:200]
                    if clipped not in seen:
                        seen.add(clipped)
                        highlights.append(f"[L{idx}] {clipped}")
                        if len(highlights) >= 15:
                            break

            body_lines = list(head_part)
            body_lines.append(
                f"... (omitted {len(middle)} lines; full output in {lp}) ..."
            )
            if highlights:
                body_lines.append("... (error/failure lines in omitted section) ...")
                body_lines.extend(highlights)
                body_lines.append("...")
            body_lines.extend(tail_part)
            print_block(
                f"{title} (exit {rc}, {total} lines, log: {lp})",
                "\n".join(body_lines),
            )
        else:
            print_block(
                f"{title} (exit {rc}, {total} lines, log: {lp})",
                combined or "(no output)",
            )
        return rc, saved_log

    suffix = f"exit {rc}, timeout" if timed_out else f"exit {rc}"
    print_block(f"{title} ({suffix})", combined or "(no output)")
    return rc, None


def consume_first_token(s: str) -> tuple[str | None, str]:
    s = s.lstrip()
    if not s:
        return None, ""
    if s[0] in ("'", '"'):
        quote = s[0]
        i = 1
        while i < len(s):
            if quote == '"' and s[i] == "\\" and i + 1 < len(s):
                i += 2
                continue
            if s[i] == quote:
                return s[: i + 1], s[i + 1 :]
            i += 1
        return s, ""
    i = 0
    while i < len(s) and not s[i].isspace():
        i += 1
    return s[:i], s[i:]


def unquote_token(tok: str) -> str:
    try:
        parts = shlex.split(tok)
        return parts[0] if parts else tok
    except ValueError:
        return tok


def extract_run_opts(raw: str) -> tuple[RunOptions, str] | tuple[None, str]:
    """Parse leading hh.py wrapper flags without disturbing trailing shell syntax."""
    opts = RunOptions()
    cur = raw
    while True:
        tok, after = consume_first_token(cur)
        if tok is None:
            return opts, ""
        if tok == "--":
            return opts, after.lstrip()
        if tok in ("-t", "--timeout"):
            val_tok, after2 = consume_first_token(after)
            if val_tok is None:
                return None, f"missing value for {tok}"
            try:
                opts.timeout = parse_timeout_value(unquote_token(val_tok))
            except ValueError:
                return None, f"invalid timeout '{val_tok}'"
            cur = after2
        elif tok.startswith("--timeout="):
            val = tok.split("=", 1)[1]
            try:
                opts.timeout = parse_timeout_value(val)
            except ValueError:
                return None, f"invalid timeout '{val}'"
            cur = after
        elif tok in ("--log", "--spill"):
            opts.log_auto = True
            cur = after
        elif tok.startswith("--log="):
            opts.log_path = unquote_token(tok.split("=", 1)[1])
            cur = after
        elif tok in ("-o", "--log-file"):
            val_tok, after2 = consume_first_token(after)
            if val_tok is None:
                return None, f"missing value for {tok}"
            opts.log_path = unquote_token(val_tok)
            cur = after2
        elif tok == "--head":
            val_tok, after2 = consume_first_token(after)
            if val_tok is None:
                return None, "missing value for --head"
            try:
                opts.head = max(0, int(unquote_token(val_tok)))
            except ValueError:
                return None, f"invalid --head value '{val_tok}'"
            cur = after2
        elif tok.startswith("--head="):
            val = tok.split("=", 1)[1]
            try:
                opts.head = max(0, int(val))
            except ValueError:
                return None, f"invalid --head value '{val}'"
            cur = after
        elif tok == "--tail":
            val_tok, after2 = consume_first_token(after)
            if val_tok is None:
                return None, "missing value for --tail"
            try:
                opts.tail = max(0, int(unquote_token(val_tok)))
            except ValueError:
                return None, f"invalid --tail value '{val_tok}'"
            cur = after2
        elif tok.startswith("--tail="):
            val = tok.split("=", 1)[1]
            try:
                opts.tail = max(0, int(val))
            except ValueError:
                return None, f"invalid --tail value '{val}'"
            cur = after
        else:
            return opts, cur.lstrip()


def split_cli_args(raw: str, label: str) -> list[str] | None:
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError as err:
        hint = " (for multiline text, use `patch`/`sloppy`/`hashline` heredoc instead of inline quotes)"
        print(f"ERROR [{label}]: {err}{hint}", file=sys.stderr)
        HUMAN.error(f"[{label}] {err}")
        return None


def fail(msg: str) -> int:
    print(msg, file=sys.stderr)
    HUMAN.error(msg)
    return 1
