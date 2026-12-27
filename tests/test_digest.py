"""Tests for bi-weekly email digest rendering, income, TFSA/FHSA chart, and idempotency."""

from datetime import date

from sqlalchemy.orm import Session

from finance_tracker.config import Settings
from finance_tracker.db.models import Account, InvestmentHolding, PlaidItem, Transaction
from finance_tracker.security import TokenCipher
from finance_tracker.services.digest import DigestService
from finance_tracker.services.investments import InvestmentAnalyticsService
from finance_tracker.services.reporting import ReportingService
from tests.conftest import FakeEmailSender


def test_digest_dry_run_cid_chart_and_idempotency(
    db_session: Session,
    test_settings: Settings,
    cipher: TokenCipher,
    fake_email: FakeEmailSender,
) -> None:
    item = PlaidItem(
        plaid_item_id="i_dig",
        institution_name="Wealthsimple",
        encrypted_access_token=cipher.encrypt("tok"),
        status="active",
    )
    db_session.add(item)
    db_session.flush()
    acct = Account(
        plaid_item_id=item.id,
        plaid_account_id="a_dig",
        name="WS Cash",
        type="depository",
        subtype="checking",
        currency="CAD",
        current_balance_cents=100000,
    )
    tfsa = Account(
        plaid_item_id=item.id,
        plaid_account_id="a_tfsa_dig",
        name="TFSA",
        official_name="TFSA",
        type="investment",
        subtype="tfsa",
        currency="CAD",
        current_balance_cents=500000,
    )
    fhsa = Account(
        plaid_item_id=item.id,
        plaid_account_id="a_fhsa_dig",
        name="Self-directed FHSA",
        official_name="Self-directed FHSA",
        type="investment",
        subtype="brokerage",
        currency="CAD",
        current_balance_cents=250000,
    )
    db_session.add_all([acct, tfsa, fhsa])
    db_session.flush()
    db_session.add_all(
        [
            Transaction(
                account_id=acct.id,
                plaid_transaction_id="d1",
                date=date(2026, 12, 20),
                name="No Frills",
                merchant_name="No Frills",
                amount_cents=8450,
                plaid_category_primary="GROCERIES",
                plaid_category_detailed="GROCERIES",
            ),
            Transaction(
                account_id=acct.id,
                plaid_transaction_id="d_inc",
                date=date(2026, 12, 18),
                name="Payroll",
                merchant_name="Employer",
                amount_cents=-120000,
                plaid_category_primary="INCOME",
                plaid_category_detailed="INCOME_WAGES",
                is_excluded=True,
            ),
            InvestmentHolding(
                account_id=tfsa.id,
                security_id="sec_xeqt",
                security_name="iShares Core Equity ETF",
                ticker_symbol="XEQT",
                quantity="100",
                institution_value_cents=500000,
                cost_basis_cents=450000,
                currency="CAD",
                as_of_date=date(2026, 12, 26),
            ),
            InvestmentHolding(
                account_id=fhsa.id,
                security_id="sec_xbal",
                security_name="iShares Core Balanced ETF",
                ticker_symbol="XBAL",
                quantity="80",
                institution_value_cents=250000,
                cost_basis_cents=230000,
                currency="CAD",
                as_of_date=date(2026, 12, 26),
            ),
        ]
    )
    db_session.commit()

    service = DigestService(
        settings=test_settings,
        reporting=ReportingService(),
        email_sender=fake_email,
        investment_analytics=InvestmentAnalyticsService(allow_network_prices=False),
    )

    # 1. Dry run embeds data URI chart and includes income, 3M avg, and TFSA/FHSA
    dry = service.send_biweekly_digest(
        db_session, date(2026, 12, 13), date(2026, 12, 26), dry_run=True
    )
    assert dry.sent is False
    assert dry.skipped_reason == "dry_run"
    assert "$84.50" in dry.html_body
    assert "$1,200.00" in dry.html_body
    assert "vs. 3M avg" in dry.html_body
    assert "TFSA &amp; FHSA portfolio" in dry.html_body
    assert "XEQT" in dry.html_body
    assert "XBAL" in dry.html_body
    assert "data:image/png;base64," in dry.html_body
    assert "Groceries" in dry.text_body
    assert "TFSA & FHSA PORTFOLIO" in dry.text_body
    assert len(fake_email.sent_messages) == 0

    # 2. Real send attaches inline PNG with cid:tfsa_fhsa_chart
    first = service.send_biweekly_digest(db_session, date(2026, 12, 13), date(2026, 12, 26))
    assert first.sent is True
    assert len(fake_email.sent_messages) == 1
    sent_msg = fake_email.sent_messages[0]
    assert "cid:tfsa_fhsa_chart" in sent_msg.html_body
    assert len(sent_msg.inline_images) == 2
    assert {i.content_id for i in sent_msg.inline_images} == {"tfsa_fhsa_chart", "category_pie"}
    assert "cid:category_pie" in sent_msg.html_body
    assert sent_msg.inline_images[0].content_bytes[:8] == b"\x89PNG\r\n\x1a\n"

    # 3. Duplicate send for the exact same window is skipped
    second = service.send_biweekly_digest(db_session, date(2026, 12, 13), date(2026, 12, 26))
    assert second.sent is False
    assert second.skipped_reason == "already_sent"
    assert len(fake_email.sent_messages) == 1

    # 4. Force resend succeeds
    forced = service.send_biweekly_digest(
        db_session, date(2026, 12, 13), date(2026, 12, 26), force=True
    )
    assert forced.sent is True
    assert len(fake_email.sent_messages) == 2
