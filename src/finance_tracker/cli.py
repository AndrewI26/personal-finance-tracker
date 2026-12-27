"""Typer CLI for running the server, migrations, Plaid sync, demo seeding, and digest emails."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import typer
import uvicorn
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import select

from finance_tracker.config import Settings
from finance_tracker.db.base import Base, create_db_engine, create_session_factory
from finance_tracker.db.models import Account, PlaidItem, Transaction
from finance_tracker.integrations.email_sender import build_email_sender
from finance_tracker.integrations.plaid_client import PlaidClient
from finance_tracker.scheduler import describe_schedule
from finance_tracker.security import TokenCipher
from finance_tracker.services.digest import DigestService
from finance_tracker.services.reporting import ReportingService, get_completed_biweekly_window
from finance_tracker.services.sync import SyncService

app = typer.Typer(help="Personal finance tracker CLI (Wealthsimple + Plaid + Bi-weekly digest).")


@app.command("generate-key")
def generate_key() -> None:
    """Print a fresh Fernet ENCRYPTION_KEY for your .env file."""
    typer.echo(TokenCipher.generate_key())


@app.command("schedule")
def show_schedule() -> None:
    """Show configured in-process APScheduler jobs and upcoming digest dates."""
    status = describe_schedule(Settings())
    state = "ENABLED" if status.scheduler_enabled else "DISABLED"
    typer.echo(f"Scheduler: {state}")
    typer.echo(f"Timezone:  {status.timezone}")
    typer.echo(f"Plaid:     {'configured' if status.plaid_configured else 'not configured'}")
    typer.echo(f"Email:     {status.email_provider} -> {status.email_to or '(not set)'}")
    typer.echo("")
    typer.echo("Configured jobs:")
    for job in status.jobs:
        next_str = job.next_run_at.strftime("%a %b %d, %Y at %H:%M %Z")
        typer.echo(f"  - {job.id} ({job.name})")
        typer.echo(f"      Cadence:  {job.cadence}")
        typer.echo(f"      Next run: {next_str}")
        typer.echo(f"      Notes:    {job.details}")
    typer.echo("")
    typer.echo("Upcoming bi-weekly digests:")
    for window in status.upcoming_digests:
        send_str = window.send_at.strftime("%a %b %d, %Y at %H:%M %Z")
        typer.echo(
            f"  - {send_str}  (covers {window.period_start.isoformat()} "
            f"to {window.period_end.isoformat()})"
        )


@app.command("db-upgrade")
def db_upgrade() -> None:
    """Apply Alembic database migrations to the latest revision."""
    settings = Settings()
    alembic_ini = Path(__file__).resolve().parents[2] / "alembic.ini"
    cfg = AlembicConfig(str(alembic_ini))
    cfg.attributes["database_url"] = settings.database_url
    alembic_command.upgrade(cfg, "head")
    typer.echo(f"Database migrated to head: {settings.database_url}")


@app.command("serve")
def serve(
    host: str = typer.Option("127.0.0.1", help="Bind host"),
    port: int = typer.Option(8000, help="Bind port"),
    reload: bool = typer.Option(False, help="Enable auto-reload for local development"),
) -> None:
    """Start the FastAPI web dashboard and background scheduler."""
    uvicorn.run(
        "finance_tracker.web.app:create_app",
        host=host,
        port=port,
        reload=reload,
        factory=True,
    )


@app.command("sync")
def sync_now() -> None:
    """Run an immediate incremental Plaid sync for all linked items."""
    settings = Settings()
    if not settings.plaid_configured:
        typer.echo("Error: PLAID_CLIENT_ID and PLAID_SECRET must be configured in .env.", err=True)
        raise typer.Exit(code=1)

    engine = create_db_engine(settings.database_url)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    provider = PlaidClient(
        client_id=settings.plaid_client_id,
        secret=settings.plaid_secret,
        environment=settings.plaid_env,
        country_codes=settings.plaid_country_codes,
    )
    service = SyncService(
        provider=provider,
        cipher=TokenCipher(settings.encryption_key),
        enable_investments=settings.enable_investments,
        timezone=settings.timezone,
    )
    try:
        with session_factory() as session:
            summary = service.sync_all(session)
    finally:
        engine.dispose()
    typer.echo(
        f"Synced {summary.items_synced} item(s): "
        f"+{summary.added} added, {summary.modified} modified, {summary.removed} removed, "
        f"{summary.holdings_synced} holding(s)."
    )


@app.command("send-digest")
def send_digest(
    start: str | None = typer.Option(None, help="Start date YYYY-MM-DD"),
    end: str | None = typer.Option(None, help="End date YYYY-MM-DD"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Render without sending email"),
    force: bool = typer.Option(False, "--force", help="Send even if already sent for this window"),
    output: Path | None = typer.Option(None, help="Optional path to write rendered HTML"),
) -> None:
    """Build and send (or preview) the bi-weekly spending digest email."""
    settings = Settings()
    tz = ZoneInfo(settings.timezone)
    today = datetime.now(tz).date()

    if start and end:
        period_start = date.fromisoformat(start)
        period_end = date.fromisoformat(end)
    else:
        period_start, period_end = get_completed_biweekly_window(settings.digest_anchor_date, today)

    engine = create_db_engine(settings.database_url)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    digest_service = DigestService(
        settings=settings,
        reporting=ReportingService(),
        email_sender=build_email_sender(settings),
    )

    try:
        with session_factory() as session:
            result = digest_service.send_biweekly_digest(
                session,
                period_start=period_start,
                period_end=period_end,
                dry_run=dry_run,
                force=force,
            )
    finally:
        engine.dispose()

    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result.html_body, encoding="utf-8")
        typer.echo(f"Wrote HTML preview to {output}")

    typer.echo(f"Subject: {result.subject}")
    typer.echo(f"Sent: {result.sent} (skipped_reason={result.skipped_reason})")


@app.command("seed-demo")
def seed_demo() -> None:
    """Seed sample Wealthsimple Cash & Credit Card CAD transactions for local testing."""
    settings = Settings()
    engine = create_db_engine(settings.database_url)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    cipher = TokenCipher(settings.encryption_key)
    today = datetime.now(ZoneInfo(settings.timezone)).date()

    with session_factory() as session:
        existing = session.scalar(
            select(PlaidItem).where(PlaidItem.plaid_item_id == "demo_wealthsimple_item")
        )
        if existing is not None:
            typer.echo("Demo data already exists; skipping.")
            return

        item = PlaidItem(
            plaid_item_id="demo_wealthsimple_item",
            institution_id="ins_demo_ws",
            institution_name="Wealthsimple (Demo)",
            encrypted_access_token=cipher.encrypt("demo-access-token"),
            status="demo",
            last_synced_at=datetime.now(ZoneInfo(settings.timezone)),
        )
        session.add(item)
        session.flush()

        cash = Account(
            plaid_item_id=item.id,
            plaid_account_id="demo_ws_cash",
            name="Wealthsimple Cash",
            official_name="Wealthsimple Cash Account",
            type="depository",
            subtype="checking",
            mask="4821",
            currency="CAD",
            current_balance_cents=342550,
            available_balance_cents=342550,
        )
        card = Account(
            plaid_item_id=item.id,
            plaid_account_id="demo_ws_card",
            name="Wealthsimple Visa",
            official_name="Wealthsimple Visa Infinite",
            type="credit",
            subtype="credit card",
            mask="9014",
            currency="CAD",
            current_balance_cents=64820,
        )
        session.add_all([cash, card])
        session.flush()

        # Realistic CAD transactions covering the last 28 days (two 14-day windows)
        sample_rows: list[tuple[int, Account, str, str, int, str, str, bool]] = [
            # Current 14-day window (0..13 days ago)
            (1, card, "Loblaws", "LOBLAWS #1042", 12845, "GROCERIES", "GROCERIES", False),
            (
                2,
                card,
                "Tim Hortons",
                "TIM HORTONS #2291",
                675,
                "FOOD_AND_DRINK",
                "FOOD_AND_DRINK_COFFEE",
                False,
            ),
            (
                3,
                card,
                "Uber",
                "UBER TRIP",
                2430,
                "TRANSPORTATION",
                "TRANSPORTATION_TAXIS_AND_RIDE_SHARES",
                False,
            ),
            (
                4,
                card,
                "Spotify",
                "SPOTIFY CANADA",
                1299,
                "SUBSCRIPTIONS",
                "ENTERTAINMENT_MUSIC_AND_AUDIO",
                False,
            ),
            (
                5,
                cash,
                "E-Transfer Rent",
                "RENT LANDLORD",
                95000,
                "RENT_AND_UTILITIES",
                "RENT_AND_UTILITIES_RENT",
                False,
            ),
            (6, card, "No Frills", "NO FRILLS #3812", 8910, "GROCERIES", "GROCERIES", False),
            (
                7,
                card,
                "Chipotle",
                "CHIPOTLE TORONTO",
                1945,
                "FOOD_AND_DRINK",
                "FOOD_AND_DRINK_RESTAURANT",
                False,
            ),
            (
                8,
                card,
                "Amazon.ca",
                "AMZN MKTP CA",
                6499,
                "GENERAL_MERCHANDISE",
                "GENERAL_MERCHANDISE_ONLINE_MARKETPLACES",
                False,
            ),
            (
                9,
                card,
                "Amazon.ca Refund",
                "AMZN MKTP CA REFUND",
                -2199,
                "GENERAL_MERCHANDISE",
                "GENERAL_MERCHANDISE_ONLINE_MARKETPLACES",
                False,
            ),
            (
                10,
                card,
                "Presto Transit",
                "PRESTO AUTO LOAD",
                5000,
                "TRANSPORTATION",
                "TRANSPORTATION_PUBLIC_TRANSIT",
                False,
            ),
            (
                11,
                card,
                "Cineplex",
                "CINEPLEX ODEON",
                3250,
                "ENTERTAINMENT",
                "ENTERTAINMENT_MOVIES",
                False,
            ),
            (
                12,
                cash,
                "Wealthsimple Visa Payment",
                "TRANSFER TO VISA",
                45000,
                "TRANSFER_OUT",
                "TRANSFER_OUT_INTERNAL_ACCOUNT_TRANSFER",
                True,
            ),
            (
                13,
                cash,
                "Employer Payroll",
                "DIRECT DEPOSIT PAYROLL",
                -185000,
                "INCOME",
                "INCOME_WAGES",
                True,
            ),
            # Prior 14-day window (14..27 days ago)
            (15, card, "Loblaws", "LOBLAWS #1042", 14210, "GROCERIES", "GROCERIES", False),
            (
                17,
                card,
                "Starbucks",
                "STARBUCKS #812",
                890,
                "FOOD_AND_DRINK",
                "FOOD_AND_DRINK_COFFEE",
                False,
            ),
            (
                19,
                cash,
                "Enbridge Gas",
                "ENBRIDGE UTIL",
                7450,
                "RENT_AND_UTILITIES",
                "RENT_AND_UTILITIES_GAS_AND_ELECTRICITY",
                False,
            ),
            (21, card, "No Frills", "NO FRILLS #3812", 7640, "GROCERIES", "GROCERIES", False),
            (
                22,
                card,
                "Shoppers Drug Mart",
                "SHOPPERS DRUG MART",
                3875,
                "PERSONAL_CARE",
                "PERSONAL_CARE_PHARMACY",
                False,
            ),
            (
                24,
                card,
                "Presto Transit",
                "PRESTO AUTO LOAD",
                5000,
                "TRANSPORTATION",
                "TRANSPORTATION_PUBLIC_TRANSIT",
                False,
            ),
            (
                26,
                card,
                "Indigo",
                "INDIGO BOOKS",
                4120,
                "GENERAL_MERCHANDISE",
                "GENERAL_MERCHANDISE_BOOKSTORES",
                False,
            ),
            (
                27,
                card,
                "Steam Games",
                "STEAM PURCHASE",
                2999,
                "ENTERTAINMENT",
                "ENTERTAINMENT_VIDEO_GAMES",
                False,
            ),
        ]
        for idx, (days_ago, acct, merchant, raw, amt, pcat, dcat, excl) in enumerate(sample_rows):
            session.add(
                Transaction(
                    account_id=acct.id,
                    plaid_transaction_id=f"demo_tx_{idx}",
                    date=today - timedelta(days=days_ago),
                    authorized_date=today - timedelta(days=days_ago),
                    name=raw,
                    merchant_name=merchant,
                    amount_cents=amt,
                    currency="CAD",
                    plaid_category_primary=pcat,
                    plaid_category_detailed=dcat,
                    is_excluded=excl,
                    pending=False,
                )
            )
        session.commit()
    engine.dispose()
    typer.echo(f"Seeded demo Wealthsimple transactions into {settings.database_url}")


@app.command("clear-demo")
def clear_demo() -> None:
    """Remove the seeded demo institution and its cascaded accounts/transactions."""
    settings = Settings()
    engine = create_db_engine(settings.database_url)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            existing = session.scalar(
                select(PlaidItem).where(PlaidItem.plaid_item_id == "demo_wealthsimple_item")
            )
            if existing is None:
                typer.echo("No demo data found.")
                return
            session.delete(existing)
            session.commit()
    finally:
        engine.dispose()
    typer.echo("Removed demo Wealthsimple data.")


if __name__ == "__main__":
    app()
