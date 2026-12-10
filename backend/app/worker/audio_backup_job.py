"""Audio backup job (owner plan F, 2026-12-10): hourly check, one snapshot per Brussels day.

Hourly instead of a fixed time: a laptop that sleeps at 18:00 still gets its daily snapshot
the next time the worker runs. Runs on the single-thread backups executor.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from app.config import Settings
from app.domain.audio import AUDIO_SUBDIR
from app.services.audio_backup import AudioBackup, AudioBackupError

logger = logging.getLogger(__name__)

AUDIO_BACKUP_JOB_ID = "audio_backup"
AUDIO_BACKUP_INTERVAL_S = 3600


def make_audio_backup(settings: Settings) -> AudioBackup:
    return AudioBackup(settings.data_dir / AUDIO_SUBDIR, settings.audio_backup_dir)


class AudioBackupJob:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def __call__(self) -> None:
        try:
            make_audio_backup(self.settings).run(datetime.now(UTC))
        except AudioBackupError as exc:
            logger.error("%s (AUDIO_BACKUP_DIR %s)", exc, self.settings.audio_backup_dir)
