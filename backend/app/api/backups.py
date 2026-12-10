"""Read-only backup status. No dump, archive scans or DB writes in API requests."""

from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.config import Settings, get_settings
from app.services.backup_schedule import BackupSchedule, next_due
from app.services.backup_state import ErrorCode
from app.services.backups import BackupStore
from app.system.db_mode import docker_compose_port
from app.worker.audio_backup_job import make_audio_backup

router = APIRouter()


AUDIO_OVERDUE = timedelta(days=2)


class AudioBackupStatus(BaseModel):
    """Audio snapshots (owner plan F 2026-12-10), from the job's state file."""

    state: Literal["ok", "failed", "overdue", "none"]
    last_success_at: datetime | None
    last_error_at: datetime | None
    last_error: str | None
    files: int | None
    bytes: int | None
    disk_bytes: int | None  # all snapshots on disk, hard links counted once


class BackupStatus(BaseModel):
    state: Literal["ok", "running", "failed", "overdue"]
    last_success_at: datetime | None
    last_failure_at: datetime | None
    last_error_code: ErrorCode | None
    error_code: ErrorCode | None
    overdue: bool
    attempts: int
    failed_attempts: int
    next_due_at: datetime
    retry_at: datetime | None
    audio: AudioBackupStatus | None = None


def get_backup_schedule(settings: Settings = Depends(get_settings)) -> BackupSchedule | None:
    try:
        return BackupSchedule(
            BackupStore(settings.backup_dir, compose_port=docker_compose_port(settings)),
            settings.database_url,
            healthy=lambda: False,
        )
    except Exception:
        return None


def _when(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def audio_status(settings: Settings, now: datetime) -> AudioBackupStatus:
    """Reads the job's state file only (no scan). Failed: the last run failed after the last
    success; overdue: no success for 2 days; none: never ran yet."""
    state = make_audio_backup(settings).state()
    ok_at, error_at = _when(state.get("last_success_at")), _when(state.get("last_error_at"))
    if error_at is not None and (ok_at is None or error_at > ok_at):
        verdict: Literal["ok", "failed", "overdue", "none"] = "failed"
    elif ok_at is None:
        verdict = "none"
    elif now - ok_at > AUDIO_OVERDUE:
        verdict = "overdue"
    else:
        verdict = "ok"
    files, size, disk = state.get("files"), state.get("bytes"), state.get("disk_bytes")
    error = state.get("last_error")
    return AudioBackupStatus(
        state=verdict,
        last_success_at=ok_at,
        last_error_at=error_at,
        last_error=error if isinstance(error, str) and verdict == "failed" else None,
        files=files if isinstance(files, int) else None,
        bytes=size if isinstance(size, int) else None,
        disk_bytes=disk if isinstance(disk, int) else None,
    )


@router.get("/backups/status", response_model=BackupStatus)
def backup_status(
    schedule: BackupSchedule | None = Depends(get_backup_schedule),
    settings: Settings = Depends(get_settings),
) -> BackupStatus:
    status = _db_status(schedule)
    return status.model_copy(update={"audio": audio_status(settings, datetime.now(UTC))})


def _db_status(schedule: BackupSchedule | None) -> BackupStatus:
    if schedule is None:
        return BackupStatus(
            state="failed",
            last_success_at=None,
            last_failure_at=None,
            last_error_code=None,
            error_code="state_unavailable",
            overdue=True,
            attempts=0,
            failed_attempts=0,
            next_due_at=next_due(datetime.now(UTC)),
            retry_at=None,
        )
    return BackupStatus.model_validate(schedule.status())
