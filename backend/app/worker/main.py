"""Worker process: an APScheduler BackgroundScheduler (UTC) running periodic jobs;
the main thread just waits for a stop signal.

Jobs: `heartbeat` (DB check), `mt5_sync` (MT5 -> DB, see `app.worker.sync_job`),
`ai_warmup` (one AI call after an extraction schema change or a quiet day, see
`app.services.ai.warmup`), `ai_warmup_daily` (Mon-Fri 07:30 Brussels cron, flags a warm-up),
`calculator_margin` (live MT5 margin for calculator requests, every 2 s, sharing the sync
job's Mt5Source and lock, see `app.worker.margin_job`),
`transcription` (voice notes -> text, see `app.worker.transcription_job`) and
`journal_requirements` (stamps required_since soon after a journal_fields.yaml change, see
`app.services.journal_requirements`; the API syncs too, on every journal read) and
`ctrader_balance` (read-only cTrader balance/equity, own lock-free job, see
`app.worker.ctrader_job`).
Every job is wrapped by `_safe` so an exception is logged and the scheduler keeps running.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import signal
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType
from zoneinfo import ZoneInfo

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.config_files import ConfigError, check_config_files, get_journal_fields
from app.db import dispose_engine, get_engine, get_session_factory
from app.domain.sessions import DEFAULT_TZ
from app.logging_setup import setup_logging
from app.mt5.source import Mt5Source
from app.services.ai.warmup import (
    DAILY_DAYS,
    DAILY_GRACE_S,
    DAILY_HOUR,
    DAILY_MINUTE,
    WARMUP_DAILY_JOB_ID,
    WARMUP_JOB_ID,
    WARMUP_JOB_INTERVAL_S,
    WarmupJob,
)
from app.services.digests import refresh_all as refresh_digests
from app.services.journal_requirements import sync_requirements
from app.services.open_positions_snapshot import snapshot_path
from app.services.risk_base import recompute_all
from app.services.sl_pending import SlPendingStore
from app.services.starting_balance_suggestion import suggestions_path
from app.services.transcriber import WhisperOptions, WhisperTranscriber
from app.system.terminals import terminal_windows
from app.worker.audio_backup_job import AUDIO_BACKUP_INTERVAL_S, AUDIO_BACKUP_JOB_ID, AudioBackupJob
from app.worker.backup_job import BACKUP_JOB_ID, BACKUP_POLL_SECONDS, BackupJob
from app.worker.ctrader_job import (
    CTRADER_JOB_ID,
    CTRADER_JOB_INTERVAL_S,
    CtraderJobConfig,
    run_ctrader_balance_cycle,
)
from app.worker.margin_job import (
    MARGIN_JOB_ID,
    MARGIN_JOB_INTERVAL_S,
    mark_interrupted_margin_requests,
    run_margin_cycle,
)
from app.worker.mt5_shared import SharedMt5
from app.worker.singleton import WORKER_LOCK_KEY, WorkerLock, acquire_worker_lock
from app.worker.sync_job import (
    SYNC_JOB_ID,
    SYNC_JOB_INTERVAL_S,
    make_source,
    make_watchdog,
    mark_interrupted_runs,
    reapply_symbol_map,
    run_sync_cycle,
)
from app.worker.terminal_watchdog import Watchdog
from app.worker.transcription_job import (
    TRANSCRIPTION_JOB_ID,
    TRANSCRIPTION_JOB_INTERVAL_S,
    reset_interrupted_notes,
    run_transcription_cycle,
)

logger = logging.getLogger(__name__)

HEARTBEAT_JOB_ID = "heartbeat"
HEARTBEAT_INTERVAL_S = 60
# M8-12: re-hide MT5 windows the terminal restored; apply «Показати / Сховати термінали».
TERMINALS_JOB_ID = "mt5_windows"
TERMINALS_JOB_INTERVAL_S = 3
REQUIREMENTS_JOB_ID = "journal_requirements"
REQUIREMENTS_JOB_INTERVAL_S = 60
# How often the main thread wakes while waiting for a stop signal. On Windows, Python only
# runs signal handlers (Ctrl+C, SIGTERM, Ctrl+Break) when the main thread wakes up, so a
# short wait keeps shutdown prompt.
STOP_POLL_S = 1.0


def _safe(job_id: str, func: Callable[[], None]) -> Callable[[], None]:
    """Wrap a job so any exception is logged with its traceback and never escapes."""

    @functools.wraps(func)
    def wrapper() -> None:
        try:
            func()
        except Exception:
            logger.exception("Job %r failed; the worker keeps running", job_id)

    return wrapper


# Live digest numbers (owner 2026-12-10): saved digests follow SL edits, size changes, late
# syncs and exclusions; the AI review is only marked stale, never regenerated here.
DIGEST_REFRESH_JOB_ID = "digest_refresh"
DIGEST_REFRESH_INTERVAL_S = 300


def default_digest_refresh_job() -> None:
    """Recompute the saved digests' numbers on a fresh session (errors: `_safe` logs them)."""
    with get_session_factory()() as db:
        refresh_digests(db, datetime.now(UTC))


def heartbeat(engine_getter: Callable[[], Engine] = get_engine) -> bool:
    """Log a heartbeat line and check DB reachability. Returns True when the DB answered.

    A DB failure is logged as a readable error and swallowed: the worker must not crash
    because Postgres is down.
    """
    try:
        with engine_getter().connect() as conn:
            conn.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        orig = getattr(exc, "orig", None) or exc
        logger.error(
            "Heartbeat: database is unreachable (%s). Is Postgres running? (`make db-up`)",
            type(orig).__name__,
        )
        logger.debug("Heartbeat DB error details", exc_info=exc)
        return False
    logger.info("Heartbeat: worker alive, database ok")
    return True


def sync_journal_requirements(session_factory: sessionmaker[Session] | None = None) -> None:
    """Sync journal_field_requirements with journal_fields.yaml (one SELECT when nothing
    changed). A broken YAML leaves the table alone (already reported at start, DEBUG)."""
    try:
        config = get_journal_fields()
    except ConfigError:
        logger.debug("journal_requirements: journal_fields.yaml is invalid, table not touched")
        return
    with (session_factory or get_session_factory())() as db:
        sync_requirements(db, config)


def default_mt5(settings: Settings) -> SharedMt5:
    """One MT5 source for the process (created on the first job run) and its lock."""

    def factory() -> Mt5Source:
        return make_source(settings)

    return SharedMt5(factory)


def default_sync_job(
    mt5: SharedMt5, data_dir: Path, watchdog: Watchdog | None = None
) -> Callable[[], None]:
    """Sync under the shared MT5 lock, DB sessions per account; each synced account's open
    positions go to DATA_DIR/open_positions.json (M8-10b), first deposits of accounts not yet
    checked to DATA_DIR/starting_balance_suggestions.json, failed SL lookups to
    DATA_DIR/sl_lookup_pending.json; ``watchdog`` sees every attempt (2026-12-08)."""
    snapshot = snapshot_path(data_dir)
    suggestions = suggestions_path(data_dir)
    sl_pending = SlPendingStore(data_dir)

    def job() -> None:
        run_sync_cycle(
            get_session_factory(),
            mt5.source(),
            lock=mt5.lock,
            snapshot_path=snapshot,
            suggestions_path=suggestions,
            sl_pending=sl_pending,
            watchdog=watchdog,
        )

    return job


def default_margin_job(mt5: SharedMt5) -> Callable[[], None]:
    """At most one margin request per run; skipped while sync holds the lock."""

    def job() -> None:
        run_margin_cycle(get_session_factory(), mt5.source(), mt5.lock)

    return job


def default_transcription_job(settings: Settings) -> Callable[[], None]:
    """One Whisper transcriber per process; the model loads on the first note and is
    unloaded after 15 idle minutes (checked after every cycle, even a failed one)."""
    transcriber: list[WhisperTranscriber] = []

    def job() -> None:
        if not transcriber:
            transcriber.append(WhisperTranscriber(WhisperOptions.from_settings(settings)))
        try:
            run_transcription_cycle(get_session_factory(), transcriber[0], settings.data_dir)
        finally:
            transcriber[0].unload_if_idle()

    return job


def default_ctrader_job(settings: Settings) -> Callable[[], None]:
    """Balance and equity of active cTrader accounts; never touches the MT5 lock."""
    config = CtraderJobConfig.from_settings(settings)

    def job() -> None:
        run_ctrader_balance_cycle(get_session_factory(), config)

    return job


def _noop() -> None:
    return None


_QUIET_SKIP_JOBS = (TRANSCRIPTION_JOB_ID, MARGIN_JOB_ID)


class _SkipNoiseFilter(logging.Filter):
    """Drop APScheduler's "skipped: maximum number of running instances" line for the
    2 s jobs: one note can take a minute, one margin lookup a terminal start-up."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return not (
            "maximum number of running instances" in message
            and any(job_id in message for job_id in _QUIET_SKIP_JOBS)
        )


def build_scheduler(
    settings: Settings | None = None,
    *,
    engine_getter: Callable[[], Engine] = get_engine,
    sync_job: Callable[[], None] | None = None,
    warmup_job: Callable[[], None] | None = None,
    warmup_daily_job: Callable[[], None] | None = None,
    transcription_job: Callable[[], None] | None = None,
    requirements_job: Callable[[], None] | None = None,
    margin_job: Callable[[], None] | None = None,
    mt5: SharedMt5 | None = None,
    backup_job: Callable[[], None] | None = None,
    terminals_job: Callable[[], None] | None = None,
    ctrader_job: Callable[[], None] | None = None,
    audio_backup_job: Callable[[], None] | None = None,
    digest_refresh_job: Callable[[], None] | None = None,
) -> BackgroundScheduler:
    """Return a configured (not started) scheduler with all worker jobs registered."""
    settings = settings or get_settings()
    # Sync and margin jobs: one source, one lock.
    shared = mt5 if mt5 is not None else default_mt5(settings)
    scheduler = BackgroundScheduler(
        timezone=UTC,
        executors={"default": ThreadPoolExecutor(10), "backups": ThreadPoolExecutor(1)},
        job_defaults={
            "coalesce": True,  # after a sleep/hibernate run a missed job once, not N times
            "max_instances": 1,
            "misfire_grace_time": HEARTBEAT_INTERVAL_S,
        },
    )

    def _heartbeat_job() -> None:
        heartbeat(engine_getter)

    scheduler.add_job(
        _safe(HEARTBEAT_JOB_ID, _heartbeat_job),
        trigger=IntervalTrigger(seconds=HEARTBEAT_INTERVAL_S, timezone=UTC),
        id=HEARTBEAT_JOB_ID,
        name=HEARTBEAT_JOB_ID,
        next_run_time=datetime.now(UTC),  # first beat right after start
        replace_existing=True,
    )
    scheduler.add_job(
        _safe(
            SYNC_JOB_ID,
            sync_job or default_sync_job(shared, settings.data_dir, make_watchdog(settings)),
        ),
        trigger=IntervalTrigger(seconds=SYNC_JOB_INTERVAL_S, timezone=UTC),
        id=SYNC_JOB_ID,
        name=SYNC_JOB_ID,
        next_run_time=datetime.now(UTC),  # due accounts sync right after start
        replace_existing=True,
    )
    scheduler.add_job(
        _safe(MARGIN_JOB_ID, margin_job or default_margin_job(shared)),
        trigger=IntervalTrigger(seconds=MARGIN_JOB_INTERVAL_S, timezone=UTC),
        id=MARGIN_JOB_ID,
        name=MARGIN_JOB_ID,
        max_instances=1,  # one MT5 lookup at a time
        coalesce=True,
        replace_existing=True,
    )
    default_warmup = WarmupJob(settings) if warmup_job is None else None
    scheduler.add_job(
        _safe(WARMUP_JOB_ID, warmup_job or default_warmup or _noop),
        trigger=IntervalTrigger(seconds=WARMUP_JOB_INTERVAL_S, timezone=UTC),
        id=WARMUP_JOB_ID,
        name=WARMUP_JOB_ID,
        max_instances=1,  # a warm-up call can take ~25 s; never two at once
        next_run_time=datetime.now(UTC),
        replace_existing=True,
    )
    # Only flags the request; the `ai_warmup` job above makes the call (never two at once).
    daily = warmup_daily_job or (default_warmup.request_daily if default_warmup else _noop)
    scheduler.add_job(
        _safe(WARMUP_DAILY_JOB_ID, daily),
        trigger=CronTrigger(
            day_of_week=DAILY_DAYS,
            hour=DAILY_HOUR,
            minute=DAILY_MINUTE,
            timezone=ZoneInfo(DEFAULT_TZ),
        ),
        id=WARMUP_DAILY_JOB_ID,
        name=WARMUP_DAILY_JOB_ID,
        coalesce=True,
        misfire_grace_time=DAILY_GRACE_S,  # asleep longer at 07:30: skip, never fire late
        replace_existing=True,
    )
    scheduler.add_job(
        _safe(TRANSCRIPTION_JOB_ID, transcription_job or default_transcription_job(settings)),
        trigger=IntervalTrigger(seconds=TRANSCRIPTION_JOB_INTERVAL_S, timezone=UTC),
        id=TRANSCRIPTION_JOB_ID,
        name=TRANSCRIPTION_JOB_ID,
        max_instances=1,  # one note at a time
        coalesce=True,
        next_run_time=datetime.now(UTC),
        replace_existing=True,
    )
    scheduler.add_job(
        _safe(REQUIREMENTS_JOB_ID, requirements_job or sync_journal_requirements),
        trigger=IntervalTrigger(seconds=REQUIREMENTS_JOB_INTERVAL_S, timezone=UTC),
        id=REQUIREMENTS_JOB_ID,
        name=REQUIREMENTS_JOB_ID,
        next_run_time=datetime.now(UTC),
        replace_existing=True,
    )
    scheduler.add_job(
        _safe(BACKUP_JOB_ID, backup_job or BackupJob(settings)),
        trigger=CronTrigger(hour=18, minute=0, timezone=ZoneInfo(DEFAULT_TZ)),
        id=BACKUP_JOB_ID,
        name=BACKUP_JOB_ID,
        executor="backups",
        max_instances=1,
        coalesce=True,
        next_run_time=datetime.now(UTC),
        replace_existing=True,
    )
    scheduler.add_job(
        _safe(BACKUP_JOB_ID, backup_job or BackupJob(settings)),
        trigger=IntervalTrigger(seconds=BACKUP_POLL_SECONDS, timezone=UTC),
        id="backup_recovery",
        name="backup_recovery",
        executor="backups",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _safe(AUDIO_BACKUP_JOB_ID, audio_backup_job or AudioBackupJob(settings)),
        trigger=IntervalTrigger(seconds=AUDIO_BACKUP_INTERVAL_S, timezone=UTC),
        id=AUDIO_BACKUP_JOB_ID,
        name=AUDIO_BACKUP_JOB_ID,
        executor="backups",
        next_run_time=datetime.now(UTC) + timedelta(minutes=5),  # after start-up settles
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _safe(CTRADER_JOB_ID, ctrader_job or default_ctrader_job(settings)),
        trigger=IntervalTrigger(seconds=CTRADER_JOB_INTERVAL_S, timezone=UTC),
        id=CTRADER_JOB_ID,
        name=CTRADER_JOB_ID,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _safe(DIGEST_REFRESH_JOB_ID, digest_refresh_job or default_digest_refresh_job),
        trigger=IntervalTrigger(seconds=DIGEST_REFRESH_INTERVAL_S, timezone=UTC),
        id=DIGEST_REFRESH_JOB_ID,
        name=DIGEST_REFRESH_JOB_ID,
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    windows = terminal_windows(settings.data_dir)
    default_terminals = windows.apply if windows is not None else None
    terminals = terminals_job or default_terminals
    if terminals is not None:  # Windows only: elsewhere there are no terminal windows
        scheduler.add_job(
            _safe(TERMINALS_JOB_ID, terminals),
            trigger=IntervalTrigger(seconds=TERMINALS_JOB_INTERVAL_S, timezone=UTC),
            id=TERMINALS_JOB_ID,
            name=TERMINALS_JOB_ID,
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
    return scheduler


def _install_signal_handlers(stop: threading.Event) -> None:
    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        logger.info("Received %s, shutting down", signal.Signals(signum).name)
        stop.set()

    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGBREAK"):  # Windows: Ctrl+Break / console close
        signals.append(signal.SIGBREAK)
    for sig in signals:
        signal.signal(sig, _on_signal)


def _take_worker_lock() -> WorkerLock | None:
    """The single-worker lock, or None (logged) when another worker holds it or the database
    cannot be asked: the start-up clean-up below is only correct for one worker."""
    try:
        lock = acquire_worker_lock(get_engine())
    except SQLAlchemyError:
        logger.exception("Worker not started: the single-worker lock could not be checked")
        return None
    if lock is None:
        logger.error(
            "Worker not started: another worker process already runs on this database "
            "(advisory lock %#x held). Stop it first (stop.bat).",
            WORKER_LOCK_KEY,
        )
    return lock


def main() -> int:
    settings = get_settings()
    log_path = setup_logging("worker.log", settings)
    logger.info("Worker starting (env=%s), logging to %s", settings.app_env, log_path)
    lock = _take_worker_lock()
    if lock is None:
        dispose_engine()
        return 1
    try:
        return _run(settings)
    finally:
        lock.release()


def _run(settings: Settings) -> int:
    # Broken YAML is logged loudly; the jobs retry every cycle. ai_pricing.yaml is checked
    # too: the warm-up job makes AI calls and prices them.
    check_config_files()
    mark_interrupted_runs(get_session_factory())
    # Single worker process assumed: every `processing` margin request was interrupted.
    mark_interrupted_margin_requests(get_session_factory())
    # Single worker process assumed: every `processing` note is re-queued here.
    reset_interrupted_notes(get_session_factory())
    # Stored rows get their canonical names from symbols.yaml (also every sync cycle).
    if reapply_symbol_map(get_session_factory()) is None:
        logger.error(
            "Symbol map not applied at start (see above); the worker starts anyway and the "
            "sync job retries it every cycle"
        )
    # Stored percents and rule violations follow the account size (M5-10), idempotent.
    if recompute_all(get_session_factory()) is None:
        logger.error(
            "Risk base recompute (account size) failed at start (see above); the worker "
            "starts anyway, percents follow the size on the next account size change"
        )
    logging.getLogger("apscheduler.scheduler").addFilter(_SkipNoiseFilter())
    stop = threading.Event()
    _install_signal_handlers(stop)
    scheduler = build_scheduler(settings)
    try:
        scheduler.start()
        token = os.environ.get("TJ_STARTUP_TOKEN", "")
        if re.fullmatch(r"[a-f0-9]{32}", token):
            sys.stdout.write("TJ_WORKER_READY:" + token + "\n")
            sys.stdout.flush()
        while not stop.wait(STOP_POLL_S):
            pass
    except KeyboardInterrupt:
        logger.info("Interrupted, shutting down")
    except Exception:
        logger.exception("Worker crashed")
        return 1
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
        dispose_engine()
        logger.info("worker stopped")
    return 0
