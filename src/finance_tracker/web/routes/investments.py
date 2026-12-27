"""TFSA & FHSA investment holdings, performance, and asset history route."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from finance_tracker.db.models import InvestmentHolding
from finance_tracker.services.investments import InvestmentAnalyticsService
from finance_tracker.services.reporting import get_completed_biweekly_window
from finance_tracker.web.deps import AppContainer, get_container, get_db_session

router = APIRouter()


@router.get("/investments", response_class=HTMLResponse)
def investments_page(
    request: Request,
    container: AppContainer = Depends(get_container),
    session: Session = Depends(get_db_session),
) -> HTMLResponse:
    """Display TFSA/FHSA performance chart, timeframe returns, and holdings."""
    tz = ZoneInfo(container.settings.timezone)
    today = datetime.now(tz).date()
    period_start, period_end = get_completed_biweekly_window(
        container.settings.digest_anchor_date, today
    )
    if period_end < today - timedelta(days=14):
        period_start, period_end = today - timedelta(days=13), today

    analytics = InvestmentAnalyticsService(
        allow_network_prices=container.settings.plaid_configured,
        timezone=container.settings.timezone,
    )
    portfolio = analytics.build_tfsa_fhsa_summary(session, period_start, period_end)

    holdings = list(
        session.scalars(
            select(InvestmentHolding)
            .options(joinedload(InvestmentHolding.account))
            .order_by(InvestmentHolding.institution_value_cents.desc())
        )
    )
    total_value_cents = sum(h.institution_value_cents for h in holdings)
    cost_basis_known = any(h.cost_basis_cents is not None for h in holdings)
    total_cost_basis_cents = sum(h.cost_basis_cents or 0 for h in holdings)
    return container.templates.TemplateResponse(
        request,
        "investments.html",
        {
            "nav_active": "investments",
            "portfolio": portfolio,
            "holdings": holdings,
            "total_value_cents": total_value_cents,
            "total_cost_basis_cents": total_cost_basis_cents,
            "cost_basis_known": cost_basis_known,
            "enable_investments": container.settings.enable_investments,
        },
    )
