# Architecture review — 2026-12-03

Read-only review of `main` at `a4df3fc`. No code changed, no live AI/Whisper/MT5 calls, no dev-DB writes, `.env` untouched.
Four reviewers worked in parallel: backend-dev (sections 2, 4, 5, 6, backend half of 9), frontend-dev (frontend half of 1, section 8), qa-tester (10, 12, frontend half of 9, gate RAM) and code-reviewer (backend half of 1, sections 3, 7, 11, 13). The orchestrator re-checked the high findings R-01, R-03, B-01 and Q-01 in the code.
Measurements were taken after 16:00 Brussels: one full backend run (with coverage), one full frontend run, one production build and RAM sampling.

## Executive summary

- **No critical findings.** MT5 stays read-only: the static guard test plus the Protocol, and nothing anywhere calls `order_send` or `order_check`. cTrader has a runtime allowlist. Money is `Numeric` end to end and serialised as strings. Secrets are redacted in logs. The API is bound to localhost and has an Origin/Host boundary. Alembic is linear with one head, every revision has a downgrade, and round-trip tests run.
- **The owner principle mostly holds already.** The frontend never builds money metrics from raw trades: no P&L %, R, win rate, drawdown or bucketing in `src/`. The backend math sits in pure shared modules (`domain/metrics.py`, `equal_weight.py`, `digest_metrics.py`, `period_pnl.py`, `firm_rules.py`).
- **Divergence risk remains in four places:**
  1. **Saved digest snapshots go stale.** Only exclude/include recomputes them. Entering an SL, changing the account size or a late sync leaves the digest's R and % different from Home.
  2. **A few business rules live in the UI:**
     - the max-loss warning threshold is 2 % in the UI but 1 % for the backend firm alert;
     - the digest re-bins R in the client;
     - the inbox rule is duplicated;
     - period bounds come from the browser clock.
  3. **"All accounts" and the timezone are decided separately per service**, so Home KPIs, Home charts and digests count different account sets.
  4. **Home uses two sources for day/week limits.** `/dashboard` drives the СТОП banner and `/home` drives the bars.
- **Live-risk display bugs:**
  - `/api/home` returns 409 for the whole page when counted trades span two currencies. Limits and open positions then disappear.
  - The firm max-loss banner ignores FundedNext limits set in Settings.
- **Operational risks:**
  - Nothing prevents a second worker process.
  - Test worker databases are shared by every worktree, so concurrent gates wipe each other. This happened during the review: the `feat/pct-sum` worktree ran its gate in parallel.
  - A backup restore has never been tested.
  - Audio files are not backed up.
- **Gate:** about 7-7.5 min. About half of the backend wall time is the double `TRUNCATE … CASCADE` per test, at 122 ms each. During the backend stage free RAM falls from 3.1 GB to 1.95 GB, but the RAM check reads free RAM only once, at the start.
- **Counts:** 0 critical, 6 high, 25 medium, 33 low (64 findings after merging duplicates).

## Sections

### 1. Metrics & domain logic
**Backend.**
- Per-trade maths lives in `domain/metrics.py`; sync, SL edits and account-size changes all use it.
- The combined % (equal-weighted over the accounts with a counted trade) comes from `domain/equal_weight.py`. Home, the Home charts and the digests all use it.
- Strategy metrics are in `domain/digest_metrics.py`, sticky period extremes in `period_pnl.py`, and the firm day and max loss in `firm_rules.py` + `services/firm_day.py`.
- Duplicated code is small: `pnl / size × 100` appears in 6 places with different guards, two `max_loss_floor` functions use opposite sign conventions, the win rate is written twice, and drawdown has a money definition and a % definition.

**Frontend.** No metric is built from raw trades. Business rules still in the UI:
- F-01: the max-loss "near" threshold;
- F-02: R re-binning;
- F-03: the inbox membership rule;
- period bounds for week/month/30 days (`dashboard/homeCharts/range.ts`, `journal/filters.ts`, `digests/format.ts`, `bias/period.ts`);
- the floor-down rounding of the room to the firm floor (`LimitsCard.tsx:86`).

**Config.**
- Sessions, timezone and fallback limits: `config/rules.yaml`.
- KeyFunding (4 % daily, 8 % static, EET reset): `config/firms.yaml`.
- FundedNext: per-account DB columns.

**Hardcoded where config would be expected:**
- the rolling window 20 (`services/home_charts.py:18`);
- the firm alert 1 % (`domain/firm_rules.py:272`);
- the norm windows (`domain/digest_metrics.py:48-50`);
- `WEEKDAYS=range(5)` (`services/home.py:48`, while `rules.sync.trading_days` also exists);
- `DEFAULT_TZ` (`sessions.py:16`), which bypasses `rules.yaml timezone`.

Findings: R-01…R-11, B-05, B-17, F-01…F-05.

### 2. Backend layering
- **Structure:** routers (`app/api`, 16 files) → services (40 modules) → domain (pure) → models.
- **No repository layer:** services query SQLAlchemy directly. That is acceptable at this size, but the PRD still promises "storage behind repository interfaces".
- **Sessions and errors:** one session per request (`db.py:56`). One error envelope (`errors.py:175-179`); no router raises a raw `HTTPException`.
- **Imports:** no import cycles at module level. One cycle is hidden by a lazy import: `services/backups` ↔ `tools/migrate`.
- **Leaks:**
  - risk/R orchestration in a router (B-01);
  - query building and sync-state rules in routers (B-15);
  - GET endpoints that commit (B-16).

### 3. API contract
- **Inventory:** 68 routes in 15 routers, all under `/api`, no versioning (fine for a single local client).
- **Responses:** uniform error envelope `{"error":{code,message,details}}`; lists are `{items,total}`; Decimals are strings.
- **Weak spots:**
  - the digest `metrics` field is `dict[str, Any]` (R-12);
  - all TypeScript types are written by hand (F-08);
  - Home lives under `/dashboard` + `/home` + `/dashboard/charts` (R-13);
  - mixed Decimal precision (R-14);
  - only `/trades` is paginated (R-15);
  - `docs/api.md` is a 150 KB changelog rather than a contract (R-16).

Proposed metrics API: see "Target architecture".

### 4. Database
- **Types:** money `Numeric(18,2)`, prices `Numeric(20,8)`, R and ratios `Numeric(10,4)`; all timestamps `TIMESTAMPTZ` (UTC).
- **Constraints:** CHECK enums, `UNIQUE(account_id, position_id)` and `UNIQUE(account_id, ticket)`, and FK `RESTRICT` on trades→accounts.
- **Days:** the firm day resets on EET via `config/firms.yaml:28`; personal limits and charts use Brussels days (on purpose). One gap: B-06, a UTC fallback before the first sync for `reset_timezone: server`.
- **Backups:**
  - a daily `pg_dump` at 18:00 Brussels, checked only with `pg_restore --list` (B-03);
  - the backup folder is on the repo disk, and the audio is not backed up (B-04).
- **Retention:** `sync_log` grows by about 550 rows per account per day with no pruning (B-10).
- **Queries:** `/api/trades` loads full ORM rows, text columns included (B-11), and its date filter cannot use an index (B-12). Home polls read the whole history every 30 s (B-13). All of this is fine at personal scale.

### 5. Sync adapters
**MT5:**
- `Mt5Source` Protocol with real and fixture sources;
- readiness gate and per-call 30 s timeout, with one retry on transient IPC errors;
- one failing account never stops the others.

**cTrader:**
- runtime guard;
- token refresh 3 days before expiry, with a file lock and a 1 h cool-down after a refusal;
- separate job and separate lock from MT5.

**Shared seam:** `trade_writer.write_trades`.
- Idempotency: select-then-upsert on `(account_id, position_id)`.
- Cursor: last successful sync minus `overlap_days`.

**Gaps:**
- There is no `PlatformReader` abstraction. Platform columns sit on `accounts`, and cTrader imports helpers from the MT5 sync module (B-07). Adding DXtrade or Match-Trader is therefore L today.
- The MT5 allowlist is static only (B-08).
- Fixed offset over a window that crosses DST (B-18).

### 6. Worker & concurrency
**Scheduling:**
- One APScheduler with 10 threads plus a single-thread backups executor.
- `coalesce=True`, `max_instances=1`, `misfire_grace_time=60`, and every job is wrapped in `_safe`.

**Locking:**
- MT5 sync and margin share a lock.
- Queues claim rows with `FOR UPDATE SKIP LOCKED`.

**Restart and config:**
- At restart the worker cleans up `running`/`processing` rows. That is correct only for a single worker, and nothing enforces it (B-02).
- Config hot-reload keeps the last valid version (`config_files/loader.py`) and shows «Конфіг не застосовано».

**Whisper:** uses every core in the worker process, also during trading hours (B-09).

### 7. Security & safety
- **Secrets:** `SecretStr`/`repr=False`; the log formatter redacts URLs, bearer tokens and `key=` values.
- **Network boundary:**
  - binds to 127.0.0.1, with no CORS middleware;
  - `LocalBoundaryMiddleware` checks Host, Origin and Sec-Fetch-Site and sets anti-framing headers (CSRF / DNS rebinding);
  - OAuth state is single-use and expires after 10 minutes; non-view-only grants are deleted.
- **AI digest payload:** a whitelist with no money, balance or size.
- **Dependency audits:**
  - `pip-audit`: no known vulnerabilities;
  - `npm audit --omit=dev`: 0;
  - full `npm audit`: 1 critical + 7 moderate, all dev-only (Q-10).
- **Low findings:** R-17 (audio magic bytes), R-18 (cTrader tokens stored in plaintext JSON) and R-19 (transcript minimisation policy).

### 8. Frontend architecture
- **Data layer:** one fetch wrapper; TanStack hooks and key factories per feature; staleTime 30 s; a global error toast; inline errors with retry on polled blocks.
- **State:** no global store.
- **File size:** no file over 400 lines except `uk.ts` (1653 lines, F-12).
- **Bundle:**
  - route-level `lazy` and vendor chunks;
  - charts are hand-written SVG; there is no Recharts, although the PRD lists it;
  - eager JS is about 190 kB gzip.
- **i18n:** clean; Cyrillic appears outside `uk.ts` only in comments.
- **Accessibility:** good. Charts are `role="img"` with an aria-label, and journal rows open from the keyboard.
- **Gaps:**
  - four formatter modules with different precision: 1 dp on Home, 2 dp in digests (F-04);
  - Home also polls `/dashboard` (F-05);
  - cache invalidation after exclude or SL edits misses `['home']` (F-06);
  - the Home code lives under `features/dashboard` (F-09);
  - two names for the same colour token, plus 116 arbitrary Tailwind values (F-10).

### 9. Performance & memory
**Process RAM (working set / private, MB):**

| Process | Working set | Private |
|---|---|---|
| worker | 158 | 615 (likely Whisper/MT5 native buffers) |
| API | 160 | 137 |
| Vite dev server | 145 | 246 |
| 3× `terminal64`, each | about 140 | — |

**During the gate:**
- **Baseline:** 3.1 GB free with the live app (Python 0.38 GB, Postgres 0.31 GB, node 0.19 GB).
- **Backend stage at `-n 2`:**
  - +0.7-0.85 GB of Python;
  - +0.25 GB of Postgres;
  - free RAM falls to a **1.95 GB minimum**.
- **Vitest at 2 workers:** node peaks at 0.99 GB.

**Why the gate keeps hitting low RAM:**
- the live app holds about 0.9 GB;
- the check reads free RAM once, before a stage that needs about 1.1 GB;
- parallel sessions in other worktrees add about 0.85 GB each (Q-14).

**Latency:** all list and payload sizes are bounded or small. The Whisper model unloads after 15 idle minutes.

### 10. Tests & quality gate
**Measured:**
- Backend: 5147 passed / 1 skipped (the real Whisper test), 369 s at `-n 2` with coverage.
- Frontend: 884 tests in 61.7 s.
- Lint and typecheck: about 35 s.
- Line coverage: 95 %. Most domain and Home/digest services are at 100 %. Branch coverage is off and the gate never measures coverage (Q-03).

**Gaps:**
- untested re-entry branches in `trade_builder` (Q-04) and error branches in `position_size` (Q-05);
- cross-endpoint checks only in `test_pct_per_account.py`: 2 accounts, no open positions (Q-06);
- two known gate-load frontend timeouts are still open (Q-09).

**Where gate time goes:**
- the double `TRUNCATE … CASCADE` per test, about 3 of the 6 min backend wall time (Q-02);
- per-worker Alembic migration on every run;
- no markers (Q-07);
- 2-5 s real-time waits in the cTrader and worker job tests (Q-08).

**Golden dataset proposal (step 1 of the plan):**
- **Fixed `now`:** a Brussels DST-switch week.
- **Accounts:**
  - A: 10K USD, MT5, FundedNext limits from Settings;
  - B: 100K USD, MT5;
  - C: 50K USD, cTrader / KeyFunding;
  - D: 25K, archived after trading in the period.
- **Trades:**
  - a partial close;
  - a re-entry;
  - a breakeven trade with no R;
  - one excluded trade on A;
  - a day on which C has only excluded trades;
  - a trade across Brussels midnight;
  - one `needs_sl` trade and one draft.
- **Open positions:** one on A and one on C.
- **Endpoints asserted against hand-computed values:**
  - `/api/home` (all accounts and `account_id`, plus 404 for the archived account)
  - `/api/dashboard`
  - `/api/dashboard/charts` (week and month)
  - `/api/digests`, `/{id}`, `/by-period`, `/suggestion`
  - `/api/trades`, `/{id}`
  - `/api/inbox/counts`
  - `/api/accounts`
  - `/api/sync/status`
  - `/api/accounts/{id}/symbol-specs`
- **Consistency test:** for the same week, the Home week % and R = the weekly digest `combined` = the last point of the equity chart = the `/api/digests` list row. The per-account digest % = the sum of `/api/trades` `pnl_pct` over counted trades.

### 11. Ops & runtime
- **Start/stop:** `start.bat` and `stop.bat` call `scripts/dev.py`, which runs, in order: dependency check, DB ensure, startup check, migrate (with `pg_dump`), then uvicorn, the worker and Vite.
- **Tray:** `pythonw` with `CREATE_NO_WINDOW` and a named mutex.
- **Logs:** rotate at 5 MB × 5 per process, UTC timestamps.
- **Health:** `/api/health` covers DB, AI key and backups; `/api/sync/status` has per-account stale detection.
- **Gaps:**
  - pre-migration backups are never pruned, but CLAUDE.md says "keep the last 10"; `KEEP_BACKUPS` is dead code (R-20);
  - health shows no worker liveness (R-21);
  - the app runs on the Vite dev server, and `dev.py` is about 1650 lines (R-22).

### 12. Dependencies & tooling
**Python:**
- pinned to 3.12; `uv.lock` present;
- 32 packages have minor or patch updates (for example `anthropic` 2.4→2.16, `fastapi` 0.162→0.165);
- `av<19` is pinned on purpose.

**npm:**
- 22 outdated packages; majors: eslint 10, typescript 7, jsdom 31;
- Node and uv are not pinned, and local Node 24.14.1 is below jsdom's engine requirement `^24.15.0` (Q-11).

**Lint and types:** strict everywhere (ruff with S/DTZ, mypy strict, TS strict, eslint strict with `jsx-no-literals`).

**Small gaps:**
- `python-dotenv` is imported but not declared;
- `httpx` is used by an app tool but is only in the dev group (Q-12);
- five scripts are missing from the typecheck list (Q-13).

**Unused packages:** none.

### 13. Docs
- **CLAUDE.md** says the current gate is "M8 started with M8-11 only", but M8 closed on 2026-11-20 (R-23). Its "keep the last 10" contradicts the code (R-20).
- **PRD:**
  - says "PM: Claude (chat)" but the PM is a ChatGPT chat;
  - lists Recharts and repository interfaces, which do not exist;
  - has nothing on cTrader, KeyFunding / `firms.yaml`, the equal-weighted % rule or excluded trades, so the core metric rules live only in DECISIONS and api.md (R-24).
- **STATUS** (126 KB) has a stale header, three "RESUME FROM HERE" lines and sections out of time order.
- **DECISIONS** (200 KB) relies on supersede chains (R-25).
- **docs/design/DESIGN_SYSTEM.md** matches the Studio tokens, but code uses two names for the muted colour (F-10).

## Findings table

Ids: B = backend, F = frontend, Q = QA, R = code-reviewer. Duplicates are merged (merged ids in brackets). All paths are relative to `backend/app/` for B and R, `frontend/src/` for F, and the repo root otherwise unless shown.

| id | sec | severity | effort | file:line | problem → fix |
|---|---|---|---|---|---|
| R-01 | 1 | high | M | services/home.py:584-594,610 | Mixed currencies → 409 for the whole `/api/home` payload; limits, firm alerts and open positions vanish → null money, keep %, never fail the payload |
| R-02 [B-05] | 1 | high | M | services/digests.py:389-435; api/trades.py:345-415; services/risk_base.py:27-47 | Saved digests recomputed only on exclude/include; SL entry, size change and late syncs leave them stale vs Home → `metrics_stale_at` flag now; later live digest numbers (snapshot keeps texts and AI summary only) |
| B-01 [R-10] | 2 | high | M | api/trades.py:345-392; tools/backfill_ctrader_sl.py:32 | Risk/R/RR/MAE-R recompute chain lives in a router; a tool imports it; second orchestration next to trade_writer.py:110-185 → `services/trade_risk.py` with one `compute_trade_risk` shared by sync and SL edit (TDD) |
| B-02 | 6 | high | S | worker/main.py:399-405; scripts/dev.py:676-697 | Single worker assumed but enforced only by the launcher; a second worker re-queues notes (double Whisper), fails live syncs, syncs MT5 twice → session `pg_advisory_lock` at worker start, exit 1 if held |
| B-03 | 4 | high | M | services/backups.py:199 | Restore never tested (`pg_restore --list` only) → periodic restore into `tj_restore_check`, compare row counts, drop, record in backup state |
| Q-01 | 10 | high | S | backend/tests/conftest.py:62,170,247 | Worker test DB names are fixed and shared by all worktrees, and each session runs `DROP SCHEMA public CASCADE`; parallel gates wipe each other (happened during this review) → hash of the checkout path in the DB name, or an advisory lock per worker DB |
| F-01 | 1 | medium | S | features/home/chartMath.ts:40; backend domain/firm_rules.py:272 | Max-loss warning 2 % in the UI vs firm alert 1 % in the backend → API sends `max_loss.near` / `warn_pct`; UI only colours |
| F-02 | 1 | medium | M | features/digests/charts/rBins.ts:27-39 | UI re-bins R buckets and moves the exactly −1 R count → snapshot serves display bins |
| F-03 | 1 | medium | S | features/inbox/api.ts:39-41; InboxList.tsx:30,79-90 | Inbox rule copied from the server; group counts from a 500-row page → server filter / per-group counts |
| F-04 | 1/8 | medium | M | lib/displayFormat.ts; features/{trades,dashboard,calculator}/format.ts | Four formatter modules: 1 dp on Home, 2 dp in digests; dead exports → one `lib/format/`, PM decides precision |
| F-05 [R-04] | 1 | medium | M | pages/HomePage.tsx:52-58; services/dashboard.py:106-132 vs services/home.py:264-279 | Home polls `/dashboard` for СТОП and `/home` for the bars; two day/week % sources → one limits block per account (`closed_pct`, `with_floating_pct`, `state`) |
| F-08 [R-12] | 3 | medium | L | api/client.ts:147; features/*/types.ts; schemas/digests.py:56 | Hand-written TS types, untyped digest `metrics`; drift already exists (`kpis.drawdown`) → typed `DigestMetrics` + openapi-typescript codegen with a CI diff (new devDependency: owner OK) |
| R-03 | 1 | medium | S | services/dashboard.py:159-178 vs services/home_max_loss.py:139-149 | Firm max-loss banner skips accounts whose limits come from Settings (FundedNext 8 %) → use `account_firm_rules().max_loss_pct` for every source |
| R-05 | 1 | medium | S | services/home.py:126; home_charts.py:40; digests.py:177 | "All accounts" = active / non-archived / all, depending on the service → one `account_scope(scope)` helper |
| R-06 | 1 | medium | S | config/rules.yaml:5; services/home.py:604 vs sessions.py:16 | `rules.yaml timezone` is read by Home, but digests, charts and buckets use the hardcoded `DEFAULT_TZ` → one source |
| R-07 [B-17] | 1 | medium | S | domain/home.py:174 vs domain/firm_rules.py:259; % at metrics.py:114, home_charts.py:60, home.py:85/181, period_pnl.py:88-92; win rate at digest_metrics.py:296,311 / home_charts.py:107-124 | Opposite-sign `max_loss_floor` twins, 6 copies of `pnl/size×100`, 2 win-rate copies → `domain/stats.py` + `domain/limits.py` |
| B-04 | 4 | medium | S | config.py:58; services/bias_notes.py:250-256 | Only the DB is backed up; `data/audio/**`, open-positions/suggestion JSON and AI model choice are not; backup folder on the repo disk; orphaned audio on delete → back up the data dir, `BACKUP_DIR` on another drive, orphan cleanup tool |
| B-06 | 4 | medium | S | config_files/firms.py:91; domain/firm_rules.py:150 | `reset_timezone: server` with unknown offset silently uses UTC (not used by current firms) → return "unknown" + warning, or require the field |
| B-07 | 5 | medium | L | models/account.py:39-48,75-76; worker/sync_job.py:183; services/sync.py | No platform adapter; platform columns on `accounts`; cTrader imports MT5 sync helpers → `sync_core` + `PlatformReader` Protocol, generic external account id (migration, before DXtrade) |
| B-09 | 6 | medium | S | services/transcriber.py:64; worker/main.py:190-207 | Whisper uses every core in the worker during trading hours; cooperative timeout only → cap threads in trading hours (owner choice) |
| R-20 | 11 | medium | S | tools/migrate.py:9,57,107,394-398,470; CLAUDE.md | CLAUDE.md "keep last 10" vs no-prune code; dead `KEEP_BACKUPS`, garbled docstring → align the rule, delete dead code |
| R-23 | 13 | medium | S | CLAUDE.md "Current gate" | Says M8 started with M8-11 only; M8 closed 2026-11-20 → update |
| R-24 | 13 | medium | S | docs/PRD.md:3,37,39 | Wrong PM, Recharts, repositories; no cTrader/firms/equal-weight/excluded rules → update §3/§5, add a metric definitions section |
| R-25 | 13 | medium | M | docs/STATUS.md:3,71-74; docs/DECISIONS.md | Stale header, 3 resume points, out-of-order sections; 200 KB DECISIONS → archive per milestone, STATUS ≤ ~100 lines, `docs/METRICS.md` glossary |
| Q-02 | 10 | medium | M | backend/tests/test_digests_api.py:68-75 (+56 `_clean` fixtures) | `TRUNCATE … CASCADE` twice per test at 122 ms; about 3 min of a 6 min backend run → truncate once / DELETE in FK order / savepoint rollback; `synchronous_commit=off` on test DBs |
| Q-03 | 10 | medium | S | Makefile:67-68; backend/pyproject.toml | Gate never measures coverage; branch coverage off; the 80 % risk/size rule is not enforced → `--cov-branch --cov-fail-under` scoped to risk/size modules |
| Q-04 | 10 | medium | S | domain/trade_builder.py:305,313-317,329-330 | Re-entry after close, opposite-direction entry, exit after close untested → deal-list fixture tests |
| Q-06 | 10 | medium | M | backend/tests/test_pct_per_account.py:1-30 | Cross-endpoint checks: 2 accounts, no open positions, fixtures imported from other test modules → golden dataset + consistency test |
| Q-09 | 10 | medium | S | docs/BACKLOG.md:43 | Two gate-load frontend timeouts still open (waits only lengthened) → MSW / query-cache isolation |
| Q-10 | 12 | medium | S | frontend/package-lock.json | Full audit: 1 critical + 7 moderate, all dev tooling (cross-spawn via eslint, minimatch via typescript-eslint) → bump typescript-eslint and eslint patch; no `--force` |
| Q-14 | 9 | medium | M | scripts/gate_ram_check.py | Single RAM read before a stage that takes about 1.1 GB; parallel worktree gates not seen → gate-wide lock file (also guards Q-01), re-check before tests, log minimum free RAM |
| F-06 | 8 | low | S | features/trades/api.ts:165-193; dashboard/homeCharts/api.ts:44 | Exclude/SL edit do not invalidate `['home']`; charts refresh only by key-prefix accident → `invalidateTradeDerived(qc)` |
| F-07 | 8 | low | S | features/bias/api.ts:87; inbox/InboxList.tsx:32 vs inbox/api.ts:12 | Literal query key; two `INBOX_POLL_MS` (60/30 s) → key factory, one constant |
| F-09 | 8 | low | S | features/dashboard/homeCharts/*, StopBanner, FirmLimitBanner, DigestSuggestionCard | Home code under `dashboard/` → move to `features/home/` |
| F-10 | 8 | low | M | 49 files `text-muted-foreground` / 50 `text-ink-muted`; features/home/PositionCard.tsx:59 | Two token names, 116 arbitrary values, raw `rgb()` shadow → Studio names, tokens for repeated radii/sizes/shadow |
| F-11 | 8 | low | S | features/inbox/InboxList.tsx:30 | Up to 500 rows, not virtualised → cap / paginate |
| F-12 [Q-15] | 8/9 | low | M | i18n/uk.ts | 1653 lines, in the eager `time` chunk (25 kB gzip) → optional split per namespace |
| B-08 | 5 | low | S | mt5/real.py:68-93,332 | MT5 allowlist static only → module proxy refusing names outside the allowlist |
| B-10 | 4 | low | S | models/sync_log.py:13-15; services/sync.py:764 | `sync_log` unbounded; `ok IS NULL` unindexed → daily pruning + partial index (migration) |
| B-11 | 9 | low | S | api/trades.py:310 | List loads full rows incl. transcript/raw_text → `load_only` |
| B-12 | 9 | low | S | api/trades.py:105 | `coalesce(close_time, open_time)` filter cannot use an index → expression index or split filter |
| B-13 | 9 | low | S | services/home_charts.py:49,110-114; services/home_max_loss.py:39 | Whole-history reads every 30 s → limit the pre-range read to the rolling window, cache by `max(updated_at)` |
| B-14 | 2 | low | S | services/backups.py:30 ↔ tools/migrate.py:405 | Hidden import cycle → `system/pg_dump.py` |
| B-15 | 2 | low | S | api/trades.py:66-215; api/sync_status.py:64-110 | Query building and state rules in routers → `services/trade_queries.py`, `services/sync_status.py` |
| B-16 | 2 | low | S | api/trades.py:218-224 | GET commits (`sync_requirements`) → compute without persisting, or document |
| B-18 | 5 | low | S | services/sync.py:539-563 | One fixed offset over a window that may cross DST during an offset mismatch → warn |
| R-08 | 1 | low | S | services/home.py:454 | `kpis.drawdown.limit_pct` from the fallback −10, unused by the UI → drop |
| R-09 | 1 | low | S | services/ai/digest_payload.py:91-100 | AI best/worst trade recomputed from live R, not the snapshot → read from the snapshot |
| R-11 | 1 | low | S | domain/home.py:65-72 vs domain/metrics.py:132-136 | Open `r_now` price-based, closed R money-based; jumps at close → glossary or label «R (ціна)» |
| R-13 | 3 | low | S | api/dashboard.py; api/config_files.py; api/bias.py `/config` | Mixed URL naming, config endpoints without response model → metrics API + models |
| R-14 | 3 | low | S | schemas/dashboard.py:23-33; schemas/trades.py:47-62; services/digest_snapshot.py:19 | Mixed Decimal precision; service imports schema types → `schemas/common.py` |
| R-15 | 3 | low | S | api/trades.py:270-271 | Only `/trades` paginated → add when the lists grow |
| R-16 | 3 | low | M | docs/api.md | Changelog, not a contract → OpenAPI as reference, api.md for definitions |
| R-17 | 7 | low | S | api/audio.py:61-65 | Audio type from the Content-Type header only → sniff magic bytes |
| R-18 | 7 | low | S | ctrader/tokens.py:28,47 | Tokens stored in plaintext JSON (gitignored) → optional DPAPI |
| R-19 | 7 | low | S | services/ai/extraction.py:325-333 vs digest_payload.py:187-194 | Transcript sent raw, digest redacted; no recorded policy → decide, record in DECISIONS |
| R-21 | 11 | low | S | api/health.py:40-47; worker/main.py:119 | No worker liveness in health → heartbeat timestamp + `worker.last_seen` |
| R-22 | 11 | low | M | scripts/dev.py:1563,1568 | App served by the Vite dev server; `dev.py` about 1650 lines → serve `dist/`, split `dev.py` |
| Q-05 | 10 | low | S | domain/position_size.py:161,202,248,256 | Error branches untested → parametrized error tests |
| Q-07 | 10 | low | S | backend/pyproject.toml | No markers → `slow`, `migration` |
| Q-08 | 10 | low | M | tests/test_ctrader_orders.py:397; test_ctrader_excursions_job.py; test_health.py | 2-5 s real-time waits → inject clock/budgets |
| Q-11 | 12 | low | S | repo root | Node/uv not pinned; local Node below jsdom engine → `.nvmrc` 24.15+, `engines`, uv `required-version` |
| Q-12 | 12 | low | S | config.py:15; tools/trade_check.py:31; tools/performance.py:31 | `python-dotenv` undeclared; `httpx` dev-only but used by an app tool → declare / document |
| Q-13 | 12 | low | S | Makefile typecheck-backend | Hand-kept script list misses 5 scripts → check `scripts/` as a whole |

Counts: critical 0, high 6, medium 25, low 33.

## Target architecture

```mermaid
flowchart LR
  subgraph Platforms["platforms/ (read-only)"]
    MT5[mt5 reader] --> CORE
    CT[ctrader reader] --> CORE
    DX[dxtrade later] -.-> CORE
    CORE[core: PlatformReader, sync_core, trade_writer, guards]
  end
  W[worker: scheduler + singleton lock] --> Platforms
  CORE --> DB[(PostgreSQL, UTC)]
  DB --> STATS[stats engine: pct, R, win rate, PF, DD, buckets, limits, firm day, account_scope, tz]
  CFG[config/*.yaml keep-last-valid] --> STATS
  STATS --> MAPI["/api/metrics/* and /api/limits"]
  STATS --> DIG[digests: texts + AI summary, numbers live or stale-flagged]
  STATS --> AIP[AI payload builder]
  MAPI --> TS[generated TS types]
  TS --> FE[React: fetch + format only]
  DIG --> FE
```

Module layout:

```
backend/app/
  api/          thin routers: parse → service → schema (no select(), no maths)
  schemas/      Pydantic DTOs only; common Money/Pct/R types
  services/     use cases, own the commit: trades/ home/ digests/ ai/ backups/
  stats/        (today domain/) pure metric engine — the single source for Home, digests, KPI, charts, AI
  platforms/    core/ (PlatformReader, sync_core, trade_writer, guards), mt5/, ctrader/
  worker/       scheduler + job wrappers; advisory-lock singleton
  config_files/ unchanged
  system/       pg_dump / restore check, Windows integration
frontend/src/
  api/          client.ts, schema.gen.ts (generated), keys.ts, invalidate.ts
  lib/format/   one formatter (overview / exact)
  features/<domain>/  hooks + components; geometry only
```

**Metrics API sketch.** Every response carries `scope_accounts` and `tz`.

```
GET /api/metrics/summary?scope=account|all&account_id=&from=&to=&include_excluded=false
GET /api/metrics/series?scope=&account_id=&from=&to=&bucket=trade|day|week|month&include_excluded=
GET /api/metrics/rolling?scope=&account_id=&window=20&from=&to=
GET /api/metrics/distribution?…&kind=r_bins|hour_heatmap|breakdown&field=
GET /api/limits?scope=active|account&account_id=   (closed_pct, with_floating_pct, state, firm_day, max_loss{near}, stop flags)
GET /api/positions/open
```

How the current endpoints map:
- `/home.kpis` → `summary` / `series` / `rolling`
- `/home.limits`, `/dashboard.accounts` and `stop` → `/limits` (then `/dashboard` is retired)
- `/dashboard/charts` → `series` + `rolling`
- digest `combined` / `by_account` → `summary`
- AI payload → `summary` + `distribution`

**Behaviours to keep:**
- Excluded trades count in limits, money and firm rules, but not in strategy statistics.
- The combined % is equal-weighted over the accounts with a counted trade; a day bar averages only the accounts that traded that day.
- СТОП uses closed trades only; the bars add floating P&L.
- The firm day uses DST-aware EET.

## Migration plan

Each step is mergeable on its own. Steps 1-3 are the requested "metrics to backend first".

| # | step | findings | tier | risk | test strategy | unblocks |
|---|---|---|---|---|---|---|
| 1 | Golden dataset + cross-endpoint consistency test (tests only) | Q-06 | M | low | the test itself; it must pass on current main, and any red result is a real bug to report | safe refactors in 2-6 |
| 2 | Move the remaining UI rules and the live-risk fixes to the backend: `max_loss.near`, R display bins, server inbox filter/counts, period bounds in `/home`, null money on mixed currency, banner for Settings limits, one limits block on `/home` (Home stops polling `/dashboard`) | F-01, F-02, F-03, F-05/R-04, R-01, R-03 | M (L if PM wants new thresholds) | medium (live-risk display) | golden dataset + API tests first; Playwright Home screens; owner 3-click check | frontend = format only; `/dashboard` retirement |
| 3 | One stats engine: `account_scope()`, one timezone source, `pct_of_size`, one floor helper, `domain/stats.py` (win rate, PF, drawdown money/%) | R-05, R-06, R-07/B-17, R-08 | L (money math) | medium | tdd-guide; golden dataset unchanged; python-reviewer | metrics API, live digests |
| — | Quick safety fixes, any time and in parallel: worker advisory lock; per-checkout test DB names + gate lock | B-02, Q-01, Q-14 | S | low | unit tests for the lock; two parallel gates | safe parallel worktrees |
| 4 | Digest freshness: `metrics_stale_at` on any trade change in the period + recompute after SL/size/sync; AI payload reads the snapshot | R-02/B-05, R-09 | L | medium | golden dataset Home = digest after an SL edit; `recompute_digests` dry run → apply after backup | live digest numbers |
| 5 | `services/trade_risk.py`: one `compute_trade_risk` for sync and the SL edit; routers thinned | B-01, B-15, B-16, B-14 | L | medium | tdd-guide; existing risk tests unchanged | platform core |
| 6 | Typed contract: Pydantic `DigestMetrics`, shared Money/Pct types, openapi-typescript codegen + CI diff (needs dependency OK) | F-08/R-12, R-14, R-13 | M | low | `tsc` fails on drift; snapshot of `openapi.json` | metrics API rename |
| 7 | `/api/metrics/*` + `/api/limits`; frontend moves over; `/dashboard` removed; one formatter module | proposal, F-04, F-06, F-09 | M | medium | golden dataset against the new endpoints; vitest; Playwright | — |
| 8 | Backups: restore check into a scratch DB, data dir/audio in the backup, `BACKUP_DIR` guidance, CLAUDE.md retention rule aligned | B-03, B-04, R-20 | M | low | restore test on the test DB; owner check of the backup folder | trustworthy recovery |
| 9 | Gate speed: single truncate / savepoint, template DB, markers, coverage gate for risk/size, clock injection | Q-02, Q-03, Q-04, Q-05, Q-07, Q-08, Q-09 | S/M | low | compare gate time and counts before/after | shorter gate, less RAM |
| 10 | Platform core: `sync_core` + `PlatformReader`; generic external account id (migration) | B-07, B-08, B-18 | L | medium | fixture sources for MT5/cTrader unchanged; database-reviewer; pre-migration backup | DXtrade / Match-Trader |
| 11 | Retention and perf: `sync_log` pruning + index, `load_only`, date index, bounded pre-range reads | B-10, B-11, B-12, B-13 | M (migration) | low | migration round-trip tests; database-reviewer | — |
| 12 | Docs: CLAUDE.md gate line, PRD §3/§5 + metric definitions, `docs/METRICS.md`, STATUS/DECISIONS archive | R-23, R-24, R-25, R-16 | S (docs only) | none | — | onboarding, PM reviews |
| 13 | Tooling: dev-dependency audit bumps, `.nvmrc`/engines/uv pin, declare python-dotenv, typecheck all scripts | Q-10, Q-11, Q-12, Q-13 | S | low | full gate | — |

## Open questions for the PM

1. **Max-loss warning:** one threshold (1 % or 2 %), or two levels on purpose ("near" on the card, alert in the banner)? (F-01)
2. **Saved digests:** live numbers, with the snapshot keeping only texts and the AI summary, or frozen numbers plus a «дані змінилися» flag? (R-02)
3. **"All accounts":** for Home KPIs, Home charts and digests: active only, non-archived, or all including archived? (R-05)
4. **Mixed currencies on Home:** show % with the money sum hidden, instead of an error? (R-01)
5. **Percent precision:** 1 dp (as on Home) or 2 dp (as in digests) everywhere? (F-04)
6. **TS codegen:** may we add `openapi-typescript` as a devDependency? This also needs Borys's OK under the dependency rule. (F-08)
7. **Backups:**
   - Back up `data/audio` as well? (B-04)
   - Point `BACKUP_DIR` at another drive or a cloud folder? (B-04)
   - Pre-migration dumps: keep the last 10, or never prune? (R-20)
8. **Whisper:** limit CPU threads during trading hours? (B-09)
9. **AI data:** may the extraction keep sending the raw transcript, or should amounts be redacted as in digests? (R-19)
