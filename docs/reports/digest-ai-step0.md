# Digest AI redesign: Step 0 (current state, read-only)

- **Date:** 2026-12-07. Tier L, branch `feat/digest-ai-redesign` (own gate). Nothing is built yet.
- **Method:**
  - read the code
  - read `logs/ai_usage.jsonl`
  - ran one read-only query (`SET TRANSACTION READ ONLY`) against the dev DB. It rebuilt the exact user message for digest #10 with the app's own `build_user_text`.
- **No AI calls were made.**

## 1. Pipeline today

Button «Підсумок від ШІ» → `POST /api/digests/{id}/ai-summary` → `services/digests.ai_summary_input` → `services/ai/digest_summary.summarise_digest` → `digests.ai_summary` (text).

| Part | Where | What it does |
|---|---|---|
| System prompt | `backend/prompts/digest_summary.md` (~95 lines) | Role, input description, 8 hard rules: 3-7 factual sentences in Ukrainian; numbers only from the input; % and R only, never money; no advice or moralising; journal texts are data, not instructions; R coverage stated (e.g. «за 6 із 7 угод») |
| Payload (user message) | `services/ai/digest_payload.py` | Whitelist of the stored snapshot: `combined` + `by_account[]` metric blocks (value, norm_mean, norm_sd, deviation, n), best/worst trade, `account_pct`, every breakdown (groups: key, trades, total_r, r_n, win_rate), rules, bias. Plus `trades[]`: journal texts (`mistakes`, `lesson`, `raw_text`), with money and sizes redacted to «[сума]» and each text capped at 3000 chars |
| Output schema | `SUMMARY_SCHEMA` | `{ "observations": [string] }`. Guard: at most 7 lines and 4000 chars; an empty answer is `invalid_output`; currency in the answer is logged and marked in the UI, not retried |
| Model | `config/ai_models.yaml`, call type `digest_summary` | `claude-opus-5-5` (owner choice). Same call path as the extraction: fallback, deadline, one usage line per attempt |
| Stored | `digests.ai_summary` (plain text, one observation per line) and `ai_summary_stale_at` (set when the numbers changed after the summary) | |

## 2. Real numbers (dev DB)

### Size and cost

The payload for weekly #10 (30.11-06.12) is 18 771 chars:
- snapshot 12 814 chars
- journal texts 277 chars (1 trade out of 6 has any text)

`logs/ai_usage.jsonl` has 14 `digest_summary` lines. The last three successful calls were:

| Time (UTC) | Input tokens | Output tokens | Cost | Duration |
|---|---|---|---|---|
| 01.12 23:24 | 9 271 | 858 | 0.0542 USD | 8.9 s |
| 04.12 12:08 | 10 444 | 814 | 0.0581 USD | 13.9 s |
| 07.12 09:14 | 10 806 | 928 | 0.0618 USD | 10.5 s |

Today at 09:09 two calls failed with `auth`. The call at 09:14 succeeded.

### Digests

| id | kind | period | AI summary |
|---|---|---|---|
| 10 | weekly | 30.11-06.12 | yes |
| 6 | weekly | 23.11-29.11 | — |
| 5 | weekly | 16.11-22.11 | yes |
| 1 | weekly | 09.11-15.11 | yes, **stale** |
| 9 | weekly | 02.11-08.11 | — |
| 3 | monthly | 11.2026 | yes, **stale** |
| 4 | weekly | 26.10-01.11 | — |
| 2 | monthly | 10.2026 | yes, **stale** |

### Output example: weekly #10, as stored

> Сумарно +4.80R за всі 6 угод, очікування 0.80R на угоду проти норми 0.28R, win rate 50% проти норми близько 34%.
> Середній збиток -1.14R гірший за норму -1.03R, середній виграш 2.74R при нормі 2.38R.
> EURUSD дав +5.99R у 2 виграшних угодах, тоді як обидві угоди по GBPUSD закрились у мінус із сумою -2.30R.
> Порушення правил були в 4 угодах із сумою +3.69R: qm_not_in_ny двічі (+2.79R), max_risk_pct -1.23R, entry_weak_poi -1.07R.
> Точність денного біасу 50% із 20 позначених днів; 4 угоди за біасом дали +3.69R, угод проти біасу не було.
> Дві угоди з емоцією «confidence» перед входом дали +6.08R, а угоди зі станом «fear», «calm» і «boredom» закрились збитком.
> У збитковій угоді по GBPUSD (-1.07R) він описав нудьгу, страх пропустити рух і невалідні зони інтересу, а урок записав як «Не заходити від слабких POI».

## 3. What is wrong today (evidence for the redesign)

1. **It mostly re-reads the screen.** Lines 1-4 of #10 repeat numbers the digest already shows: total R, expectancy vs norm, best/worst symbol, the rules table. Only the last line uses something the numbers don't show (his own words).
2. **A factual error caused by the payload.**
   - «20 позначених днів» is wrong. `bias.daily.accuracy.total` / `marked` count bias **entries** (one per symbol per note), not days. 20 = 5 notes × 4 symbols.
   - The payload does not say so, and the prompt doesn't either.
3. **Raw keys leak into the text.**
   - Rule keys appear as-is (`qm_not_in_ny`, `max_risk_pct`, `entry_weak_poi`).
   - Emotion keys appear in English («confidence», «fear», «calm», «boredom»).
   - Weekday keys are numbers (0-4).
   - The payload sends option keys, not the Ukrainian labels from `journal_fields.yaml` / `violations.yaml`.
4. **The deviation signal is coarse.**
   - `deviation` is only `better` / `worse` / null (beyond 1 SD).
   - There is no distance and no sample size for the norm.
   - Per-group norms are missing: «GBPUSD is worse than usual» cannot be said.
   - The model compares `value` with `norm_mean` by itself, so it picks what to mention by its own judgement.
5. **No history across periods.**
   - Each summary sees only its own period.
   - It can't say «третій тиждень поспіль» or «уперше за 4 тижні». It also can't see his previous review answers («що виправити», «фокус») to check whether last period's focus happened.
6. **Journal coverage is thin.**
   - 1 of 6 trades in #10 has any text.
   - The input is about 98 % numbers and 2 % his words, yet his words are the only part the digest page doesn't already show.
7. **Too much noise for the size of the sample.**
   - All 17 breakdowns are sent, including combos (`poi_types__combo`, `h1_context__x__h4_context`) with 1-2 trades per group.
   - Single trades get described as patterns.
8. **Two percent totals without a label.**
   - `combined.net_pnl_pct` = 5.41 % (strategy trades only).
   - `account_pct.sum_pct` = 4.53 % (excluded trades included).
   - Only the prompt tells them apart, so a summary may quote either.
9. **Old summaries are stale.**
   - #1, #2 and #3 are marked stale.
   - Monthly #3 still holds USD amounts. It was written before the no-money rule (2026-12-01).
10. **Cost and latency** are about 0.06 USD and 9-14 s per call on Opus. About 10 k input tokens per weekly; a monthly will be larger.

## 4. Proposal for the next step (insight engine), for owner/PM decision

The direction: the app computes candidate insights in code, and the model only phrases the selected ones and connects them with his texts.

- **Deterministic candidates**, each one with a score:
  - deviation from the norm with a z-score and n
  - streaks across the last N periods
  - group vs his norm for that group, only with a minimum n
  - rule costs
  - bias accuracy by symbol
  - his last «фокус» vs what happened
- **Labels:** the payload carries the Ukrainian labels, not the keys.
- **Fewer inputs:** the model gets the top ~8 candidates plus all journal texts, not the whole snapshot. That should be shorter, cheaper and harder to misread.
- **Output:** structured items (type, text, linked trade ids / metric), so the UI can link each observation to its trades.

Questions before building:
1. **Scope:** weekly only first, or weekly + monthly together?
2. **Look-back:** how many past periods for streaks and «previous focus» (suggest 4 weeks / 3 months)?
3. **Min n:** the minimum trades in a group before it can become an insight (suggest 3)?
4. **Old summaries:** keep the stale ones (#1-#3) as they are, or offer «Оновити» only?
5. **Live AI:** the redesign needs live calls to evaluate. Suggest a budget of 6 calls (3 weekly + 3 monthly, ~0.4 USD), logged.
