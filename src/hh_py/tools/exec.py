"""Execution and AST search/rewrite commands: sh, python, ast-grep."""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

from ..config import DEFAULT_TIMEOUT, tool
from ..log import HUMAN
from ..runtime import (
    extract_run_opts,
    fail,
    parse_timeout_value,
    print_block,
    print_proc_result,
    run_cmd,
    split_cli_args,
    strip_ansi,
)
from ..snapshot import report_snapshot_diff, snapshot_git, snapshot_paths
from ..treesitter import find_ast_grep


@tool(
    "sh",
    "sh [-t SEC] [--log | --log=PATH | -o PATH] [--head N] [--tail N] <cmd>  |  sh [opts] [bash-args] <<'EOF' ...",
    "Run bash command/script (NO_COLOR, no pager, timeout=60s). Use for rg, fd/find, ls, git, builds.",
)
def cmd_sh(args: list[str], payload: str) -> int:
    raw = args[0] if args else ""
    opts_res, rest = extract_run_opts(raw)
    if opts_res is None:
        return fail(f"ERROR [sh]: {rest}.")
    opts = opts_res

    if payload != "":
        bash_args = split_cli_args(rest, "sh") if rest else []
        if bash_args is None:
            return 1
        cmd = ["bash", *bash_args]
        stdin_txt: str | None = payload
        first_ln = next((ln.strip() for ln in payload.splitlines() if ln.strip()), "")
        label = f"sh (heredoc, {len(payload.splitlines())} lines)"
        if first_ln:
            label += f": {first_ln[:60]}"
        title = "sh"
    else:
        if not rest:
            return fail(
                "Usage: sh [-t SEC] [--log | -o PATH] <cmd>  |  sh [opts] <<'EOF' ... EOF"
            )
        cmd = ["bash", "-c", rest]
        stdin_txt = None
        label = f"sh: {rest}"
        title = label

    before = snapshot_git()
    t0 = time.monotonic()
    rc, out, err, timed_out = run_cmd(cmd, input_text=stdin_txt, timeout=opts.timeout)
    elapsed = time.monotonic() - t0
    after = snapshot_git() if before is not None else None

    rc, log_path = print_proc_result(
        title, rc, out, err, timed_out, tag="sh", opts=opts
    )
    HUMAN.exec_done(
        label,
        rc,
        elapsed,
        timed_out=timed_out,
        log_path=log_path,
        err_hint=strip_ansi(err),
    )
    if rc != 0:
        HUMAN.errors += 1
    report_snapshot_diff(before, after, tool_name="sh", risk="side-effect")
    return rc


@tool(
    "python",
    "python [-t SEC] [--log | --log=PATH | -o PATH] [--head N] [--tail N] <code|-c ...|-m ...|file.py>  |  python [opts] [py-args] <<'EOF' ...",
    "Run Python script or one-liner (NO_COLOR, no pager, timeout=60s).",
)
def cmd_python(args: list[str], payload: str) -> int:
    raw = args[0] if args else ""
    opts_res, rest = extract_run_opts(raw)
    if opts_res is None:
        return fail(f"ERROR [python]: {rest}.")
    opts = opts_res

    if payload != "":
        py_args = split_cli_args(rest, "python") if rest else []
        if py_args is None:
            return 1
        cmd = [sys.executable, *py_args, "-"]
        stdin_txt: str | None = payload
        first_ln = next((ln.strip() for ln in payload.splitlines() if ln.strip()), "")
        label = f"python (heredoc, {len(payload.splitlines())} lines)"
        if first_ln:
            label += f": {first_ln[:60]}"
    else:
        if not rest:
            return fail(
                "Usage: python [-t SEC] [--log | -o PATH] <code>  |  python [opts] <<'EOF' ... EOF"
            )
        tokens = split_cli_args(rest, "python")
        if tokens and (tokens[0] in ("-c", "-m") or Path(tokens[0]).is_file()):
            cmd = [sys.executable, *tokens]
        else:
            cmd = [sys.executable, "-c", rest]
        stdin_txt = None
        label = f"python: {rest}"

    before = snapshot_git()
    t0 = time.monotonic()
    rc, out, err, timed_out = run_cmd(cmd, input_text=stdin_txt, timeout=opts.timeout)
    elapsed = time.monotonic() - t0
    after = snapshot_git() if before is not None else None

    rc, log_path = print_proc_result(
        "python", rc, out, err, timed_out, tag="python", opts=opts
    )
    HUMAN.exec_done(
        label,
        rc,
        elapsed,
        timed_out=timed_out,
        log_path=log_path,
        err_hint=strip_ansi(err),
    )
    if rc != 0:
        HUMAN.errors += 1
    report_snapshot_diff(before, after, tool_name="python", risk="side-effect")
    return rc


def parse_ast_heredoc(
    payload: str, is_edit: bool
) -> tuple[str | None, str | None, str | None]:
    norm = payload.replace("\r\n", "\n")
    if not is_edit:
        return norm.rstrip("\n"), None, None
    lines = norm.splitlines()
    state = "idle"
    pat_lines: list[str] = []
    rew_lines: list[str] = []
    for line in lines:
        if state == "idle":
            if line.rstrip() == "<<<<<<< PATTERN":
                state = "in_pattern"
            elif line.strip():
                return None, None, "ERROR: expected '<<<<<<< PATTERN' header."
        elif state == "in_pattern":
            if line.rstrip() == "=======":
                state = "in_rewrite"
            else:
                pat_lines.append(line)
        elif state == "in_rewrite":
            if line.rstrip() == ">>>>>>> REWRITE":
                return "\n".join(pat_lines), "\n".join(rew_lines), None
            rew_lines.append(line)
    return None, None, "ERROR: unterminated PATTERN/REWRITE heredoc."


@tool(
    "ast-grep",
    "ast-grep [-l LANG] [-t SEC] <pattern> [path...]  |  ast-grep edit [-l LANG] [-n|--dry-run] [-t SEC] <pattern> <rewrite> [path...]",
    "Structural AST search and rewrite via ast-grep (supports PATTERN/REWRITE heredoc).",
)
def cmd_ast_grep(args: list[str], payload: str) -> int:
    exe = find_ast_grep()
    if not exe:
        return fail("ERROR: 'ast-grep' binary not found in PATH.")
    if not args:
        return fail(
            "Usage:\n"
            "  ast-grep [-l LANG] [-t SEC] <pattern> [path...]\n"
            "  ast-grep edit [-l LANG] [-n|--dry-run] [-t SEC] <pattern> <rewrite> [path...]\n"
            "  ast-grep run|scan <ast-grep-args...>"
        )

    if args[0] in ("run", "scan"):
        mutates = args[0] == "run" and ("-U" in args or "--update-all" in args)
        before = (snapshot_git() or snapshot_paths(["."])) if mutates else None
        t0 = time.monotonic()
        rc, out, err, timed_out = run_cmd([exe, *args], timeout=DEFAULT_TIMEOUT)
        elapsed = time.monotonic() - t0
        if mutates and before is not None:
            after = (
                snapshot_git() if before.kind == "git" else snapshot_paths(["."])
            )
        else:
            after = None
        rc, _ = print_proc_result(f"ast-grep {args[0]}", rc, out, err, timed_out)
        if mutates:
            HUMAN.exec_done(
                f"ast-grep {' '.join(args)}",
                rc,
                elapsed,
                timed_out=timed_out,
                err_hint=strip_ansi(err),
            )
            report_snapshot_diff(before, after, tool_name="ast-grep edit")
        else:
            HUMAN.read_op(f"ast-grep {args[0]}")
        return rc

    is_edit = args[0] == "edit"
    rest = args[1:] if is_edit else args
    lang: str | None = None
    dry_run = False
    timeout: float | None = DEFAULT_TIMEOUT
    positionals: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            positionals.extend(rest[i + 1 :])
            break
        if tok in ("-l", "--lang"):
            if i + 1 >= len(rest):
                return fail(f"ERROR: missing value for {tok}.")
            lang = rest[i + 1]
            i += 2
        elif tok.startswith("--lang="):
            lang = tok.split("=", 1)[1]
            i += 1
        elif tok in ("-t", "--timeout"):
            if i + 1 >= len(rest):
                return fail(f"ERROR: missing value for {tok}.")
            try:
                timeout = parse_timeout_value(rest[i + 1])
            except ValueError:
                return fail(f"ERROR: invalid timeout '{rest[i + 1]}'.")
            i += 2
        elif tok in ("-n", "--dry-run"):
            dry_run = True
            i += 1
        else:
            positionals.append(tok)
            i += 1

    cmd = [exe, "run"]
    if lang:
        cmd.extend(["-l", lang])

    if payload != "":
        pattern, rewrite, err = parse_ast_heredoc(payload, is_edit)
        if err:
            return fail(err)
        if not pattern:
            return fail("ERROR: AST pattern must not be empty.")
        cmd.extend(["-p", pattern])
        if is_edit:
            assert rewrite is not None
            cmd.extend(["-r", rewrite])
            if not dry_run:
                cmd.append("-U")
        paths = positionals or ["."]
    else:
        if is_edit:
            if len(positionals) < 2:
                return fail(
                    "Usage: ast-grep edit [-l LANG] [-n|--dry-run] [-t SEC] <pattern> <rewrite> [path...]"
                )
            pattern, rewrite, *paths = positionals
            cmd.extend(["-p", pattern, "-r", rewrite])
            if not dry_run:
                cmd.append("-U")
            paths = paths or ["."]
        else:
            if not positionals:
                return fail(
                    "Usage: ast-grep [-l LANG] [-t SEC] <pattern> [path...]"
                )
            pattern, *paths = positionals
            cmd.extend(["-p", pattern])
            paths = paths or ["."]

    cmd.extend(paths)
    label = (
        ("ast-grep edit (dry-run)" if dry_run else "ast-grep edit")
        if is_edit
        else "ast-grep"
    )
    mutates = is_edit and not dry_run
    before = (snapshot_git() or snapshot_paths(paths)) if mutates else None
    t0 = time.monotonic()
    rc, out, err, timed_out = run_cmd(cmd, timeout=timeout)
    elapsed = time.monotonic() - t0
    if mutates and before is not None:
        after = snapshot_git() if before.kind == "git" else snapshot_paths(paths)
    else:
        after = None

    if rc == 1 and not out and not err and not timed_out:
        print_block(f"{label} (no matches)", "(no matches)")
        if mutates:
            HUMAN.exec_done(f"{label} {' '.join(paths)}", 0, elapsed)
        else:
            HUMAN.read_op(f"{label} (no matches)")
        return 0

    rc, _ = print_proc_result(label, rc, out, err, timed_out)
    if mutates:
        HUMAN.exec_done(
            f"{label} {' '.join(paths)}",
            rc,
            elapsed,
            timed_out=timed_out,
            err_hint=strip_ansi(err),
        )
        if rc != 0:
            HUMAN.errors += 1
        report_snapshot_diff(
            before, after, tool_name="ast-grep edit", risk="AST-BULK"
        )
    else:
        HUMAN.read_op(f"{label} {' '.join(paths)}")
    return rc
