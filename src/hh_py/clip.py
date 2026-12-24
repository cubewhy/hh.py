"""Clipboard runner integrating the legacy hh-clip workflow as `hh clip`."""

from __future__ import annotations

import io
import sys
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout

import clipboard


def _read_clipboard() -> str | None:
    try:
        return clipboard.paste()
    except Exception:
        return None


def _write_clipboard(text: str) -> bool:
    try:
        clipboard.copy(text)
        return True
    except Exception:
        return False


def _build_init_bundle(help_fn: Callable[[], str]) -> str:
    from .cli import run_stream

    parts = [help_fn().rstrip()]
    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        run_stream(io.StringIO("tree -d 2\nsh git status -s\n"), save_undo=False)
    ctx = buf.getvalue().strip()
    if ctx:
        parts.extend(["", "## Initial Workspace Context", ctx])
    return "\n".join(parts) + "\n"


def run_clip(args: list[str], help_fn: Callable[[], str]) -> int:
    """Execute commands from the clipboard and copy combined output back."""
    if args and args[0] in ("-h", "--help"):
        if not _write_clipboard(help_fn()):
            print("ERROR: failed to copy help contract to clipboard.", file=sys.stderr)
            return 1
        print("Copied hh prompt contract to clipboard.", file=sys.stderr)
        return 0

    if args and args[0] == "--init":
        bundle = _build_init_bundle(help_fn)
        if not _write_clipboard(bundle):
            print("ERROR: failed to copy init bundle to clipboard.", file=sys.stderr)
            return 1
        line_count = bundle.count("\n")
        print(f"Copied hh init bundle ({line_count} lines) to clipboard.", file=sys.stderr)
        return 0

    if args:
        print("Usage: hh clip [-h|--help|--init]", file=sys.stderr)
        return 2

    content = _read_clipboard()
    if content is None or not content.strip():
        print("ERROR: clipboard is empty or unreadable.", file=sys.stderr)
        return 1

    from .cli import run_stream
    from .log import HUMAN

    buf = io.StringIO()
    HUMAN.open_tty()
    try:
        with redirect_stdout(buf), redirect_stderr(buf):
            rc = run_stream(io.StringIO(content))
    finally:
        HUMAN.print_summary()
        HUMAN.close()

    output = buf.getvalue()
    if not output:
        print(f"No output produced (exit {rc}); clipboard unchanged.", file=sys.stderr)
        return rc

    if not _write_clipboard(output):
        print("ERROR: failed to write output back to clipboard.", file=sys.stderr)
        return 1

    line_count = output.count("\n") + (0 if output.endswith("\n") else 1)
    print(f"Copied {line_count} lines to clipboard (exit {rc}).", file=sys.stderr)
    return rc
