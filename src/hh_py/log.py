"""Terminal logging (/dev/tty) and diff view helpers."""

from __future__ import annotations

import hashlib
import os
import sys
from difflib import unified_diff
from pathlib import Path
from typing import TextIO

from .config import (
    DIFF_MAX_FILE_BYTES,
    HASH_MAX_FILE_BYTES,
    MAX_CREATE_PREVIEW_LINES,
    MAX_DIFF_LINES,
    NO_TEXT,
    TrackedFile,
)


def compute_diff_view(
    path_label: str,
    before: Any,
    after: Any,
    *,
    max_lines: int = MAX_DIFF_LINES,
) -> tuple[list[str], int | None, int | None]:
    """Return (display_lines, added_count, removed_count)."""
    if before is NO_TEXT or after is NO_TEXT:
        return ["  (binary, large, or baseline unavailable; diff skipped)"], None, None

    if before is None and after is not None:
        a_lines = after.splitlines()
        added = len(a_lines)
        if added == 0:
            return ["  (empty new file)"], 0, 0
        limit = min(max_lines, MAX_CREATE_PREVIEW_LINES)
        preview = [f"+{ln}" for ln in a_lines[:limit]]
        if added > limit:
            preview.append(f"... ({added - limit} more lines)")
        return preview, added, 0

    if after is None and before is not None:
        b_lines = before.splitlines()
        removed = len(b_lines)
        if removed == 0:
            return ["  (empty file deleted)"], 0, 0
        limit = min(max_lines, MAX_CREATE_PREVIEW_LINES)
        preview = [f"-{ln}" for ln in b_lines[:limit]]
        if removed > limit:
            preview.append(f"... ({removed - limit} more lines)")
        return preview, 0, removed

    if before is None and after is None:
        return [], 0, 0

    b_lines = before.splitlines()
    a_lines = after.splitlines()
    diff_lines = list(
        unified_diff(
            b_lines,
            a_lines,
            fromfile=f"a/{path_label}",
            tofile=f"b/{path_label}",
            n=2,
            lineterm="",
        )
    )
    if not diff_lines:
        if before != after:
            return ["  (trailing newline / line ending changed)"], 0, 0
        return ["  (no content change)"], 0, 0

    added = sum(
        1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++ ")
    )
    removed = sum(
        1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("--- ")
    )
    if len(diff_lines) > max_lines:
        shown = diff_lines[:max_lines] + [
            f"... ({len(diff_lines) - max_lines} more diff lines; run `git diff` to view all)"
        ]
    else:
        shown = diff_lines
    return shown, added, removed


def read_text_for_diff(p: Path) -> Any:
    """Read normalized UTF-8 text if file is small and non-binary, else NO_TEXT."""
    try:
        if not p.is_file():
            return None
        if p.stat().st_size > DIFF_MAX_FILE_BYTES:
            return NO_TEXT
        raw = p.read_bytes()
    except OSError:
        return NO_TEXT
    if b"\x00" in raw[:8192]:
        return NO_TEXT
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n")


def file_content_sig(p: Path) -> tuple[bool, str]:
    try:
        st = p.lstat()
    except OSError:
        return False, "missing"
    if p.is_symlink():
        try:
            target = os.readlink(p)
        except OSError:
            target = "?"
        return True, f"symlink:{target}"
    if not p.is_file():
        return True, f"mode:{st.st_mode}"
    if st.st_size > HASH_MAX_FILE_BYTES:
        return True, f"stat:{st.st_size}:{st.st_mtime_ns}"
    try:
        h = hashlib.sha1()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return True, f"sha1:{h.hexdigest()}"
    except OSError:
        return True, f"stat:{st.st_size}:{st.st_mtime_ns}"


class HumanLog:
    def __init__(self) -> None:
        self.tty: TextIO | None = None
        self.use_color = False
        self.files: dict[str, TrackedFile] = {}
        self.index_events = 0
        self.head_moves: list[tuple[str, str]] = []
        self.errors = 0

    def open_tty(self) -> None:
        try:
            fp = open("/dev/tty", "w", encoding="utf-8", errors="replace", buffering=1)
        except OSError:
            self.tty = None
            self.use_color = False
            return
        self.tty = fp
        self.use_color = bool(fp.isatty() and not os.environ.get("NO_COLOR"))

    def close(self) -> None:
        if self.tty is not None:
            try:
                self.tty.close()
            except OSError:
                pass
            self.tty = None

    def _c(self, code: str, text: str) -> str:
        if not self.use_color:
            return text
        return f"\033[{code}m{text}\033[0m"

    def write(self, text: str) -> None:
        if self.tty is None:
            return
        try:
            self.tty.write(text)
            self.tty.flush()
        except OSError:
            self.close()

    def step(self, comment: str) -> None:
        self.write(f"\n{self._c('1;36', f'── {comment}')}\n")

    def read_op(self, label: str) -> None:
        self.write(f"  {self._c('2', f'[read] {label}')}\n")

    def exec_done(
        self,
        label: str,
        rc: int,
        elapsed: float,
        *,
        timed_out: bool = False,
        log_path: str | None = None,
        err_hint: str = "",
    ) -> None:
        if rc == 0 and not timed_out:
            badge = self._c("32", f"exit 0")
        elif timed_out:
            badge = self._c("1;31", f"TIMEOUT exit {rc}")
        else:
            badge = self._c("1;31", f"exit {rc}")
        extra = f", log: {log_path}" if log_path else ""
        shown = label if len(label) <= 100 else label[:97] + "..."
        self.write(f"  {self._c('1', '▸')} {shown} ({badge}, {elapsed:.2f}s{extra})\n")
        if rc != 0 and err_hint:
            clipped = err_hint.strip().splitlines()[0][:120]
            self.write(f"    {self._c('31', clipped)}\n")

    def error(self, msg: str) -> None:
        self.errors += 1
        first = msg.strip().splitlines()[0] if msg.strip() else "error"
        self.write(f"  {self._c('1;31', '✗')} {self._c('31', first)}\n")

    def note_head_move(self, old_head: str, new_head: str) -> None:
        self.head_moves.append((old_head, new_head))
        self.write(
            f"  {self._c('1;33', '[git-head]')} {old_head or '(none)'} -> {new_head or '(none)'}\n"
        )

    def note_index_change(self, path_label: str, old_code: str, new_code: str) -> None:
        self.index_events += 1
        self.write(
            f"  {self._c('2', f'[git-index] {old_code.strip() or clean_dot()} -> {new_code.strip() or clean_dot()} {path_label}')}\n"
        )

    def record_change(
        self,
        path_label: str,
        action: str,
        before: Any,
        after: Any,
        *,
        tool_name: str,
        risk: str = "",
        moved_from: str | None = None,
    ) -> None:
        diff_lines, added, removed = compute_diff_view(path_label, before, after)
        key = str(Path(path_label))
        tf = self.files.get(key)
        if tf is None:
            tf = TrackedFile(display=path_label, initial=before, latest=after)
            self.files[key] = tf
        else:
            if tf.initial is NO_TEXT and before is not NO_TEXT:
                tf.initial = before
            tf.latest = after

        if added is None or removed is None:
            tf.has_unknown_counts = True
        else:
            tf.added_sum += added
            tf.removed_sum += removed
        tf.last_action = action
        if moved_from:
            tf.moved_from = moved_from
        if tool_name not in tf.tools:
            tf.tools.append(tool_name)
        if risk and risk not in tf.risks:
            tf.risks.append(risk)

        # Print immediate per-step report to /dev/tty
        if added is None or removed is None:
            stat = self._c("33", "(?/?)")
        else:
            stat = f"{self._c('32', f'+{added}')}/{self._c('31', f'-{removed}')}"

        action_color = {
            "created": "32",
            "deleted": "1;31",
            "moved": "1;33",
            "reverted": "33",
        }.get(action, "34")
        header = (
            f"  {self._c(action_color, f'[{action}]')} "
            f"{self._c('1', path_label)} {stat} {self._c('2', f'via {tool_name}')}"
        )
        if moved_from:
            header += f" {self._c('2', f'(from {moved_from})')}"
        if risk:
            header += f" {self._c('1;33', f'[{risk}]')}"
        self.write(header + "\n")

        for ln in diff_lines:
            if ln.startswith("+++ ") or ln.startswith("--- "):
                self.write(f"    {self._c('1', ln)}\n")
            elif ln.startswith("@@"):
                self.write(f"    {self._c('36', ln)}\n")
            elif ln.startswith("+"):
                self.write(f"    {self._c('32', ln)}\n")
            elif ln.startswith("-"):
                self.write(f"    {self._c('31', ln)}\n")
            else:
                self.write(f"    {self._c('2', ln)}\n")

    def print_summary(self) -> None:
        if self.tty is None:
            return
        if not self.files and not self.head_moves and self.index_events == 0:
            err_txt = (
                self._c("1;31", f"{self.errors} error(s)")
                if self.errors
                else "0 errors"
            )
            self.write(
                f"{self._c('2', f'── Done: 0 files changed, ')}{err_txt}\n"
            )
            return

        rows: list[tuple[str, str, int | None, int | None, str, str]] = []
        tot_add = 0
        tot_del = 0
        any_unknown = False

        for tf in self.files.values():
            if tf.moved_from:
                code = "R"
                label = f"{tf.moved_from} -> {tf.display}"
            elif tf.initial is None and tf.latest is not None:
                code = "A"
                label = tf.display
            elif tf.initial is not None and tf.latest is None:
                code = "D"
                label = tf.display
            elif tf.initial is None and tf.latest is None:
                code = "A/D"
                label = tf.display
            else:
                code = "M"
                label = tf.display

            if tf.initial is not NO_TEXT and tf.latest is not NO_TEXT:
                _, net_add, net_del = compute_diff_view(
                    tf.display, tf.initial, tf.latest, max_lines=0
                )
            elif not tf.has_unknown_counts:
                net_add, net_del = tf.added_sum, tf.removed_sum
            else:
                net_add, net_del = None, None

            if net_add is None or net_del is None:
                any_unknown = True
            else:
                tot_add += net_add
                tot_del += net_del

            tools_txt = ", ".join(tf.tools)
            risk_txt = " ".join(f"[{r}]" for r in tf.risks)
            rows.append((code, label, net_add, net_del, tools_txt, risk_txt))

        bar = self._c("2", "─" * 44)
        tot_stat = (
            f"{self._c('32', f'+{tot_add}')}/{self._c('31', f'-{tot_del}')}"
            + ("+?" if any_unknown else "")
        )
        err_part = (
            self._c("1;31", f"{self.errors} error(s)")
            if self.errors
            else self._c("32", "0 errors")
        )
        self.write(f"\n{bar}\n")
        self.write(
            f"{self._c('1', 'Summary:')} {len(rows)} file(s) changed ({tot_stat}), {err_part}\n"
        )
        for code, label, n_add, n_del, tools_txt, risk_txt in rows:
            c_col = {"A": "32", "D": "1;31", "R": "1;33"}.get(code, "34")
            if n_add is None or n_del is None:
                st = self._c("33", "(?/?)")
            else:
                st = f"{self._c('32', f'+{n_add}')}/{self._c('31', f'-{n_del}')}"
            line = f"  {self._c(c_col, f'{code:<3}')} {label} {st} {self._c('2', f'[{tools_txt}]')}"
            if risk_txt:
                line += f" {self._c('1;33', risk_txt)}"
            self.write(line + "\n")
        if self.index_events:
            self.write(
                f"  {self._c('2', f'git index-only changes: {self.index_events}')}\n"
            )
        self.write(f"{bar}\n")


def clean_dot() -> str:
    return "clean"


HUMAN = HumanLog()
