"""Tests for categorization rules, transfer exclusion, and incremental Plaid sync."""

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from finance_tracker.db.models import CategoryRule, InvestmentHolding, PlaidItem, Transaction
from finance_tracker.integrations.plaid_client import (
    PlaidAccountDTO,
    PlaidHoldingDTO,
    PlaidSyncBatch,
    PlaidTransactionDTO,
)
from finance_tracker.security import TokenCipher
from finance_tracker.services.categorization import (
    apply_category_rules,
    should_exclude_by_default,
)
from finance_tracker.services.sync import SyncService
from tests.conftest import FakeFinanceProvider


def test_default_exclusion_rules() -> None:
    assert should_exclude_by_default("TRANSFER_OUT", "TRANSFER_OUT_INTERNAL_ACCOUNT_TRANSFER")
    assert should_exclude_by_default("TRANSFER_IN", "TRANSFER_IN_DEPOSIT")
    assert should_exclude_by_default("INCOME", "INCOME_WAGES")
    assert should_exclude_by_default("LOAN_PAYMENTS", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT")
    assert not should_exclude_by_default("FOOD_AND_DRINK", "FOOD_AND_DRINK_COFFEE")
    assert not should_exclude_by_default("GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_ONLINE")


def test_category_rule_priority_matching() -> None:
    rules = [
        CategoryRule(
            id=1,
            match_pattern="amazon",
            target_category="GENERAL_MERCHANDISE",
            mark_excluded=False,
            priority=100,
        ),
        CategoryRule(
            id=2,
            match_pattern="amazon prime",
            target_category="SUBSCRIPTIONS",
            mark_excluded=False,
            priority=10,
        ),
    ]
    cat, excl = apply_category_rules("AMAZON PRIME CA", rules)
    assert cat == "SUBSCRIPTIONS"
    assert excl is False


def test_incremental_sync_pagination_pending_and_override_preservation(
    db_session: Session, cipher: TokenCipher
) -> None:
    item = PlaidItem(
        plaid_item_id="item_1",
        institution_name="Wealthsimple",
        encrypted_access_token=cipher.encrypt("tok_1"),
        status="active",
    )
    db_session.add(item)
    db_session.add(
        CategoryRule(
            match_pattern="loblaws",
            target_category="GROCERIES",
            mark_excluded=False,
            priority=50,
        )
    )
    db_session.commit()

    acct = PlaidAccountDTO(
        plaid_account_id="acct_ws_cash",
        name="Wealthsimple Cash",
        type="depository",
        subtype="checking",
        mask="1111",
        currency="CAD",
        current_balance_cents=250000,
    )
    page1 = PlaidSyncBatch(
        accounts=[acct],
        added=[
            PlaidTransactionDTO(
                plaid_transaction_id="tx_pending_1",
                plaid_account_id="acct_ws_cash",
                date=date(2026, 12, 20),
                name="LOBLAWS #1042",
                merchant_name="Loblaws",
                amount_cents=9500,
                primary_category="FOOD_AND_DRINK",
                detailed_category="FOOD_AND_DRINK_GROCERIES",
                pending=True,
            ),
            PlaidTransactionDTO(
                plaid_transaction_id="tx_transfer_1",
                plaid_account_id="acct_ws_cash",
                date=date(2026, 12, 21),
                name="TRANSFER TO TFSA",
                amount_cents=50000,
                primary_category="TRANSFER_OUT",
                detailed_category="TRANSFER_OUT_INVESTMENT_AND_RETIREMENT_FUNDS",
            ),
        ],
        next_cursor="cursor_1",
        has_more=True,
    )
    page2 = PlaidSyncBatch(
        accounts=[acct],
        added=[
            PlaidTransactionDTO(
                plaid_transaction_id="tx_posted_1",
                plaid_account_id="acct_ws_cash",
                date=date(2026, 12, 21),
                name="LOBLAWS #1042",
                merchant_name="Loblaws",
                amount_cents=9500,
                primary_category="FOOD_AND_DRINK",
                detailed_category="FOOD_AND_DRINK_GROCERIES",
                pending=False,
                pending_transaction_id="tx_pending_1",
            ),
            PlaidTransactionDTO(
                plaid_transaction_id="tx_to_remove",
                plaid_account_id="acct_ws_cash",
                date=date(2026, 12, 22),
                name="TEMP AUTH",
                amount_cents=100,
                primary_category="OTHER",
                detailed_category="OTHER",
            ),
        ],
        next_cursor="cursor_2",
        has_more=False,
    )
    provider = FakeFinanceProvider(batches=[page1, page2])
    provider.holdings_response = (
        [
            PlaidAccountDTO(
                plaid_account_id="acct_tfsa",
                name="Wealthsimple TFSA",
                type="investment",
                subtype="tfsa",
                currency="CAD",
                current_balance_cents=1000000,
            )
        ],
        [
            PlaidHoldingDTO(
                plaid_account_id="acct_tfsa",
                security_id="sec_xeqt",
                security_name="iShares Core Equity ETF",
                ticker_symbol="XEQT",
                quantity=Decimal("300.5"),
                institution_value_cents=1000000,
                cost_basis_cents=850000,
                currency="CAD",
                as_of_date=date(2026, 12, 27),
            )
        ],
    )

    service = SyncService(provider=provider, cipher=cipher, enable_investments=True)
    summary = service.sync_all(db_session)

    assert summary.items_synced == 1
    assert summary.added == 4
    assert summary.holdings_synced == 1
    assert provider.cursors_seen == [None, "cursor_1"]
    assert item.transactions_cursor == "cursor_2"

    txs = {t.plaid_transaction_id: t for t in db_session.scalars(select(Transaction))}
    # Pending transaction was removed when posted arrived
    assert "tx_pending_1" not in txs
    assert "tx_posted_1" in txs
    assert txs["tx_posted_1"].override_category == "GROCERIES"
    assert txs["tx_transfer_1"].is_excluded is True

    # Manually override tx_posted_1 and ensure subsequent modification preserves override
    txs["tx_posted_1"].override_category = "HOME_IMPROVEMENT"
    db_session.commit()

    page3 = PlaidSyncBatch(
        accounts=[acct],
        modified=[
            PlaidTransactionDTO(
                plaid_transaction_id="tx_posted_1",
                plaid_account_id="acct_ws_cash",
                date=date(2026, 12, 21),
                name="LOBLAWS #1042 UPDATED",
                merchant_name="Loblaws",
                amount_cents=9800,
                primary_category="FOOD_AND_DRINK",
                detailed_category="FOOD_AND_DRINK_GROCERIES",
            )
        ],
        removed_ids=["tx_to_remove"],
        next_cursor="cursor_3",
        has_more=False,
    )
    service2 = SyncService(
        provider=FakeFinanceProvider(batches=[page3]),
        cipher=cipher,
        enable_investments=False,
    )
    summary2 = service2.sync_all(db_session)
    assert summary2.modified == 1
    assert summary2.removed == 1

    refreshed = db_session.scalar(
        select(Transaction).where(Transaction.plaid_transaction_id == "tx_posted_1")
    )
    assert refreshed is not None
    assert refreshed.amount_cents == 9800
    assert refreshed.override_category == "HOME_IMPROVEMENT"
    assert len(list(db_session.scalars(select(InvestmentHolding)))) == 1


def test_sync_skips_and_marks_demo_item(db_session: Session, cipher: TokenCipher) -> None:
    demo = PlaidItem(
        plaid_item_id="demo_wealthsimple_item",
        institution_name="Wealthsimple (Demo)",
        encrypted_access_token=cipher.encrypt("demo-access-token"),
        status="active",
    )
    legacy_demo = PlaidItem(
        plaid_item_id="other_demo_id",
        institution_name="Demo Copy",
        encrypted_access_token=cipher.encrypt("demo-access-token"),
        status="active",
    )
    db_session.add_all([demo, legacy_demo])
    db_session.commit()

    provider = FakeFinanceProvider()
    service = SyncService(provider=provider, cipher=cipher)
    summary = service.sync_all(db_session)

    assert summary.items_synced == 0
    assert provider.cursors_seen == []
    db_session.refresh(legacy_demo)
    assert legacy_demo.status == "demo"
