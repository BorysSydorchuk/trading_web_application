"""Restore drill (owner plan F, 2026-12-10): pg_dump -> scratch DB -> counts and trades match."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session

from app.db import make_session_factory
from app.system.pg_tools import pg_tool
from app.tools import restore_drill as drill
from tests.conftest import TEST_DATABASE_URL
from tests.test_trades_api import add_account, add_trade

NOW = datetime(2026, 12, 10, 18, 0, tzinfo=UTC)
# Resolved once at import: the autouse `_no_native_pg_install` hides %PROGRAMFILES% later.
TOOLS = {name: pg_tool(name) for name in ("pg_dump", "pg_restore")}
needs_tools = pytest.mark.skipif(
    None in TOOLS.values(), reason="PostgreSQL client tools not installed"
)


@pytest.fixture(autouse=True)
def _real_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(drill, "pg_tool", lambda name, **_kw: TOOLS[name])


@pytest.fixture(autouse=True)
def _clean(db_engine: Engine) -> None:
    with db_engine.begin() as conn:
        conn.execute(text("TRUNCATE accounts, digests, bias_notes RESTART IDENTITY CASCADE"))


@pytest.fixture
def seeded(db_engine: Engine) -> Iterator[list[int]]:
    db: Session = make_session_factory(db_engine)()
    try:
        account = add_account(db, "Drill", 501, reference_balance=Decimal("10000.00"))
        ids = [
            add_trade(db, account, net_pnl=Decimal(f"{i}.25"), r_multiple=Decimal("0.5")).id
            for i in range(25)
        ]
        yield ids
    finally:
        db.close()


def scratch_exists(name: str) -> bool:
    engine = create_engine(TEST_DATABASE_URL)
    try:
        with engine.connect() as conn:
            found = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}
            ).first()
    finally:
        engine.dispose()
    return found is not None


@needs_tools
def test_drill_restores_and_everything_matches(seeded: list[int]) -> None:
    result = drill.run_drill(TEST_DATABASE_URL, now=NOW, sample=20)

    assert result.error is None
    assert result.ok
    assert result.tables > 10
    assert result.rows >= 26  # 1 account + 25 trades + alembic_version ...
    assert result.sampled_trades == 20
    assert result.count_mismatches == []
    assert result.trade_mismatches == []
    assert result.dump_bytes > 0
    assert result.scratch_dropped
    assert not scratch_exists(result.scratch_db)  # dropped afterwards


@needs_tools
def test_drill_detects_a_missing_trade_and_still_drops_the_scratch_db(
    seeded: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = drill._compare
    victim = seeded[-1]  # newest: in the sample

    def damaged(result: drill.DrillResult, scratch_url: str, *args: Any) -> None:
        engine = create_engine(scratch_url)
        try:
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM trades WHERE id = :i"), {"i": victim})
        finally:
            engine.dispose()
        real(result, scratch_url, *args)

    monkeypatch.setattr(drill, "_compare", damaged)

    result = drill.run_drill(TEST_DATABASE_URL, now=NOW, sample=5)

    assert not result.ok
    assert result.trade_mismatches == [victim]
    assert {"table": "trades", "source": 25, "restored": 24} in result.count_mismatches
    assert not scratch_exists(result.scratch_db)


def test_missing_client_tools_are_an_error_not_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(drill, "pg_tool", lambda _name: None)

    result = drill.run_drill(TEST_DATABASE_URL, now=NOW)

    assert not result.ok
    assert result.error is not None
    assert "pg_dump" in result.error


@needs_tools
def test_a_failed_restore_is_reported_and_the_scratch_db_dropped(
    seeded: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = drill._run

    def failing(argv: list[str], password: str | None, what: str) -> None:
        if what == "pg_restore":
            raise drill.DrillError("pg_restore failed (exit 1): boom")
        real(argv, password, what)

    monkeypatch.setattr(drill, "_run", failing)

    result = drill.run_drill(TEST_DATABASE_URL, now=NOW)

    assert result.error == "pg_restore failed (exit 1): boom"
    assert result.scratch_dropped
    assert not scratch_exists(result.scratch_db)


@needs_tools
def test_a_failed_drop_is_reported_never_ok(
    seeded: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_a: object) -> None:
        raise drill.DrillError("drop refused")

    monkeypatch.setattr(drill, "_drop", broken)

    result = drill.run_drill(TEST_DATABASE_URL, now=NOW)

    assert not result.ok
    assert result.scratch_created
    assert not result.scratch_dropped
    assert result.error == "drop refused"
    engine = create_engine(TEST_DATABASE_URL, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{result.scratch_db}" WITH (FORCE)'))
    finally:
        engine.dispose()


def test_a_missing_createdb_right_is_named() -> None:
    class Diag:
        message_primary = "permission denied to create database"

    class Orig:
        sqlstate = "42501"
        diag = Diag()

    class DeniedError(Exception):
        orig = Orig()

    assert drill._db_error(DeniedError()) == (
        "database error 42501: permission denied to create database (the DB role needs CREATEDB)"
    )
    assert drill._db_error(ValueError("postgresql://u:secret@h/db")) == "drill failed: ValueError"


def test_an_unusual_database_name_is_an_error_not_a_crash() -> None:
    result = drill.run_drill("postgresql+psycopg://u:p@127.0.0.1:5432/Bad-Name", now=NOW)

    assert result.error == "unsafe scratch database name"
    assert not result.ok


def test_scratch_name_is_safe_and_never_the_source() -> None:
    name = drill.scratch_name("trading_journal", NOW, "ab12cd")
    assert name == "trading_journal_restore_check_20261210180000_ab12cd"
    assert drill.scratch_name("trading_journal", NOW) != drill.scratch_name("trading_journal", NOW)
    long = drill.scratch_name("x" * 60, NOW)
    assert len(long) == 63
    with pytest.raises(drill.DrillError):
        drill.scratch_name('bad"name', NOW)
