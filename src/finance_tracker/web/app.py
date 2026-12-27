"""FastAPI application factory and lifespan management."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import Engine

from finance_tracker.config import Settings
from finance_tracker.db.base import Base, create_db_engine, create_session_factory
from finance_tracker.integrations.email_sender import EmailSender, build_email_sender
from finance_tracker.integrations.plaid_client import FinanceProvider, PlaidClient
from finance_tracker.scheduler import build_scheduler
from finance_tracker.security import TokenCipher
from finance_tracker.services.digest import DigestService
from finance_tracker.services.investments import InvestmentAnalyticsService
from finance_tracker.services.reporting import ReportingService
from finance_tracker.services.sync import SyncService
from finance_tracker.web.deps import AppContainer, build_templates
from finance_tracker.web.routes import dashboard, investments, plaid_link, transactions


def create_app(
    *,
    settings: Settings | None = None,
    engine: Engine | None = None,
    provider: FinanceProvider | None = None,
    email_sender: EmailSender | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application.

    Accepts optional injected dependencies so tests can run against in-memory
    SQLite and fake Plaid/Email adapters.
    """
    cfg = settings or Settings()
    db_engine = engine or create_db_engine(cfg.database_url)
    session_factory = create_session_factory(db_engine)
    cipher = TokenCipher(cfg.encryption_key)

    resolved_provider: FinanceProvider | None = provider
    if resolved_provider is None and cfg.plaid_configured:
        resolved_provider = PlaidClient(
            client_id=cfg.plaid_client_id,
            secret=cfg.plaid_secret,
            environment=cfg.plaid_env,
            country_codes=cfg.plaid_country_codes,
        )

    sync_service = (
        SyncService(
            provider=resolved_provider,
            cipher=cipher,
            enable_investments=cfg.enable_investments,
            timezone=cfg.timezone,
        )
        if resolved_provider is not None
        else None
    )
    reporting = ReportingService()
    resolved_email = email_sender or build_email_sender(cfg)
    investment_analytics = InvestmentAnalyticsService(
        allow_network_prices=cfg.plaid_configured,
        timezone=cfg.timezone,
    )
    digest_service = DigestService(
        settings=cfg,
        reporting=reporting,
        email_sender=resolved_email,
        investment_analytics=investment_analytics,
    )
    templates = build_templates()

    container = AppContainer(
        settings=cfg,
        session_factory=session_factory,
        cipher=cipher,
        provider=resolved_provider,
        sync_service=sync_service,
        reporting=reporting,
        email_sender=resolved_email,
        digest_service=digest_service,
        templates=templates,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        Base.metadata.create_all(db_engine)
        scheduler = None
        if cfg.scheduler_enabled:
            scheduler = build_scheduler(
                settings=cfg,
                session_factory=session_factory,
                sync_service=sync_service,
                digest_service=digest_service,
            )
            scheduler.start()
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown(wait=False)

    app = FastAPI(
        title="Personal Finance Tracker",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.container = container

    @app.middleware("http")
    async def security_and_csrf_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            if origin:
                origin_host = urlparse(origin).netloc.lower()
                request_host = (request.headers.get("host") or "").lower()
                if origin_host and request_host and origin_host != request_host:
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Cross-origin state-changing request rejected."},
                    )
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(dashboard.router)
    app.include_router(transactions.router)
    app.include_router(plaid_link.router)
    app.include_router(investments.router)
    return app
