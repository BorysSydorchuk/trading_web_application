# MT5 terminal watchdog and per-trade SL lookup failures (2026-12-08, tier L)

Branch `mt5/terminal-watchdog` (from `main` b66c878). Backend commits: fa6e48c, 4a4d3cf,
b539a2d, a0d5c0a, d23c8df (docs); review round 1: c9d761a, 4adcb01, 881309b (docs); review round 2: c8ddc00 plus its docs
commit.
Frontend (by the orchestrator): 2ad8364, 8d49692, b3ffb2e. No migration. MT5 stays read-only: the
allow-list in `app/mt5/real.py` is unchanged, and no real MT5, AI or process call was made.

## Why

On 2026-12-07 the terminal of account 5 (`D:\MT5 Terminals\Challenge P1 100K`) degraded:

- 0 deals all day;
- two hung calls;
- six cycles of `history_orders_get(ticket=…)` -2 «Terminal: Invalid params». This one SL
  lookup failed the whole account sync, and the log never said which ticket it was;
- after a worker restart, IPC timeout -10005, then `terminal_loading` / `terminal_not_ready`
  until the next morning.

## What was built

A. **Ticket in MT5 errors.** `RealMt5Source.opening_order` and `deals_for_position` now
label the call `history_orders_get(ticket=N)` / `history_deals_get(position=N)`. That label
appears in the `Mt5Error` message (`history_orders_get(ticket=123) failed: Terminal: Invalid
params (MT5 -2)`), in the retry warning and in the hung-call guard message (`previous MT5
call history_deals_get(position=99) still running`). Secret masking is unchanged.

B. **One failed SL lookup no longer fails the sync** (`app/services/sl_pending.py`):
- `is_single_call_failure` (in `app/mt5/errors.py`) is true when the error code is
  `mt5_error` and the MT5 code is outside the IPC range -10000..-10005. Only such a failure is
  caught. Timeouts, IPC failures, "not connected" and a raising module still fail the sync.
- The trade is built without the order SL. The existing deal and position fallbacks still
  apply.
- A WARNING names the account, position, order ticket and MT5 code.
- The sync stays `ok` and gets `error_code=sl_lookup_pending`, so the status API shows state
  `warning`.
- The position id goes to `DATA_DIR/sl_lookup_pending.json` (atomic write). The next sync
  reads it by position id, even outside the window, and repeats the lookup. Once the lookup
  answers, the id is removed.
- A user SL is never overwritten: the writer already protects it, and the queue drops trades
  whose SL the user entered.

C. **Terminal watchdog** (`app/worker/terminal_watchdog.py`, state in
`app/services/terminal_restarts.py`). It is called by `_sync_due_accounts` after each
account's attempt.
- **Triggers:**
  - `dead`: no process at the path after a timeout, start or mt5_error failure. Only the
    connection state is reset; the next `initialize` starts the terminal hidden.
  - `unresponsive`: the attempt timed out.
  - `empty_history`: more than 3 `terminal_loading` / `terminal_not_ready` attempts in a row
    since the last relaunch, and only when the DB has trades for the account.
- **Relaunch** stops the process(es) at that exact path. It uses `TerminateProcess` on the
  recorded PID and creation time (`ProcessControl` in `app/system/win32.py`). Then
  `RealMt5Source.reset_connection()` runs: it waits up to 10 s for the hung call, then
  abandons it.
- **Owner's terminals are never stopped.** If any process at the path is not in
  `mt5_terminals.json`, the event is `skipped_not_ours`.
- **Limit:** at most 3 relaunches per account per rolling hour, persisted in
  `DATA_DIR/terminal_watchdog.json`. After that the event is `limit_reached`, logged once.
- **Another terminal's hang is not held against this account.** The hung-call guard is
  shared by all accounts, so `RealMt5Source.hung_terminal()` names the terminal whose call
  hung. A timeout caused by a different terminal does not trigger anything for this account.
- The watchdog never raises into the loop: it guards itself, and the sync loop guards it a
  second time.
- It runs only with `MT5_SOURCE=real` on Windows.
- `GET /api/sync/status` has two new fields: `terminal_restarted_at` and
  `terminal_restart_reason`. The contract is in `docs/api.md`.

## Review round 1 (2026-12-08)

- CRITICAL fixed: `RealMt5Source` now records the terminal with every tracked thread
  (shutdown included). `hung_call()` names the hanging call, or the call that last refused a
  connect. A timeout while another or an unknown terminal's call hangs never stops this
  account's terminal. Tested with `RealMt5Source` + `FakeMt5` and a hanging shutdown on A:
  B is not relaunched.
- A failed `deals_for_position` of a queued position is a per-trade failure: it is logged,
  stays queued and appears in the warning.
- Money/risk: a failed order lookup keeps a stored order (or user) SL. A moved position SL
  never changes the initial SL, risk or rules. A mutation check confirmed the test fails
  without the writer change.
- The read transaction is rolled back before stopping a terminal.
- Fail closed:
  - a bad relaunch timestamp is dropped alone;
  - an unreadable state blocks relaunches for the cycle and is never rewritten;
  - a corrupt state is moved to `*.bad` and blocks relaunches for an hour;
  - `sl_lookup_pending.json` is quarantined the same way before a rewrite.
- Only relaunches that stopped a process count towards 3/hour. `dead` resets and failed stops
  are logged, not counted. (Changed in round 2: every stop attempt counts.)
- `last_relaunch` and `last_event` are kept separately. The API shows the last real relaunch
  for 30 min, then the latest event (rule in `docs/api.md`).
- `sync.py` is down to 790 lines. The SL wiring and `warning_of` moved to `sl_pending.py`.
  `_check` is split into `_blocked` / `_skip`.
- Low items:
  - the abandoned-thread warning names the terminal; MetaTrader5 is not reentrant (comment);
  - a queued position without deals is dropped after 3 reads;
  - bools are excluded from counts;
  - a comment says only the sync thread writes these files;
  - the API logs read problems at DEBUG.
- RED: 26 failed, 36 passed (3 test files, after adding only the two new names).
- GREEN: 62 passed. Related suites: 647 passed. ruff and mypy are clean.

## Review round 2 (2026-12-08)

- **Counting rule (replaces round 1):** every stop attempt uses the 3/hour budget, whether
  it succeeded or not, and is recorded before the stop. Only a `dead` reset with nothing to
  stop is free.
- **Reset:** `reset_connection` runs only when nothing ran or every process stopped. A failed
  stop logs an ERROR (DEBUG when it repeats within the hour) and never abandons the hung
  thread while its terminal is alive.
- **Fail closed on write errors:** attempts and the quarantine deadline are also kept in
  memory, and the limit uses the file plus memory. Quarantine copies the bad file to `*.bad`
  before replacing it, so a failed write never leaves "no file".
- **Invalid UTF-8:** in `terminal_watchdog.json` it counts as corrupt and is quarantined;
  `GET /api/sync/status` reads it as empty and never returns 500. `sl_lookup_pending.json`
  already handled this, and a test now covers it.
- **Foreign hang:** the same foreign or unknown hung call refusing connects for more than
  5 cycles in a row logs one WARNING that the worker needs a restart. Nothing is reset
  automatically.
- **RED:** 8 failed, 53 passed. **GREEN:** 61 passed. Related suites: 468 passed. ruff and
  mypy are clean.

## Tests (TDD)

RED before the implementation:
- `tests/mt5/test_real_tickets.py`: 8 failed (no ticket in the messages, no
  `reset_connection`).
- `tests/test_sync_sl_pending.py`: collection ImportError (no module). After the store module
  was added and before the sync change: 10 failed, 2 passed (the 2 store tests).
- `tests/test_terminal_watchdog.py`: collection ImportError (no module).
- For the review fix (another terminal's hang): 2 failed before the fix.

GREEN:
- The 3 new files: 47 passed.
- The related suites together: 533 passed. These are sync, reconcile, fx, risk base,
  status API, worker, margin job, system, mt5 incl. the guard, excursions, snapshot,
  suggestion, hardening, encoding and fs guards.
- `ruff check`, `ruff format --check` and `mypy app tests` are clean.
- The full `make check` was not run; the orchestrator runs the gate.
- `tests/test_sync_status_api.py::test_never` was updated for the two new response fields.

## Known issues and risks

- `empty_history` also fires when the trade server is unreachable (internet or broker down).
  That costs up to 3 relaunches per hour, which is harmless but useless.
- A terminal that really needs more than 4 minutes to load could be relaunched while it is
  loading. This is capped at 3 per hour.
- A successful sync with 0 deals although trades exist is not detected. It cannot be told
  apart from a quiet window without more data (backlog candidate).
- If the hung terminal is the owner's, the shared hung-call guard keeps blocking every
  account until the worker restarts, as before. The watchdog only logs `skipped_not_ours`.
- An abandoned hung thread may still be inside the MetaTrader5 module when the next connect
  enters it. This is only after 10 s and after its terminal was stopped.
- `sl_lookup_pending` has no cap while the order keeps answering with an error: the warning
  stays until the order answers or the owner enters the SL. Only positions whose deals come
  back empty are dropped, after 3 reads.
- After a corrupt watchdog state, relaunches stay blocked for one hour (fail closed). The old
  file stays in `terminal_watchdog.json.bad` for inspection.
- Frontend is done (orchestrator):
  - the status bar shows «Термінал перезапущено» for 30 min;
  - the reason is in the details;
  - the `sl_lookup_pending` warning text is there.

## Owner check (after merge, push and restart)

1. Будь-яка сторінка → рядок статусу синхронізації: жоден рахунок не червоний через «Invalid params» (жовтий = попередження, синхронізація пройшла).
2. Якщо в `logs/worker.log` є рядок `SL lookup (order ticket …) failed for position …`: «Потрібен опис» → група «Потрібен початковий SL» містить цю угоду, або SL з'явився після наступної синхронізації.
3. Якщо термінал завис: у `logs/worker.log` є `MT5 terminal … relaunched (…)`; термінал, який ви відкрили самі, не закривається (у лозі `terminal not started by the app; not restarted`).

Risk added in round 2: a terminal process that cannot be stopped keeps its hung thread. All
accounts stay blocked by the hung-call guard until the worker restarts. After 5 cycles the
log says so once.

## Review round 3 (2026-12-08, final)

code-reviewer APPROVE and python-reviewer APPROVE on the full diff (no CRITICAL/HIGH). Fixed
before the merge:
- **MEDIUM (python-reviewer):** a failed process snapshot looked like "nothing runs", so a
  `dead` reset could abandon a live hung call. Now `NativeWin32` raises `OSError` on a failed
  snapshot (the watchdog logs it and does nothing that cycle), and a `dead` reset calls
  `reset_connection(abandon=False)`: a call still inside the module is never abandoned.
- **MEDIUM (code-reviewer):** `last_relaunch` was written before the stop, so a failed stop
  showed «Термінал перезапущено» for 30 min. Now the attempt still counts (recorded before the
  stop), but `last_relaunch` is set only after every process stopped; a failed stop stores a
  `stop_failed` event («Термінал не перезапущено: процес не зупинився»).
- LOW: a process that exited by itself before `TerminateProcess` counts as stopped; a shutdown
  that hangs inside `reset_connection` stays tracked and logged; the `limit_reached` text also
  covers an unreadable state.
- RED: 5 failed / 53 passed. GREEN: 160 passed (watchdog, real tickets, status API, SL pending,
  system). Frontend sync 27 passed. ruff, mypy, tsc clean.
- To BACKLOG (LOW): `.bad` copy overwritten by a second corruption; a user-SL trade re-queued in
  `sl_lookup_pending` keeps the warning on.

## Review round 4 (2026-12-08, re-review of the round 3 fix)

code-reviewer CHANGES REQUESTED on d62e4d8 (1 MEDIUM regression, 1 MEDIUM pre-existing, 1 LOW):
- MEDIUM: a `dead` reset that kept a running call still logged "connection reset" and showed
  «Термінал перезапущено», and waited 10 s every cycle. Now `reset_connection` returns a bool;
  when False nothing is shown as relaunched, a `stop_failed` event is stored, one ERROR per hour
  says the worker needs a restart, and repeats wait 0.5 s.
- MEDIUM: `TerminalWindows.snapshot` turned an unknown list into "nothing ran", so `started`
  could register the owner's terminal as the app's. Now `snapshot` returns None and `started`
  registers nothing (WARNING).
- LOW: `NativeWin32.alive` is False only when the process is positively gone (OpenProcess
  ERROR_INVALID_PARAMETER, exited, or PID reused); any other open failure counts as alive.
  Not unit-testable without real processes (ctypes).
- RED 5 failed / 62 passed; GREEN 339 passed (watchdog, mt5, system, status API, SL pending).
