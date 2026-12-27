"""APScheduler setup and inspection helpers for daily sync and bi-weekly digests."""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from finance_tracker.config import Settings
from finance_tracker.services.digest import DigestService
from finance_tracker.services.reporting import get_completed_biweekly_window
from finance_tracker.services.sync import SyncService

logger = logging.getLogger(__name__)


class ScheduledJobInfo(BaseModel):
    """Human-readable metadata and next run time for a configured background job."""

    id: str
    name: str
    cadence: str
    next_run_at: datetime
    details: str


class UpcomingDigestWindow(BaseModel):
    """An upcoming bi-weekly email send timestamp and the 14-day window it covers."""

    send_at: datetime
    period_start: date
    period_end: date


class ScheduleStatus(BaseModel):
    """Snapshot of the in-process APScheduler configuration and next runs."""

    scheduler_enabled: bool
    timezone: str
    plaid_configured: bool
    email_provider: str
    email_to: str
    jobs: list[ScheduledJobInfo]
    upcoming_digests: list[UpcomingDigestWindow]


def describe_schedule(settings: Settings, now: datetime | None = None) -> ScheduleStatus:
    """Compute exact next run times for all configured background jobs."""
    tz = ZoneInfo(settings.timezone)
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    today = current.date()

    # Next daily Plaid sync run
    sync_today = datetime.combine(today, time(hour=settings.sync_cron_hour), tzinfo=tz)
    next_sync = sync_today if current < sync_today else sync_today + timedelta(days=1)

    # Next 3 bi-weekly digest sends anchored to settings.digest_anchor_date
    days_since_anchor = (today - settings.digest_anchor_date).days
    remainder = days_since_anchor % 14
    offset_days = 0 if remainder == 0 else (14 - remainder)
    first_send_date = today + timedelta(days=offset_days)
    first_send_dt = datetime.combine(first_send_date, time(hour=settings.digest_hour), tzinfo=tz)
    if current >= first_send_dt:
        first_send_date += timedelta(days=14)
        first_send_dt = datetime.combine(
            first_send_date, time(hour=settings.digest_hour), tzinfo=tz
        )

    upcoming_digests: list[UpcomingDigestWindow] = []
    for idx in range(3):
        send_date = first_send_date + timedelta(days=14 * idx)
        send_at = datetime.combine(send_date, time(hour=settings.digest_hour), tzinfo=tz)
        period_start, period_end = get_completed_biweekly_window(
            settings.digest_anchor_date, send_date
        )
        upcoming_digests.append(
            UpcomingDigestWindow(
                send_at=send_at,
                period_start=period_start,
                period_end=period_end,
            )
        )

    sync_details = (
        "Pulls incremental Plaid transactions."
        if settings.plaid_configured
        else "Skipped until PLAID_CLIENT_ID and PLAID_SECRET are set."
    )
    digest_details = (
        f"Checks daily at {settings.digest_hour:02d}:00; sends every 14 days "
        f"anchored on {settings.digest_anchor_date.isoformat()}."
    )

    jobs = [
        ScheduledJobInfo(
            id="daily_plaid_sync",
            name="Daily Plaid sync",
            cadence=f"Every day at {settings.sync_cron_hour:02d}:00 ({settings.timezone})",
            next_run_at=next_sync,
            details=sync_details,
        ),
        ScheduledJobInfo(
            id="biweekly_digest_check",
            name="Bi-weekly spending digest",
            cadence=f"Every 14 days at {settings.digest_hour:02d}:00 ({settings.timezone})",
            next_run_at=first_send_dt,
            details=digest_details,
        ),
    ]

    return ScheduleStatus(
        scheduler_enabled=settings.scheduler_enabled,
        timezone=settings.timezone,
        plaid_configured=settings.plaid_configured,
        email_provider=settings.email_provider,
        email_to=settings.email_to,
        jobs=jobs,
        upcoming_digests=upcoming_digests,
    )


def build_scheduler(
    *,
    settings: Settings,
    session_factory: sessionmaker[Session],
    sync_service: SyncService | None,
    digest_service: DigestService,
) -> BackgroundScheduler:
    """Create a timezone-aware BackgroundScheduler with sync and digest jobs."""
    tz = ZoneInfo(settings.timezone)
    scheduler = BackgroundScheduler(timezone=tz)

    def _run_daily_sync() -> None:
        if sync_service is None:
            return
        with session_factory() as session:
            try:
                summary = sync_service.sync_all(session)
                logger.info("Scheduled sync finished: %s", summary.model_dump())
            except Exception:
                logger.exception("Scheduled Plaid sync failed")

    def _check_biweekly_digest() -> None:
        today = datetime.now(tz).date()
        days_since_anchor = (today - settings.digest_anchor_date).days
        if days_since_anchor % 14 != 0:
            return
        period_start, period_end = get_completed_biweekly_window(settings.digest_anchor_date, today)
        with session_factory() as session:
            try:
                result = digest_service.send_biweekly_digest(
                    session, period_start=period_start, period_end=period_end
                )
                logger.info(
                    "Scheduled bi-weekly digest (%s to %s): sent=%s skipped=%s",
                    period_start,
                    period_end,
                    result.sent,
                    result.skipped_reason,
                )
            except Exception:
                logger.exception("Scheduled bi-weekly digest failed")

    scheduler.add_job(
        _run_daily_sync,
        trigger=CronTrigger(hour=settings.sync_cron_hour, minute=0, timezone=tz),
        id="daily_plaid_sync",
        replace_existing=True,
    )
    scheduler.add_job(
        _check_biweekly_digest,
        trigger=CronTrigger(hour=settings.digest_hour, minute=0, timezone=tz),
        id="biweekly_digest_check",
        replace_existing=True,
    )
    return scheduler
