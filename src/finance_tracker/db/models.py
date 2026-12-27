"""Strictly typed SQLAlchemy 2.0 ORM models."""

from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from finance_tracker.db.base import Base


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class PlaidItem(Base):
    """A linked institution connection (e.g., Wealthsimple) managed by Plaid."""

    __tablename__ = "plaid_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plaid_item_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    institution_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    institution_name: Mapped[str] = mapped_column(String(255), nullable=False, default="Unknown")
    encrypted_access_token: Mapped[str] = mapped_column(Text, nullable=False)
    transactions_cursor: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    last_synced_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    accounts: Mapped[list[Account]] = relationship(
        back_populates="plaid_item", cascade="all, delete-orphan"
    )


class Account(Base):
    """An individual bank, credit card, or investment account inside a Plaid item."""

    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plaid_item_id: Mapped[int] = mapped_column(
        ForeignKey("plaid_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    plaid_account_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    official_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    subtype: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mask: Mapped[str | None] = mapped_column(String(16), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CAD")
    current_balance_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_balance_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    plaid_item: Mapped[PlaidItem] = relationship(back_populates="accounts")
    transactions: Mapped[list[Transaction]] = relationship(
        back_populates="account", cascade="all, delete-orphan"
    )
    holdings: Mapped[list[InvestmentHolding]] = relationship(
        back_populates="account", cascade="all, delete-orphan", passive_deletes=True
    )
    investment_transactions: Mapped[list[InvestmentTransaction]] = relationship(
        back_populates="account", cascade="all, delete-orphan", passive_deletes=True
    )
    portfolio_snapshots: Mapped[list[PortfolioSnapshot]] = relationship(
        back_populates="account", cascade="all, delete-orphan", passive_deletes=True
    )


class Transaction(Base):
    """A financial transaction using Plaid sign convention (+ spend, - inflow/refund)."""

    __tablename__ = "transactions"
    __table_args__ = (Index("ix_transactions_date_excluded", "date", "is_excluded"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    plaid_transaction_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    date: Mapped[dt.date] = mapped_column(Date, nullable=False, index=True)
    authorized_date: Mapped[dt.date | None] = mapped_column(Date, nullable=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    merchant_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CAD")
    plaid_category_primary: Mapped[str] = mapped_column(
        String(128), nullable=False, default="OTHER"
    )
    plaid_category_detailed: Mapped[str] = mapped_column(
        String(128), nullable=False, default="OTHER"
    )
    override_category: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_excluded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow
    )

    account: Mapped[Account] = relationship(back_populates="transactions")

    @property
    def effective_category(self) -> str:
        """Return manual override category if present, otherwise Plaid primary category."""
        return self.override_category or self.plaid_category_primary

    @property
    def display_name(self) -> str:
        """Return the cleanest human-readable merchant/description string."""
        return self.merchant_name or self.name


class CategoryRule(Base):
    """User-defined substring rule applied automatically to incoming transactions."""

    __tablename__ = "category_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_pattern: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    target_category: Mapped[str] = mapped_column(String(128), nullable=False)
    mark_excluded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class DigestRun(Base):
    """Audit and idempotency log for bi-weekly spending digest emails."""

    __tablename__ = "digest_runs"
    __table_args__ = (
        Index("ix_digest_runs_window_recipient", "period_start", "period_end", "recipient"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    period_start: Mapped[dt.date] = mapped_column(Date, nullable=False)
    period_end: Mapped[dt.date] = mapped_column(Date, nullable=False)
    recipient: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    total_spend_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sent_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class InvestmentHolding(Base):
    """Optional snapshot of a Wealthsimple investment holding (TFSA, RRSP, etc.)."""

    __tablename__ = "investment_holdings"
    __table_args__ = (
        UniqueConstraint("account_id", "security_id", name="uq_holding_account_security"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    security_id: Mapped[str] = mapped_column(String(128), nullable=False)
    security_name: Mapped[str] = mapped_column(String(255), nullable=False)
    ticker_symbol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    quantity: Mapped[str] = mapped_column(String(64), nullable=False)
    institution_value_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    cost_basis_cents: Mapped[int | None] = mapped_column(Integer, nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CAD")
    as_of_date: Mapped[dt.date] = mapped_column(Date, nullable=False)

    account: Mapped[Account] = relationship(back_populates="holdings")


class InvestmentTransaction(Base):
    """Historical buy/sell/dividend/contribution activity inside an investment account."""

    __tablename__ = "investment_transactions"
    __table_args__ = (Index("ix_investment_tx_account_date", "account_id", "date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    plaid_investment_transaction_id: Mapped[str] = mapped_column(
        String(128), unique=True, nullable=False
    )
    security_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    ticker_symbol: Mapped[str | None] = mapped_column(String(32), nullable=True)
    date: Mapped[dt.date] = mapped_column(Date, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    subtype: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quantity: Mapped[str] = mapped_column(String(64), nullable=False, default="0")
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CAD")

    account: Mapped[Account] = relationship(back_populates="investment_transactions")


class PortfolioSnapshot(Base):
    """Daily market & book value snapshot per investment account."""

    __tablename__ = "portfolio_snapshots"
    __table_args__ = (
        UniqueConstraint("account_id", "snapshot_date", name="uq_portfolio_snapshot_acct_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    snapshot_date: Mapped[dt.date] = mapped_column(Date, nullable=False, index=True)
    market_value_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    cost_basis_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    account: Mapped[Account] = relationship(back_populates="portfolio_snapshots")


class SecurityPricePoint(Base):
    """Cached daily closing price for a security ticker."""

    __tablename__ = "security_prices"
    __table_args__ = (
        UniqueConstraint("ticker_symbol", "price_date", name="uq_security_price_ticker_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticker_symbol: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    price_date: Mapped[dt.date] = mapped_column(Date, nullable=False, index=True)
    close_price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CAD")
