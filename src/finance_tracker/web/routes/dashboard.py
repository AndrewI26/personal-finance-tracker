"""Dashboard spending report and bi-weekly digest preview routes."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from finance_tracker.scheduler import ScheduleStatus, describe_schedule
from finance_tracker.services.reporting import (
    get_completed_biweekly_window,
    resolve_preset_range,
)
from finance_tracker.web.deps import AppContainer, get_container, get_db_session

router = APIRouter()


@router.get("/", response_class=HTMLResponse)
def spending_dashboard(
    request: Request,
    preset: str = Query(default="14d"),
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    account_id: int | None = Query(default=None),
    container: AppContainer = Depends(get_container),
    session: Session = Depends(get_db_session),
) -> HTMLResponse:
    """Render the interactive spending dashboard with charts and category deltas."""
    tz = ZoneInfo(container.settings.timezone)
    today = datetime.now(tz).date()
    max_span_days = 730
    use_custom = (
        start is not None
        and end is not None
        and start <= end
        and (end - start).days <= max_span_days
    )
    if start is not None and end is not None and not use_custom:
        raise HTTPException(
            status_code=400,
            detail=f"Date range must have start <= end and span at most {max_span_days} days.",
        )
    period_start, period_end = resolve_preset_range(
        preset,
        anchor=container.settings.digest_anchor_date,
        today=today,
        custom_start=start if use_custom else None,
        custom_end=end if use_custom else None,
    )
    active_preset = "custom" if use_custom else preset
    report = container.reporting.build_spending_report(
        session,
        period_start,
        period_end,
        account_id=account_id,
    )
    accounts = container.reporting.list_accounts(session)
    return container.templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "nav_active": "dashboard",
            "report": report,
            "accounts": accounts,
            "selected_account_id": account_id,
            "preset": active_preset,
            "enable_investments": container.settings.enable_investments,
        },
    )


@router.get("/digest/preview", response_class=HTMLResponse)
def digest_preview(
    request: Request,
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    status_message: str | None = Query(default=None),
    container: AppContainer = Depends(get_container),
    session: Session = Depends(get_db_session),
) -> HTMLResponse:
    """Preview the rendered bi-weekly spending email and review send history."""
    tz = ZoneInfo(container.settings.timezone)
    today = datetime.now(tz).date()
    if start is not None and end is not None and start <= end:
        period_start, period_end = start, end
    else:
        period_start, period_end = get_completed_biweekly_window(
            container.settings.digest_anchor_date, today
        )
    digest = container.digest_service.render_digest(session, period_start, period_end)
    runs = container.digest_service.list_runs(session, limit=15)
    schedule = describe_schedule(container.settings)
    return container.templates.TemplateResponse(
        request,
        "digest_preview.html",
        {
            "nav_active": "digest",
            "digest": digest,
            "runs": runs,
            "schedule": schedule,
            "email_provider": container.settings.email_provider,
            "email_to": container.settings.email_to,
            "status_message": status_message,
            "enable_investments": container.settings.enable_investments,
        },
    )


@router.get("/api/schedule", response_model=ScheduleStatus)
def get_schedule(
    container: AppContainer = Depends(get_container),
) -> ScheduleStatus:
    """Return configured background jobs and upcoming bi-weekly digest dates."""
    return describe_schedule(container.settings)


@router.post("/digest/send-now", response_class=HTMLResponse)
def send_digest_now(
    request: Request,
    period_start: date = Form(...),
    period_end: date = Form(...),
    force: bool = Form(default=False),
    container: AppContainer = Depends(get_container),
    session: Session = Depends(get_db_session),
) -> HTMLResponse:
    """Trigger an immediate send of the previewed bi-weekly digest email."""
    if period_start > period_end or (period_end - period_start).days > 366:
        raise HTTPException(
            status_code=400,
            detail="Digest period must have start <= end and span at most 366 days.",
        )
    result = container.digest_service.send_biweekly_digest(
        session,
        period_start=period_start,
        period_end=period_end,
        force=force,
    )
    if result.sent:
        msg = f"Digest sent for {period_start.isoformat()} to {period_end.isoformat()}."
    else:
        msg = (
            f"Digest skipped ({result.skipped_reason}). "
            "Check 'Resend if already sent' to send again."
        )
    runs = container.digest_service.list_runs(session, limit=15)
    schedule = describe_schedule(container.settings)
    return container.templates.TemplateResponse(
        request,
        "digest_preview.html",
        {
            "nav_active": "digest",
            "digest": result,
            "runs": runs,
            "schedule": schedule,
            "email_provider": container.settings.email_provider,
            "email_to": container.settings.email_to,
            "status_message": msg,
            "enable_investments": container.settings.enable_investments,
        },
    )
