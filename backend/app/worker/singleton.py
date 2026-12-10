"""One worker process per database (architecture review B-02).

The worker assumes it is alone: at start it re-queues `processing` notes, fails `running`
syncs and margin requests. A second worker on the same database would re-run Whisper on the
same notes and sync MT5 twice. A PostgreSQL session advisory lock enforces it: it is held by
one dedicated connection for the worker's whole life and released by PostgreSQL itself when
the process dies, so a crash never leaves a stale lock behind.
"""

from __future__ import annotations

import logging

from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)

# Fixed 64-bit key; advisory locks are per database, so the dev DB and every test DB each
# have their own. Any constant works as long as nothing else in the app uses it.
WORKER_LOCK_KEY = 0x544A_574F_524B_0001  # "TJWORK" + 1


class WorkerLock:
    """Holds the advisory lock on its own connection until release()."""

    def __init__(self, conn: Connection) -> None:
        self._conn: Connection | None = conn

    @property
    def held(self) -> bool:
        return self._conn is not None

    def release(self) -> None:
        conn, self._conn = self._conn, None
        if conn is None:
            return
        try:
            conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": WORKER_LOCK_KEY})
            conn.commit()
        except SQLAlchemyError:
            logger.warning("Worker lock: unlock failed; closing the connection releases it")
        finally:
            conn.invalidate()  # never back to the pool: a pooled session would keep the lock
            conn.close()


def acquire_worker_lock(engine: Engine) -> WorkerLock | None:
    """The lock, or None when another worker holds it. DB errors propagate to the caller."""
    conn = engine.connect()
    try:
        got = conn.execute(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": WORKER_LOCK_KEY}
        ).scalar_one()
        conn.commit()  # end the transaction; a session-level lock survives it
    except BaseException:
        conn.invalidate()
        conn.close()
        raise
    if not got:
        conn.close()
        return None
    return WorkerLock(conn)
