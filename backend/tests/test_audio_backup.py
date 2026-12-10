"""Audio note backup (owner plan F, 2026-12-10): daily snapshots, 14 daily + 8 weekly."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.api.backups import audio_status
from app.config import Settings
from app.services.audio_backup import AudioBackup, AudioBackupError, disk_use
from app.worker.audio_backup_job import AudioBackupJob

NOW = datetime(2026, 12, 10, 17, 30, tzinfo=UTC)  # 18:30 Brussels


@pytest.fixture
def source(tmp_path: Path) -> Path:
    audio = tmp_path / "data" / "audio" / "2026" / "12"
    audio.mkdir(parents=True)
    (audio / "a.webm").write_bytes(b"A" * 1000)
    (audio / "b.webm").write_bytes(b"B" * 500)
    return tmp_path / "data" / "audio"


@pytest.fixture
def backup(source: Path, tmp_path: Path) -> AudioBackup:
    return AudioBackup(source, tmp_path / "TradingJournalBackups")


def test_first_run_copies_every_file_and_records_success(backup: AudioBackup, source: Path) -> None:
    result = backup.run(NOW)

    assert result.directory is not None
    assert (result.files, result.bytes, result.linked) == (2, 1500, 0)
    copied = result.directory / "2026" / "12" / "a.webm"
    assert copied.read_bytes() == (source / "2026" / "12" / "a.webm").read_bytes()
    assert (result.directory / "manifest.json").is_file()
    assert backup.state()["last_success_at"] == NOW.isoformat()
    assert backup.state()["last_error"] is None


def test_one_snapshot_per_brussels_day(backup: AudioBackup) -> None:
    backup.run(NOW)
    again = backup.run(NOW + timedelta(hours=3))  # 21:30 Brussels, same day

    assert again.directory is None
    assert len(backup.snapshots()) == 1
    next_day = backup.run(NOW + timedelta(hours=6))  # 00:30 Brussels the next day
    assert next_day.directory is not None
    assert len(backup.snapshots()) == 2


def test_unchanged_files_are_hard_links_changed_files_are_copies(
    backup: AudioBackup, source: Path
) -> None:
    first = backup.run(NOW).directory
    (source / "2026" / "12" / "b.webm").write_bytes(b"C" * 700)
    os.utime(source / "2026" / "12" / "b.webm", ns=(1, 1))
    second = backup.run(NOW + timedelta(days=1))

    assert first is not None
    assert second.directory is not None
    assert second.linked == 1
    a1, a2 = first / "2026/12/a.webm", second.directory / "2026/12/a.webm"
    assert a1.stat().st_ino == a2.stat().st_ino  # one copy on disk
    assert (second.directory / "2026/12/b.webm").read_bytes() == b"C" * 700
    assert (first / "2026/12/b.webm").read_bytes() == b"B" * 500  # old snapshot untouched
    assert disk_use(backup.root) < 2 * 1500  # a: once; b: two versions


def test_deleting_an_old_snapshot_keeps_the_newer_one_whole(backup: AudioBackup) -> None:
    first = backup.run(NOW).directory
    second = backup.run(NOW + timedelta(days=1)).directory
    assert first is not None
    assert second is not None

    import shutil

    shutil.rmtree(first)

    assert (second / "2026/12/a.webm").read_bytes() == b"A" * 1000


def test_retention_keeps_14_daily_and_8_weekly(backup: AudioBackup) -> None:
    for day in range(70):  # 10 weeks of daily snapshots
        backup.run(NOW + timedelta(days=day))

    kept = backup.snapshots()
    days = sorted({s.created_at.date() for s in kept}, reverse=True)
    newest = (NOW + timedelta(days=69)).date()
    assert days[:14] == [newest - timedelta(days=i) for i in range(14)]
    weeks = {s.created_at.isocalendar()[:2] for s in kept}
    assert len(weeks) == 8
    daily_weeks = {d.isocalendar()[:2] for d in days[:14]}
    assert len(kept) == 14 + 8 - len(daily_weeks)  # weeks already covered by a daily one


def test_no_audio_folder_yet_is_an_empty_snapshot(tmp_path: Path) -> None:
    backup = AudioBackup(tmp_path / "data" / "audio", tmp_path / "bk")

    result = backup.run(NOW)

    assert result.directory is not None
    assert result.files == 0


def test_failure_is_recorded_and_raised(tmp_path: Path) -> None:
    source = tmp_path / "audio"
    source.write_text("not a folder", encoding="utf-8")
    backup = AudioBackup(source, tmp_path / "bk")

    with pytest.raises(AudioBackupError, match="not_a_directory"):
        backup.run(NOW)

    assert backup.state()["last_error"] == "not_a_directory"
    assert backup.snapshots() == []


def test_an_interrupted_snapshot_is_never_published(
    backup: AudioBackup, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    def broken(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copy2", broken)

    with pytest.raises(AudioBackupError):
        backup.run(NOW)

    assert backup.snapshots() == []
    assert not any(p.name.endswith(".partial") for p in backup.root.iterdir())
    assert backup.state()["last_error"] == "unknown"


def settings_for(tmp_path: Path, source: Path) -> Settings:
    return Settings(
        database_url="postgresql+psycopg://u:p@127.0.0.1:5432/x_test",
        data_dir=source.parent,
        audio_backup_dir=tmp_path / "TradingJournalBackups",
    )


def test_status_none_ok_overdue_failed(tmp_path: Path, source: Path) -> None:
    settings = settings_for(tmp_path, source)
    assert audio_status(settings, NOW).state == "none"

    backup = AudioBackup(source, settings.audio_backup_dir)
    backup.run(NOW)
    ok = audio_status(settings, NOW + timedelta(hours=1))
    assert (ok.state, ok.files, ok.bytes) == ("ok", 2, 1500)
    assert ok.disk_bytes is not None
    assert ok.disk_bytes >= 1500
    assert audio_status(settings, NOW + timedelta(days=3)).state == "overdue"

    (source / "2026").rename(tmp_path / "moved")
    source.rmdir()
    source.write_text("x", encoding="utf-8")
    with pytest.raises(AudioBackupError):
        backup.run(NOW + timedelta(days=1))
    failed = audio_status(settings, NOW + timedelta(days=1))
    assert failed.state == "failed"
    assert failed.last_error == "not_a_directory"


def test_job_logs_an_error_and_never_raises(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = tmp_path / "data" / "audio"
    source.parent.mkdir(parents=True)
    source.write_text("x", encoding="utf-8")
    settings = settings_for(tmp_path, source)

    with caplog.at_level("ERROR"):
        AudioBackupJob(settings)()

    assert "Audio backup failed" in caplog.text


def test_state_records_disk_use_of_all_snapshots_links_counted_once(
    backup: AudioBackup,
) -> None:
    backup.run(NOW)
    backup.run(NOW + timedelta(days=1))  # every file hard-linked

    disk = backup.state()["disk_bytes"]
    assert disk == disk_use(backup.root)
    assert disk < 2 * 1500  # two snapshots, audio stored once (+ two small manifests)


def test_uploads_in_progress_are_skipped(backup: AudioBackup, source: Path) -> None:
    (source / "2026" / "12" / "c.webm.part").write_bytes(b"growing")

    result = backup.run(NOW)

    assert result.files == 2
    assert result.directory is not None
    assert not (result.directory / "2026/12/c.webm.part").exists()


def test_a_leftover_partial_folder_is_cleared_and_never_published(
    backup: AudioBackup,
) -> None:
    leftover = backup.root / (NOW.strftime("%Y%m%dT%H%M%SZ") + ".partial")
    leftover.mkdir(parents=True)
    (leftover / "junk").write_bytes(b"x")

    result = backup.run(NOW)

    assert not leftover.exists()
    assert [s.directory for s in backup.snapshots()] == [result.directory]


def test_an_unreachable_backup_folder_shows_failed_not_none(tmp_path: Path, source: Path) -> None:
    blocker = tmp_path / "not-a-drive"
    blocker.write_text("x", encoding="utf-8")
    settings = settings_for(tmp_path, source).model_copy(
        update={"audio_backup_dir": blocker / "TradingJournalBackups"}
    )

    AudioBackupJob(settings)()

    status = audio_status(settings, NOW)
    assert (status.state, status.last_error) == ("failed", "target_unavailable")


@pytest.mark.skipif(os.name != "nt", reason="NTFS junctions")
def test_a_junction_in_the_backup_folder_is_never_a_snapshot(
    backup: AudioBackup, tmp_path: Path
) -> None:
    import _winapi

    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    backup.root.mkdir(parents=True)
    _winapi.CreateJunction(str(outside), str(backup.root / "20200101T000000Z"))

    for day in range(30):
        backup.run(NOW + timedelta(days=day))

    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert all(s.directory.name != "20200101T000000Z" for s in backup.snapshots())
