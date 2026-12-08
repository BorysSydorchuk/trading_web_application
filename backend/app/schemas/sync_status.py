"""GET /api/sync/status schema (docs/api.md M1 "Sync status")."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from app.schemas.common import UtcDatetime

SyncState = Literal["ok", "warning", "error", "running", "never", "stale"]
# app.services.terminal_restarts.RestartReason values.
TerminalRestartReason = Literal[
    "dead", "unresponsive", "empty_history", "skipped_not_ours", "limit_reached", "stop_failed"
]


class AccountSyncStatus(BaseModel):
    account_id: int
    account_name: str
    state: SyncState
    last_attempt_utc: UtcDatetime | None
    last_success_utc: UtcDatetime | None
    error_code: str | None
    error_message: str | None
    server_offset_hours: int | None
    open_positions: int
    # Terminal watchdog (2026-12-08): its latest event for the account, None = never.
    terminal_restarted_at: UtcDatetime | None = None
    terminal_restart_reason: TerminalRestartReason | None = None


class SyncStatusList(BaseModel):
    items: list[AccountSyncStatus]
    # Config files not applied right now (file names); the status bar warns (PM 2026-11-27).
    config_not_applied: list[str] = []
