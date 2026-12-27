"""Verify Alembic migrations apply cleanly and round-trip downgrade/upgrade."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect

from finance_tracker.db.base import create_db_engine


def test_alembic_upgrade_downgrade_roundtrip(tmp_path: Path) -> None:
    db_file = tmp_path / "migration_test.db"
    db_url = f"sqlite:///{db_file}"
    alembic_ini = Path(__file__).resolve().parents[1] / "alembic.ini"

    cfg = Config(str(alembic_ini))
    cfg.attributes["database_url"] = db_url
    command.upgrade(cfg, "head")

    engine = create_db_engine(db_url)
    tables = set(inspect(engine).get_table_names())
    expected = {
        "plaid_items",
        "accounts",
        "transactions",
        "category_rules",
        "digest_runs",
        "investment_holdings",
        "investment_transactions",
        "portfolio_snapshots",
        "security_prices",
    }
    assert expected.issubset(tables)

    command.downgrade(cfg, "0001_initial_schema")
    mid_tables = set(inspect(engine).get_table_names())
    assert "investment_transactions" not in mid_tables
    assert "transactions" in mid_tables

    command.downgrade(cfg, "base")
    base_tables = set(inspect(engine).get_table_names()) - {"alembic_version"}
    assert base_tables == set()

    command.upgrade(cfg, "head")
    final_tables = set(inspect(engine).get_table_names())
    assert expected.issubset(final_tables)
    engine.dispose()
