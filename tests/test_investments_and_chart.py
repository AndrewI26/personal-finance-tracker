"""Tests for TFSA/FHSA classification, history reconstruction, and PNG chart rendering."""

from datetime import date
from decimal import Decimal

from sqlalchemy.orm import Session

from finance_tracker.db.models import (
    Account,
    InvestmentHolding,
    InvestmentTransaction,
    PlaidItem,
    SecurityPricePoint,
)
from finance_tracker.security import TokenCipher
from finance_tracker.services.chart_renderer import render_tfsa_fhsa_chart_png
from finance_tracker.services.investments import (
    InvestmentAnalyticsService,
    classify_registered_account,
)


def test_classify_registered_account_handles_wealthsimple_fhsa() -> None:
    tfsa = Account(
        plaid_item_id=1,
        plaid_account_id="a1",
        name="TFSA",
        official_name="TFSA",
        type="investment",
        subtype="tfsa",
    )
    fhsa = Account(
        plaid_item_id=1,
        plaid_account_id="a2",
        name="Self-directed FHSA",
        official_name="Self-directed FHSA",
        type="investment",
        subtype="brokerage",
    )
    cash = Account(
        plaid_item_id=1,
        plaid_account_id="a3",
        name="Savings",
        official_name="Cash",
        type="depository",
        subtype="checking",
    )
    assert classify_registered_account(tfsa) == "TFSA"
    assert classify_registered_account(fhsa) == "FHSA"
    assert classify_registered_account(cash) is None


def test_tfsa_fhsa_reconstruction_ignores_dividend_record_qty_and_renders_png(
    db_session: Session, cipher: TokenCipher
) -> None:
    item = PlaidItem(
        plaid_item_id="i_inv",
        institution_name="Wealthsimple",
        encrypted_access_token=cipher.encrypt("tok"),
        status="active",
    )
    db_session.add(item)
    db_session.flush()

    tfsa = Account(
        plaid_item_id=item.id,
        plaid_account_id="a_tfsa",
        name="TFSA",
        official_name="TFSA",
        type="investment",
        subtype="tfsa",
        currency="CAD",
        current_balance_cents=440000,
    )
    fhsa = Account(
        plaid_item_id=item.id,
        plaid_account_id="a_fhsa",
        name="Self-directed FHSA",
        official_name="Self-directed FHSA",
        type="investment",
        subtype="brokerage",
        currency="CAD",
        current_balance_cents=310000,
    )
    db_session.add_all([tfsa, fhsa])
    db_session.flush()

    # Current holdings: 100 XEQT @ $44 = $4,400; 100 XBAL @ $31 = $3,100
    today = date(2026, 12, 27)
    db_session.add_all(
        [
            InvestmentHolding(
                account_id=tfsa.id,
                security_id="sec_xeqt",
                security_name="iShares Core Equity ETF",
                ticker_symbol="XEQT",
                quantity="100",
                institution_value_cents=440000,
                cost_basis_cents=380000,
                currency="CAD",
                as_of_date=today,
            ),
            InvestmentHolding(
                account_id=fhsa.id,
                security_id="sec_xbal",
                security_name="iShares Core Balanced ETF",
                ticker_symbol="XBAL",
                quantity="100",
                institution_value_cents=310000,
                cost_basis_cents=290000,
                currency="CAD",
                as_of_date=today,
            ),
        ]
    )

    # Buy 20 XEQT on 2026-12-15 (so before Dec 15 user held 80 XEQT, NOT affected by cash dividend!)
    db_session.add_all(
        [
            InvestmentTransaction(
                account_id=tfsa.id,
                plaid_investment_transaction_id="it_buy_1",
                security_id="sec_xeqt",
                ticker_symbol="XEQT",
                date=date(2026, 12, 15),
                name="Buy XEQT",
                type="buy",
                subtype="buy",
                quantity="20",
                amount_cents=84000,
                price_cents=4200,
                currency="CAD",
            ),
            # Cash dividend carries record-date quantity=80; must NOT subtract when walking back
            InvestmentTransaction(
                account_id=tfsa.id,
                plaid_investment_transaction_id="it_div_1",
                security_id="sec_xeqt",
                ticker_symbol="XEQT",
                date=date(2026, 12, 20),
                name="Dividend XEQT",
                type="cash",
                subtype="dividend",
                quantity="80",
                amount_cents=-2000,
                price_cents=0,
                currency="CAD",
            ),
        ]
    )

    # Cached daily prices
    db_session.add_all(
        [
            SecurityPricePoint(
                ticker_symbol="XEQT", price_date=date(2026, 12, 1), close_price_cents=4000
            ),
            SecurityPricePoint(
                ticker_symbol="XEQT", price_date=date(2026, 12, 15), close_price_cents=4200
            ),
            SecurityPricePoint(
                ticker_symbol="XEQT", price_date=date(2026, 12, 26), close_price_cents=4400
            ),
            SecurityPricePoint(
                ticker_symbol="XBAL", price_date=date(2026, 12, 1), close_price_cents=3000
            ),
            SecurityPricePoint(
                ticker_symbol="XBAL", price_date=date(2026, 12, 26), close_price_cents=3100
            ),
        ]
    )
    db_session.commit()

    service = InvestmentAnalyticsService(allow_network_prices=False)
    report = service.build_tfsa_fhsa_summary(db_session, date(2026, 12, 13), date(2026, 12, 26))

    assert report.has_accounts is True
    assert report.total_market_value_cents == 750000
    assert report.total_cost_basis_cents == 670000
    assert report.total_unrealized_gain_cents == 80000
    assert report.total_unrealized_gain_pct == Decimal("11.9")
    assert [a.account_type for a in report.accounts] == ["TFSA", "FHSA"]

    by_date = {p.date: p for p in report.history}
    # On Dec 13 (before Dec 15 buy): 80 * $40 = $3,200 TFSA; 100 * $30 = $3,000 FHSA
    assert by_date[date(2026, 12, 13)].tfsa_cents == 320000
    assert by_date[date(2026, 12, 13)].fhsa_cents == 300000
    # On Dec 26: 100 * $44 = $4,400 TFSA; 100 * $31 = $3,100 FHSA
    assert by_date[date(2026, 12, 26)].tfsa_cents == 440000
    assert by_date[date(2026, 12, 26)].fhsa_cents == 310000

    period_labels = [p.label for p in report.combined_periods]
    assert period_labels == ["This period", "1M", "3M", "YTD", "1Y"]
    this_p = report.combined_periods[0]
    assert this_p.change_cents == 130000  # 7500 - 6200
    assert this_p.net_contributions_cents == 84000  # Dec 15 buy
    assert this_p.market_gain_cents == 46000  # 1300 - 840

    png_bytes = render_tfsa_fhsa_chart_png(report, date(2026, 12, 13), date(2026, 12, 26))
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png_bytes) > 5000
