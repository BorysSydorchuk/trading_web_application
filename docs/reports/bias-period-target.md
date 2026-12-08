# Bias period assignment (batch 2026-12-07, fix 1)

- **Request:** owner, 2026-12-07. Tier S, no migration.
- **Branch:** `batch/2026-12-07`, commits `e2aa453` (fix) and `56f5c7d` (review fixes).
- **Status:** code-reviewer APPROVE. The full gate is still pending: the batch gate runs on the final batch commit, after 16:00.

## Rule (one backend function)

The rule lives in `backend/app/domain/bias_period.py` as `target_period(kind, now)`. It uses Brussels local time, with DST handled by zoneinfo. The trading week closes on Friday at 16:00 Brussels.

| Kind | Written | Period |
|---|---|---|
| weekly | Mon to Fri 15:59 | this week (its Monday) |
| weekly | Fri 16:00 to Sun 23:59 | next week |
| pre_london / pre_ny | Mon to Fri 15:59, including Mon–Thu evenings | that day |
| pre_london / pre_ny | Fri from 16:00, Sat, Sun | next Monday |
| monthly | before the month's last weekday at 16:00 | this month |
| monthly | from the month's last weekday at 16:00 | next month |

Two helpers sit next to it:
- `shift_period` moves to the previous or next period. For a daily bias it skips Saturday and Sunday.
- `period_choice` returns the previous, target and next periods together.

## What changed

- **API:** new `GET /api/bias/targets` returns `{ now, <kind>: { previous, target, next } }` for each kind. The contract is in `docs/api.md`, section «Bias target period».
- **Bias status (Home «Біас» card):** each kind now looks up the note of its target period instead of the current calendar period.
- **Home header chips:**
  - The London bias chip shows the note of its target day, so at the weekend it shows Monday's.
  - «+ Біас NY» is shown only while NY's target day is today. It no longer appears on Friday after 16:00.
  - The links no longer pass `date`.
- **Bias form (new note):**
  - It starts on the server target.
  - It shows «Період: Тиждень 07–11.12». A daily note shows «День пн 07.12» and a monthly note shows «Місяць грудень 2026».
  - Three buttons switch the period: «Попередній», «Поточний», «Наступний».
  - Changing the type moves the date to that type's target.
  - If the targets cannot be loaded, the form shows a visible error with «Повторити».
- **Existing notes:** the form shows the period label only, with no choice buttons.
- **Unchanged:**
  - Trade alignment still uses calendar periods.
  - POST/PUT still accept any period.
  - An explicit `?date=` still wins. The digest «біас наступного періоду» link uses it.

## Tests

- **Domain:** `tests/domain/test_bias_period.py` has 47 cases. They cover:
  - Fri 15:59 vs 16:00, Sat, Sun 23:59 and Mon 00:00
  - a month ending on a weekend (January 2027, October 2026)
  - a month ending on a weekday (November 2026)
  - the year roll
  - DST start (28.03.2027) and DST end (25.10.2026)
  - summer time on a Friday
  - rejection of naive datetimes
  - shifting a period both ways
- **API:**
  - `/bias/targets` on Saturday and on Friday at 15:59
  - status after the Friday close and after the month close
  - Home header on Fri 16:30, on Sunday and on Fri 15:30
- **Frontend:**
  - a new weekly note starts on the target, and picking «Попередній» saves 30.11
  - a type change moves the date to that type's target
  - a failed targets load shows the error
  - an existing note shows no choice buttons
  - Home links updated
- **Targeted runs:** 149 backend tests and 237 frontend tests pass. ruff, ruff format, mypy, eslint and tsc pass.

## Review

code-reviewer first returned CHANGES REQUESTED and approved after one round of fixes:

- **HIGH:** the Home header chips still used today and `?date=today`. A London note opened at the weekend was dated Saturday. Fixed.
- **MEDIUM:** the choice buttons stayed on a note after it was first saved. They are now shown only for unsaved notes.
- **LOW:**
  - the hint now says that a type change moves the date
  - one redundant assert was removed
  - a month-close status test was added
  - the date in the «Біас» card header went to BACKLOG

## Existing bias notes (dev DB, read-only query, nothing changed)

There are 17 notes in total. Each one's current period already matches the period the new rule gives. Only two were written after the Friday close:

| id | kind | written (Brussels) | current period | proposed |
|---|---|---|---|---|
| 1 | weekly | Fri 13.11.2026 16:44 | week of 16.11 | week of 16.11 (same) |
| 7 | weekly | Sun 22.11.2026 19:28 | week of 23.11 | week of 23.11 (same) |

The other 15 are daily notes written on weekdays before 16:00, plus the weekly note of Mon 07.12. Each one keeps its period. No decision is needed.

## Owner check (after merge and restart)

1. «Біас» → «Новий біас», type «Тижневий»: «Період» shows the current week, and the three buttons are there.
2. On Friday after 16:00, or at the weekend: «Головна» → «Біас» → «Записати» on «Тижневий» opens next week.
3. Click «Попередній» → «Зберегти»: the note is saved to the previous week.

## Known issues / BACKLOG

- The «Біас» card header on «Головна» shows today's date while its rows look up the target period.
