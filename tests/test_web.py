"""Integration tests for FastAPI web routes, HTMX endpoints, CSV export, and Plaid API."""

from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from plaid.core.api_error import ApiError
from sqlalchemy import select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from finance_tracker.cli import app as cli_app
from finance_tracker.config import Settings
from finance_tracker.db.models import (
    Account,
    CategoryRule,
    InvestmentHolding,
    PlaidItem,
    Transaction,
)
from finance_tracker.integrations.plaid_client import (
    PlaidClient,
    _parse_date,
    format_plaid_api_error,
)
from finance_tracker.scheduler import describe_schedule
from finance_tracker.security import TokenCipher
from finance_tracker.services.categorization import category_tone


def test_health_and_pages_render(client: TestClient) -> None:
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/").status_code == 200
    assert client.get("/transactions").status_code == 200
    assert client.get("/connect").status_code == 200
    assert client.get("/digest/preview").status_code == 200
    assert client.get("/investments").status_code == 200


def test_plaid_link_token_and_exchange_flow(client: TestClient) -> None:
    tok_res = client.post("/api/plaid/link-token")
    assert tok_res.status_code == 200
    assert tok_res.json()["link_token"].startswith("link-sandbox-")

    ex_res = client.post(
        "/api/plaid/exchange",
        json={"public_token": "pub-123", "institution_name": "Wealthsimple"},
    )
    assert ex_res.status_code == 200
    assert ex_res.json()["item_id"] == "item-pub-123"

    sync_res = client.post("/api/plaid/sync")
    assert sync_res.status_code == 200
    assert sync_res.json()["items_synced"] == 1


def test_htmx_category_override_saves_rule_and_csv_export(
    client: TestClient, db_session: Session, cipher: TokenCipher
) -> None:
    item = PlaidItem(
        plaid_item_id="i_web",
        institution_name="Wealthsimple",
        encrypted_access_token=cipher.encrypt("tok"),
        status="active",
    )
    db_session.add(item)
    db_session.flush()
    acct = Account(
        plaid_item_id=item.id,
        plaid_account_id="a_web",
        name="WS Card",
        type="credit",
        subtype="credit card",
        currency="CAD",
        current_balance_cents=0,
    )
    db_session.add(acct)
    db_session.flush()
    tx = Transaction(
        account_id=acct.id,
        plaid_transaction_id="tx_web_1",
        date=date.today(),
        name="BEANFIELD METROCONNECT",
        merchant_name="Beanfield",
        amount_cents=5650,
        plaid_category_primary="GENERAL_SERVICES",
        plaid_category_detailed="GENERAL_SERVICES",
    )
    db_session.add(tx)
    db_session.commit()

    res = client.post(
        f"/transactions/{tx.id}/category",
        data={
            "category": "RENT_AND_UTILITIES",
            "is_excluded": "false",
            "save_rule": "true",
        },
        headers={"HX-Request": "true"},
    )
    assert res.status_code == 200
    assert "Rule saved" in res.text
    assert 'data-tone="indigo"' in res.text
    assert "cat-badge" in res.text

    rule = db_session.scalar(select(CategoryRule).where(CategoryRule.match_pattern == "Beanfield"))
    assert rule is not None
    assert rule.target_category == "RENT_AND_UTILITIES"

    csv_res = client.get("/transactions/export.csv")
    assert csv_res.status_code == 200
    assert "Beanfield,Rent & Utilities,56.50,CAD" in csv_res.text


def test_dashboard_and_activity_render_with_transactions(
    client: TestClient, db_session: Session, cipher: TokenCipher
) -> None:
    item = PlaidItem(
        plaid_item_id="i_ui",
        institution_name="Wealthsimple",
        encrypted_access_token=cipher.encrypt("tok"),
        status="active",
    )
    db_session.add(item)
    db_session.flush()
    acct = Account(
        plaid_item_id=item.id,
        plaid_account_id="a_ui",
        name="Wealthsimple Cash",
        type="depository",
        subtype="checking",
        mask="4821",
        currency="CAD",
        current_balance_cents=342550,
    )
    db_session.add(acct)
    db_session.flush()
    db_session.add(
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="tx_ui_1",
            date=date.today(),
            name="LOBLAWS #1042",
            merchant_name="Loblaws",
            amount_cents=12845,
            plaid_category_primary="GROCERIES",
            plaid_category_detailed="GROCERIES",
        )
    )
    db_session.add(
        InvestmentHolding(
            account_id=acct.id,
            security_id="sec_xeqt",
            security_name="iShares Core Equity ETF",
            ticker_symbol="XEQT",
            quantity="100",
            institution_value_cents=320000,
            cost_basis_cents=290000,
            currency="CAD",
            as_of_date=date.today(),
        )
    )
    db_session.add(
        CategoryRule(
            match_pattern="Loblaws",
            target_category="GROCERIES",
            mark_excluded=False,
            priority=50,
        )
    )
    db_session.commit()

    assert category_tone("GROCERIES") == "emerald"
    assert category_tone("FOOD_AND_DRINK") == "amber"
    assert category_tone("TRANSPORTATION") == "sky"
    assert category_tone("UNKNOWN_CODE") == "stone"

    for path, expected in [
        ("/", "$128.45"),
        ("/transactions", "Loblaws"),
        ("/connect", "Wealthsimple Cash"),
        ("/investments", "XEQT"),
        ("/digest/preview", "Bi-weekly digest"),
    ]:
        resp = client.get(path)
        assert resp.status_code == 200
        assert expected in resp.text
        assert 'id="theme-toggle"' in resp.text
        assert "html.dark" in resp.text
        assert "ws-theme" in resp.text
        assert "bg-slate-950" not in resp.text
        if path in ("/", "/transactions"):
            assert 'data-tone="emerald"' in resp.text


def test_schedule_inspector_api_and_cli(client: TestClient) -> None:
    tz = ZoneInfo("America/Toronto")
    cfg = Settings(
        _env_file=None,
        encryption_key=TokenCipher.generate_key(),
        timezone="America/Toronto",
        sync_cron_hour=6,
        digest_anchor_date=date(2026, 12, 27),
        digest_hour=9,
    )
    now = datetime(2026, 12, 27, 15, 0, tzinfo=tz)
    status = describe_schedule(cfg, now=now)
    assert [j.id for j in status.jobs] == ["daily_plaid_sync", "biweekly_digest_check"]
    assert status.jobs[0].next_run_at == datetime(2026, 12, 28, 6, 0, tzinfo=tz)
    assert status.jobs[1].next_run_at == datetime(2027, 1, 10, 9, 0, tzinfo=tz)
    assert status.upcoming_digests[0].period_start == date(2026, 12, 27)
    assert status.upcoming_digests[0].period_end == date(2027, 1, 9)

    api_res = client.get("/api/schedule")
    assert api_res.status_code == 200
    body = api_res.json()
    assert len(body["jobs"]) == 2
    assert len(body["upcoming_digests"]) == 3

    with patch("finance_tracker.cli.Settings", return_value=cfg):
        cli_res = CliRunner().invoke(cli_app, ["schedule"])
    assert cli_res.exit_code == 0
    assert "daily_plaid_sync" in cli_res.output
    assert "biweekly_digest_check" in cli_res.output


def test_security_headers_csrf_csv_injection_and_plaid_error_model(
    client: TestClient, db_session: Session, cipher: TokenCipher
) -> None:
    # Security headers present
    health = client.get("/health")
    assert health.headers["x-content-type-options"] == "nosniff"
    assert health.headers["x-frame-options"] == "DENY"
    assert health.headers["referrer-policy"] == "same-origin"

    # Cross-origin POST rejected
    csrf_res = client.post("/api/plaid/sync", headers={"Origin": "https://evil.example"})
    assert csrf_res.status_code == 403

    # Inverted date ranges rejected cleanly
    assert client.get("/?start=2026-12-27&end=2026-12-01").status_code == 400
    assert client.get("/transactions?start=2026-12-27&end=2026-12-01").status_code == 400

    # Secrets hidden from Settings repr
    secret_cfg = Settings(
        _env_file=None,
        encryption_key=TokenCipher.generate_key(),
        plaid_secret="super-secret-plaid",
        smtp_password="super-secret-smtp",
        resend_api_key="super-secret-resend",
    )
    rendered_repr = repr(secret_cfg)
    assert "super-secret-plaid" not in rendered_repr
    assert "super-secret-smtp" not in rendered_repr
    assert "super-secret-resend" not in rendered_repr

    # CSV formula injection neutralized
    item = PlaidItem(
        plaid_item_id="i_csv",
        institution_name="Wealthsimple",
        encrypted_access_token=cipher.encrypt("tok"),
        status="active",
    )
    db_session.add(item)
    db_session.flush()
    acct = Account(
        plaid_item_id=item.id,
        plaid_account_id="a_csv",
        name="WS Cash",
        type="depository",
        subtype="checking",
        currency="CAD",
        current_balance_cents=0,
    )
    db_session.add(acct)
    db_session.flush()
    db_session.add(
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="tx_csv_1",
            date=date.today(),
            name="=CMD('calc')",
            merchant_name="=SUM(A1:A2)",
            amount_cents=100,
            plaid_category_primary="OTHER",
            plaid_category_detailed="OTHER",
        )
    )
    db_session.commit()
    csv_res = client.get("/transactions/export.csv")
    assert "'=SUM(A1:A2)" in csv_res.text

    # PlaidError model (not dict) parsed properly by format_plaid_api_error
    err_obj = SimpleNamespace(
        error_code="INVALID_PRODUCT",
        error_message="product not enabled",
        display_message=None,
    )
    api_err = ApiError(status_code=400, body=err_obj)
    assert format_plaid_api_error(api_err) == "INVALID_PRODUCT: product not enabled"


def test_cli_seed_digest_and_clear_isolated(tmp_path: Path) -> None:
    db_file = tmp_path / "cli_test.db"
    out_html = tmp_path / "preview.html"
    cfg = Settings(
        _env_file=None,
        database_url=f"sqlite:///{db_file}",
        encryption_key=TokenCipher.generate_key(),
        email_provider="console",
        email_to="test@example.com",
    )
    runner = CliRunner()
    with patch("finance_tracker.cli.Settings", return_value=cfg):
        assert runner.invoke(cli_app, ["generate-key"]).exit_code == 0
        assert runner.invoke(cli_app, ["seed-demo"]).exit_code == 0
        # Idempotent re-seed
        second_seed = runner.invoke(cli_app, ["seed-demo"])
        assert second_seed.exit_code == 0
        assert "already exists" in second_seed.output
        dig = runner.invoke(cli_app, ["send-digest", "--dry-run", "--output", str(out_html)])
        assert dig.exit_code == 0
        assert out_html.exists()
        assert "Bi-weekly summary" in out_html.read_text(encoding="utf-8")
        assert runner.invoke(cli_app, ["clear-demo"]).exit_code == 0
        empty_clear = runner.invoke(cli_app, ["clear-demo"])
        assert empty_clear.exit_code == 0
        assert "No demo data found" in empty_clear.output


def test_plaid_datetime_expiration_and_delete_item(
    client: TestClient, db_session: Session, cipher: TokenCipher
) -> None:
    # Ensure PlaidClient normalizes v49 datetime expiration to ISO string
    pc = PlaidClient(client_id="cid", secret="sec", environment="sandbox")
    exp = datetime(2026, 12, 27, 20, 10, 4, tzinfo=UTC)
    pc._client.link.create_token = lambda **_kwargs: SimpleNamespace(
        link_token="link-sandbox-abc",
        expiration=exp,
    )
    res = pc.create_link_token("primary-owner", include_investments=True)
    assert res.link_token == "link-sandbox-abc"
    assert res.expiration == exp.isoformat()
    assert _parse_date(exp) == date(2026, 12, 27)

    # Ensure DELETE /api/plaid/items/{id} removes institution and cascaded tx
    item = PlaidItem(
        plaid_item_id="i_del",
        institution_name="To Remove",
        encrypted_access_token=cipher.encrypt("tok"),
        status="demo",
    )
    db_session.add(item)
    db_session.flush()
    acct = Account(
        plaid_item_id=item.id,
        plaid_account_id="a_del",
        name="Demo Cash",
        type="depository",
        subtype="checking",
        currency="CAD",
        current_balance_cents=0,
    )
    db_session.add(acct)
    db_session.flush()
    db_session.add(
        Transaction(
            account_id=acct.id,
            plaid_transaction_id="tx_del",
            date=date.today(),
            name="Coffee",
            amount_cents=500,
            plaid_category_primary="FOOD_AND_DRINK",
            plaid_category_detailed="FOOD_AND_DRINK_COFFEE",
        )
    )
    db_session.commit()

    item_id = item.id
    del_res = client.delete(f"/api/plaid/items/{item_id}")
    assert del_res.status_code == 200
    assert del_res.json() == {"removed": True, "institution_name": "To Remove"}
    db_session.expire_all()
    assert db_session.get(PlaidItem, item_id) is None
    assert (
        db_session.scalar(select(Transaction).where(Transaction.plaid_transaction_id == "tx_del"))
        is None
    )
