"""Raw model output of failed AI attempts, for diagnosis (owner 2026-12-08).

One JSON file per failed attempt in ``logs/ai_debug/``: the purpose, model, why it failed
and the model's raw text. The digest review input holds only % and R (no money, no keys),
and the request (prompt, key) is never written. A write failure is logged, never raised.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DEBUG_DIR_NAME = "ai_debug"


@dataclass(frozen=True)
class FailedAttempt:
    at: datetime  # aware UTC
    purpose: str
    attempt: int
    model: str | None
    kind: str  # "schema" | "grounding"
    problems: Sequence[str]
    raw_output: str | None


def save_failed_attempt(directory: Path, failed: FailedAttempt) -> Path | None:
    """Write ``failed`` as a new file (never overwrites); None when it could not be written."""
    stamp = failed.at.strftime("%Y%m%dT%H%M%S%fZ")
    path = directory / f"{stamp}-{failed.purpose}-attempt{failed.attempt}.json"
    body = {
        "ts": failed.at.isoformat().replace("+00:00", "Z"),
        "purpose": failed.purpose,
        "attempt": failed.attempt,
        "model": failed.model,
        "kind": failed.kind,
        "problems": list(failed.problems),
        "raw_output": failed.raw_output,
    }
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as handle:
            json.dump(body, handle, ensure_ascii=False, indent=1)
    except OSError:
        logger.exception("AI debug output not saved to %s", directory)
        return None
    logger.warning(
        "AI %s attempt %s failed (%s); raw output in %s",
        failed.purpose,
        failed.attempt,
        failed.kind,
        path,
    )
    return path
