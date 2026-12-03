# % and R per account, AI summary without money, unread-digest badge (owner 2026-12-01)

> Superseded 2026-12-03 (owner): «Усі рахунки» % is now the SUM of the trades' % (`app.domain.pct_sum`), not the average below. DECISIONS 2026-12-03.


Branch `feat/pct-per-account` (worktree `../WEB_application-pct`). Owner tier M; handled with the
tier L reviewers because it has a migration (`c5a9d2e7b314`) and % math.

## Rule

- One account: P&L % = P&L / that account's own size. Trade R = net result / that trade's initial
  risk (initial SL distance x volume, in that account's money).
- «Усі рахунки»: % = average of the per-account % («середнє по рахунках»), N = accounts with a
  closed trade in the period (excluded trades included; digest strategy numbers: only accounts with
  a counted trade, PM 2026-12-01 follow-up). Never total P&L / sum of sizes. Curves =
  average of the per-account cumulative %. R = sum or mean of per-trade R, as each metric says.
- One helper: `backend/app/domain/equal_weight.py`. The size-weighted helper `period_base.py` is
  deleted, so nothing can call it.

## Audit of every % and R

| Place | Code | Result |
|---|---|---|
| Trade `pnl_pct`, `risk_pct` | `domain/metrics.py`, `services/risk_base.py` | OK (own size) |
| Trade R, planned RR | `domain/metrics.py` | OK (own initial risk) |
| Home hero: total %, curve, daily bars | `services/home_charts.py` | OK; unused `account_size` (sum of sizes) removed |
| Home hero: total R | `equal_weight.total_r` | OK (sum of trade R) |
| Home KPI «Сьогодні» | `services/home.py` | OK |
| Home KPI win rate, avg R | `domain/home_charts.py` rolling | OK (counts, trade R) |
| Home API drawdown KPI (not shown in the UI) | `domain/home.py` drawdown | **FIXED** (was money / sum of sizes) |
| «До макс. збитку» | `services/home_max_loss.py` | OK (one account, own floor and size) |
| «Ліміти» day / week / month, «СТОП» | `services/home.py`, `dashboard.py`, `domain/period_pnl.py` | OK per account, tested (-3/+5, -6/+10) |
| Firm limits and alerts | `domain/firm_rules.py`, `services/firm_day.py` | OK per account |
| Rules engine (risk, daily, weekly stops) | `domain/rules.py` | OK per account |
| Open position card: P&L %, risk %, R, MAE/MFE R, TP R | `services/home.py`, `domain/home.py` | OK (own size / own SL) |
| Open positions total P&L % | `equal_weight.average` | OK |
| Open positions total risk % | `domain/home.py` open_totals | **FIXED** (was a plain sum over accounts; now sum per account, then average) |
| Digest P&L %, its norm | `domain/digest_metrics.py` | **FIXED** for «Усі рахунки» (was / sum of sizes) |
| Digest max drawdown %, its norm | `domain/digest_metrics.py` | **FIXED** (on the average curve) |
| Digest line «P&L рахунків» | `digest_snapshot.py`, `AccountPctLine.tsx` | **FIXED** (only «середнє по рахунках») |
| Digest «Разом по рахунках (з виключеними)» % | `digest_snapshot.py` | **FIXED** |
| Digest list column «P&L, %» | `services/digests.py` | **FIXED** (reads the same number) |
| Digest P&L curves | `digest_metrics.py`, `EquityChart.tsx` | **FIXED** (were money; now %) |
| Digest profit factor | `digest_metrics.py` | **FIXED** (PM 2026-12-01: sum of positive R / \|sum of negative R\|, was money) |
| Digest best / worst trade | `digest_metrics.py` | **FIXED** (by R, shown in R and % of its own account; no R at all: by %) |
| Digest R metrics, R distribution, excursions | `digest_metrics.py`, `digest_snapshot.py` | OK (per-trade R) |
| Digest breakdowns (symbol, session, hour, weekday, journal) | `digest_metrics.py` | OK: R and win rate per trade; no % of size |
| Digest hour heatmap, weekday / hour cells | `digest_metrics.py`, `HourHeatmap.tsx`, `TimeBreakdownCard.tsx` | **FIXED** (sum of R, as it showed a sum; a cell without R is neutral) |
| Digest money columns and rows (metric blocks, breakdowns, rules, bias, excluded, list) | `features/digests/*` | **FIXED** (not shown; R / % instead; PM: money only in trade details and «Рахунки») |
| MAE / MFE | `domain/excursion.py`, `services/excursions.py` | OK (own SL distance) |
| Calculator | `domain/position_size.py` | OK (the chosen account's size) |
| Journal, Describe, trade details | stored trade values | OK |
| AI summary payload | `services/ai/digest_payload.py` | **FIXED** (whitelist, % / R / counts) |
| `trade_check` tool | `tools/trade_check.py` | OK (own size) |

## AI summary

- Sent: per-account P&L % and max drawdown %, the equal-weighted average, R, win rate, counts,
  norms of those, bias accuracy, R per rule, journal texts. Not sent: currency, P&L in money,
  money drawdown, best/worst trade money, balance, equity, sizes. Profit factor is sent (R-based).
  Best/worst trade are picked by R. Currency amounts in the
  journal texts become «[сума]»; a size in an account name («FN 100K») is cut off.
- Limit: a bare amount without a currency («втратив 500») in a journal text cannot be told from
  another number; the prompt tells the model to leave it out.
- Output check `domain/money_text.py`: `$ € £`, a number next to USD/EUR/GBP/дол/долар/євро/бакс,
  «дол.», «доларів», common number words («сто USD»). EURUSD, EUR/USD, «USD 14:30», «EUR +2R»
  do not count. «100K» and «рахунок 100 000» in a text are cut too. The flag
  `ai_summary_has_money` is computed on read, so old summaries get it too. No retry, no batch.

## Unviewed digests

- `digests.viewed_at`, one row per period. `POST /api/digests/{id}/viewed` sets it on the first
  opening after the period ended (Brussels); opening a still running week does not count.
  Regenerate, exclusion recompute and `recompute_digests` never touch it (`--missing` sets it on the old rows it creates).
- Badge = closed weeks + months not opened, including closed periods with trades whose digest is
  not created yet (it is created on opening).
- Migration: digests generated or reviewed after their period ended are marked viewed (a row
  exists only because its page was opened). On the live list of 2026-12-01 that is every closed
  one, so the badge starts at 0; the week 30.11–06.12 appears on Monday 07.12.
- Periods without a saved digest count only from 2026-12-01 (`UNVIEWED_SINCE`), and not when their
  trades are in two currencies (such a digest cannot be created).

## Saved digests

Old snapshots hold size-weighted % and a money-based profit factor, best / worst trade and heatmap
(all hidden until recomputed). `recompute_digests` makes no AI call; `--apply` rewrites `metrics`
plus `generated_at`, the summary's stale mark and `updated_at` (tested), nothing else. Archived
accounts keep their trades in every digest (PM 2026-12-01, tested): an old digest that lost them in an
earlier refresh gets them back. Every saved AI summary with trades gets «Підсумок застарів» (the
definitions changed); none is refreshed automatically. Until recomputed, the combined «P&L, %», «Макс. просідання, %»
and their norms show «—» and the curve asks for «Оновити» (per-account % stay; every block's profit factor, best and worst trade are hidden). After the
restart Borys runs once (dry run, then apply; apply takes a pg_dump first):

    python -m uv run --project backend python -m app.tools.recompute_digests
    python -m uv run --project backend python -m app.tools.recompute_digests --apply

## Assumptions / questions for the PM

1. Item 1 said both lines stay, item 3 removes «% від суми рахунків»: item 3 was followed.
2. PM answer 2026-12-01: no money in profit factor, best/worst, heatmap; «money stays only in trade
   details and Settings → Рахунки» was read as: no money anywhere on the digest pages. The Journal
   table and Describe (per-trade) and the calculator (risk in money is its result) keep it.
3. Open risk total is now an average over accounts, so it is lower than the former sum.

## Known issues

- If an archived account has another currency than an account that traded in the same period, that
  period answers 409 `mixed_currency` («Оновити», exclude / include, and `recompute_digests`, which
  then writes nothing). The dry run shows it safely.
- Archived demo / test accounts with trades come back into past digests and the norm; a trade that
  should not count can be excluded.
- A past Home range hides accounts archived since, so it can differ from the digest.
