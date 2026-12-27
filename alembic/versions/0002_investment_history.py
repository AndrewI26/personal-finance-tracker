"""Add investment transactions, portfolio snapshots, and cached security prices.

Revision ID: 0002_investment_history
Revises: 0001_initial_schema
Create Date: 2026-12-27 15:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_investment_history"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "investment_transactions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("plaid_investment_transaction_id", sa.String(length=128), nullable=False),
        sa.Column("security_id", sa.String(length=128), nullable=True),
        sa.Column("ticker_symbol", sa.String(length=32), nullable=True),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("type", sa.String(length=64), nullable=False),
        sa.Column("subtype", sa.String(length=64), nullable=True),
        sa.Column("quantity", sa.String(length=64), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("price_cents", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("plaid_investment_transaction_id"),
    )
    op.create_index(
        "ix_investment_transactions_account_id", "investment_transactions", ["account_id"]
    )
    op.create_index("ix_investment_transactions_date", "investment_transactions", ["date"])
    op.create_index(
        "ix_investment_tx_account_date", "investment_transactions", ["account_id", "date"]
    )

    op.create_table(
        "portfolio_snapshots",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("snapshot_date", sa.Date(), nullable=False),
        sa.Column("market_value_cents", sa.Integer(), nullable=False),
        sa.Column("cost_basis_cents", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("account_id", "snapshot_date", name="uq_portfolio_snapshot_acct_date"),
    )
    op.create_index("ix_portfolio_snapshots_account_id", "portfolio_snapshots", ["account_id"])
    op.create_index(
        "ix_portfolio_snapshots_snapshot_date", "portfolio_snapshots", ["snapshot_date"]
    )

    op.create_table(
        "security_prices",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("ticker_symbol", sa.String(length=32), nullable=False),
        sa.Column("price_date", sa.Date(), nullable=False),
        sa.Column("close_price_cents", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ticker_symbol", "price_date", name="uq_security_price_ticker_date"),
    )
    op.create_index("ix_security_prices_ticker_symbol", "security_prices", ["ticker_symbol"])
    op.create_index("ix_security_prices_price_date", "security_prices", ["price_date"])


def downgrade() -> None:
    op.drop_index("ix_security_prices_price_date", table_name="security_prices")
    op.drop_index("ix_security_prices_ticker_symbol", table_name="security_prices")
    op.drop_table("security_prices")
    op.drop_index("ix_portfolio_snapshots_snapshot_date", table_name="portfolio_snapshots")
    op.drop_index("ix_portfolio_snapshots_account_id", table_name="portfolio_snapshots")
    op.drop_table("portfolio_snapshots")
    op.drop_index("ix_investment_tx_account_date", table_name="investment_transactions")
    op.drop_index("ix_investment_transactions_date", table_name="investment_transactions")
    op.drop_index("ix_investment_transactions_account_id", table_name="investment_transactions")
    op.drop_table("investment_transactions")
