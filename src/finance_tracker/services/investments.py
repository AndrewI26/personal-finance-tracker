"""TFSA & FHSA holdings analytics, cached market prices, and historical asset series."""

from __future__ import annotations

import datetime as dt
import logging
import math
import re
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from finance_tracker.db.models import (
    Account,
    InvestmentHolding,
    InvestmentTransaction,
    PortfolioSnapshot,
    SecurityPricePoint,
)
from finance_tracker.money import dollars_to_cents

logger = logging.getLogger(__name__)

RegisteredAccountType = Literal["TFSA", "FHSA"]

_HUNDRED = Decimal("100")
_ONE_DP = Decimal("0.1")
_VALID_TICKER_RE = re.compile(r"^[A-Za-z0-9.\-^=]{1,24}$")


def _safe_decimal(raw: str) -> Decimal:
    try:
        val = Decimal(raw)
    except (InvalidOperation, ValueError):
        return Decimal("0")
    return val if val.is_finite() else Decimal("0")


def _calc_gain_pct(gain_cents: int, base_cents: int) -> Decimal | None:
    if base_cents <= 0:
        return None
    return ((Decimal(gain_cents) * _HUNDRED) / Decimal(base_cents)).quantize(
        _ONE_DP, rounding=ROUND_HALF_UP
    )


def classify_registered_account(account: Account) -> RegisteredAccountType | None:
    """Classify a Wealthsimple/Plaid account as TFSA or FHSA.

    Plaid often tags Wealthsimple's FHSA as subtype='brokerage' while preserving
    'FHSA' inside `name`/`official_name`, so we inspect all three fields.
    """
    haystack = f"{account.subtype or ''} {account.name} {account.official_name or ''}".casefold()
    if "fhsa" in haystack:
        return "FHSA"
    if "tfsa" in haystack:
        return "TFSA"
    return None


class HoldingPerformanceItem(BaseModel):
    """Individual TFSA/FHSA holding with market value, book value, and unrealized return."""

    ticker: str | None = None
    name: str
    account_label: str
    quantity: str
    market_value_cents: int
    cost_basis_cents: int | None = None
    gain_cents: int | None = None
    gain_pct: Decimal | None = None
    currency: str = "CAD"


class PeriodReturnItem(BaseModel):
    """Asset value change and market gain across a specific lookback timeframe."""

    label: str
    start_date: dt.date
    end_date: dt.date
    start_value_cents: int
    end_value_cents: int
    change_cents: int
    change_pct: Decimal | None = None
    net_contributions_cents: int = 0
    market_gain_cents: int = 0


class AccountPortfolioSummary(BaseModel):
    """Performance summary and holdings for a single registered account (TFSA or FHSA)."""

    account_type: RegisteredAccountType
    account_name: str
    market_value_cents: int
    cost_basis_cents: int
    unrealized_gain_cents: int
    unrealized_gain_pct: Decimal | None = None
    period_change_cents: int = 0
    period_change_pct: Decimal | None = None
    holdings: list[HoldingPerformanceItem] = Field(default_factory=list)
    periods: list[PeriodReturnItem] = Field(default_factory=list)


class PortfolioHistoryPoint(BaseModel):
    """Daily combined and per-account asset value point for charting."""

    date: dt.date
    tfsa_cents: int
    fhsa_cents: int
    total_cents: int


class RegisteredPortfolioReport(BaseModel):
    """Complete TFSA & FHSA holdings, multi-period performance, and daily history."""

    has_accounts: bool = False
    total_market_value_cents: int = 0
    total_cost_basis_cents: int = 0
    total_unrealized_gain_cents: int = 0
    total_unrealized_gain_pct: Decimal | None = None
    accounts: list[AccountPortfolioSummary] = Field(default_factory=list)
    combined_periods: list[PeriodReturnItem] = Field(default_factory=list)
    history: list[PortfolioHistoryPoint] = Field(default_factory=list)


def _fetch_and_cache_yahoo_prices(
    session: Session,
    ticker: str,
    currency: str,
    end_date: dt.date,
) -> None:
    """Fetch up to 1 year of daily closes from Yahoo Finance and cache in SQLite."""
    latest_cached = session.scalar(
        select(SecurityPricePoint.price_date)
        .where(SecurityPricePoint.ticker_symbol == ticker)
        .order_by(SecurityPricePoint.price_date.desc())
        .limit(1)
    )
    if latest_cached is not None and (end_date - latest_cached).days <= 3:
        return

    if not _VALID_TICKER_RE.match(ticker):
        logger.warning("Skipping invalid ticker symbol for Yahoo Finance fetch: %r", ticker)
        return

    candidates = [ticker]
    if currency.upper() == "CAD" and "." not in ticker:
        candidates = [f"{ticker}.TO", ticker]

    payload: dict[str, Any] | None = None
    with httpx.Client(timeout=8.0, headers={"User-Agent": "Mozilla/5.0"}) as client:
        for symbol in candidates:
            encoded = quote(symbol, safe="")
            url = (
                f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=1y&interval=1d"
            )
            try:
                resp = client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    results = data.get("chart", {}).get("result") or []
                    if results and results[0].get("timestamp"):
                        payload = results[0]
                        break
            except Exception as exc:
                logger.warning("Yahoo Finance fetch failed for %s: %s", symbol, exc)
                continue

    if payload is None:
        return

    timestamps: list[int] = payload.get("timestamp") or []
    quotes = payload.get("indicators", {}).get("quote") or []
    closes: list[float | None] = quotes[0].get("close") if quotes else []
    if not timestamps or not closes:
        return

    existing_dates = set(
        session.scalars(
            select(SecurityPricePoint.price_date).where(SecurityPricePoint.ticker_symbol == ticker)
        )
    )
    added = 0
    for ts, close in zip(timestamps, closes, strict=False):
        if close is None or not math.isfinite(close):
            continue
        p_date = dt.datetime.fromtimestamp(ts, tz=dt.UTC).date()
        if p_date in existing_dates:
            continue
        session.add(
            SecurityPricePoint(
                ticker_symbol=ticker,
                price_date=p_date,
                close_price_cents=dollars_to_cents(Decimal(str(close))),
                currency=currency,
            )
        )
        existing_dates.add(p_date)
        added += 1
    if added > 0:
        session.commit()


def _load_price_series(session: Session, ticker: str) -> dict[dt.date, int]:
    rows = session.execute(
        select(SecurityPricePoint.price_date, SecurityPricePoint.close_price_cents).where(
            SecurityPricePoint.ticker_symbol == ticker
        )
    )
    return {p_date: cents for p_date, cents in rows}


def _reconstruct_daily_account_values(
    *,
    dates: list[dt.date],
    holdings: list[InvestmentHolding],
    inv_txs: list[InvestmentTransaction],
    snapshots: list[PortfolioSnapshot],
    prices_by_ticker: dict[str, dict[dt.date, int]],
) -> dict[dt.date, int]:
    """Reconstruct daily account market value backward from current holdings.

    Note: Plaid ('cash', 'dividend') rows carry record-date shares in `quantity`,
    so ONLY `tx.type in ('buy', 'sell')` modifies historical share balances.
    """
    snapshot_map = {s.snapshot_date: s.market_value_cents for s in snapshots}

    # Build mapping of security_id -> metadata
    holding_by_sec: dict[str, InvestmentHolding] = {h.security_id: h for h in holdings}
    ticker_by_sec: dict[str, str | None] = {h.security_id: h.ticker_symbol for h in holdings}
    for tx in inv_txs:
        if tx.security_id and tx.security_id not in ticker_by_sec and tx.ticker_symbol:
            ticker_by_sec[tx.security_id] = tx.ticker_symbol

    # Group buy/sell share deltas by (security_id, date)
    share_deltas: dict[str, dict[dt.date, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    tx_price_by_sec: dict[str, dict[dt.date, int]] = defaultdict(dict)
    for tx in inv_txs:
        if not tx.security_id:
            continue
        if tx.price_cents > 0:
            tx_price_by_sec[tx.security_id][tx.date] = tx.price_cents
        if tx.type == "buy":
            share_deltas[tx.security_id][tx.date] += abs(_safe_decimal(tx.quantity))
        elif tx.type == "sell":
            share_deltas[tx.security_id][tx.date] -= abs(_safe_decimal(tx.quantity))

    all_sec_ids = set(holding_by_sec.keys()) | set(share_deltas.keys())
    if not all_sec_ids:
        return {d: snapshot_map.get(d, 0) for d in dates}

    # Walk backward from end date to compute end-of-day quantities per security
    qty_by_sec_date: dict[str, dict[dt.date, Decimal]] = {}
    for sec_id in all_sec_ids:
        current_holding = holding_by_sec.get(sec_id)
        running_qty = _safe_decimal(current_holding.quantity) if current_holding else Decimal("0")
        sec_deltas = share_deltas.get(sec_id, {})
        daily_qty: dict[dt.date, Decimal] = {}
        for d in reversed(dates):
            daily_qty[d] = max(running_qty, Decimal("0"))
            delta = sec_deltas.get(d, Decimal("0"))
            if delta != 0:
                next_qty = running_qty - delta
                running_qty = max(next_qty, Decimal("0"))
        qty_by_sec_date[sec_id] = daily_qty

    # Build unit price lookup with forward-fill (and backward-fill fallback)
    price_by_sec_date: dict[str, dict[dt.date, Decimal]] = {}
    for sec_id in all_sec_ids:
        ticker = ticker_by_sec.get(sec_id)
        market_prices = prices_by_ticker.get(ticker, {}) if ticker else {}
        trade_prices = tx_price_by_sec.get(sec_id, {})
        holding = holding_by_sec.get(sec_id)
        fallback_price: Decimal | None = None
        if holding is not None:
            hq = _safe_decimal(holding.quantity)
            if hq > 0:
                fallback_price = Decimal(holding.institution_value_cents) / hq

        raw_points: dict[dt.date, Decimal] = {}
        for d, c in market_prices.items():
            raw_points[d] = Decimal(c)
        for d, c in trade_prices.items():
            raw_points.setdefault(d, Decimal(c))
        if fallback_price is not None and dates:
            raw_points[dates[-1]] = fallback_price

        # Forward-fill across dates
        sorted_known = sorted(raw_points.items())
        filled: dict[dt.date, Decimal] = {}
        last_price: Decimal | None = sorted_known[0][1] if sorted_known else fallback_price
        known_idx = 0
        for d in dates:
            while known_idx < len(sorted_known) and sorted_known[known_idx][0] <= d:
                last_price = sorted_known[known_idx][1]
                known_idx += 1
            if last_price is not None:
                filled[d] = last_price
        price_by_sec_date[sec_id] = filled

    # Combine daily market values; prefer exact snapshots when present
    values: dict[dt.date, int] = {}
    current_total_cents = sum(h.institution_value_cents for h in holdings)
    last_date = dates[-1] if dates else None
    for d in dates:
        if d in snapshot_map:
            values[d] = snapshot_map[d]
            continue
        if last_date is not None and d == last_date and holdings:
            values[d] = current_total_cents
            continue
        total = Decimal("0")
        for sec_id in all_sec_ids:
            q = qty_by_sec_date[sec_id].get(d, Decimal("0"))
            p = price_by_sec_date[sec_id].get(d, Decimal("0"))
            total += q * p
        values[d] = int(total.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return values


def _compute_net_contributions(
    inv_txs: list[InvestmentTransaction],
    start: dt.date,
    end: dt.date,
) -> int:
    """Estimate net external cash invested in (start, end] per account (positive = inflow/buy).

    Uses an exclusive lower bound `start < tx.date <= end` because daily_values[start]
    already represents the end-of-day balance on `start`.
    """
    by_account: dict[int, list[InvestmentTransaction]] = defaultdict(list)
    for tx in inv_txs:
        if start < tx.date <= end:
            by_account[tx.account_id].append(tx)

    total = 0
    for acct_txs in by_account.values():
        cash_in = 0
        buy_sell_net = 0
        has_cash_flow_rows = False
        for tx in acct_txs:
            if tx.type in ("cash", "transfer") and tx.subtype in (
                "deposit",
                "contribution",
                "transfer",
                "withdrawal",
            ):
                has_cash_flow_rows = True
                cash_in += -tx.amount_cents
            elif (tx.type == "buy" and tx.subtype != "dividend reinvestment") or tx.type == "sell":
                buy_sell_net += tx.amount_cents
        total += cash_in if has_cash_flow_rows else buy_sell_net
    return total


def _compute_period_returns(
    *,
    daily_values: dict[dt.date, int],
    inv_txs: list[InvestmentTransaction],
    period_start: dt.date,
    period_end: dt.date,
    first_active_date: dt.date,
) -> list[PeriodReturnItem]:
    if not daily_values:
        return []
    sorted_dates = sorted(daily_values.keys())
    ref_end = min(period_end, sorted_dates[-1])
    earliest = sorted_dates[0]

    def _value_on_or_before(target: dt.date) -> tuple[dt.date, int]:
        chosen = earliest
        for d in sorted_dates:
            if d <= target:
                chosen = d
            else:
                break
        return chosen, daily_values[chosen]

    windows: list[tuple[str, dt.date]] = [
        ("This period", period_start),
        ("1M", ref_end - dt.timedelta(days=29)),
        ("3M", ref_end - dt.timedelta(days=89)),
        ("YTD", dt.date(ref_end.year, 1, 1)),
        ("1Y", max(ref_end - dt.timedelta(days=364), first_active_date)),
    ]
    end_d, end_val = _value_on_or_before(ref_end)
    items: list[PeriodReturnItem] = []
    for label, raw_start in windows:
        clamped_start = max(raw_start, earliest)
        start_d, start_val = _value_on_or_before(clamped_start)
        change = end_val - start_val
        net_contrib = _compute_net_contributions(inv_txs, start_d, end_d)
        market_gain = change - net_contrib
        base_for_pct = start_val if start_val > 0 else max(net_contrib, 0)
        items.append(
            PeriodReturnItem(
                label=label,
                start_date=start_d,
                end_date=end_d,
                start_value_cents=start_val,
                end_value_cents=end_val,
                change_cents=change,
                change_pct=_calc_gain_pct(change, base_for_pct),
                net_contributions_cents=net_contrib,
                market_gain_cents=market_gain,
            )
        )
    return items


class InvestmentAnalyticsService:
    """Computes TFSA & FHSA holdings, performance metrics, and historical chart data."""

    def __init__(
        self,
        *,
        allow_network_prices: bool = True,
        timezone: str = "America/Toronto",
    ) -> None:
        self._allow_network_prices = allow_network_prices
        self._timezone = ZoneInfo(timezone)

    def build_tfsa_fhsa_summary(
        self,
        session: Session,
        period_start: dt.date,
        period_end: dt.date,
    ) -> RegisteredPortfolioReport:
        """Build holdings, performance across timeframes, and daily history for TFSA & FHSA."""
        all_accounts = list(
            session.scalars(
                select(Account).options(joinedload(Account.holdings)).order_by(Account.name)
            ).unique()
        )
        registered: list[tuple[RegisteredAccountType, Account]] = []
        for acct in all_accounts:
            acct_type = classify_registered_account(acct)
            if acct_type is not None:
                registered.append((acct_type, acct))

        if not registered:
            return RegisteredPortfolioReport(has_accounts=False)

        # Sort TFSA first, then FHSA
        registered.sort(key=lambda pair: (0 if pair[0] == "TFSA" else 1, pair[1].name))
        reg_ids = [acct.id for _, acct in registered]

        all_inv_txs = list(
            session.scalars(
                select(InvestmentTransaction)
                .where(InvestmentTransaction.account_id.in_(reg_ids))
                .order_by(InvestmentTransaction.date.asc())
            )
        )
        all_snapshots = list(
            session.scalars(
                select(PortfolioSnapshot)
                .where(PortfolioSnapshot.account_id.in_(reg_ids))
                .order_by(PortfolioSnapshot.snapshot_date.asc())
            )
        )

        # Determine unified daily chart axis
        today = dt.datetime.now(self._timezone).date()
        axis_end = max(period_end, today)
        one_year_ago = axis_end - dt.timedelta(days=364)
        candidate_starts = [period_start - dt.timedelta(days=90)]
        if all_inv_txs:
            candidate_starts.append(all_inv_txs[0].date)
        if all_snapshots:
            candidate_starts.append(all_snapshots[0].snapshot_date)
        axis_start = max(min(candidate_starts), one_year_ago)
        if axis_start > axis_end:
            axis_start = axis_end - dt.timedelta(days=13)

        dates: list[dt.date] = []
        cursor = axis_start
        while cursor <= axis_end:
            dates.append(cursor)
            cursor += dt.timedelta(days=1)

        # Collect distinct tickers and refresh cached prices if allowed
        ticker_currencies: dict[str, str] = {}
        for _, acct in registered:
            for h in acct.holdings:
                if h.ticker_symbol:
                    ticker_currencies[h.ticker_symbol] = h.currency
        for tx in all_inv_txs:
            if tx.ticker_symbol:
                ticker_currencies.setdefault(tx.ticker_symbol, tx.currency)

        if self._allow_network_prices:
            for ticker, currency in ticker_currencies.items():
                _fetch_and_cache_yahoo_prices(session, ticker, currency, axis_end)

        prices_by_ticker = {t: _load_price_series(session, t) for t in ticker_currencies}

        txs_by_acct: dict[int, list[InvestmentTransaction]] = defaultdict(list)
        for tx in all_inv_txs:
            txs_by_acct[tx.account_id].append(tx)
        snaps_by_acct: dict[int, list[PortfolioSnapshot]] = defaultdict(list)
        for snap in all_snapshots:
            snaps_by_acct[snap.account_id].append(snap)

        tfsa_daily: dict[dt.date, int] = defaultdict(int)
        fhsa_daily: dict[dt.date, int] = defaultdict(int)
        account_summaries: list[AccountPortfolioSummary] = []

        total_mv = 0
        total_cb = 0
        for acct_type, acct in registered:
            acct_holdings = sorted(
                acct.holdings, key=lambda h: h.institution_value_cents, reverse=True
            )
            acct_txs = txs_by_acct.get(acct.id, [])
            acct_snaps = snaps_by_acct.get(acct.id, [])

            acct_daily = _reconstruct_daily_account_values(
                dates=dates,
                holdings=acct_holdings,
                inv_txs=acct_txs,
                snapshots=acct_snaps,
                prices_by_ticker=prices_by_ticker,
            )
            target_bucket = tfsa_daily if acct_type == "TFSA" else fhsa_daily
            for d, val in acct_daily.items():
                target_bucket[d] += val

            first_active = acct_txs[0].date if acct_txs else dates[0]
            acct_periods = _compute_period_returns(
                daily_values=acct_daily,
                inv_txs=acct_txs,
                period_start=period_start,
                period_end=period_end,
                first_active_date=first_active,
            )
            this_period = acct_periods[0] if acct_periods else None

            mv = sum(h.institution_value_cents for h in acct_holdings)
            known_cost_holdings = [h for h in acct_holdings if h.cost_basis_cents is not None]
            cb = sum(h.cost_basis_cents or 0 for h in known_cost_holdings)
            mv_with_cost = sum(h.institution_value_cents for h in known_cost_holdings)
            gain = mv_with_cost - cb if known_cost_holdings else 0
            total_mv += mv
            total_cb += cb

            holding_items: list[HoldingPerformanceItem] = []
            for h in acct_holdings:
                h_gain = (
                    h.institution_value_cents - h.cost_basis_cents
                    if h.cost_basis_cents is not None
                    else None
                )
                h_gain_pct = (
                    _calc_gain_pct(h_gain, h.cost_basis_cents)
                    if h_gain is not None and h.cost_basis_cents is not None
                    else None
                )
                holding_items.append(
                    HoldingPerformanceItem(
                        ticker=h.ticker_symbol,
                        name=h.security_name,
                        account_label=acct_type,
                        quantity=h.quantity,
                        market_value_cents=h.institution_value_cents,
                        cost_basis_cents=h.cost_basis_cents,
                        gain_cents=h_gain,
                        gain_pct=h_gain_pct,
                        currency=h.currency,
                    )
                )

            account_summaries.append(
                AccountPortfolioSummary(
                    account_type=acct_type,
                    account_name=acct.name,
                    market_value_cents=mv,
                    cost_basis_cents=cb,
                    unrealized_gain_cents=gain,
                    unrealized_gain_pct=_calc_gain_pct(gain, cb) if cb > 0 else None,
                    period_change_cents=this_period.change_cents if this_period else 0,
                    period_change_pct=this_period.change_pct if this_period else None,
                    holdings=holding_items,
                    periods=acct_periods,
                )
            )

        history = [
            PortfolioHistoryPoint(
                date=d,
                tfsa_cents=tfsa_daily[d],
                fhsa_cents=fhsa_daily[d],
                total_cents=tfsa_daily[d] + fhsa_daily[d],
            )
            for d in dates
        ]
        combined_daily = {p.date: p.total_cents for p in history}
        first_combined = all_inv_txs[0].date if all_inv_txs else dates[0]
        combined_periods = _compute_period_returns(
            daily_values=combined_daily,
            inv_txs=all_inv_txs,
            period_start=period_start,
            period_end=period_end,
            first_active_date=first_combined,
        )
        total_gain = sum(a.unrealized_gain_cents for a in account_summaries)

        return RegisteredPortfolioReport(
            has_accounts=True,
            total_market_value_cents=total_mv,
            total_cost_basis_cents=total_cb,
            total_unrealized_gain_cents=total_gain,
            total_unrealized_gain_pct=_calc_gain_pct(total_gain, total_cb)
            if total_cb > 0
            else None,
            accounts=account_summaries,
            combined_periods=combined_periods,
            history=history,
        )
