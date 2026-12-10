"""`GET /api/home` (M8-10b; docs/api.md "M8-10b - «Головна» rebuild").

Accounts (owner decision R-05, 2026-12-10): period statistics (today, drawdown, win rate,
average R) count every account, archived included, as digests do; ``account_id`` may name any
account (an archived one is viewable). Current-state blocks (limits, open positions, «До макс.
збитку», firm alerts) only use active accounts, or the selected one unless it is archived.
Limits and open P&L include M8-01 excluded trades (account money); the KPIs (today, drawdown,
win rate, average R) use strategy trades only: an excluded trade is as if it did not happen
(PM 2026-12-03). Percents use `app.domain.pct_sum`: the sum of the trades' % of their own
account's size, one account or all (owner decision 2026-12-03). Open positions are
those of every active account whatever ``account_id`` is (live risk is never hidden), with
live values from the worker's snapshot file (never fails the endpoint). The limit bars add
the floating P&L (accounts.equity - balance) when the worker's balance sync is fresh; the
rules engine / «СТОП» stay on closed trades (DECISIONS M8-01). Fixes 2026-11-20.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final, cast
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session, selectinload

from app.config_files import ConfigError, get_rules
from app.config_files.firms import FirmsConfig, get_firms_config
from app.config_files.rules import WEEKDAYS as RULE_WEEKDAYS
from app.config_files.rules import DecimalRule, RulesConfig
from app.domain import firm_rules as fr
from app.domain import home as dh
from app.domain import home_charts as hc
from app.domain import pct_sum as ps
from app.domain.bias_period import target_period
from app.domain.period_pnl import local_day, period_extremes, week_start
from app.domain.sessions import find_window, to_local
from app.errors import ApiError, config_error
from app.models import Account, BiasNote, SyncLog, Trade
from app.models.enums import AccountStatus, BiasKind
from app.schemas import home as schemas
from app.services import open_positions_snapshot as snapshot
from app.services.firm_day import account_firm_rules, firm_day_of
from app.services.firm_day import balance_fresh as _balance_fresh
from app.services.firm_day import floating as _floating
from app.services.home_max_loss import account_firm_limits, accounts_equity, max_loss

OUTSIDE: Final = "outside"
WEEKDAYS = range(5)  # Monday..Friday, as the bias reminders (app.services.bias_status)


@dataclass(frozen=True)
class _Period:
    """Brussels dates of ``now``: today, Monday of the week, 1st of the month."""

    now: datetime
    tz: str
    today: date
    monday: date
    month: date

    def midnight(self, day: date) -> datetime:
        return datetime.combine(day, time(0), tzinfo=ZoneInfo(self.tz)).astimezone(UTC)


@dataclass(frozen=True)
class _Keyed:
    """`app.domain.period_pnl.ClosedTrade` view of a chart trade."""

    key: int
    close_time: datetime | None
    net_pnl: Decimal | None


def _period(now: datetime, tz: str) -> _Period:
    today = local_day(now, tz)
    return _Period(now, tz, today, today - timedelta(days=today.weekday()), dh.month_start(today))


def _rules() -> RulesConfig:
    try:
        return get_rules()
    except ConfigError as exc:
        raise config_error(exc) from None


def _firms() -> FirmsConfig:
    try:
        return get_firms_config()
    except ConfigError as exc:
        raise config_error(exc) from None


def _firm_day_schema(day: fr.FirmDay | None) -> schemas.FirmDayOut | None:
    if day is None:
        return None
    return schemas.FirmDayOut(
        reset_at=day.reset_at,
        start_balance=day.start_balance,
        floor=day.floor,
        loss_pct=day.loss_pct,
        pnl_pct=day.pnl_pct,
        room_pct=day.room_pct,
        breached=day.breached,
        to_verify=list(day.to_verify),
    )


def _firm_alert_schema(
    day: fr.FirmDay | None,
    size: Decimal | None,
    max_loss_pct: Decimal | None,
    equity_now: Decimal | None,
) -> schemas.FirmAlertOut | None:
    """Firm alert (PM 2026-11-26): daily floor or static max loss within 1 % of the size."""
    usable = dh.usable_size(size)
    room = None
    if usable is not None and max_loss_pct is not None and equity_now is not None:
        room = dh.max_loss_distance(equity_now, usable, max_loss_pct)
    alert = fr.firm_alert(day, room)
    return None if alert is None else schemas.FirmAlertOut(kind=alert.kind, room_pct=alert.room_pct)


def _accounts(db: Session, account_id: int | None) -> list[Account]:
    """Statistics scope: every account (archived included) or the selected one, else 404."""
    query = select(Account).order_by(Account.id)
    if account_id is not None:
        query = query.where(Account.id == account_id)
    found = list(db.scalars(query))
    if account_id is not None and not found:
        raise ApiError(404, "not_found", "Account not found", {"id": account_id})
    return found


def _current(accounts: Sequence[Account], one: bool) -> list[Account]:
    """Current-state scope: active accounts; the selected one unless it is archived."""
    if one:
        return [a for a in accounts if a.status != AccountStatus.ARCHIVED.value]
    return [a for a in accounts if a.status == AccountStatus.ACTIVE.value]


def _closed_since(db: Session, account_ids: list[int], since: datetime) -> list[hc.ChartTrade]:
    """Closed trades from ``since`` on, excluded ones included (account money)."""
    if not account_ids:
        return []
    rows = db.execute(
        select(
            Trade.id,
            Trade.account_id,
            Trade.close_time,
            Trade.net_pnl,
            Trade.r_multiple,
            Trade.excluded_from_stats,
        ).where(
            Trade.account_id.in_(account_ids),
            Trade.close_time >= since,
            Trade.net_pnl.is_not(None),
        )
    ).all()
    return [
        hc.ChartTrade(trade_id, account, closed, pnl, r_multiple, excluded)
        for trade_id, account, closed, pnl, r_multiple, excluded in rows
        if closed is not None and pnl is not None
    ]


def _last_strategy_trades(db: Session, account_ids: list[int]) -> list[hc.ChartTrade]:
    """The last trades the rolling KPI points need (strategy trades only)."""
    if not account_ids:
        return []
    rows = db.execute(
        select(Trade.id, Trade.account_id, Trade.close_time, Trade.net_pnl, Trade.r_multiple)
        .where(
            Trade.account_id.in_(account_ids),
            Trade.close_time.is_not(None),
            Trade.net_pnl.is_not(None),
            Trade.excluded_from_stats.is_(False),
        )
        .order_by(Trade.close_time.desc(), Trade.id.desc())
        .limit(dh.ROLLING_TRADES)
    ).all()
    return [
        hc.ChartTrade(trade_id, account, closed, pnl, r_multiple, False)
        for trade_id, account, closed, pnl, r_multiple in rows
        if closed is not None and pnl is not None
    ]


def _open_trades(db: Session, accounts: Sequence[Account]) -> list[tuple[Trade, Account]]:
    """Open trades of every active account plus the selected ones (live risk, never hidden)."""
    selected = [a.id for a in accounts]
    rows = db.execute(
        select(Trade, Account)
        .join(Account, Account.id == Trade.account_id)
        .where(
            Trade.close_time.is_(None),
            or_(Account.status == AccountStatus.ACTIVE.value, Account.id.in_(selected)),
        )
        .order_by(Trade.open_time, Trade.id)
    ).all()
    return [(trade, account) for trade, account in rows]


def _trades_this_week(db: Session, account_ids: list[int], period: _Period) -> dict[int, int]:
    """Trades opened this Brussels week per account, open and excluded ones included."""
    if not account_ids:
        return {}
    start = period.midnight(period.monday)
    end = period.midnight(period.monday + timedelta(days=7))
    rows = db.execute(
        select(Trade.account_id, func.count())
        .where(Trade.account_id.in_(account_ids), Trade.open_time >= start, Trade.open_time < end)
        .group_by(Trade.account_id)
    ).all()
    return {int(account): int(count) for account, count in rows}


# --- header ----------------------------------------------------------------------------------


def _session(rules: RulesConfig, now: datetime) -> schemas.SessionNow:
    """Brussels now vs rules.yaml sessions; a non-trading day (sync.trading_days) is outside."""
    weekday = RULE_WEEKDAYS[to_local(now, rules.timezone).weekday()]
    window = find_window(now, rules.sessions, rules.timezone)
    if window is None or weekday not in rules.sync.trading_days:
        return schemas.SessionNow(key=OUTSIDE, entries_allowed=False)
    # Session names are validated against TradingSession by the rules loader.
    key = cast(schemas.SessionKey, window.name)
    return schemas.SessionNow(key=key, entries_allowed=window.entries_allowed)


def _pre_ny_due(rules: RulesConfig, period: _Period) -> bool:
    """Weekdays from the start of the rules.yaml ``premarket`` session (11:00 Brussels) on;
    without a premarket session, the whole weekday."""
    if period.today.weekday() not in WEEKDAYS:
        return False
    premarket = rules.session("premarket")
    return premarket is None or to_local(period.now, period.tz).time() >= premarket.start


def _bias_today(db: Session, rules: RulesConfig, period: _Period) -> schemas.BiasToday:
    """Header chips: the London note of its target day (after Friday 16:00 / at the weekend
    the next Monday, owner 2026-12-07); «+ Біас NY» only while NY's target day is today."""
    london_day = target_period(BiasKind.PRE_LONDON, period.now, period.tz)
    ny_day = target_period(BiasKind.PRE_NY, period.now, period.tz)
    notes = {
        note.kind: note
        for note in db.scalars(
            select(BiasNote)
            .where(
                tuple_(BiasNote.kind, BiasNote.period_date).in_(
                    [(BiasKind.PRE_LONDON.value, london_day), (BiasKind.PRE_NY.value, ny_day)]
                )
            )
            .options(selectinload(BiasNote.entries))
        )
    }
    london = notes.get(BiasKind.PRE_LONDON.value)
    return schemas.BiasToday(
        pre_london=None
        if london is None
        else [schemas.BiasEntryOut(symbol=e.symbol, direction=e.direction) for e in london.entries],
        pre_ny_missing=_pre_ny_due(rules, period)
        and ny_day == period.today
        and BiasKind.PRE_NY.value not in notes,
    )


# --- limits ----------------------------------------------------------------------------------


def _rule(rule: DecimalRule) -> Decimal | None:
    return rule.value if rule.enabled else None


def _bar(
    trades: Sequence[_Keyed],
    key_fn: Callable[[datetime], date],
    start: date,
    size: Decimal | None,
    limits: tuple[Decimal | None, Decimal | None],
    floating: Decimal,
    open_booked: Sequence[tuple[datetime, Decimal]] = (),
) -> schemas.LimitBar:
    """Closed P&L + floating + cash already booked to the balance by still-open trades
    opened in this period (entry commission, partial exits: the trade's net_pnl so far)."""
    extremes = period_extremes(trades, key_fn, start, size)
    loss, profit = limits
    booked = sum((cash for opened, cash in open_booked if key_fn(opened) == start), Decimal(0))
    pct = dh.with_floating(extremes.pnl, floating + booked, size) if extremes is not None else None
    return schemas.LimitBar(pct=pct, loss_pct=loss, profit_pct=profit)


def _period_keys(tz: str) -> tuple[Callable[[datetime], date], ...]:
    """Brussels day, Monday of the week and 1st of the month of a close time."""

    def day(dt: datetime) -> date:
        return local_day(dt, tz)

    def week(dt: datetime) -> date:
        return week_start(dt, tz)

    def month(dt: datetime) -> date:
        return dh.month_start(local_day(dt, tz))

    return day, week, month


def _account_limits(
    db: Session,
    account: Account,
    trades: Sequence[hc.ChartTrade],
    trades_week: int,
    open_booked: Sequence[tuple[datetime, Decimal]],
    rules: RulesConfig,
    firms: FirmsConfig,
    period: _Period,
    equity_now: Decimal | None,
) -> schemas.AccountLimitsOut:
    cfg = rules.rules
    has_open = bool(open_booked)
    size = dh.usable_size(account.reference_balance)
    floating, included = _floating(account, has_open, period.now)
    extra = floating if floating is not None else Decimal(0)
    keyed = [_Keyed(t.id, t.close_time, t.net_pnl) for t in trades if t.account_id == account.id]
    day_key, week_key, month_key = _period_keys(period.tz)
    firm = account_firm_limits(account, rules, firms)
    month_range = (firm.max_loss_pct, firm.profit_target_pct)
    day_range = (_rule(cfg.daily_stop_loss_pct), _rule(cfg.daily_stop_profit_pct))
    week_range = (_rule(cfg.weekly_stop_loss_pct), _rule(cfg.weekly_stop_profit_pct))
    day = _bar(keyed, day_key, period.today, size, day_range, extra, open_booked)
    max_trades = cfg.max_trades_per_week
    firm_day = firm_day_of(db, account, account_firm_rules(account, rules, firms), period.now)
    return schemas.AccountLimitsOut(
        account_id=account.id,
        account_name=account.name,
        currency=account.currency,
        day=day,
        week=_bar(keyed, week_key, period.monday, size, week_range, extra, open_booked),
        month=_bar(keyed, month_key, period.month, size, month_range, extra, open_booked),
        floating_pnl=floating,
        floating_included=included,
        balance=account.balance,
        equity=account.equity,
        balance_fresh=_balance_fresh(account, period.now),
        trades_week=trades_week,
        max_trades_week=max_trades.value if max_trades.enabled else None,
        to_daily_stop_pct=dh.to_daily_stop(day.pct, day.loss_pct),
        firm_day=_firm_day_schema(firm_day),
        firm_alert=_firm_alert_schema(firm_day, size, firm.max_loss_pct, equity_now),
    )


def _limits(
    db: Session,
    accounts: Sequence[Account],
    trades: Sequence[hc.ChartTrade],
    opened: Sequence[tuple[Trade, Account]],
    rules: RulesConfig,
    firms: FirmsConfig,
    period: _Period,
) -> schemas.AccountLimitsOut | None:
    """One account: the selected one; of several, one within 1 % of a firm limit first,
    else the one closest to its personal daily stop (PM 2026-11-26)."""
    counts = _trades_this_week(db, [a.id for a in accounts], period)
    sized = [(a, s) for a in accounts if (s := dh.usable_size(a.reference_balance)) is not None]
    equity = accounts_equity(db, sized, period.now)
    booked: dict[int, list[tuple[datetime, Decimal]]] = {}
    for trade, account in opened:
        booked.setdefault(account.id, []).append((trade.open_time, trade.net_pnl or Decimal(0)))
    items = [
        _account_limits(
            db,
            a,
            trades,
            counts.get(a.id, 0),
            booked.get(a.id, []),
            rules,
            firms,
            period,
            equity.get(a.id),
        )
        for a in accounts
    ]
    return fr.pick_limits_item(
        items,
        lambda item: item.to_daily_stop_pct,
        lambda item: _alert_of(item.firm_alert),
    )


def _alert_of(alert: schemas.FirmAlertOut | None) -> fr.FirmAlert | None:
    return None if alert is None else fr.FirmAlert(alert.kind, alert.room_pct)


# --- KPIs ------------------------------------------------------------------------------------


def _sizes(accounts: Sequence[Account]) -> dict[int, Decimal | None]:
    return {a.id: a.reference_balance for a in accounts}


def _known(accounts: Sequence[Account], one: bool, trades: Sequence[hc.ChartTrade]) -> bool:
    """A percent can be given: the one selected account has a size (even without trades);
    for all accounts, with no trade, every active account has one (a flat 0 % line; an old
    archived / passed / failed account without a size never blanks it, R-05)."""
    if one and accounts:
        return ps.usable(accounts[0].reference_balance)
    return bool(trades) or all(
        ps.usable(a.reference_balance) for a in accounts if a.status == AccountStatus.ACTIVE.value
    )


def _today(
    accounts: Sequence[Account], trades: Sequence[hc.ChartTrade], period: _Period, one: bool
) -> schemas.TodayKpi:
    midnight = period.midnight(period.today)
    today = [t for t in hc.counted(trades) if t.close_time >= midnight]
    # Architecture review R-01: never add USD and EUR; the money sum is null, % and R stay.
    one_currency = len(_currencies(accounts, today)) <= 1
    pnl = sum((t.net_pnl for t in today), Decimal(0)) if one_currency else None
    cum = (
        ps.cumulative(today, _sizes(accounts))
        if _known(accounts, one, today)
        else [None] * (len(today) + 1)
    )
    cum_r = ps.cumulative_r(today)
    return schemas.TodayKpi(
        pnl=pnl,
        pct=cum[-1],
        total_r=ps.total_r(today),
        trades=len(today),
        series=[
            schemas.CumPoint(
                time=p.time, cum_pnl=p.cum_pnl if one_currency else None, cum_pct=pct, cum_r=r
            )
            for p, pct, r in zip(hc.equity(today, period.today), cum, cum_r, strict=True)
        ],
    )


def _rolling(
    db: Session, account_ids: list[int], breakeven_r: Decimal
) -> tuple[schemas.RollingKpi, schemas.RollingKpi]:
    """Win rate and average R: the last 20 points of the M8-14 rolling chart."""
    trades = _last_strategy_trades(db, account_ids)
    points = hc.rolling(trades, breakeven_r=breakeven_r)[-dh.KPI_POINTS :]
    last = points[-1] if points else None
    window = hc.ROLLING_WINDOW
    win_rate = schemas.RollingKpi(
        value=last.win_rate if last is not None else None,
        n=last.n if last is not None else 0,
        window=window,
        series=[schemas.ValuePoint(time=p.time, value=p.win_rate) for p in points],
    )
    avg_r = schemas.RollingKpi(
        value=last.avg_r if last is not None else None,
        n=last.n if last is not None else 0,
        window=window,
        series=[
            schemas.ValuePoint(time=p.time, value=p.avg_r) for p in points if p.avg_r is not None
        ],
    )
    return win_rate, avg_r


def _drawdown(
    accounts: Sequence[Account],
    trades: Sequence[hc.ChartTrade],
    rules: RulesConfig,
    period: _Period,
    one: bool,
) -> schemas.DrawdownKpi:
    since = period.midnight(period.month)
    month = [t for t in hc.counted(trades) if t.close_time >= since]
    limit = rules.account_limits.max_drawdown_pct if rules.account_limits is not None else None
    points = (
        dh.drawdown(month, period.month, _sizes(accounts))
        if accounts and _known(accounts, one, month)
        else None
    )
    if points is None:
        return schemas.DrawdownKpi(pct=None, limit_pct=limit, series=[])
    return schemas.DrawdownKpi(
        pct=points[-1].pct,
        limit_pct=limit,
        series=[schemas.PctPoint(time=p.time, pct=p.pct) for p in points],
    )


def _kpis(
    db: Session,
    accounts: Sequence[Account],
    current: Sequence[Account],
    trades: Sequence[hc.ChartTrade],
    rules: RulesConfig,
    firms: FirmsConfig,
    period: _Period,
    one: bool,
) -> schemas.Kpis:
    win_rate, avg_r = _rolling(db, [a.id for a in accounts], rules.breakeven_r_threshold)
    return schemas.Kpis(
        today=_today(accounts, trades, period, one),
        win_rate=win_rate,
        avg_r=avg_r,
        drawdown=_drawdown(accounts, trades, rules, period, one),
        max_loss=max_loss(db, current, rules, firms, period.now),
    )


# --- open positions --------------------------------------------------------------------------


def _position(
    trade: Trade,
    account: Account,
    live: snapshot.LiveValue | None,
    now: datetime,
    *,
    close_unconfirmed: bool = False,
) -> schemas.OpenPositionOut:
    """``close_unconfirmed``: MT5 no longer reports the position but its close is not in the
    history yet (owner bug 2026-11-20): no live values, the UI says so instead."""
    fresh = live if live is not None and snapshot.is_fresh(live, now) else None
    if close_unconfirmed:
        live = fresh = None
    price = fresh.price_current if fresh is not None else None
    return schemas.OpenPositionOut(
        trade_id=trade.id,
        symbol=trade.symbol,
        direction=trade.direction,
        volume=trade.volume,
        account_id=account.id,
        account_name=account.name,
        open_time=trade.open_time,
        entry_price=trade.entry_price,
        initial_sl=trade.initial_sl,
        tp=trade.tp,
        current_price=price,
        price_time=live.time if live is not None else None,
        pnl=fresh.pnl if fresh is not None else None,
        pnl_pct=(
            hc.pct(fresh.pnl, account.reference_balance)
            if fresh is not None and fresh.pnl is not None
            else None
        ),
        r_now=dh.r_now(trade.direction, trade.entry_price, trade.initial_sl, price),
        tp_r=dh.tp_r(trade.direction, trade.entry_price, trade.initial_sl, trade.tp),
        mae_r=trade.mae_r,
        mfe_r=trade.mfe_r,
        risk_pct=trade.risk_pct,
        described=trade.described_at is not None,
        close_unconfirmed=close_unconfirmed,
    )


def _current_snapshot_accounts(db: Session, path: Path, account_ids: set[int]) -> set[int]:
    """Accounts whose snapshot entry was written by their latest successful sync: only then
    does a missing position mean "MT5 no longer reports it" (not a failed or pending
    snapshot write, nor a file shared with another database)."""
    if not account_ids:
        return set()
    written = snapshot.synced_at(path)
    rows = db.execute(
        select(SyncLog.account_id, func.max(SyncLog.started_at))
        .where(SyncLog.account_id.in_(account_ids), SyncLog.ok.is_(True))
        .group_by(SyncLog.account_id)
    )
    last_ok: dict[int, datetime] = {row[0]: row[1] for row in rows}
    return {
        account_id
        for account_id, at in written.items()
        if account_id in last_ok and at >= last_ok[account_id]
    }


def _open_pnl_pct(
    positions: Sequence[schemas.OpenPositionOut], sizes: Mapping[int, Decimal | None]
) -> Decimal | None:
    """Open P&L %: the sum of each position's P&L in % of its own account's size (owner
    decision 2026-12-03); None without positions or when any P&L or size is unknown."""
    if not positions:
        return None
    return ps.sum_pcts(
        None if p.pnl is None else ps.money_pct(p.pnl, sizes.get(p.account_id)) for p in positions
    )


def _open_totals(
    positions: Sequence[schemas.OpenPositionOut],
    currencies: set[str],
    sizes: Mapping[int, Decimal | None],
) -> schemas.OpenTotalsOut:
    """Sum of the open positions; never USD + EUR: mixed currencies -> pnl None (no 409)."""
    totals = dh.open_totals(
        [p.pnl for p in positions],
        [(p.account_id, p.risk_pct) for p in positions],
        [p.price_time for p in positions],
    )
    pnl = totals.pnl if len(currencies) <= 1 else None
    return schemas.OpenTotalsOut(
        pnl=pnl,
        pnl_pct=_open_pnl_pct(positions, sizes),
        risk_pct=totals.risk_pct,
        price_time=totals.price_time,
    )


def _currencies(accounts: Sequence[Account], trades: Sequence[hc.ChartTrade]) -> set[str]:
    """Currencies of the accounts with one of ``trades``."""
    used = {t.account_id for t in trades}
    return {a.currency for a in accounts if a.id in used}


# --- endpoint --------------------------------------------------------------------------------


def build_home(db: Session, now: datetime, account_id: int | None, data_dir: Path) -> schemas.Home:
    """The «Головна» payload at ``now`` (aware UTC). Broken rules.yaml -> 500 config_error."""
    rules = _rules()
    firms = _firms()
    period = _period(now, rules.timezone)
    accounts = _accounts(db, account_id)
    ids = [a.id for a in accounts]
    since = min(period.midnight(period.month), period.midnight(period.monday))
    trades = _closed_since(db, ids, since)
    one = account_id is not None
    live_accounts = _current(accounts, one)
    opened = _open_trades(db, live_accounts)
    path = snapshot.snapshot_path(data_dir)
    live = snapshot.read_snapshot(path) if opened else {}
    current = _current_snapshot_accounts(db, path, {a.id for _, a in opened})
    positions = [
        _position(
            t,
            a,
            live.get((a.id, t.position_id)),
            now,
            close_unconfirmed=a.id in current and (a.id, t.position_id) not in live,
        )
        for t, a in opened
    ]
    return schemas.Home(
        now=now,
        timezone=rules.timezone,
        session=_session(rules, now),
        bias_today=_bias_today(db, rules, period),
        limits=_limits(db, live_accounts, trades, opened, rules, firms, period),
        kpis=_kpis(db, accounts, live_accounts, trades, rules, firms, period, one),
        open_positions=positions,
        account_archived=one and not live_accounts,
        open_totals=_open_totals(
            positions,
            {a.currency for _, a in opened},
            {a.id: a.reference_balance for _, a in opened},
        ),
    )
