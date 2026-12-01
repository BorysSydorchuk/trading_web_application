"""One-off: recompute the numbers of every saved digest after a formula change.

    (repo root, PowerShell or cmd)
    python -m uv run --project backend python -m app.tools.recompute_digests          # dry run
    python -m uv run --project backend python -m app.tools.recompute_digests --apply
    ... recompute_digests --missing [--apply]   # also create the missing digests

Review texts and saved AI summary texts are kept; a saved summary
whose numbers changed gets «Підсумок застарів» (``ai_summary_stale_at``). No AI call.
``--missing`` (PM 2026-12-01) also creates the digest, numbers only, of every closed period with
trades and none, marked viewed so the menu badge does not count old periods; without it no
digest is created. ``--apply`` on a non-test database first writes a verified pre-migration backup
(`backups/pre-migration-recompute-digests-<UTC>.dump`, same tool as `app.tools.migrate`) and
writes nothing when the backup fails. The dry run rolls back.
"""

from __future__ import annotations

import argparse
import io
import logging
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_session_factory
from app.logging_setup import setup_logging
from app.services.digests import create_missing, recompute_all
from app.system.db_mode import docker_compose_port
from app.tools import migrate

logger = logging.getLogger(__name__)
LOG_FILE = "maintenance.log"
BACKUP_LABEL = "recompute-digests"
LOG_PATH = f"logs/{LOG_FILE}"
FAILED = "Помилка резервування чи перерахунку дайджестів; нічого не змінено. Деталі:"

Backup = Callable[[Settings, TextIO], Path | None]


def take_backup(settings: Settings, out: TextIO, deps: migrate.Deps | None = None) -> Path | None:
    """Verified pg_dump of a real database; None for a test database. Raises BackupError."""
    target = migrate.parse_target(settings.database_url)
    if target.is_test:
        return None
    deps = deps or migrate.Deps()
    compose_port = docker_compose_port(settings)
    deps.confirm_target(settings.database_url, compose_port)
    return migrate.make_backup(target, BACKUP_LABEL, deps, out, compose_port=compose_port)


def run(
    session: Session,
    *,
    apply: bool,
    now: datetime,
    out: TextIO,
    backup: Callable[[], Path | None] = lambda: None,
    missing: bool = False,
) -> list[tuple[int, bool]]:
    """Recompute all digests (``missing``: create the missing ones too); commit only with
    ``apply`` (after the backup), else roll back."""
    path = backup() if apply else None
    if path is not None:
        print(f"Резервна копія: {path}", file=out)
    result = recompute_all(session, now)
    changed = [digest_id for digest_id, diff in result if diff]
    created = create_missing(session, now) if missing else []
    # read before the rollback / commit expires the rows
    lines = [f"  {d.kind} {d.period_start}..{d.period_end}: угод {n}" for d, n in created]
    if apply:
        session.commit()
        logger.info(
            "Digests recomputed: %d, numbers changed: %s, created: %d",
            len(result),
            changed,
            len(created),
        )
    else:
        session.rollback()
    mode = "застосовано" if apply else "пробний запуск, нічого не змінено"
    print(
        f"Дайджестів: {len(result)}, змінилися числа: {len(changed)} {changed} ({mode})", file=out
    )
    if missing:
        print(f"Відсутні дайджести закритих періодів, створено: {len(created)} ({mode})", file=out)
        for line in lines:
            print(line, file=out)
    return result


def main(argv: Sequence[str] | None = None, *, backup: Backup = take_backup) -> int:
    parser = argparse.ArgumentParser(prog="recompute_digests", description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the recomputed numbers")
    parser.add_argument(
        "--missing", action="store_true", help="also create digests of closed periods without one"
    )
    args = parser.parse_args(argv)
    out = sys.stdout
    if isinstance(out, io.TextIOWrapper):
        out.reconfigure(encoding="utf-8")
    settings = get_settings()
    setup_logging(LOG_FILE, settings)
    with get_session_factory()() as session:
        try:
            run(
                session,
                apply=args.apply,
                now=datetime.now(UTC),
                out=out,
                backup=lambda: backup(settings, out),
                missing=args.missing,
            )
        except migrate.MigrateError as exc:  # BackupError included; texts carry no secrets
            return _fail(f"Резервну копію не створено, нічого не змінено: {exc}")
        except Exception:
            logger.exception("recompute_digests failed")
            return _fail(f"{FAILED} {LOG_PATH}")
    return 0


def _fail(text: str) -> int:
    logger.error("%s", text)
    print(text, file=sys.stderr, flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
