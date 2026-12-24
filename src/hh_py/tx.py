"""Transactional workspace snapshot/restore manager for `hh`."""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .config import DIFF_MAX_FILE_BYTES, IGNORE_DIRS, SNAPSHOT_MAX_WALK_FILES


@dataclass
class _Snap:
    backup_dir: Path
    # Map of relative posix path -> exists (True) or did not exist (False)
    files: dict[str, bool] = field(default_factory=dict)


class TransactionManager:
    def __init__(self) -> None:
        self._active: bool = False
        self._root: Path | None = None
        self._temp_root: tempfile.TemporaryDirectory[str] | None = None
        self._base: _Snap | None = None
        self._savepoints: list[tuple[str, _Snap]] = []
        self._counter: int = 0

    @property
    def active(self) -> bool:
        return self._active

    def _walk_files(self, root: Path) -> list[str]:
        rels: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS and not d.startswith(".hh_")]
            base = Path(dirpath)
            for fname in filenames:
                if len(rels) >= SNAPSHOT_MAX_WALK_FILES:
                    return rels
                full = base / fname
                try:
                    st = full.stat()
                except OSError:
                    continue
                if st.st_size > DIFF_MAX_FILE_BYTES:
                    continue
                if not full.is_file() or full.is_symlink():
                    continue
                try:
                    rels.append(full.relative_to(root).as_posix())
                except ValueError:
                    continue
        return rels

    def _take_snap(self, root: Path, label: str) -> _Snap:
        assert self._temp_root is not None
        self._counter += 1
        bdir = Path(self._temp_root.name) / f"{self._counter}_{label}"
        bdir.mkdir(parents=True, exist_ok=True)
        files: dict[str, bool] = {}
        for rel in self._walk_files(root):
            src = root / rel
            dst = bdir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(src, dst)
                files[rel] = True
            except OSError:
                continue
        return _Snap(backup_dir=bdir, files=files)

    def _diff_against(self, root: Path, snap: _Snap) -> tuple[list[str], list[str], list[str]]:
        """Return (modified, created, deleted) relative paths compared to snap."""
        current = set(self._walk_files(root))
        original = set(snap.files.keys())
        created = sorted(current - original)
        deleted = sorted(original - current)
        modified: list[str] = []
        for rel in sorted(current & original):
            src = root / rel
            bak = snap.backup_dir / rel
            try:
                if src.read_bytes() != bak.read_bytes():
                    modified.append(rel)
            except OSError:
                modified.append(rel)
        return modified, created, deleted

    def _restore_snap(self, root: Path, snap: _Snap) -> tuple[int, int, int]:
        modified, created, deleted = self._diff_against(root, snap)
        for rel in created:
            target = root / rel
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        for rel in modified + deleted:
            bak = snap.backup_dir / rel
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(bak, target)
            except OSError:
                pass
        return len(modified), len(created), len(deleted)

    def _cleanup(self) -> None:
        if self._temp_root is not None:
            self._temp_root.cleanup()
        self._temp_root = None
        self._base = None
        self._savepoints.clear()
        self._root = None
        self._active = False

    def begin(self, root: Path) -> str:
        if self._active:
            return "ERROR: transaction already active. Use `commit`, `rollback`, or `savepoint <name>`."
        self._root = root.resolve()
        self._temp_root = tempfile.TemporaryDirectory(prefix="hh_tx_")
        self._base = self._take_snap(self._root, "base")
        self._savepoints.clear()
        self._active = True
        return f"BEGIN (snapshotted {len(self._base.files)} files in {self._root})"

    def savepoint(self, name: str) -> str:
        if not self._active or self._root is None:
            return "ERROR: no active transaction. Run `begin` first."
        if not name:
            return "ERROR: savepoint requires a name (e.g. `savepoint sp1`)."
        snap = self._take_snap(self._root, name)
        self._savepoints.append((name, snap))
        return f"SAVEPOINT {name}"

    def commit(self) -> str:
        if not self._active or self._root is None or self._base is None:
            return "ERROR: no active transaction."
        modified, created, deleted = self._diff_against(self._root, self._base)
        total = len(modified) + len(created) + len(deleted)
        self._cleanup()
        return f"COMMIT ({total} changed: {len(modified)} modified, {len(created)} created, {len(deleted)} deleted)"

    def rollback(self, target: str | None = None) -> str:
        if not self._active or self._root is None or self._base is None:
            return "ERROR: no active transaction."
        if target:
            idx = -1
            for i in range(len(self._savepoints) - 1, -1, -1):
                if self._savepoints[i][0] == target:
                    idx = i
                    break
            if idx < 0:
                return f"ERROR: savepoint '{target}' not found."
            _, snap = self._savepoints[idx]
            mod, cre, dlt = self._restore_snap(self._root, snap)
            # Keep target savepoint and drop newer ones, matching PostgreSQL
            self._savepoints = self._savepoints[: idx + 1]
            return f"ROLLBACK TO SAVEPOINT {target} (restored {mod} modified, removed {cre} created, recovered {dlt} deleted)"
        mod, cre, dlt = self._restore_snap(self._root, self._base)
        self._cleanup()
        return f"ROLLBACK (restored {mod} modified, removed {cre} created, recovered {dlt} deleted)"


TX = TransactionManager()

UNDO_ROOT = Path(tempfile.gettempdir()) / "hh_last_undo"


def _undo_dir_for(root: Path) -> Path:
    import hashlib

    key = hashlib.sha1(str(root.resolve()).encode("utf-8")).hexdigest()[:12]
    return UNDO_ROOT / key


def save_last_undo(root: Path) -> int:
    """Snapshot the workspace into a persistent single-step undo slot."""
    import json

    resolved = root.resolve()
    slot = _undo_dir_for(resolved)
    if slot.exists():
        shutil.rmtree(slot, ignore_errors=True)
    snap_dir = slot / "files"
    snap_dir.mkdir(parents=True, exist_ok=True)
    mgr = TransactionManager()
    files: list[str] = []
    for rel in mgr._walk_files(resolved):
        src = resolved / rel
        dst = snap_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src, dst)
            files.append(rel)
        except OSError:
            continue
    meta = {"root": str(resolved), "files": files}
    (slot / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return len(files)


def run_undo(root: Path | None = None) -> tuple[int, str]:
    """Restore the most recent hh batch snapshot for root (default cwd)."""
    import json

    resolved = (root or Path.cwd()).resolve()
    slot = _undo_dir_for(resolved)
    meta_path = slot / "meta.json"
    if not meta_path.is_file():
        return 1, f"Nothing to undo for {resolved}."
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 1, f"ERROR: corrupted undo metadata at {meta_path}."
    snap = _Snap(
        backup_dir=slot / "files",
        files={rel: True for rel in meta.get("files", [])},
    )
    mgr = TransactionManager()
    mod, cre, dlt = mgr._restore_snap(resolved, snap)
    shutil.rmtree(slot, ignore_errors=True)
    return 0, f"UNDO (restored {mod} modified, removed {cre} created, recovered {dlt} deleted)"
