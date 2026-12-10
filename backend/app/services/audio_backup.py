"""Audio note backup (owner plan F, 2026-12-10; architecture review B-04).

The DB dump holds the notes' rows but not their audio files (DATA_DIR/audio). Once a Brussels
day the worker copies that folder to ``<AUDIO_BACKUP_DIR>/audio/<UTC stamp>/`` and keeps 14
daily + 8 weekly snapshots (the newest is always kept).

Every snapshot is a complete folder. A file unchanged since the previous snapshot (same size
and modification time) is a hard link to it, so N snapshots of unchanged audio cost one copy on
disk; deleting any snapshot never affects the others. Publication is a directory rename: a
snapshot is visible only once all its files are copied and checked. A state file next to the
audio folder (``DATA_DIR/audio_backup_state.json``, outside the backup target so an unreachable
backup drive is still reported) records the last success, the disk use of all snapshots and the
last error code for the status chip. Uploads still being written (``*.part``) are skipped.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.services.backups import BRUSSELS, Archive, retention_union

logger = logging.getLogger(__name__)

DAILY_KEEP = 14
WEEKLY_KEEP = 8
SNAPSHOT = re.compile(r"\d{8}T\d{6}Z")
STATE_FILE = "audio_backup_state.json"
MANIFEST = "manifest.json"
PART_SUFFIX = ".part"  # app.services.audio_notes: an upload still being written

# Error codes stored in the state; the UI maps them to Ukrainian text (uk.backups.audio.errors).
ErrorCode = str
NOT_A_DIRECTORY = "not_a_directory"
TARGET_UNAVAILABLE = "target_unavailable"
TARGET_IS_LINK = "target_is_link"
NO_SPACE = "no_space"
PERMISSION = "permission"
COPY_MISMATCH = "copy_mismatch"
UNKNOWN = "unknown"


class AudioBackupError(Exception):
    """A snapshot or the retention failed; ``code`` is stored and shown, the text is logged."""

    def __init__(self, code: ErrorCode, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def error_code(exc: BaseException) -> ErrorCode:
    if isinstance(exc, AudioBackupError):
        return exc.code
    if isinstance(exc, PermissionError):
        return PERMISSION
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return NO_SPACE
    return UNKNOWN


@dataclass(frozen=True)
class SnapshotResult:
    directory: Path | None  # None: today's snapshot already existed
    files: int
    bytes: int
    linked: int
    pruned: int


def _plain(path: Path) -> bool:
    return not path.is_symlink() and not path.is_junction()


def _files(source: Path) -> list[Path]:
    """Regular files under ``source`` (relative paths); links and junctions are skipped."""
    found: list[Path] = []
    for directory, dirs, names in os.walk(source):
        here = Path(directory)
        dirs[:] = sorted(d for d in dirs if _plain(here / d))
        for name in sorted(names):
            path = here / name
            if _plain(path) and path.is_file() and not name.endswith(PART_SUFFIX):
                found.append(path.relative_to(source))
    return found


class AudioBackup:
    def __init__(self, source: Path, root: Path, state_file: Path | None = None) -> None:
        self.source = Path(os.path.abspath(source))
        self.root = Path(os.path.abspath(root)) / "audio"
        self.state_file = state_file or self.source.parent / STATE_FILE

    # --- snapshots ---------------------------------------------------------------------------

    def snapshots(self) -> list[Archive]:
        """Published snapshots, newest first."""
        if not self.root.is_dir():
            return []
        items = [
            Archive(d, datetime.strptime(d.name, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC))
            for d in self.root.iterdir()
            if SNAPSHOT.fullmatch(d.name) and _plain(d) and d.is_dir()
        ]
        return sorted(items, key=lambda a: a.created_at, reverse=True)

    def _done_today(self, now: datetime) -> bool:
        today = now.astimezone(BRUSSELS).date()
        return any(a.created_at.astimezone(BRUSSELS).date() == today for a in self.snapshots())

    def run(self, now: datetime) -> SnapshotResult:
        """Today's snapshot (once per Brussels day), then retention. Records the outcome."""
        try:
            result = self._run(now)
            disk = disk_use(self.root) if result.directory is not None else None
        except Exception as exc:
            code = error_code(exc)
            # Full detail (path, errno, traceback) in the log; the state keeps the code only.
            logger.exception("Audio backup failed (%s), backup folder %s", code, self.root)
            self._write_state({"last_error_at": now.isoformat(), "last_error": code})
            raise AudioBackupError(code, str(exc)) from exc
        if result.directory is not None:
            self._write_state(
                {
                    "last_success_at": now.isoformat(),
                    "last_error_at": None,
                    "last_error": None,
                    "files": result.files,
                    "bytes": result.bytes,
                    "disk_bytes": disk,
                }
            )
        return result

    def _run(self, now: datetime) -> SnapshotResult:
        if not self.source.is_dir():
            if self.source.exists():
                raise AudioBackupError(NOT_A_DIRECTORY, str(self.source))
            self.source.mkdir(parents=True, exist_ok=True)  # no notes yet: an empty snapshot
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            raise
        except OSError as exc:  # drive missing or removed, path not creatable
            raise AudioBackupError(TARGET_UNAVAILABLE, str(exc)) from exc
        if not _plain(self.root):
            raise AudioBackupError(TARGET_IS_LINK, str(self.root))
        if self._done_today(now):
            return SnapshotResult(None, 0, 0, 0, 0)
        result = self._snapshot(now)
        pruned = self.prune()
        return SnapshotResult(result.directory, result.files, result.bytes, result.linked, pruned)

    def _snapshot(self, now: datetime) -> SnapshotResult:
        name = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        final = self.root / name
        if final.exists():
            raise AudioBackupError(UNKNOWN, f"snapshot {name} already exists")
        staging = self.root / (name + ".partial")
        if staging.exists():
            shutil.rmtree(staging)  # our own leftover of an interrupted run, never published
        staging.mkdir()
        previous = self.snapshots()
        base = previous[0].directory if previous else None
        files = _files(self.source)
        total = linked = 0
        try:
            for rel in files:
                src, dst = self.source / rel, staging / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                stat = src.stat()
                old = base / rel if base is not None else None
                if old is not None and _same(old, stat):
                    os.link(old, dst)
                    linked += 1
                else:
                    shutil.copy2(src, dst)
                if dst.stat().st_size != stat.st_size:
                    raise AudioBackupError(COPY_MISMATCH, rel.as_posix())
                total += stat.st_size
            manifest = {
                "version": 1,
                "created_at": now.astimezone(UTC).isoformat(),
                "files": len(files),
                "bytes": total,
            }
            (staging / MANIFEST).write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
            staging.rename(final)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        logger.info(
            "Audio backup %s: %d files, %d bytes (%d unchanged, hard-linked)",
            name,
            len(files),
            total,
            linked,
        )
        return SnapshotResult(final, len(files), total, linked, 0)

    def prune(self) -> int:
        """Keep 14 daily + 8 weekly (Brussels) snapshots and the newest; delete the rest."""
        items = self.snapshots()
        keep = retention_union(items, daily=DAILY_KEEP, weekly=WEEKLY_KEEP, monthly=0)
        removed = 0
        for item in items:
            if item.directory not in keep:
                if not item.directory.is_relative_to(self.root) or not _plain(item.directory):
                    raise AudioBackupError(TARGET_IS_LINK, f"refused to delete {item.directory}")
                shutil.rmtree(item.directory)
                removed += 1
        return removed

    # --- state and disk use ------------------------------------------------------------------

    def _write_state(self, changes: dict[str, Any]) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            state = {**self.state(), **changes}
            path = self.state_file
            staging = path.with_suffix(".tmp")
            staging.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
            staging.replace(path)
        except OSError:
            logger.exception("Audio backup state not written")

    def state(self) -> dict[str, Any]:
        path = self.state_file
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


def _same(old: Path, stat: os.stat_result) -> bool:
    try:
        before = old.stat()
    except OSError:
        return False
    return _plain(old) and before.st_size == stat.st_size and before.st_mtime_ns == stat.st_mtime_ns


def disk_use(root: Path) -> int:
    """Bytes on disk under ``root``, each hard-linked file counted once."""
    seen: set[tuple[int, int]] = set()
    total = 0
    for directory, _dirs, names in os.walk(root):
        for name in names:
            stat = (Path(directory) / name).stat()
            key = (stat.st_dev, stat.st_ino)
            if key not in seen:
                seen.add(key)
                total += stat.st_size
    return total
