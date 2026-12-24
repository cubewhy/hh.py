"""Core constants, regex patterns, data models, and tool registry."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_TIMEOUT = 60.0


DEFAULT_HEAD_LINES = 30


DEFAULT_TAIL_LINES = 80


AGENTS_MAX_BYTES = 32 * 1024


DIFF_MAX_FILE_BYTES = 256 * 1024


HASH_MAX_FILE_BYTES = 2 * 1024 * 1024


SNAPSHOT_CACHE_LIMIT = 4 * 1024 * 1024


SNAPSHOT_MAX_WALK_FILES = 2000


MAX_DIFF_LINES = 120


MAX_CREATE_PREVIEW_LINES = 40


GIT_SNAPSHOT_TIMEOUT = 5.0


IGNORE_DIRS = {
    ".git",
    "node_modules",
    "target",
    "build",
    "dist",
    "__pycache__",
    ".venv",
    ".direnv",
    "result",
}


NO_TEXT: Any = object()


REGISTRY: dict[str, tuple[str, str, Callable[[list[str], str], int]]] = {}


HEREDOC_RE = re.compile(
    r"\s<<(-?)\s*(?:'([A-Za-z0-9_.-]+)'|\"([A-Za-z0-9_.-]+)\"|([A-Za-z_][A-Za-z0-9_-]*))\s*$"
)


FILE_HEADER_RE = re.compile(r"^FILE:\s*(.+?)\s*$")


FIRST_TOKEN_RE = re.compile(r"^(\S+)(?:\s+(.*))?$", re.DOTALL)


HASH_REF_RE = re.compile(r"^(\d+)#([0-9a-fA-F]+)$")


HASH_RANGE_RE = re.compile(r"^(\d+#[0-9a-fA-F]+)(?:\.\.(\d+#[0-9a-fA-F]+))?$")


ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)


ERROR_LINE_RE = re.compile(
    r"\b(?:error|exception|fatal|fail(?:ed|ure)?|panic|traceback|unresolved|"
    r"cannot find|undefined reference)\b",
    re.IGNORECASE,
)


TS_OPEN_RE = re.compile(
    r"(?:([A-Za-z_][A-Za-z0-9_]*):\s*)?\("
    r"([A-Za-z_][A-Za-z0-9_]*)"
    r'(?:\s+"(?:\\.|[^"\\])*")?'
    r"\s+\[(\d+),\s*(\d+)\]\s*-\s*\[(\d+),\s*(\d+)\]"
)


@dataclass
class RunOptions:
    timeout: float | None = DEFAULT_TIMEOUT
    log_auto: bool = False
    log_path: str | None = None
    head: int = DEFAULT_HEAD_LINES
    tail: int = DEFAULT_TAIL_LINES


@dataclass
class TSNode:
    kind: str
    field: str | None
    sr: int
    sc: int
    er: int
    ec: int
    children: list[TSNode]


@dataclass
class Symbol:
    kind: str
    name: str
    qual_name: str
    start_line: int
    end_line: int
    depth: int
    signature: str


@dataclass
class FileEntry:
    code: str
    exists: bool
    content_sig: str


@dataclass
class WorkspaceSnapshot:
    kind: str  # "git" or "paths"
    root: Path
    head: str
    entries: dict[str, FileEntry]
    texts: dict[str, str]


@dataclass
class TrackedFile:
    display: str
    initial: Any = NO_TEXT  # str | None | NO_TEXT
    latest: Any = NO_TEXT  # str | None | NO_TEXT
    added_sum: int = 0
    removed_sum: int = 0
    has_unknown_counts: bool = False
    last_action: str = "modified"
    moved_from: str | None = None
    tools: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)


def tool(name: str, usage: str, desc: str):
    def decorator(fn: Callable[[list[str], str], int]):
        REGISTRY[name] = (usage, desc, fn)
        return fn

    return decorator
