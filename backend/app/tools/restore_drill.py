"""Restore drill (owner plan F, 2026-12-10; architecture review B-03).

    python -m app.tools.restore_drill [--sample 20]

Proves a backup can be restored, without touching the live database:

1. In one REPEATABLE READ transaction on the source DB: export a snapshot, count the rows of
   every table and read a sample of trades.
2. `pg_dump -Fc --snapshot=<that snapshot>`: the dump holds exactly what was counted, even while
   the app keeps syncing.
3. Restore into a new scratch database `<db>_restore_check_<UTC stamp>_<random>` on the same server
   (`pg_restore --no-owner --exit-on-error`).
4. Compare the row counts of every table and the sampled trades field by field.
5. Drop the scratch database and delete the dump, also after a failure.

The result is printed and written to `<BACKUP_DIR>/restore-drill/<stamp>.json`; exit code 0
only when everything matches. Read-only on the source; the role needs CREATEDB. The password
is passed to pg_dump / pg_restore through PGPASSWORD in the child environment only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import make_url

from app.config import get_settings
from app.system.pg_tools import pg_tool

TIMEOUT_S = 600
INSUFFICIENT_PRIVILEGE = "42501"
SAFE_NAME = re.compile(r"[a-z0-9_]{1,63}")
TRADE_FIELDS = (
    "id",
    "account_id",
    "position_id",
    "symbol",
    "direction",
    "status",
    "open_time",
    "close_time",
    "volume",
    "entry_price",
    "exit_price",
    "initial_sl",
    "net_pnl",
    "pnl_pct",
    "r_multiple",
    "risk_pct",
    "excluded_from_stats",
)


class DrillError(Exception):
    """A step failed; the message is safe to print (no URL, no password)."""


@dataclass
class DrillResult:
    started_at: str
    source_db: str
    scratch_db: str
    tables: int = 0
    rows: int = 0
    count_mismatches: list[dict[str, Any]] = field(default_factory=list)
    sampled_trades: int = 0
    trade_mismatches: list[int] = field(default_factory=list)
    dump_bytes: int = 0
    scratch_created: bool = False
    scratch_dropped: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return (
            self.error is None
            and self.scratch_dropped
            and self.tables > 0
            and not self.count_mismatches
            and not self.trade_mismatches
        )


def scratch_name(database: str, now: datetime, token: str | None = None) -> str:
    """`<db>_restore_check_<stamp>_<token>`, cut to PostgreSQL's 63 characters; never the
    source. The random token keeps two drills (or a leftover of a killed one) apart."""
    stamp = now.astimezone(UTC).strftime("%Y%m%d%H%M%S")
    suffix = f"_restore_check_{stamp}_{token or uuid4().hex[:6]}"
    name = (database[: 63 - len(suffix)] + suffix).lower()
    if not database or not SAFE_NAME.fullmatch(name) or name == database:
        raise DrillError("unsafe scratch database name")
    return name


def _tables(conn: Connection) -> list[str]:
    rows = conn.execute(
        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
    ).scalars()
    return [r for r in rows if SAFE_NAME.fullmatch(r)]


def _counts(conn: Connection, tables: Sequence[str]) -> dict[str, int]:
    return {
        t: int(conn.execute(text(f'SELECT count(*) FROM public."{t}"')).scalar_one())  # noqa: S608 - names from pg_tables, checked
        for t in tables
    }


def _trades(conn: Connection, ids: Sequence[int] | None, sample: int) -> dict[int, list[str]]:
    """Sampled trades as text per field (exact comparison): the newest ``sample`` by id
    (ordered by the integer column: the output column ``id`` is text)."""
    columns = ", ".join(f"{c}::text" for c in TRADE_FIELDS)
    if ids is None:
        query = text(f"SELECT {columns} FROM trades ORDER BY trades.id DESC LIMIT :n")  # noqa: S608 - fixed columns
        rows = conn.execute(query, {"n": sample}).all()
    else:
        if not ids:
            return {}
        query = text(f"SELECT {columns} FROM trades WHERE id = ANY(:ids)")  # noqa: S608 - fixed columns
        rows = conn.execute(query, {"ids": list(ids)}).all()
    return {int(r[0]): list(r) for r in rows}


def _env(password: str | None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "PGPASSWORD"}
    if password:
        env["PGPASSWORD"] = password
    return env


def _run(argv: Sequence[str], password: str | None, what: str) -> None:
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, no shell
            list(argv),
            env=_env(password),
            stdin=subprocess.DEVNULL,  # never wait on a password prompt
            capture_output=True,
            timeout=TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DrillError(f"{what} did not run ({type(exc).__name__})") from None
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        raise DrillError(f"{what} failed (exit {result.returncode}): {detail[0][:200]}")


def _conn_args(url: str) -> tuple[list[str], str | None]:
    parsed = make_url(url)
    args = ["-h", parsed.host or "localhost", "-p", str(parsed.port or 5432)]
    if parsed.username:
        args += ["-U", parsed.username]
    return args, parsed.password


def _drop(engine: Engine, name: str) -> None:
    with engine.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


@contextmanager
def _scratch_database(admin_url: str, result: DrillResult) -> Iterator[str]:
    """Creates the scratch DB; drops it afterwards, also after a failure (recorded in
    ``result.scratch_dropped``)."""
    name = result.scratch_db
    engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        result.scratch_created = True
        try:
            yield make_url(admin_url).set(database=name).render_as_string(hide_password=False)
        finally:
            _drop(engine, name)
            result.scratch_dropped = True
    finally:
        engine.dispose()


def _db_error(exc: Exception) -> str:
    """SQLSTATE and PostgreSQL's primary message (never the URL or the password)."""
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None)
    diag = getattr(orig, "diag", None)
    primary = getattr(diag, "message_primary", None)
    if sqlstate == INSUFFICIENT_PRIVILEGE:
        return f"database error {sqlstate}: {primary} (the DB role needs CREATEDB)"
    if sqlstate:
        return f"database error {sqlstate}: {primary}"
    return f"drill failed: {type(exc).__name__}"


def run_drill(url: str, *, now: datetime, sample: int = 20) -> DrillResult:
    """The whole drill against ``url`` (see the module docstring). Never raises DrillError:
    a failed step is the result's ``error``."""
    source = make_url(url)
    database = source.database or ""
    result = DrillResult(
        started_at=now.astimezone(UTC).isoformat(), source_db=database, scratch_db=""
    )
    try:
        result.scratch_db = scratch_name(database, now)
    except DrillError as exc:
        result.error = str(exc)
        return result
    pg_dump, pg_restore = pg_tool("pg_dump"), pg_tool("pg_restore")
    if pg_dump is None or pg_restore is None:
        result.error = "pg_dump / pg_restore not found (PostgreSQL 16 client tools)"
        return result
    args, password = _conn_args(url)
    engine = create_engine(url)
    try:
        with tempfile.TemporaryDirectory(prefix="tj-restore-drill-") as tmp:
            dump = Path(tmp) / "drill.dump"
            with engine.connect().execution_options(
                isolation_level="REPEATABLE READ", postgresql_readonly=True
            ) as conn:
                snapshot = conn.execute(text("SELECT pg_export_snapshot()")).scalar_one()
                tables = _tables(conn)
                counts = _counts(conn, tables)
                trades = _trades(conn, None, sample) if "trades" in tables else {}
                # The transaction stays open (it holds the snapshot) while pg_dump runs.
                _run(
                    [
                        pg_dump,
                        "-Fc",
                        f"--snapshot={snapshot}",
                        *args,
                        "-f",
                        str(dump),
                        "-d",
                        database,
                    ],
                    password,
                    "pg_dump",
                )
                conn.rollback()
            result.dump_bytes = dump.stat().st_size
            with _scratch_database(url, result) as scratch_url:
                _run(
                    [
                        pg_restore,
                        "--no-owner",
                        "--exit-on-error",
                        *args,
                        "-d",
                        result.scratch_db,
                        str(dump),
                    ],
                    password,
                    "pg_restore",
                )
                _compare(result, scratch_url, tables, counts, trades)
    except DrillError as exc:
        result.error = str(exc)
    except Exception as exc:  # never str(exc): a URL could be in the message
        result.error = _db_error(exc)
    finally:
        engine.dispose()
    return result


def _compare(
    result: DrillResult,
    scratch_url: str,
    tables: Sequence[str],
    counts: dict[str, int],
    trades: dict[int, list[str]],
) -> None:
    engine = create_engine(scratch_url)
    try:
        with engine.connect() as conn:
            restored_tables = _tables(conn)
            restored = _counts(conn, [t for t in tables if t in restored_tables])
            restored_trades = _trades(conn, list(trades), 0) if trades else {}
    finally:
        engine.dispose()
    result.tables = len(tables)
    result.rows = sum(counts.values())
    result.count_mismatches = [
        {"table": t, "source": counts[t], "restored": restored.get(t)}
        for t in tables
        if restored.get(t) != counts[t]
    ]
    result.sampled_trades = len(trades)
    result.trade_mismatches = sorted(
        i for i, row in trades.items() if restored_trades.get(i) != row
    )


def _write(result: DrillResult, directory: Path, now: datetime) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ") + ".json")
    data = {**asdict(result), "ok": result.ok}
    path.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Restore drill: dump -> scratch DB -> compare")
    parser.add_argument("--sample", type=int, default=20, help="trades compared field by field")
    options = parser.parse_args(argv)
    settings = get_settings()
    now = datetime.now(UTC)
    result = run_drill(settings.database_url, now=now, sample=options.sample)
    path = _write(result, settings.backup_dir / "restore-drill", now)
    verdict = "OK" if result.ok else "FAILED"
    scratch = (
        "dropped"
        if result.scratch_dropped
        else "NOT DROPPED, drop it by hand"
        if result.scratch_created
        else "not created"
    )
    print(
        f"Restore drill {verdict}: {result.tables} tables, {result.rows} rows, "
        f"{result.sampled_trades} trades compared, dump {result.dump_bytes} bytes, "
        f"scratch {result.scratch_db} {scratch}. "
        f"Count mismatches: {result.count_mismatches or 0}; "
        f"trade mismatches: {result.trade_mismatches or 0}"
        + (f"; error: {result.error}" if result.error else "")
        + f". Report: {path}"
    )
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
