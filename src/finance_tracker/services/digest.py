"""Bi-weekly spending & TFSA/FHSA portfolio digest rendering and delivery."""

from __future__ import annotations

import base64
from datetime import UTC, date, datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from finance_tracker.config import Settings
from finance_tracker.db.models import DigestRun
from finance_tracker.integrations.email_sender import (
    EmailMessagePayload,
    EmailSender,
    InlineImageAttachment,
)
from finance_tracker.money import format_cad
from finance_tracker.services.chart_renderer import render_tfsa_fhsa_chart_png
from finance_tracker.services.investments import (
    InvestmentAnalyticsService,
    RegisteredPortfolioReport,
)
from finance_tracker.services.reporting import ReportingService, SpendingReport

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "web" / "templates"
_CHART_CONTENT_ID = "tfsa_fhsa_chart"


def _create_template_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["cad"] = format_cad
    return env


class DigestResult(BaseModel):
    """Outcome of generating (and optionally sending) a bi-weekly digest."""

    period_start: date
    period_end: date
    total_spend_cents: int
    subject: str
    sent: bool
    skipped_reason: str | None = None
    html_body: str
    text_body: str


class DigestService:
    """Builds, renders, deduplicates, and sends bi-weekly spending & investment emails."""

    def __init__(
        self,
        *,
        settings: Settings,
        reporting: ReportingService,
        email_sender: EmailSender,
        investment_analytics: InvestmentAnalyticsService | None = None,
    ) -> None:
        self._settings = settings
        self._reporting = reporting
        self._email_sender = email_sender
        self._investments = investment_analytics or InvestmentAnalyticsService(
            allow_network_prices=True
        )
        self._env = _create_template_env()

    def render_digest(self, session: Session, period_start: date, period_end: date) -> DigestResult:
        """Render the HTML and plain-text digest with inline data-URI chart for preview."""
        report, portfolio, chart_png = self._build_data(session, period_start, period_end)
        chart_src = self._data_uri(chart_png) if chart_png is not None else None
        subject, html_body, text_body = self._render_templates(
            report, portfolio, chart_img_src=chart_src
        )
        return DigestResult(
            period_start=period_start,
            period_end=period_end,
            total_spend_cents=report.total_spend_cents,
            subject=subject,
            sent=False,
            html_body=html_body,
            text_body=text_body,
        )

    def send_biweekly_digest(
        self,
        session: Session,
        period_start: date,
        period_end: date,
        *,
        recipient: str | None = None,
        dry_run: bool = False,
        force: bool = False,
    ) -> DigestResult:
        """Render and send a bi-weekly digest email with idempotency protection."""
        target = recipient or self._settings.email_to or "preview@localhost"
        report, portfolio, chart_png = self._build_data(session, period_start, period_end)

        if dry_run:
            preview_src = self._data_uri(chart_png) if chart_png is not None else None
            subject, html_body, text_body = self._render_templates(
                report, portfolio, chart_img_src=preview_src
            )
            return DigestResult(
                period_start=period_start,
                period_end=period_end,
                total_spend_cents=report.total_spend_cents,
                subject=subject,
                sent=False,
                skipped_reason="dry_run",
                html_body=html_body,
                text_body=text_body,
            )

        if not force and self._already_sent(session, period_start, period_end, target):
            preview_src = self._data_uri(chart_png) if chart_png is not None else None
            subject, html_body, text_body = self._render_templates(
                report, portfolio, chart_img_src=preview_src
            )
            return DigestResult(
                period_start=period_start,
                period_end=period_end,
                total_spend_cents=report.total_spend_cents,
                subject=subject,
                sent=False,
                skipped_reason="already_sent",
                html_body=html_body,
                text_body=text_body,
            )

        # Render with CID reference for email delivery, and data URI for browser preview
        inline_images: list[InlineImageAttachment] = []
        email_chart_src: str | None = None
        if chart_png is not None:
            email_chart_src = f"cid:{_CHART_CONTENT_ID}"
            inline_images.append(
                InlineImageAttachment(
                    content_id=_CHART_CONTENT_ID,
                    filename="tfsa-fhsa-history.png",
                    content_bytes=chart_png,
                    mime_type="image/png",
                )
            )

        subject, email_html_body, text_body = self._render_templates(
            report, portfolio, chart_img_src=email_chart_src
        )
        payload = EmailMessagePayload(
            to=target,
            subject=subject,
            html_body=email_html_body,
            text_body=text_body,
            inline_images=inline_images,
        )
        try:
            self._email_sender.send(payload)
        except Exception as exc:
            session.add(
                DigestRun(
                    period_start=period_start,
                    period_end=period_end,
                    recipient=target,
                    status="failed",
                    total_spend_cents=report.total_spend_cents,
                    sent_at=datetime.now(UTC),
                    error_message=str(exc),
                )
            )
            session.commit()
            raise

        session.add(
            DigestRun(
                period_start=period_start,
                period_end=period_end,
                recipient=target,
                status="sent",
                total_spend_cents=report.total_spend_cents,
                sent_at=datetime.now(UTC),
            )
        )
        session.commit()

        # Return data-URI HTML so web preview after "Send digest" still shows the chart
        preview_src = self._data_uri(chart_png) if chart_png is not None else None
        _, preview_html_body, _ = self._render_templates(
            report, portfolio, chart_img_src=preview_src
        )
        return DigestResult(
            period_start=period_start,
            period_end=period_end,
            total_spend_cents=report.total_spend_cents,
            subject=subject,
            sent=True,
            html_body=preview_html_body,
            text_body=text_body,
        )

    def list_runs(self, session: Session, limit: int = 20) -> list[DigestRun]:
        """Return recent digest send history."""
        return list(
            session.scalars(select(DigestRun).order_by(DigestRun.sent_at.desc()).limit(limit))
        )

    def _build_data(
        self, session: Session, period_start: date, period_end: date
    ) -> tuple[SpendingReport, RegisteredPortfolioReport, bytes | None]:
        report = self._reporting.build_spending_report(session, period_start, period_end)
        portfolio = self._investments.build_tfsa_fhsa_summary(session, period_start, period_end)
        chart_png: bytes | None = None
        if portfolio.has_accounts and len(portfolio.history) >= 2:
            chart_png = render_tfsa_fhsa_chart_png(portfolio, period_start, period_end)
        return report, portfolio, chart_png

    @staticmethod
    def _data_uri(png_bytes: bytes) -> str:
        encoded = base64.b64encode(png_bytes).decode("ascii")
        return f"data:image/png;base64,{encoded}"

    def _already_sent(
        self, session: Session, period_start: date, period_end: date, recipient: str
    ) -> bool:
        existing = session.scalar(
            select(DigestRun).where(
                DigestRun.period_start == period_start,
                DigestRun.period_end == period_end,
                DigestRun.recipient == recipient,
                DigestRun.status == "sent",
            )
        )
        return existing is not None

    def _render_templates(
        self,
        report: SpendingReport,
        portfolio: RegisteredPortfolioReport,
        *,
        chart_img_src: str | None,
    ) -> tuple[str, str, str]:
        base = self._settings.app_base_url.rstrip("/")
        dashboard_url = (
            f"{base}/?start={report.period_start.isoformat()}&end={report.period_end.isoformat()}"
        )
        subject = (
            f"Bi-Weekly Spending Digest: {format_cad(report.total_spend_cents)} "
            f"({report.period_start.strftime('%b %d')} - {report.period_end.strftime('%b %d')})"
        )
        context = {
            "report": report,
            "portfolio": portfolio,
            "chart_img_src": chart_img_src,
            "subject": subject,
            "dashboard_url": dashboard_url,
            "investments_url": f"{base}/investments",
        }
        html_body = self._env.get_template("email/digest.html").render(**context)
        text_body = self._env.get_template("email/digest.txt").render(**context)
        return subject, html_body, text_body
