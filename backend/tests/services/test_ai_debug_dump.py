"""Raw output of failed AI attempts in logs/ai_debug/ (owner 2026-12-08)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.services.ai.debug_dump import FailedAttempt, save_failed_attempt

AT = datetime(2026, 12, 8, 19, 0, tzinfo=UTC)


def failed(attempt: int = 1) -> FailedAttempt:
    return FailedAttempt(AT, "digest_review", attempt, "claude-opus-5-5", "schema", ["x"], "{}")


def test_each_attempt_is_a_new_utf8_file(tmp_path: Path) -> None:
    first = save_failed_attempt(tmp_path / "ai_debug", failed(1))
    second = save_failed_attempt(tmp_path / "ai_debug", failed(2))
    assert first is not None
    assert second is not None
    assert first != second
    body = json.loads(first.read_text(encoding="utf-8"))
    assert (body["purpose"], body["kind"], body["raw_output"]) == ("digest_review", "schema", "{}")


def test_a_write_failure_is_logged_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocked = tmp_path / "ai_debug"
    blocked.write_text("a file, not a directory", encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger="app.services.ai.debug_dump"):
        assert save_failed_attempt(blocked, failed()) is None
    assert "not saved" in caplog.text
