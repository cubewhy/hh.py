"""Transactional editing commands: begin, savepoint, commit, rollback."""

from __future__ import annotations

from pathlib import Path

from ..config import tool
from ..runtime import fail
from ..tx import TX


@tool("begin", "begin", "Start a Postgres-style edit transaction (snapshots workspace).")
def cmd_begin(args: list[str], payload: str) -> int:
    msg = TX.begin(Path.cwd())
    if msg.startswith("ERROR:"):
        fail(msg)
        return 1
    print(msg)
    return 0


@tool("savepoint", "savepoint <name>", "Create a named savepoint inside the active transaction.")
def cmd_savepoint(args: list[str], payload: str) -> int:
    if not args:
        fail("Usage: savepoint <name>")
        return 1
    msg = TX.savepoint(args[0])
    if msg.startswith("ERROR:"):
        fail(msg)
        return 1
    print(msg)
    return 0


@tool("commit", "commit", "Commit the active transaction and discard rollback snapshots.")
def cmd_commit(args: list[str], payload: str) -> int:
    msg = TX.commit()
    if msg.startswith("ERROR:"):
        fail(msg)
        return 1
    print(msg)
    return 0


@tool(
    "rollback",
    "rollback [to <savepoint>]",
    "Roll back all edits to transaction start or a named savepoint.",
)
def cmd_rollback(args: list[str], payload: str) -> int:
    target: str | None = None
    if args:
        if len(args) == 2 and args[0].lower() == "to":
            target = args[1]
        elif len(args) == 1:
            target = args[0]
        else:
            fail("Usage: rollback [to <savepoint>]")
            return 1
    msg = TX.rollback(target)
    if msg.startswith("ERROR:"):
        fail(msg)
        return 1
    print(msg)
    return 0
