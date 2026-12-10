"""B-02: one worker process per database, enforced by a session advisory lock."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Engine

from app.config import Settings
from app.worker.singleton import acquire_worker_lock


def test_second_lock_is_refused_while_the_first_is_held(db_engine: Engine) -> None:
    first = acquire_worker_lock(db_engine)
    assert first is not None
    assert first.held
    try:
        assert acquire_worker_lock(db_engine) is None
    finally:
        first.release()
    assert not first.held


def test_lock_is_free_again_after_release(db_engine: Engine) -> None:
    first = acquire_worker_lock(db_engine)
    assert first is not None
    first.release()
    first.release()  # idempotent
    again = acquire_worker_lock(db_engine)
    assert again is not None
    again.release()


def test_lock_is_free_after_the_holding_connection_dies(db_engine: Engine) -> None:
    """A crashed worker never leaves the lock behind: PostgreSQL drops it with the session."""
    first = acquire_worker_lock(db_engine)
    assert first is not None
    conn = first._conn
    assert conn is not None
    conn.invalidate()  # the process died: its connection is gone
    conn.close()
    first._conn = None
    again = acquire_worker_lock(db_engine)
    assert again is not None
    again.release()


def test_second_worker_exits_1_before_any_start_up_clean_up(
    settings: Settings,
    db_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.worker import main as worker_main

    touched: list[str] = []
    monkeypatch.setattr(worker_main, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_main, "setup_logging", lambda *_: tmp_path / "worker.log")
    monkeypatch.setattr(worker_main, "get_engine", lambda: db_engine)
    monkeypatch.setattr(worker_main, "dispose_engine", lambda: None)
    monkeypatch.setattr(worker_main, "check_config_files", lambda: touched.append("config"))
    monkeypatch.setattr(worker_main, "mark_interrupted_runs", lambda _f: touched.append("sync"))
    monkeypatch.setattr(worker_main, "reset_interrupted_notes", lambda _f: touched.append("notes"))

    running = acquire_worker_lock(db_engine)  # the first worker
    assert running is not None
    try:
        with caplog.at_level("ERROR"):
            assert worker_main.main() == 1
    finally:
        running.release()
    assert touched == []  # notes never re-queued, syncs never failed by the second worker
    assert "another worker process already runs" in caplog.text


def test_worker_exits_1_when_the_lock_cannot_be_checked(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from sqlalchemy.exc import OperationalError

    from app.worker import main as worker_main

    def broken(_engine: object) -> None:
        raise OperationalError("SELECT 1", {}, Exception("down"))

    monkeypatch.setattr(worker_main, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_main, "setup_logging", lambda *_: tmp_path / "worker.log")
    monkeypatch.setattr(worker_main, "acquire_worker_lock", broken)
    monkeypatch.setattr(worker_main, "dispose_engine", lambda: None)
    with caplog.at_level("ERROR"):
        assert worker_main.main() == 1
    assert "single-worker lock could not be checked" in caplog.text


@pytest.mark.parametrize("outcome", ["returns", "raises"])
def test_lock_is_released_when_the_worker_stops(
    outcome: str,
    settings: Settings,
    db_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from app.worker import main as worker_main

    def fake_run(_settings: Settings) -> int:
        if outcome == "raises":
            raise RuntimeError("boom")
        return 0

    monkeypatch.setattr(worker_main, "get_settings", lambda: settings)
    monkeypatch.setattr(worker_main, "setup_logging", lambda *_: tmp_path / "worker.log")
    monkeypatch.setattr(worker_main, "get_engine", lambda: db_engine)
    monkeypatch.setattr(worker_main, "_run", fake_run)
    if outcome == "raises":
        with pytest.raises(RuntimeError):
            worker_main.main()
    else:
        assert worker_main.main() == 0
    again = acquire_worker_lock(db_engine)
    assert again is not None
    again.release()
