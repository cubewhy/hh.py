"""Workspace and git snapshot diffing for shell/python side-effect tracking."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .config import (
    DIFF_MAX_FILE_BYTES,
    FileEntry,
    GIT_SNAPSHOT_TIMEOUT,
    IGNORE_DIRS,
    NO_TEXT,
    SNAPSHOT_CACHE_LIMIT,
    SNAPSHOT_MAX_WALK_FILES,
    WorkspaceSnapshot,
)
from .log import HUMAN, file_content_sig, read_text_for_diff
from .runtime import build_subprocess_env, run_cmd


def parse_git_status_z(output: str) -> dict[str, str]:
    tokens = output.split("\0")
    result: dict[str, str] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        code = tok[:2]
        path = tok[3:]
        result[path] = code
        if code[0] in ("R", "C") or code[1] in ("R", "C"):
            # Consume old filename in rename/copy record
            i += 1
    return result


def snapshot_git() -> WorkspaceSnapshot | None:
    if not shutil.which("git"):
        return None
    rc, top_out, _, timed_out = run_cmd(
        ["git", "rev-parse", "--show-toplevel"], timeout=GIT_SNAPSHOT_TIMEOUT
    )
    if rc != 0 or timed_out or not top_out.strip():
        return None
    root = Path(top_out.strip())

    rc_h, head_out, _, t_h = run_cmd(
        ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
        timeout=GIT_SNAPSHOT_TIMEOUT,
    )
    head = head_out.strip() if (rc_h == 0 and not t_h) else ""

    rc_s, st_out, _, t_s = run_cmd(
        ["git", "-C", str(root), "status", "--porcelain=v1", "-z", "-uall"],
        timeout=GIT_SNAPSHOT_TIMEOUT,
    )
    if rc_s != 0 or t_s:
        return None

    status_map = parse_git_status_z(st_out)
    entries: dict[str, FileEntry] = {}
    texts: dict[str, str] = {}
    cached_bytes = 0

    for rel, code in status_map.items():
        abs_p = root / rel
        exists, sig = file_content_sig(abs_p)
        entries[rel] = FileEntry(code=code, exists=exists, content_sig=sig)
        if exists and cached_bytes < SNAPSHOT_CACHE_LIMIT:
            txt = read_text_for_diff(abs_p)
            if isinstance(txt, str):
                sz = len(txt.encode("utf-8", errors="ignore"))
                if cached_bytes + sz <= SNAPSHOT_CACHE_LIMIT:
                    texts[rel] = txt
                    cached_bytes += sz

    return WorkspaceSnapshot(
        kind="git", root=root, head=head, entries=entries, texts=texts
    )


def snapshot_paths(paths: list[str]) -> WorkspaceSnapshot:
    cwd = Path.cwd().resolve()
    entries: dict[str, FileEntry] = {}
    texts: dict[str, str] = {}
    cached_bytes = 0
    seen = 0

    for raw_p in paths:
        p = Path(raw_p)
        candidates: list[Path] = []
        if p.is_file():
            candidates = [p]
        elif p.is_dir():
            for cur, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
                for fname in files:
                    candidates.append(Path(cur) / fname)
                    if len(candidates) + seen >= SNAPSHOT_MAX_WALK_FILES:
                        break
                if len(candidates) + seen >= SNAPSHOT_MAX_WALK_FILES:
                    break
        for fp in candidates:
            seen += 1
            try:
                rel = str(fp.resolve().relative_to(cwd))
            except ValueError:
                rel = str(fp)
            exists, sig = file_content_sig(fp)
            entries[rel] = FileEntry(code="?", exists=exists, content_sig=sig)
            if exists and cached_bytes < SNAPSHOT_CACHE_LIMIT:
                txt = read_text_for_diff(fp)
                if isinstance(txt, str):
                    sz = len(txt.encode("utf-8", errors="ignore"))
                    if cached_bytes + sz <= SNAPSHOT_CACHE_LIMIT:
                        texts[rel] = txt
                        cached_bytes += sz
            if seen >= SNAPSHOT_MAX_WALK_FILES:
                break

    return WorkspaceSnapshot(
        kind="paths", root=cwd, head="", entries=entries, texts=texts
    )


def git_show_head(root: Path, rel: str) -> Any:
    rc, out, _, timed_out = run_cmd(
        ["git", "-C", str(root), "show", f"HEAD:{rel}"],
        timeout=GIT_SNAPSHOT_TIMEOUT,
    )
    if rc != 0 or timed_out:
        return NO_TEXT
    if len(out.encode("utf-8", errors="ignore")) > DIFF_MAX_FILE_BYTES:
        return NO_TEXT
    if "\x00" in out[:8192]:
        return NO_TEXT
    return out.replace("\r\n", "\n")


def git_changed_files(exts: set[str] | None = None) -> list[Path] | None:
    """Return existing modified/untracked files from git status, optionally filtered by suffix."""
    if not shutil.which("git"):
        return None
    rc, top_out, _, timed_out = run_cmd(
        ["git", "rev-parse", "--show-toplevel"], timeout=GIT_SNAPSHOT_TIMEOUT
    )
    if rc != 0 or timed_out or not top_out.strip():
        return None
    root = Path(top_out.strip())

    rc_s, st_out, _, t_s = run_cmd(
        ["git", "-C", str(root), "status", "--porcelain=v1", "-z", "-uall"],
        timeout=GIT_SNAPSHOT_TIMEOUT,
    )
    if rc_s != 0 or t_s:
        return None

    status_map = parse_git_status_z(st_out)
    out: list[Path] = []
    seen: set[Path] = set()
    for rel in sorted(status_map):
        p = root / rel
        if not p.is_file():
            continue
        if exts is not None and p.suffix.lower() not in exts:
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


def display_rel(root: Path, rel: str) -> str:
    abs_p = (root / rel).resolve()
    cwd = Path.cwd().resolve()
    try:
        return str(abs_p.relative_to(cwd))
    except ValueError:
        return rel


def _record_change(
    label: str,
    status: str,
    old_text: str | object | None,
    new_text: str | object | None,
    *,
    tool_name: str,
    risk: str,
) -> None:
    eff_risk = ("DELETE" if not risk else risk) if status == "deleted" else risk
    HUMAN.record_change(
        label,
        status,
        old_text,
        new_text,
        tool_name=tool_name,
        risk=eff_risk,
    )


def _diff_git_entry(
    before: WorkspaceSnapshot,
    after: WorkspaceSnapshot,
    rel: str,
    b: object | None,
    a: object | None,
    abs_p: Path,
    label: str,
    *,
    head_moved: bool,
    tool_name: str,
    risk: str,
) -> None:
    if b is not None and a is not None and b.content_sig == a.content_sig:
        HUMAN.note_index_change(label, b.code, a.code)
        return

    if b is None and a is not None:
        if a.code == "??" or "A" in a.code:
            _record_change(label, "created", None, read_text_for_diff(abs_p), tool_name=tool_name, risk=risk)
            return
        base = git_show_head(after.root, rel) if before.head else NO_TEXT
        if "D" in a.code or not a.exists:
            _record_change(label, "deleted", base, None, tool_name=tool_name, risk=risk)
        else:
            _record_change(label, "modified", base, read_text_for_diff(abs_p), tool_name=tool_name, risk=risk)
        return

    if b is not None and a is None:
        old = before.texts.get(rel, NO_TEXT)
        if not abs_p.exists():
            _record_change(label, "deleted", old, None, tool_name=tool_name, risk=risk)
        elif not head_moved:
            _record_change(label, "reverted", old, read_text_for_diff(abs_p), tool_name=tool_name, risk=risk)
        return

    assert b is not None and a is not None
    if a.exists and not b.exists:
        _record_change(label, "created", None, read_text_for_diff(abs_p), tool_name=tool_name, risk=risk)
    elif b.exists and not a.exists:
        _record_change(label, "deleted", before.texts.get(rel, NO_TEXT), None, tool_name=tool_name, risk=risk)
    else:
        _record_change(
            label,
            "modified",
            before.texts.get(rel, NO_TEXT),
            read_text_for_diff(abs_p),
            tool_name=tool_name,
            risk=risk,
        )


def _diff_fs_entry(
    before: WorkspaceSnapshot,
    rel: str,
    b: object | None,
    a: object | None,
    abs_p: Path,
    label: str,
    *,
    tool_name: str,
    risk: str,
) -> None:
    if b is not None and a is not None and b.content_sig != a.content_sig:
        _record_change(
            label,
            "modified",
            before.texts.get(rel, NO_TEXT),
            read_text_for_diff(abs_p),
            tool_name=tool_name,
            risk=risk,
        )
    elif b is None and a is not None and a.exists:
        _record_change(label, "created", None, read_text_for_diff(abs_p), tool_name=tool_name, risk=risk)
    elif b is not None and a is None:
        _record_change(label, "deleted", before.texts.get(rel, NO_TEXT), None, tool_name=tool_name, risk=risk)


def report_snapshot_diff(
    before: WorkspaceSnapshot | None,
    after: WorkspaceSnapshot | None,
    *,
    tool_name: str,
    risk: str = "",
) -> None:
    if before is None or after is None or before.root != after.root:
        return

    head_moved = before.kind == "git" and before.head != after.head
    if head_moved:
        HUMAN.note_head_move(before.head, after.head)

    all_keys = sorted(set(before.entries) | set(after.entries))
    for rel in all_keys:
        b = before.entries.get(rel)
        a = after.entries.get(rel)
        if b == a:
            continue

        abs_p = after.root / rel
        label = display_rel(after.root, rel)
        if before.kind == "git":
            _diff_git_entry(
                before,
                after,
                rel,
                b,
                a,
                abs_p,
                label,
                head_moved=head_moved,
                tool_name=tool_name,
                risk=risk,
            )
        else:
            _diff_fs_entry(before, rel, b, a, abs_p, label, tool_name=tool_name, risk=risk)
