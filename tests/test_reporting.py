"""Tests for bi-weekly spending reports, refund netting, and period comparisons."""

from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from finance_tracker.db.models import Account, PlaidItem, Transaction
from finance_tracker.security import TokenCipher
from finance_tracker.services.reporting import (
    ReportingService,
    get_active_biweekly_window,
    get_completed_biweekly_window,
)


def _seed_sample(session: Session, cipher: TokenCipher) -> Account:
    item = PlaidItem(
        plaid_item_id="i_rep",
        institution_name="Wealthsimple",
        encrypted_access_token=cipher.encrypt("tok"),
        status="active",
    )
    session.add(item)
    session.flush()
    acct = Account(
        plaid_item_id=item.id,
        plaid_account_id="a_rep",
        name="WS Visa",
        type="credit",
        subtype="credit card",
        currency="CAD",
        current_balance_cents=0,
    )
    session.add(acct)
    session.flush()
    return acct


def test_biweekly_windows() -> None:
    anchor = date(2026, 12, 27)
    assert get_completed_biweekly_window(anchor, date(2026, 12, 27)) == (
        date(2026, 12, 13),
        date(2026, 12, 26),
    )
    assert get_active_biweekly_window(anchor, date(2026, 12, 29)) == (
        date(2026, 12, 27),
        date(2027, 1, 9),
    )


def test_spending_report_aggregates_and_nets_refunds(
    db_session: Session, cipher: TokenCipher
) -> None:
    acct = _seed_sample(db_session, cipher)
    txs = [
        # Current 14-day period: 2026-12-13 .. 2026-12-26
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="r1",
            date=date(2026, 12, 14),
            name="Loblaws",
            merchant_name="Loblaws",
            amount_cents=10000,
            plaid_category_primary="GROCERIES",
            plaid_category_detailed="GROCERIES",
        ),
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="r2",
            date=date(2026, 12, 15),
            name="Amazon",
            merchant_name="Amazon",
            amount_cents=6000,
            plaid_category_primary="GENERAL_MERCHANDISE",
            plaid_category_detailed="GENERAL_MERCHANDISE",
        ),
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="r3",
            date=date(2026, 12, 16),
            name="Amazon Refund",
            merchant_name="Amazon",
            amount_cents=-2000,
            plaid_category_primary="GENERAL_MERCHANDISE",
            plaid_category_detailed="GENERAL_MERCHANDISE",
        ),
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="r4",
            date=date(2026, 12, 17),
            name="Internal Transfer",
            amount_cents=50000,
            plaid_category_primary="TRANSFER_OUT",
            plaid_category_detailed="TRANSFER_OUT",
            is_excluded=True,
        ),
        # Prior 14-day period: 2026-11-29 .. 2026-12-12
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="p1",
            date=date(2026, 12, 1),
            name="Loblaws",
            merchant_name="Loblaws",
            amount_cents=10000,
            plaid_category_primary="GROCERIES",
            plaid_category_detailed="GROCERIES",
        ),
    ]
    db_session.add_all(txs)
    db_session.commit()

    report = ReportingService().build_spending_report(
        db_session, date(2026, 12, 13), date(2026, 12, 26)
    )
    # 100.00 + 60.00 - 20.00 = 140.00 (500.00 transfer excluded)
    assert report.total_spend_cents == 14000
    assert report.previous_spend_cents == 10000
    assert report.delta_cents == 4000
    assert report.delta_pct == Decimal("40.0")
    assert report.transaction_count == 3
    assert len(report.daily_series) == 14
    assert report.largest_expense is not None
    assert report.largest_expense.amount_cents == 10000
    cats = {c.category: c for c in report.categories}
    assert cats["GENERAL_MERCHANDISE"].amount_cents == 4000
    assert cats["GROCERIES"].amount_cents == 10000


def test_income_and_3_month_category_averages(db_session: Session, cipher: TokenCipher) -> None:
    acct = _seed_sample(db_session, cipher)
    txs = [
        # Current 14-day period: 2026-12-13 .. 2026-12-26
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="cur_groc",
            date=date(2026, 12, 18),
            name="Loblaws",
            amount_cents=18000,
            plaid_category_primary="GROCERIES",
            plaid_category_detailed="GROCERIES",
        ),
        # Manual override to INCOME with is_excluded=False must count as income, not spending!
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="cur_inc_manual",
            date=date(2026, 12, 15),
            name="Freelance Invoice",
            amount_cents=-150000,
            plaid_category_primary="TRANSFER_IN",
            plaid_category_detailed="TRANSFER_IN",
            override_category="INCOME",
            is_excluded=False,
        ),
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="cur_inc_plaid",
            date=date(2026, 12, 20),
            name="Interest",
            amount_cents=-2500,
            plaid_category_primary="INCOME",
            plaid_category_detailed="INCOME_INTEREST_EARNED",
            is_excluded=True,
        ),
        # 90-day lookback: 2026-09-14 .. 2026-12-12 (spread across full 90 days)
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="hist_groc_1",
            date=date(2026, 9, 14),
            name="Loblaws",
            amount_cents=30000,
            plaid_category_primary="GROCERIES",
            plaid_category_detailed="GROCERIES",
        ),
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="hist_groc_2",
            date=date(2026, 10, 28),
            name="Loblaws",
            amount_cents=30000,
            plaid_category_primary="GROCERIES",
            plaid_category_detailed="GROCERIES",
        ),
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="hist_groc_3",
            date=date(2026, 12, 1),
            name="Loblaws",
            amount_cents=30000,
            plaid_category_primary="GROCERIES",
            plaid_category_detailed="GROCERIES",
        ),
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="hist_inc_1",
            date=date(2026, 9, 14),
            name="Payroll",
            amount_cents=-45000,
            plaid_category_primary="INCOME",
            plaid_category_detailed="INCOME_WAGES",
            is_excluded=True,
        ),
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="hist_inc_2",
            date=date(2026, 12, 1),
            name="Payroll",
            amount_cents=-45000,
            plaid_category_primary="INCOME",
            plaid_category_detailed="INCOME_WAGES",
            is_excluded=True,
        ),
    ]
    db_session.add_all(txs)
    db_session.commit()

    report = ReportingService().build_spending_report(
        db_session, date(2026, 12, 13), date(2026, 12, 26)
    )
    assert report.total_spend_cents == 18000
    assert report.income_cents == 152500
    assert report.net_cash_flow_cents == 134500
    # 90000 cents over 90 days normalized to 14 days = 14000 cents
    assert report.avg_3m_spend_cents == 14000
    assert report.delta_vs_3m_cents == 4000
    assert report.income_avg_3m_cents == 14000
    groc = {c.category: c for c in report.categories}["GROCERIES"]
    assert groc.avg_3m_amount_cents == 14000
    assert groc.delta_vs_3m_cents == 4000
