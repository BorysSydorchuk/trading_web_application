"""Golden dataset (architecture review step 1 / owner plan C, 2026-12-10).

One fixed week, Mon 09.11 - Sun 15.11.2026 (Brussels, UTC+1), «now» Fri 13.11 17:00 UTC, after
the close. Four accounts of different sizes:

| acc | size    | state    | closed trades (net, R, % of size)                                  |
|-----|---------|----------|--------------------------------------------------------------------|
| A   | 10 000  | active   | Mon 00:30 +100 1R +1 %; Tue -50 -0.5R -0.5 %; Wed -200 -2R EXCLUDED |
| B   | 100 000 | active   | Tue +1000 2R +1 %; Thu -500 -1R -0.5 %; Thu 0 no R 0 % (breakeven) |
| C   | 50 000  | active   | Wed +250 0.5R +0.5 %; Thu -100 -0.2R -0.2 % (C's only EXCLUDED)    |
| D   | 25 000  | archived | Mon -250 -1R -1 % (traded in the week, archived afterwards)       |

Week boundary: A's Monday trade closes Sun 08.11 23:30 UTC = Mon 00:30 Brussels (in the week);
B has +5000 5R closed Sun 08.11 22:30 UTC = Sun 23:30 Brussels (previous week: every source
leaves it out). Open positions: one on A, one on C. A has a Settings max loss of 8 %.

Hand-computed week (strategy = excluded trades left out):
- per account %: A +0.5, B +0.5, C +0.5, D -1.0;  R: A +0.5, B +1.0, C +0.5, D -1.0
- all accounts incl. archived D (digests count every account): % +0.5, R +1.0
- active accounts only (Home): % +1.5, R +2.0
- money view incl. excluded trades: A -1.5 %, C +0.3 %
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from app.models import Account, Trade
from app.models.enums import AccountStatus
from app.services.risk_base import recompute_account
from tests.test_dashboard_api import open_position
from tests.test_trades_api import add_account, add_trade

D = Decimal
NOW = datetime(2026, 11, 13, 17, 0, tzinfo=UTC)
WEEK_FROM, WEEK_TO = "2026-11-09", "2026-11-15"
MON = datetime(2026, 11, 9, 10, 0, tzinfo=UTC)
MON_BRUSSELS_0030 = datetime(2026, 11, 8, 23, 30, tzinfo=UTC)  # Mon 09.11 00:30 Brussels
SUN_BRUSSELS_2330 = datetime(2026, 11, 8, 22, 30, tzinfo=UTC)  # Sun 08.11 23:30 Brussels
EXCLUDED_REASON = "golden dataset: excluded"


@dataclass(frozen=True)
class Golden:
    accounts: dict[str, Account]
    trades: dict[str, Trade]


def _closed(
    session: Session, account: Account, day: int, hour: int, pnl: str, r: str | None, **kw: Any
) -> Trade:
    close = kw.pop("close_time", None) or MON + timedelta(days=day, hours=hour - 10)
    fields: dict[str, Any] = {
        "open_time": close - timedelta(minutes=30),
        "close_time": close,
        "net_pnl": D(pnl),
        "gross_pnl": D(pnl),
        "commission": D("0.00"),
        "r_multiple": None if r is None else D(r),
        "status": "complete",
        "symbol": "EURUSD",
    }
    return add_trade(session, account, **(fields | kw))


def _excluded(trade: Trade, session: Session) -> Trade:
    trade.excluded_from_stats = True
    trade.excluded_reason = EXCLUDED_REASON
    trade.excluded_at = NOW
    session.commit()
    return trade


def build(session: Session) -> Golden:
    a = add_account(session, "Golden A", 101, reference_balance=D("10000.00"))
    a.max_drawdown_pct = D("8.00")
    b = add_account(session, "Golden B", 102, reference_balance=D("100000.00"))
    c = add_account(session, "Golden C", 103, reference_balance=D("50000.00"))
    d = add_account(session, "Golden D", 104, reference_balance=D("25000.00"))
    session.commit()
    trades = {
        "a_mon": _closed(session, a, 0, 10, "100.00", "1.0", close_time=MON_BRUSSELS_0030),
        "b_prev_week": _closed(session, b, 0, 10, "5000.00", "5.0", close_time=SUN_BRUSSELS_2330),
        "a_tue": _closed(session, a, 1, 10, "-50.00", "-0.5"),
        "a_wed_excl": _excluded(_closed(session, a, 2, 10, "-200.00", "-2.0"), session),
        "b_tue": _closed(session, b, 1, 11, "1000.00", "2.0"),
        "b_thu": _closed(session, b, 3, 11, "-500.00", "-1.0"),
        "b_thu_be": _closed(session, b, 3, 14, "0.00", None),
        "c_wed": _closed(session, c, 2, 12, "250.00", "0.5"),
        "c_thu_excl": _excluded(_closed(session, c, 3, 12, "-100.00", "-0.2"), session),
        "d_mon": _closed(session, d, 0, 12, "-250.00", "-1.0"),
        "a_open": open_position(session, a, open_time=NOW - timedelta(hours=3)),
        "c_open": open_position(session, c, open_time=NOW - timedelta(hours=2), symbol="EURUSD"),
    }
    for account in (a, b, c, d):  # stored pnl_pct / risk_pct, as a sync writes them
        recompute_account(session, account.id)
    d.status = AccountStatus.ARCHIVED.value
    session.commit()
    return Golden(accounts={"A": a, "B": b, "C": c, "D": d}, trades=trades)
