"""Alembic environment configuration."""

from __future__ import annotations

from logging.config import fileConfig

from alembic import context

from finance_tracker.config import Settings
from finance_tracker.db import models as _models  # noqa: F401
from finance_tracker.db.base import Base, create_db_engine

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _get_url() -> str:
    configured = config.get_main_option("sqlalchemy.url")
    # Prefer explicit attribute override (tests / CLI), then Settings.database_url
    override = config.attributes.get("database_url")
    if isinstance(override, str) and override:
        return override
    env_url = Settings().database_url
    return env_url or configured or "sqlite:///./data/finance.db"


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    context.configure(
        url=_get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    engine = create_db_engine(_get_url())
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection,
                target_metadata=target_metadata,
                render_as_batch=True,
            )
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
