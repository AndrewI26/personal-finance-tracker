"""Shared pytest fixtures: in-memory SQLite, fake Plaid provider, fake email sender."""

from __future__ import annotations

import datetime as dt
from collections.abc import Generator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from finance_tracker.config import Settings
from finance_tracker.db.base import Base, create_db_engine, create_session_factory
from finance_tracker.integrations.email_sender import EmailMessagePayload
from finance_tracker.integrations.plaid_client import (
    ExchangeTokenResult,
    LinkTokenResult,
    PlaidAccountDTO,
    PlaidHoldingDTO,
    PlaidInvestmentTransactionDTO,
    PlaidSyncBatch,
)
from finance_tracker.security import TokenCipher
from finance_tracker.services.digest import DigestService
from finance_tracker.services.investments import InvestmentAnalyticsService
from finance_tracker.services.reporting import ReportingService
from finance_tracker.web.app import create_app


class FakeFinanceProvider:
    """In-memory FinanceProvider double supporting paginated sync batches."""

    def __init__(self, batches: list[PlaidSyncBatch] | None = None) -> None:
        self._batches = list(batches or [])
        self._call_index = 0
        self.cursors_seen: list[str | None] = []
        self.holdings_response: tuple[list[PlaidAccountDTO], list[PlaidHoldingDTO]] = ([], [])
        self.holdings_error: Exception | None = None
        self.investment_transactions: list[PlaidInvestmentTransactionDTO] = []

    def create_link_token(self, user_id: str, include_investments: bool = False) -> LinkTokenResult:
        return LinkTokenResult(
            link_token=f"link-sandbox-{user_id}", expiration="2027-01-01T00:00:00Z"
        )

    def exchange_public_token(self, public_token: str) -> ExchangeTokenResult:
        return ExchangeTokenResult(
            access_token=f"access-sandbox-{public_token}",
            item_id=f"item-{public_token}",
        )

    def sync_transactions(self, access_token: str, cursor: str | None = None) -> PlaidSyncBatch:
        self.cursors_seen.append(cursor)
        if self._call_index < len(self._batches):
            batch = self._batches[self._call_index]
            self._call_index += 1
            return batch
        return PlaidSyncBatch(next_cursor=cursor or "cursor-empty", has_more=False)

    def get_investment_holdings(
        self, access_token: str
    ) -> tuple[list[PlaidAccountDTO], list[PlaidHoldingDTO]]:
        if self.holdings_error is not None:
            raise self.holdings_error
        return self.holdings_response

    def get_investment_transactions(
        self, access_token: str, start_date: dt.date, end_date: dt.date
    ) -> list[PlaidInvestmentTransactionDTO]:
        return [tx for tx in self.investment_transactions if start_date <= tx.date <= end_date]


class FakeEmailSender:
    """Records sent email payloads in memory."""

    def __init__(self) -> None:
        self.sent_messages: list[EmailMessagePayload] = []

    def send(self, payload: EmailMessagePayload) -> None:
        self.sent_messages.append(payload)


@pytest.fixture()
def encryption_key() -> str:
    return TokenCipher.generate_key()


@pytest.fixture()
def cipher(encryption_key: str) -> TokenCipher:
    return TokenCipher(encryption_key)


@pytest.fixture()
def test_settings(encryption_key: str) -> Settings:
    return Settings(
        _env_file=None,
        database_url="sqlite:///:memory:",
        encryption_key=encryption_key,
        scheduler_enabled=False,
        plaid_client_id="",
        plaid_secret="",
        plaid_env="sandbox",
        email_provider="console",
        email_to="tester@example.com",
        email_from="finance@example.com",
        smtp_username="",
        smtp_password="",
        resend_api_key="",
        app_base_url="http://testserver",
        enable_investments=True,
    )


@pytest.fixture()
def engine() -> Generator[Engine, None, None]:
    eng = create_db_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    yield eng
    eng.dispose()


@pytest.fixture()
def session_factory(engine: Engine) -> sessionmaker[Session]:
    return create_session_factory(engine)


@pytest.fixture()
def db_session(session_factory: sessionmaker[Session]) -> Generator[Session, None, None]:
    with session_factory() as session:
        yield session


@pytest.fixture()
def fake_email() -> FakeEmailSender:
    return FakeEmailSender()


@pytest.fixture()
def client(
    test_settings: Settings,
    engine: Engine,
    fake_email: FakeEmailSender,
) -> Generator[TestClient, None, None]:
    provider = FakeFinanceProvider()
    app = create_app(
        settings=test_settings,
        engine=engine,
        provider=provider,
        email_sender=fake_email,
    )
    app.state.container.digest_service = DigestService(
        settings=test_settings,
        reporting=ReportingService(),
        email_sender=fake_email,
        investment_analytics=InvestmentAnalyticsService(allow_network_prices=False),
    )
    with TestClient(app) as tc:
        yield tc
