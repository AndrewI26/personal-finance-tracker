"""Spending aggregations, period-over-period comparisons, and transaction queries."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, joinedload

from finance_tracker.db.models import Account, Transaction
from finance_tracker.services.categorization import category_label

_HUNDRED = Decimal("100")
_ONE_DP = Decimal("0.1")


def _calc_pct(part: int, whole: int) -> Decimal:
    if whole <= 0:
        return Decimal("0.0")
    return ((Decimal(part) * _HUNDRED) / Decimal(whole)).quantize(_ONE_DP, rounding=ROUND_HALF_UP)


def _calc_delta_pct(current: int, previous: int) -> Decimal | None:
    if previous == 0:
        return None
    diff = current - previous
    return ((Decimal(diff) * _HUNDRED) / Decimal(abs(previous))).quantize(
        _ONE_DP, rounding=ROUND_HALF_UP
    )


def _normalize_to_period(total_cents: int, num_days: int, covered_days: int) -> int:
    if covered_days <= 0:
        return 0
    return int(
        (Decimal(total_cents) * Decimal(num_days) / Decimal(covered_days)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )


def get_completed_biweekly_window(anchor: date, today: date) -> tuple[date, date]:
    """Return the most recently completed 14-day window ending strictly before the current cycle.

    For example, if anchor is Sunday 2026-12-27 and today is 2026-12-27,
    returns (2026-12-13, 2026-12-26).
    """
    days_since_anchor = (today - anchor).days
    cycles = days_since_anchor // 14
    cycle_start = anchor + timedelta(days=cycles * 14)
    period_end = cycle_start - timedelta(days=1)
    period_start = period_end - timedelta(days=13)
    return period_start, period_end


def get_active_biweekly_window(anchor: date, today: date) -> tuple[date, date]:
    """Return the current 14-day cycle covering `today`."""
    days_since_anchor = (today - anchor).days
    cycles = days_since_anchor // 14
    period_start = anchor + timedelta(days=cycles * 14)
    period_end = period_start + timedelta(days=13)
    return period_start, period_end


def resolve_preset_range(
    preset: str,
    anchor: date,
    today: date,
    custom_start: date | None = None,
    custom_end: date | None = None,
) -> tuple[date, date]:
    """Resolve a dashboard date range preset to inclusive (start, end) dates."""
    if custom_start is not None and custom_end is not None and custom_start <= custom_end:
        return custom_start, custom_end
    if preset == "last_biweekly":
        return get_completed_biweekly_window(anchor, today)
    if preset == "biweekly":
        return get_active_biweekly_window(anchor, today)
    if preset == "30d":
        return today - timedelta(days=29), today
    if preset == "this_month":
        return today.replace(day=1), today
    if preset == "last_month":
        first_this_month = today.replace(day=1)
        last_prev_month = first_this_month - timedelta(days=1)
        return last_prev_month.replace(day=1), last_prev_month
    if preset == "ytd":
        return date(today.year, 1, 1), today
    # Default: trailing 14 days including today
    return today - timedelta(days=13), today


class TransactionView(BaseModel):
    """Display-ready transaction DTO for templates, JSON, and emails."""

    id: int
    date: date
    account_id: int
    account_name: str
    display_name: str
    raw_name: str
    category: str
    category_label: str
    has_override: bool
    amount_cents: int
    currency: str
    is_excluded: bool
    pending: bool


class CategoryBreakdownItem(BaseModel):
    """Per-category spending summary with comparison against prior period and 3M average."""

    category: str
    label: str
    amount_cents: int
    previous_amount_cents: int
    delta_cents: int
    delta_pct: Decimal | None
    avg_3m_amount_cents: int = 0
    delta_vs_3m_cents: int = 0
    delta_vs_3m_pct: Decimal | None = None
    share_pct: Decimal
    transaction_count: int


class DailySpendPoint(BaseModel):
    """Daily net spending total for time-series charting."""

    date: date
    amount_cents: int


class MerchantSummary(BaseModel):
    """Aggregated spend for a single merchant."""

    merchant: str
    amount_cents: int
    transaction_count: int


class SpendingReport(BaseModel):
    """Complete spending report for an inclusive date window."""

    period_start: date
    period_end: date
    previous_start: date
    previous_end: date
    total_spend_cents: int
    previous_spend_cents: int
    delta_cents: int
    delta_pct: Decimal | None
    avg_3m_spend_cents: int = 0
    delta_vs_3m_cents: int = 0
    delta_vs_3m_pct: Decimal | None = None
    income_cents: int = 0
    previous_income_cents: int = 0
    income_delta_cents: int = 0
    income_avg_3m_cents: int = 0
    net_cash_flow_cents: int = 0
    daily_average_cents: int
    transaction_count: int
    largest_expense: TransactionView | None
    categories: list[CategoryBreakdownItem]
    daily_series: list[DailySpendPoint]
    top_merchants: list[MerchantSummary]
    top_transactions: list[TransactionView]


def _to_tx_view(tx: Transaction) -> TransactionView:
    cat = tx.effective_category
    return TransactionView(
        id=tx.id,
        date=tx.date,
        account_id=tx.account_id,
        account_name=tx.account.name,
        display_name=tx.display_name,
        raw_name=tx.name,
        category=cat,
        category_label=category_label(cat),
        has_override=tx.override_category is not None,
        amount_cents=tx.amount_cents,
        currency=tx.currency,
        is_excluded=tx.is_excluded,
        pending=tx.pending,
    )


class ReportingService:
    """Computes exact spending analytics from SQLAlchemy transactions."""

    def build_spending_report(
        self,
        session: Session,
        period_start: date,
        period_end: date,
        *,
        account_id: int | None = None,
    ) -> SpendingReport:
        """Build a detailed spending report for [period_start, period_end] inclusive."""
        num_days = (period_end - period_start).days + 1
        previous_end = period_start - timedelta(days=1)
        previous_start = previous_end - timedelta(days=num_days - 1)

        current_txs = self._fetch_spending_transactions(
            session, period_start, period_end, account_id=account_id
        )
        previous_txs = self._fetch_spending_transactions(
            session, previous_start, previous_end, account_id=account_id
        )

        # 3-month (90-day) lookback window ending immediately before period_start
        lookback_90_start = previous_end - timedelta(days=89)
        lookback_txs = self._fetch_spending_transactions(
            session, lookback_90_start, previous_end, account_id=account_id
        )
        earliest_prior_date = self._fetch_earliest_tx_date(
            session, previous_end, account_id=account_id
        )
        if earliest_prior_date is not None:
            eff_start = max(lookback_90_start, earliest_prior_date)
            covered_days = min(90, max((previous_end - eff_start).days + 1, num_days))
        else:
            covered_days = 90

        # Income aggregates
        income_cents = self._fetch_income_cents(
            session, period_start, period_end, account_id=account_id
        )
        previous_income_cents = self._fetch_income_cents(
            session, previous_start, previous_end, account_id=account_id
        )
        lookback_income_cents = self._fetch_income_cents(
            session, lookback_90_start, previous_end, account_id=account_id
        )
        earliest_income_date = self._fetch_earliest_income_date(
            session, previous_end, account_id=account_id
        )
        if earliest_income_date is not None:
            inc_eff_start = max(lookback_90_start, earliest_income_date)
            income_covered_days = min(90, max((previous_end - inc_eff_start).days + 1, num_days))
        else:
            income_covered_days = 90
        income_avg_3m_cents = (
            _normalize_to_period(lookback_income_cents, num_days, income_covered_days)
            if lookback_income_cents != 0
            else 0
        )

        # Aggregate current period
        cat_totals: dict[str, int] = defaultdict(int)
        cat_counts: dict[str, int] = defaultdict(int)
        daily_totals: dict[date, int] = defaultdict(int)
        merchant_totals: dict[str, int] = defaultdict(int)
        merchant_counts: dict[str, int] = defaultdict(int)

        total_spend_cents = 0
        for tx in current_txs:
            cat = tx.effective_category
            cat_totals[cat] += tx.amount_cents
            cat_counts[cat] += 1
            daily_totals[tx.date] += tx.amount_cents
            total_spend_cents += tx.amount_cents
            if tx.amount_cents > 0:
                merchant_totals[tx.display_name] += tx.amount_cents
                merchant_counts[tx.display_name] += 1

        # Aggregate previous period for deltas
        prev_cat_totals: dict[str, int] = defaultdict(int)
        previous_spend_cents = 0
        for tx in previous_txs:
            prev_cat_totals[tx.effective_category] += tx.amount_cents
            previous_spend_cents += tx.amount_cents

        # Aggregate 90-day lookback per category and normalize to period length
        lookback_cat_totals: dict[str, int] = defaultdict(int)
        lookback_spend_total = 0
        for tx in lookback_txs:
            lookback_cat_totals[tx.effective_category] += tx.amount_cents
            lookback_spend_total += tx.amount_cents
        avg_3m_spend_cents = (
            _normalize_to_period(lookback_spend_total, num_days, covered_days)
            if lookback_txs
            else 0
        )

        # Category breakdown sorted by highest net spend
        positive_total_cents = sum(v for v in cat_totals.values() if v > 0)
        all_categories = set(cat_totals.keys())
        categories: list[CategoryBreakdownItem] = []
        for cat in all_categories:
            amt = cat_totals[cat]
            prev_amt = prev_cat_totals.get(cat, 0)
            cat_lookback = lookback_cat_totals.get(cat, 0)
            avg_3m_amt = (
                _normalize_to_period(cat_lookback, num_days, covered_days)
                if cat_lookback != 0
                else 0
            )
            categories.append(
                CategoryBreakdownItem(
                    category=cat,
                    label=category_label(cat),
                    amount_cents=amt,
                    previous_amount_cents=prev_amt,
                    delta_cents=amt - prev_amt,
                    delta_pct=_calc_delta_pct(amt, prev_amt),
                    avg_3m_amount_cents=avg_3m_amt,
                    delta_vs_3m_cents=amt - avg_3m_amt,
                    delta_vs_3m_pct=_calc_delta_pct(amt, avg_3m_amt),
                    share_pct=_calc_pct(amt, positive_total_cents) if amt > 0 else Decimal("0.0"),
                    transaction_count=cat_counts[cat],
                )
            )
        categories.sort(key=lambda item: item.amount_cents, reverse=True)

        # Complete daily series with zero-filled days
        daily_series: list[DailySpendPoint] = []
        cursor = period_start
        while cursor <= period_end:
            daily_series.append(
                DailySpendPoint(date=cursor, amount_cents=daily_totals.get(cursor, 0))
            )
            cursor += timedelta(days=1)

        # Top merchants
        top_merchants = [
            MerchantSummary(
                merchant=name,
                amount_cents=amt,
                transaction_count=merchant_counts[name],
            )
            for name, amt in sorted(merchant_totals.items(), key=lambda kv: kv[1], reverse=True)[:8]
        ]

        # Top individual expense transactions
        positive_views = sorted(
            (_to_tx_view(tx) for tx in current_txs if tx.amount_cents > 0),
            key=lambda v: v.amount_cents,
            reverse=True,
        )
        largest_expense = positive_views[0] if positive_views else None
        daily_avg = int(
            (Decimal(total_spend_cents) / Decimal(max(num_days, 1))).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )

        return SpendingReport(
            period_start=period_start,
            period_end=period_end,
            previous_start=previous_start,
            previous_end=previous_end,
            total_spend_cents=total_spend_cents,
            previous_spend_cents=previous_spend_cents,
            delta_cents=total_spend_cents - previous_spend_cents,
            delta_pct=_calc_delta_pct(total_spend_cents, previous_spend_cents),
            avg_3m_spend_cents=avg_3m_spend_cents,
            delta_vs_3m_cents=total_spend_cents - avg_3m_spend_cents,
            delta_vs_3m_pct=_calc_delta_pct(total_spend_cents, avg_3m_spend_cents),
            income_cents=income_cents,
            previous_income_cents=previous_income_cents,
            income_delta_cents=income_cents - previous_income_cents,
            income_avg_3m_cents=income_avg_3m_cents,
            net_cash_flow_cents=income_cents - total_spend_cents,
            daily_average_cents=daily_avg,
            transaction_count=len(current_txs),
            largest_expense=largest_expense,
            categories=categories,
            daily_series=daily_series,
            top_merchants=top_merchants,
            top_transactions=positive_views[:5],
        )

    def list_transactions(
        self,
        session: Session,
        *,
        period_start: date | None = None,
        period_end: date | None = None,
        category: str | None = None,
        account_id: int | None = None,
        search: str | None = None,
        include_excluded: bool = True,
        limit: int = 500,
    ) -> list[TransactionView]:
        """Query transactions with flexible filtering for the explorer and CSV export."""
        stmt = (
            select(Transaction)
            .options(joinedload(Transaction.account))
            .order_by(Transaction.date.desc(), Transaction.id.desc())
        )
        if period_start is not None:
            stmt = stmt.where(Transaction.date >= period_start)
        if period_end is not None:
            stmt = stmt.where(Transaction.date <= period_end)
        if account_id is not None:
            stmt = stmt.where(Transaction.account_id == account_id)
        if not include_excluded:
            stmt = stmt.where(Transaction.is_excluded.is_(False))
        if search:
            pattern = f"%{search.strip()}%"
            stmt = stmt.where(
                or_(Transaction.name.ilike(pattern), Transaction.merchant_name.ilike(pattern))
            )
        if category:
            stmt = stmt.where(
                or_(
                    Transaction.override_category == category,
                    (
                        Transaction.override_category.is_(None)
                        & (Transaction.plaid_category_primary == category)
                    ),
                )
            )
        stmt = stmt.limit(limit)
        rows = list(session.scalars(stmt))
        return [_to_tx_view(tx) for tx in rows]

    def list_accounts(self, session: Session) -> list[Account]:
        """List all known accounts ordered by name."""
        return list(session.scalars(select(Account).order_by(Account.name)))

    def _fetch_spending_transactions(
        self,
        session: Session,
        start: date,
        end: date,
        *,
        account_id: int | None = None,
    ) -> list[Transaction]:
        stmt = (
            select(Transaction)
            .options(joinedload(Transaction.account))
            .where(
                Transaction.date >= start,
                Transaction.date <= end,
                Transaction.is_excluded.is_(False),
                or_(
                    Transaction.override_category.is_(None),
                    Transaction.override_category != "INCOME",
                ),
            )
        )
        if account_id is not None:
            stmt = stmt.where(Transaction.account_id == account_id)
        rows = list(session.scalars(stmt))
        return [tx for tx in rows if tx.effective_category != "INCOME"]

    def _fetch_income_cents(
        self,
        session: Session,
        start: date,
        end: date,
        *,
        account_id: int | None = None,
    ) -> int:
        # Respect manual exclusion only when the user explicitly overrode the category;
        # default Plaid INCOME rows are auto-marked is_excluded=True to keep them out of spending.
        stmt = select(Transaction.amount_cents).where(
            Transaction.date >= start,
            Transaction.date <= end,
            or_(
                (Transaction.override_category == "INCOME") & Transaction.is_excluded.is_(False),
                Transaction.override_category.is_(None)
                & (Transaction.plaid_category_primary == "INCOME"),
            ),
        )
        if account_id is not None:
            stmt = stmt.where(Transaction.account_id == account_id)
        return sum(-amt for amt in session.scalars(stmt))

    def _fetch_earliest_tx_date(
        self,
        session: Session,
        before_or_on: date,
        *,
        account_id: int | None = None,
    ) -> date | None:
        stmt = (
            select(Transaction.date)
            .where(
                Transaction.date <= before_or_on,
                Transaction.is_excluded.is_(False),
                or_(
                    Transaction.override_category.is_(None),
                    Transaction.override_category != "INCOME",
                ),
            )
            .order_by(Transaction.date.asc())
            .limit(1)
        )
        if account_id is not None:
            stmt = stmt.where(Transaction.account_id == account_id)
        return session.scalar(stmt)

    def _fetch_earliest_income_date(
        self,
        session: Session,
        before_or_on: date,
        *,
        account_id: int | None = None,
    ) -> date | None:
        stmt = (
            select(Transaction.date)
            .where(
                Transaction.date <= before_or_on,
                or_(
                    (Transaction.override_category == "INCOME")
                    & Transaction.is_excluded.is_(False),
                    Transaction.override_category.is_(None)
                    & (Transaction.plaid_category_primary == "INCOME"),
                ),
            )
            .order_by(Transaction.date.asc())
            .limit(1)
        )
        if account_id is not None:
            stmt = stmt.where(Transaction.account_id == account_id)
        return session.scalar(stmt)
