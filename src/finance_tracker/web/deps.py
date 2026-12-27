"""Shared FastAPI dependencies and typed application state container."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session, sessionmaker

from finance_tracker.config import Settings
from finance_tracker.integrations.email_sender import EmailSender
from finance_tracker.integrations.plaid_client import FinanceProvider
from finance_tracker.money import cents_to_dollars, format_cad
from finance_tracker.security import TokenCipher
from finance_tracker.services.categorization import category_label, category_tone
from finance_tracker.services.digest import DigestService
from finance_tracker.services.reporting import ReportingService
from finance_tracker.services.sync import SyncService

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def build_templates() -> Jinja2Templates:
    """Create a configured Jinja2Templates instance with currency filters."""
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["cad"] = format_cad
    templates.env.filters["dollars"] = lambda cents: float(cents_to_dollars(cents))
    templates.env.filters["cat_tone"] = category_tone
    templates.env.filters["cat_label"] = category_label
    return templates


@dataclass
class AppContainer:
    """Holds singleton services wired onto FastAPI app.state."""

    settings: Settings
    session_factory: sessionmaker[Session]
    cipher: TokenCipher
    provider: FinanceProvider | None
    sync_service: SyncService | None
    reporting: ReportingService
    email_sender: EmailSender
    digest_service: DigestService
    templates: Jinja2Templates


def get_container(request: Request) -> AppContainer:
    """Retrieve the AppContainer attached to the running FastAPI app."""
    container: AppContainer = request.app.state.container
    return container


def get_db_session(request: Request) -> Generator[Session, None, None]:
    """Yield a scoped SQLAlchemy Session per HTTP request."""
    container = get_container(request)
    with container.session_factory() as session:
        yield session
