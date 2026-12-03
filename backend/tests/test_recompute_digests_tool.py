# ruff: noqa: F811  (pytest fixtures imported from test_trade_exclusion)
"""M8-10b fixes: one-off recompute of every saved digest after the % base change.

Old snapshots (before the shared base) are simulated by editing a stored number; the tool
must restore the current numbers, keep review texts and summary text, mark a saved summary
stale only when numbers changed, roll back on a dry run, and never write before the backup.
"""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Account, Digest
from app.tools import migrate, recompute_digests
from app.tools.recompute_digests import run, take_backup
from tests.test_digest_recompute import MONTH, WEEK, create, stored
from tests.test_trade_exclusion import (  # noqa: F401  (fixtures)
    _clean,
    _now,
    account,
    closed,
    session,
    week,
)
from tests.test_trades_api import add_account

LATER = datetime(2026, 11, 20, 17, 0, tzinfo=UTC)


def _make_old(session: Session, digest_id: int, *, summary: bool) -> None:
    digest = stored(session, digest_id)
    metrics = dict(digest.metrics)
    combined = dict(metrics["combined"])
    combined["metrics"] = {**combined["metrics"], "net_pnl_pct": {"value": "7.2879"}}
    metrics["combined"] = combined
    digest.metrics = metrics
    digest.what_worked = "терпіння"
    digest.ai_summary = "Факт: 3 угоди." if summary else None
    session.commit()


def test_a_snapshot_that_only_lacks_the_new_keys_is_not_changed(
    client: TestClient, session: Session, week: dict[str, object]
) -> None:
    weekly = create(client, "weekly", WEEK)
    row = stored(session, weekly["id"])
    row.metrics = {k: v for k, v in row.metrics.items() if k != "pct_basis"}
    row.ai_summary = "Факт: 3 угоди."
    session.commit()

    result = run(session, apply=True, now=LATER, out=io.StringIO())

    assert result == [(weekly["id"], False)]
    row = stored(session, weekly["id"])
    assert row.ai_summary_stale_at is None
    assert row.metrics["pct_basis"] == "pct_sum"


def test_an_equal_weighted_snapshot_is_recomputed_and_both_percents_are_printed(
    client: TestClient, session: Session, week: dict[str, object]
) -> None:
    """Owner 2026-12-03: a snapshot of the average rule gets the sum; the tool prints the old
    and the new all-accounts % (the old «equal_weighted» line read as the «all trades» one)."""
    weekly = create(client, "weekly", WEEK)
    row = stored(session, weekly["id"])
    metrics = dict(row.metrics)
    combined = dict(metrics["combined"])
    combined["metrics"] = {**combined["metrics"], "net_pnl_pct": {"value": "0.2500"}}
    metrics.update(
        combined=combined,
        pct_basis="equal_weighted",
        account_pct={"accounts": 1, "equal_weighted": "0.2500"},
    )
    row.metrics = metrics
    session.commit()
    out = io.StringIO()

    result = run(session, apply=True, now=LATER, out=out, backup=lambda: Path("x.dump"))

    assert result == [(weekly["id"], True)]
    row = stored(session, weekly["id"])
    assert row.metrics["pct_basis"] == "pct_sum"
    # 10K account: +2 % - 1 % - 0.5 % = +0.5 %
    assert row.metrics["account_pct"] == {"accounts": 1, "sum_pct": "0.5000"}
    text = out.getvalue()
    assert "% угод у статистиці 0.2500 → 0.5000" in text  # noqa: RUF001
    assert "сума % угод (з виключеними) 0.2500 → 0.5000" in text


def test_apply_recomputes_old_numbers_keeps_texts_and_marks_summary_stale(
    client: TestClient, session: Session, week: dict[str, object]
) -> None:
    weekly, monthly = create(client, "weekly", WEEK), create(client, "monthly", MONTH)
    fresh = stored(session, weekly["id"]).metrics
    _make_old(session, weekly["id"], summary=True)
    _make_old(session, monthly["id"], summary=False)
    calls: list[str] = []
    out = io.StringIO()

    def backup() -> Path:
        calls.append("b")
        return Path("x.dump")

    result = run(session, apply=True, now=LATER, out=out, backup=backup)

    assert calls == ["b"]
    assert dict(result) == {weekly["id"]: True, monthly["id"]: True}
    w = stored(session, weekly["id"])
    assert w.metrics == fresh
    assert w.what_worked == "терпіння"
    assert w.ai_summary == "Факт: 3 угоди."
    assert w.ai_summary_stale_at == LATER
    assert w.generated_at == LATER
    m = stored(session, monthly["id"])
    assert m.ai_summary_stale_at is None
    assert m.what_worked == "терпіння"
    assert "x.dump" in out.getvalue()


def test_unchanged_numbers_leave_the_summary_fresh(
    client: TestClient, session: Session, week: dict[str, object]
) -> None:
    weekly = create(client, "weekly", WEEK)
    digest = stored(session, weekly["id"])
    digest.ai_summary = "Факт."
    session.commit()

    assert run(session, apply=True, now=LATER, out=io.StringIO()) == [(weekly["id"], False)]
    assert stored(session, weekly["id"]).ai_summary_stale_at is None


def test_dry_run_changes_nothing_and_takes_no_backup(
    client: TestClient, session: Session, week: dict[str, object]
) -> None:
    weekly = create(client, "weekly", WEEK)
    _make_old(session, weekly["id"], summary=True)

    def no_backup() -> Path:
        raise AssertionError("dry run must not back up")

    result = run(session, apply=False, now=LATER, out=io.StringIO(), backup=no_backup)

    assert result == [(weekly["id"], True)]
    digest = stored(session, weekly["id"])
    assert digest.metrics["combined"]["metrics"]["net_pnl_pct"] == {"value": "7.2879"}
    assert digest.ai_summary_stale_at is None


def test_failed_backup_writes_nothing(
    client: TestClient, session: Session, week: dict[str, object]
) -> None:
    weekly = create(client, "weekly", WEEK)
    _make_old(session, weekly["id"], summary=True)

    def broken() -> Path:
        raise migrate.BackupError("pg_dump failed")

    with pytest.raises(migrate.BackupError):
        run(session, apply=True, now=LATER, out=io.StringIO(), backup=broken)
    session.rollback()
    digest = stored(session, weekly["id"])
    assert digest.metrics["combined"]["metrics"]["net_pnl_pct"] == {"value": "7.2879"}


class _Settings:
    def __init__(self, url: str) -> None:
        self.database_url = url
        self.postgres_port = 5432
        self.native_pg_port = 5433
        self.db_mode = None


def test_take_backup_skips_a_test_database_without_confirming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(*_: object, **__: object) -> None:
        raise AssertionError("no confirm / dump for a test database")

    monkeypatch.setattr(migrate, "make_backup", never)
    url = "postgresql+psycopg://u:p@localhost:5432/trading_journal_test"
    deps = migrate.Deps(confirm_target=never)
    assert take_backup(_Settings(url), io.StringIO(), deps) is None  # type: ignore[arg-type]


def test_take_backup_confirms_the_target_then_dumps(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def confirm(url: str, port: int | None) -> None:
        calls.append("confirm")

    def dump(target: migrate.DbTarget, label: str, *_: object, **__: object) -> Path:
        calls.append(f"dump {target.database} {label}")
        return Path("b.dump")

    monkeypatch.setattr(migrate, "make_backup", dump)
    url = "postgresql+psycopg://u:p@localhost:5432/trading_journal"
    deps = migrate.Deps(confirm_target=confirm)
    assert take_backup(_Settings(url), io.StringIO(), deps) == Path("b.dump")  # type: ignore[arg-type]
    assert calls == ["confirm", "dump trading_journal recompute-digests"]


@pytest.mark.parametrize("error", [migrate.MigrateError("bad url"), RuntimeError("docker down")])
def test_main_fails_readably_and_writes_nothing(
    client: TestClient,
    session: Session,
    week: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    weekly = create(client, "weekly", WEEK)
    _make_old(session, weekly["id"], summary=True)
    monkeypatch.setattr(recompute_digests, "setup_logging", lambda *_: Path("x.log"))

    def broken(*_: object) -> Path:
        raise error

    assert recompute_digests.main(["--apply"], backup=broken) == 1
    assert "нічого не змінено" in capsys.readouterr().err
    digest = stored(session, weekly["id"])
    assert digest.metrics["combined"]["metrics"]["net_pnl_pct"] == {"value": "7.2879"}


def test_apply_makes_no_ai_call_and_rewrites_only_the_numbers(
    client: TestClient,
    session: Session,
    week: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PM 2026-12-01: metrics and their bookkeeping (generated_at, the stale mark, updated_at)
    change; every other column keeps its value and no model call is made."""

    def no_call(*args: object, **kwargs: object) -> None:
        raise AssertionError("AI call")

    monkeypatch.setattr("app.services.ai.digest_summary.call_model", no_call)
    monkeypatch.setattr("app.services.ai.extraction.call_model", no_call)
    weekly = create(client, "weekly", WEEK)
    _make_old(session, weekly["id"], summary=True)
    row = stored(session, weekly["id"])
    row.viewed_at = row.reviewed_at = LATER
    row.what_to_fix = "ризик"
    session.commit()
    session.refresh(row)
    columns = [c.key for c in row.__table__.columns]
    before = {key: getattr(row, key) for key in columns}

    run(session, apply=True, now=LATER, out=io.StringIO())

    after = stored(session, weekly["id"])
    changed = {key for key in columns if getattr(after, key) != before[key]}
    assert "metrics" in changed
    assert changed <= {"metrics", "generated_at", "ai_summary_stale_at", "updated_at"}


# --- --missing: digests of closed periods without one (PM 2026-12-01) --------------------------

# The `week` fixture trades are in WEEK / MONTH; on 1 December both are closed.
DECEMBER = datetime(2026, 12, 1, 21, 0, tzinfo=UTC)


def _rows(session: Session) -> dict[tuple[str, str], Digest]:
    session.expire_all()
    rows = session.scalars(select(Digest)).all()
    return {(d.kind, d.period_start.isoformat()): d for d in rows}


def test_missing_creates_only_closed_periods_numbers_only_and_viewed(
    client: TestClient,
    session: Session,
    account: Account,
    week: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_call(*args: object, **kwargs: object) -> None:
        raise AssertionError("AI call")

    monkeypatch.setattr("app.services.ai.digest_summary.call_model", no_call)
    monkeypatch.setattr("app.services.ai.extraction.call_model", no_call)
    closed(session, account, datetime(2026, 10, 28, 10, tzinfo=UTC), "50.00", "0.5")
    closed(session, account, datetime(2026, 12, 1, 10, tzinfo=UTC), "10.00", "0.1")  # running
    weekly = create(client, "weekly", WEEK)
    fresh = dict(stored(session, weekly["id"]).metrics)
    out = io.StringIO()

    run(session, apply=True, now=DECEMBER, out=out, missing=True)

    rows = _rows(session)
    assert set(rows) == {
        ("monthly", "2026-10-01"),
        ("weekly", "2026-10-26"),
        ("monthly", MONTH),
        ("weekly", WEEK),
    }
    assert rows["weekly", WEEK].id == weekly["id"]
    assert rows["weekly", WEEK].metrics == fresh
    made = rows["weekly", "2026-10-26"]
    assert (made.generated_at, made.viewed_at) == (DECEMBER, DECEMBER)
    assert (made.ai_summary, made.what_worked, made.reviewed_at) == (None, None, None)
    assert made.period_end.isoformat() == "2026-11-01"
    assert made.metrics["combined"]["metrics"]["net_pnl_pct"]["value"] == "0.5000"
    assert rows["weekly", WEEK].viewed_at is None  # an existing digest keeps its state
    assert "створено: 3 (застосовано)" in out.getvalue()
    assert "weekly 2026-10-26..2026-11-01: угод 1" in out.getvalue()

    again = io.StringIO()
    run(session, apply=True, now=DECEMBER, out=again, missing=True)
    assert "створено: 0" in again.getvalue()


def test_missing_dry_run_and_a_plain_run_create_nothing(
    client: TestClient, session: Session, week: dict[str, object]
) -> None:
    out = io.StringIO()
    run(session, apply=False, now=DECEMBER, out=out, missing=True)
    assert _rows(session) == {}
    assert "створено: 2 (пробний запуск, нічого не змінено)" in out.getvalue()

    run(session, apply=True, now=DECEMBER, out=io.StringIO())
    assert _rows(session) == {}


def test_missing_leaves_the_badge_of_a_new_period_alone(
    client: TestClient, session: Session, account: Account
) -> None:
    """A closed week after the badge started, not opened yet: created, but still unviewed."""
    closed(session, account, datetime(2026, 12, 2, 10, tzinfo=UTC), "10.00", "0.1")
    run(
        session,
        apply=True,
        now=datetime(2026, 12, 7, 8, tzinfo=UTC),
        out=io.StringIO(),
        missing=True,
    )
    rows = _rows(session)
    assert set(rows) == {("weekly", "2026-11-30")}
    assert rows["weekly", "2026-11-30"].viewed_at is None


def test_missing_skips_a_period_in_two_currencies(
    client: TestClient,
    session: Session,
    account: Account,
    week: dict[str, object],
    caplog: pytest.LogCaptureFixture,
) -> None:
    euro = add_account(session, "Euro", 9)
    euro.currency = "EUR"
    session.commit()
    closed(session, euro, datetime(2026, 11, 3, 10, tzinfo=UTC), "10.00", "0.1")
    run(session, apply=True, now=DECEMBER, out=io.StringIO(), missing=True)
    # November mixes USD and EUR; both weeks have one currency
    assert set(_rows(session)) == {("weekly", "2026-11-02"), ("weekly", WEEK)}
    assert "Digest monthly 2026-11-01 skipped: two currencies" in caplog.text


def test_main_passes_missing_to_the_run(
    client: TestClient,
    session: Session,
    week: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[object] = []
    monkeypatch.setattr(recompute_digests, "setup_logging", lambda *_: Path("x.log"))
    monkeypatch.setattr(
        recompute_digests, "run", lambda *_, **kw: seen.append((kw["apply"], kw["missing"]))
    )
    assert recompute_digests.main(["--missing"]) == 0
    assert recompute_digests.main(["--apply"]) == 0
    assert seen == [(False, True), (True, False)]
