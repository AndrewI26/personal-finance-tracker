"""Incremental Plaid transaction and optional investment holding synchronization."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from plaid.core.api_error import ApiError
from pydantic import BaseModel
from sqlalchemy import CursorResult, delete, select
from sqlalchemy.orm import Session

from finance_tracker.db.models import (
    Account,
    CategoryRule,
    InvestmentHolding,
    InvestmentTransaction,
    PlaidItem,
    PortfolioSnapshot,
    Transaction,
)
from finance_tracker.integrations.plaid_client import (
    FinanceProvider,
    PlaidAccountDTO,
    PlaidHoldingDTO,
    PlaidInvestmentTransactionDTO,
    PlaidSyncBatch,
    PlaidTransactionDTO,
    _extract_plaid_error_fields,
    format_plaid_api_error,
)
from finance_tracker.security import TokenCipher
from finance_tracker.services.categorization import (
    apply_category_rules,
    should_exclude_by_default,
)

logger = logging.getLogger(__name__)


class SyncSummary(BaseModel):
    """Aggregate counts produced by a sync run."""

    items_synced: int = 0
    added: int = 0
    modified: int = 0
    removed: int = 0
    holdings_synced: int = 0


class SyncService:
    """Orchestrates cursor-based incremental syncs from a FinanceProvider into SQLite."""

    def __init__(
        self,
        *,
        provider: FinanceProvider,
        cipher: TokenCipher,
        enable_investments: bool = False,
        timezone: str = "America/Toronto",
    ) -> None:
        self._provider = provider
        self._cipher = cipher
        self._enable_investments = enable_investments
        self._timezone = ZoneInfo(timezone)

    def sync_all(self, session: Session) -> SyncSummary:
        """Sync every active non-demo PlaidItem in the database."""
        items = list(
            session.scalars(
                select(PlaidItem).where(
                    PlaidItem.status == "active",
                    PlaidItem.plaid_item_id != "demo_wealthsimple_item",
                )
            )
        )
        summary = SyncSummary()
        for item in items:
            try:
                item_summary = self.sync_item(session, item)
            except Exception:
                session.rollback()
                logger.exception("Failed syncing Plaid item %s", item.plaid_item_id)
                continue
            summary.items_synced += item_summary.items_synced
            summary.added += item_summary.added
            summary.modified += item_summary.modified
            summary.removed += item_summary.removed
            summary.holdings_synced += item_summary.holdings_synced
        return summary

    def sync_item(self, session: Session, item: PlaidItem) -> SyncSummary:
        """Sync a single PlaidItem incrementally without holding DB locks over HTTP."""
        access_token = self._cipher.decrypt(item.encrypted_access_token)
        if item.plaid_item_id == "demo_wealthsimple_item" or access_token == "demo-access-token":
            if item.status != "demo":
                item.status = "demo"
                session.commit()
            logger.info("Skipping Plaid sync for demo item %s", item.plaid_item_id)
            return SyncSummary()

        initial_cursor = item.transactions_cursor
        today = datetime.now(self._timezone).date()

        # 1. Fetch all Plaid pages into memory BEFORE writing to SQLite
        batches: list[PlaidSyncBatch] = []
        cursor = initial_cursor
        has_more = True
        pages = 0
        max_pages = 50
        while has_more and pages < max_pages:
            try:
                batch = self._provider.sync_transactions(access_token=access_token, cursor=cursor)
            except ApiError as exc:
                code, _, _ = _extract_plaid_error_fields(exc)
                if code == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION" and pages > 0:
                    logger.warning(
                        "Transactions mutated during pagination for %s; restarting from cursor.",
                        item.plaid_item_id,
                    )
                    batches.clear()
                    cursor = initial_cursor
                    pages = 0
                    continue
                raise
            batches.append(batch)
            cursor = batch.next_cursor
            has_more = batch.has_more
            pages += 1

        # Optional investments fetch (also outside SQLite write transaction)
        fetched_holdings: tuple[list[PlaidAccountDTO], list[PlaidHoldingDTO]] | None = None
        fetched_inv_txs: list[PlaidInvestmentTransactionDTO] | None = None
        if self._enable_investments:
            fetched_holdings = self._fetch_holdings_safe(item, access_token)
            if fetched_holdings is not None:
                fetched_inv_txs = self._fetch_investment_transactions_safe(
                    item, access_token, today
                )

        # 2. Apply all fetched updates in a single short DB transaction
        rules = list(
            session.scalars(select(CategoryRule).order_by(CategoryRule.priority, CategoryRule.id))
        )
        added_count = 0
        modified_count = 0
        removed_count = 0
        account_map: dict[str, Account] = {acct.plaid_account_id: acct for acct in item.accounts}
        tx_cache: dict[str, Transaction] = {}

        for batch in batches:
            for acct_dto in batch.accounts:
                account = self._upsert_account(session, item, acct_dto, account_map)
                account_map[acct_dto.plaid_account_id] = account

            for tx_dto in batch.added:
                tx_account = account_map.get(tx_dto.plaid_account_id)
                if tx_account is None:
                    logger.warning(
                        "Skipping transaction %s for unknown account %s",
                        tx_dto.plaid_transaction_id,
                        tx_dto.plaid_account_id,
                    )
                    continue
                if self._upsert_transaction(
                    session, tx_account, tx_dto, rules, tx_cache, is_new=True
                ):
                    added_count += 1

            for tx_dto in batch.modified:
                mod_account = account_map.get(tx_dto.plaid_account_id)
                if mod_account is None:
                    continue
                if self._upsert_transaction(
                    session, mod_account, tx_dto, rules, tx_cache, is_new=False
                ):
                    modified_count += 1

            if batch.removed_ids:
                session.flush()
                stmt = delete(Transaction).where(
                    Transaction.plaid_transaction_id.in_(batch.removed_ids)
                )
                result = cast(CursorResult[Any], session.execute(stmt))
                removed_count += int(result.rowcount or 0)
                for rid in batch.removed_ids:
                    tx_cache.pop(rid, None)

        item.transactions_cursor = cursor
        item.last_synced_at = datetime.now(UTC)
        holdings_synced = 0

        if fetched_holdings is not None:
            holdings_synced = self._persist_holdings(
                session, item, fetched_holdings, fetched_inv_txs, account_map, today
            )

        session.commit()
        return SyncSummary(
            items_synced=1,
            added=added_count,
            modified=modified_count,
            removed=removed_count,
            holdings_synced=holdings_synced,
        )

    def _upsert_account(
        self,
        session: Session,
        item: PlaidItem,
        dto: PlaidAccountDTO,
        account_map: dict[str, Account],
    ) -> Account:
        existing = account_map.get(dto.plaid_account_id)
        if existing is None:
            existing = session.scalar(
                select(Account).where(Account.plaid_account_id == dto.plaid_account_id)
            )
        if existing is None:
            existing = Account(
                plaid_item_id=item.id,
                plaid_account_id=dto.plaid_account_id,
                name=dto.name,
                official_name=dto.official_name,
                type=dto.type,
                subtype=dto.subtype,
                mask=dto.mask,
                currency=dto.currency,
                current_balance_cents=dto.current_balance_cents,
                available_balance_cents=dto.available_balance_cents,
            )
            session.add(existing)
            session.flush()
        else:
            existing.name = dto.name
            existing.official_name = dto.official_name
            existing.type = dto.type
            existing.subtype = dto.subtype
            existing.mask = dto.mask
            existing.currency = dto.currency
            existing.current_balance_cents = dto.current_balance_cents
            existing.available_balance_cents = dto.available_balance_cents
        return existing

    def _upsert_transaction(
        self,
        session: Session,
        account: Account,
        dto: PlaidTransactionDTO,
        rules: list[CategoryRule],
        tx_cache: dict[str, Transaction],
        *,
        is_new: bool,
    ) -> bool:
        # Preserve manual overrides from superseded pending transaction before deleting it.
        carried_override: str | None = None
        carried_excluded: bool | None = None
        if dto.pending_transaction_id:
            pending_tx = tx_cache.pop(dto.pending_transaction_id, None) or session.scalar(
                select(Transaction).where(
                    Transaction.plaid_transaction_id == dto.pending_transaction_id
                )
            )
            if pending_tx is not None:
                carried_override = pending_tx.override_category
                carried_excluded = pending_tx.is_excluded if carried_override is not None else None
                if pending_tx in session.new:
                    session.expunge(pending_tx)
                else:
                    session.delete(pending_tx)
                    session.flush()

        existing = tx_cache.get(dto.plaid_transaction_id) or session.scalar(
            select(Transaction).where(Transaction.plaid_transaction_id == dto.plaid_transaction_id)
        )
        match_text = dto.merchant_name or dto.name
        rule_category, rule_excluded = apply_category_rules(match_text, rules)

        if existing is None:
            default_excluded = should_exclude_by_default(
                dto.primary_category, dto.detailed_category
            )
            resolved_override = carried_override if carried_override is not None else rule_category
            if carried_excluded is not None:
                resolved_excluded = carried_excluded
            elif rule_excluded is not None:
                resolved_excluded = rule_excluded
            else:
                resolved_excluded = default_excluded
            tx = Transaction(
                account_id=account.id,
                plaid_transaction_id=dto.plaid_transaction_id,
                date=dto.date,
                authorized_date=dto.authorized_date,
                name=dto.name,
                merchant_name=dto.merchant_name,
                amount_cents=dto.amount_cents,
                currency=dto.currency,
                plaid_category_primary=dto.primary_category,
                plaid_category_detailed=dto.detailed_category,
                override_category=resolved_override,
                is_excluded=resolved_excluded,
                pending=dto.pending,
            )
            session.add(tx)
            tx_cache[dto.plaid_transaction_id] = tx
            return True

        # Update provider-owned fields while preserving user manual category overrides.
        existing.date = dto.date
        existing.authorized_date = dto.authorized_date
        existing.name = dto.name
        existing.merchant_name = dto.merchant_name
        existing.amount_cents = dto.amount_cents
        existing.currency = dto.currency
        existing.plaid_category_primary = dto.primary_category
        existing.plaid_category_detailed = dto.detailed_category
        existing.pending = dto.pending
        if existing.override_category is None and rule_category is not None:
            existing.override_category = rule_category
            if rule_excluded is not None:
                existing.is_excluded = rule_excluded
        tx_cache[dto.plaid_transaction_id] = existing
        return not is_new

    def _fetch_holdings_safe(
        self,
        item: PlaidItem,
        access_token: str,
    ) -> tuple[list[PlaidAccountDTO], list[PlaidHoldingDTO]] | None:
        try:
            return self._provider.get_investment_holdings(access_token)
        except ApiError as exc:
            logger.warning(
                "Skipping investment holdings sync for item %s: %s",
                item.plaid_item_id,
                format_plaid_api_error(exc),
            )
            return None
        except Exception:
            logger.exception(
                "Unexpected error fetching investment holdings for item %s", item.plaid_item_id
            )
            return None

    def _fetch_investment_transactions_safe(
        self,
        item: PlaidItem,
        access_token: str,
        today: date,
    ) -> list[PlaidInvestmentTransactionDTO] | None:
        try:
            return self._provider.get_investment_transactions(
                access_token,
                start_date=today - timedelta(days=370),
                end_date=today,
            )
        except ApiError as exc:
            logger.warning(
                "Skipping investment transactions sync for item %s: %s",
                item.plaid_item_id,
                format_plaid_api_error(exc),
            )
            return None
        except Exception:
            logger.exception(
                "Unexpected error fetching investment transactions for item %s", item.plaid_item_id
            )
            return None

    def _persist_holdings(
        self,
        session: Session,
        item: PlaidItem,
        fetched_holdings: tuple[list[PlaidAccountDTO], list[PlaidHoldingDTO]],
        inv_txs: list[PlaidInvestmentTransactionDTO] | None,
        account_map: dict[str, Account],
        today: date,
    ) -> int:
        accounts, holdings = fetched_holdings
        for acct_dto in accounts:
            account = self._upsert_account(session, item, acct_dto, account_map)
            account_map[acct_dto.plaid_account_id] = account

        synced = 0
        holding_cache: dict[tuple[int, str], InvestmentHolding] = {}
        account_value_totals: dict[int, int] = {}
        account_cost_totals: dict[int, int] = {}
        for h_dto in holdings:
            holding_account = account_map.get(h_dto.plaid_account_id)
            if holding_account is None:
                continue
            cache_key = (holding_account.id, h_dto.security_id)
            existing = holding_cache.get(cache_key) or session.scalar(
                select(InvestmentHolding).where(
                    InvestmentHolding.account_id == holding_account.id,
                    InvestmentHolding.security_id == h_dto.security_id,
                )
            )
            if existing is None:
                existing = InvestmentHolding(
                    account_id=holding_account.id,
                    security_id=h_dto.security_id,
                    security_name=h_dto.security_name,
                    ticker_symbol=h_dto.ticker_symbol,
                    quantity=str(h_dto.quantity),
                    institution_value_cents=h_dto.institution_value_cents,
                    cost_basis_cents=h_dto.cost_basis_cents,
                    currency=h_dto.currency,
                    as_of_date=h_dto.as_of_date,
                )
                session.add(existing)
            else:
                existing.security_name = h_dto.security_name
                existing.ticker_symbol = h_dto.ticker_symbol
                existing.quantity = str(h_dto.quantity)
                existing.institution_value_cents = h_dto.institution_value_cents
                existing.cost_basis_cents = h_dto.cost_basis_cents
                existing.currency = h_dto.currency
                existing.as_of_date = h_dto.as_of_date
            holding_cache[cache_key] = existing
            account_value_totals[holding_account.id] = (
                account_value_totals.get(holding_account.id, 0) + h_dto.institution_value_cents
            )
            account_cost_totals[holding_account.id] = account_cost_totals.get(
                holding_account.id, 0
            ) + (h_dto.cost_basis_cents or 0)
            synced += 1

        for acct_id, market_val in account_value_totals.items():
            cost_val = account_cost_totals.get(acct_id, 0)
            snap = session.scalar(
                select(PortfolioSnapshot).where(
                    PortfolioSnapshot.account_id == acct_id,
                    PortfolioSnapshot.snapshot_date == today,
                )
            )
            if snap is None:
                session.add(
                    PortfolioSnapshot(
                        account_id=acct_id,
                        snapshot_date=today,
                        market_value_cents=market_val,
                        cost_basis_cents=cost_val,
                    )
                )
            else:
                snap.market_value_cents = market_val
                snap.cost_basis_cents = cost_val

        if inv_txs:
            inv_tx_cache: dict[str, InvestmentTransaction] = {}
            for dto in inv_txs:
                inv_account = account_map.get(dto.plaid_account_id)
                if inv_account is None:
                    continue
                existing_tx = inv_tx_cache.get(dto.plaid_investment_transaction_id) or (
                    session.scalar(
                        select(InvestmentTransaction).where(
                            InvestmentTransaction.plaid_investment_transaction_id
                            == dto.plaid_investment_transaction_id
                        )
                    )
                )
                if existing_tx is None:
                    existing_tx = InvestmentTransaction(
                        account_id=inv_account.id,
                        plaid_investment_transaction_id=dto.plaid_investment_transaction_id,
                        security_id=dto.security_id,
                        ticker_symbol=dto.ticker_symbol,
                        date=dto.date,
                        name=dto.name,
                        type=dto.type,
                        subtype=dto.subtype,
                        quantity=str(dto.quantity),
                        amount_cents=dto.amount_cents,
                        price_cents=dto.price_cents,
                        currency=dto.currency,
                    )
                    session.add(existing_tx)
                else:
                    existing_tx.security_id = dto.security_id
                    existing_tx.ticker_symbol = dto.ticker_symbol
                    existing_tx.date = dto.date
                    existing_tx.name = dto.name
                    existing_tx.type = dto.type
                    existing_tx.subtype = dto.subtype
                    existing_tx.quantity = str(dto.quantity)
                    existing_tx.amount_cents = dto.amount_cents
                    existing_tx.price_cents = dto.price_cents
                    existing_tx.currency = dto.currency
                inv_tx_cache[dto.plaid_investment_transaction_id] = existing_tx
        return synced
