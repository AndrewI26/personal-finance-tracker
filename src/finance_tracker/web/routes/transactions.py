"""Transaction explorer, HTMX inline category override, rules, and CSV export."""

from __future__ import annotations

import csv
import io
from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from finance_tracker.db.models import CategoryRule, Transaction
from finance_tracker.money import cents_to_dollars
from finance_tracker.services.categorization import (
    CATEGORY_LABELS,
    CATEGORY_OPTIONS,
    category_label,
)
from finance_tracker.services.reporting import TransactionView
from finance_tracker.web.deps import AppContainer, get_container, get_db_session

router = APIRouter()

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: str) -> str:
    """Prefix leading spreadsheet formula characters to prevent CSV injection."""
    if value.startswith(_CSV_FORMULA_PREFIXES):
        return f"'{value}"
    return value


@router.get("/transactions", response_class=HTMLResponse)
def list_transactions_page(
    request: Request,
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    category: str | None = Query(default=None),
    account_id: int | None = Query(default=None),
    search: str | None = Query(default=None),
    include_excluded: bool = Query(default=True),
    container: AppContainer = Depends(get_container),
    session: Session = Depends(get_db_session),
) -> HTMLResponse:
    """Render the searchable transaction table (returns partial table for HTMX)."""
    if start is not None and end is not None and start > end:
        raise HTTPException(status_code=400, detail="Start date must be on or before end date.")
    txs = container.reporting.list_transactions(
        session,
        period_start=start,
        period_end=end,
        category=category or None,
        account_id=account_id,
        search=search or None,
        include_excluded=include_excluded,
    )
    accounts = container.reporting.list_accounts(session)
    context = {
        "nav_active": "transactions",
        "transactions": txs,
        "accounts": accounts,
        "category_options": CATEGORY_OPTIONS,
        "filters": {
            "start": start.isoformat() if start else "",
            "end": end.isoformat() if end else "",
            "category": category or "",
            "account_id": account_id,
            "search": search or "",
            "include_excluded": include_excluded,
        },
        "enable_investments": container.settings.enable_investments,
    }
    if request.headers.get("HX-Request") == "true":
        return container.templates.TemplateResponse(
            request, "partials/transactions_table.html", context
        )
    return container.templates.TemplateResponse(request, "transactions.html", context)


@router.post("/transactions/{tx_id}/category", response_class=HTMLResponse)
def update_transaction_category(
    request: Request,
    tx_id: int,
    category: str = Form(...),
    is_excluded: bool = Form(default=False),
    save_rule: bool = Form(default=False),
    container: AppContainer = Depends(get_container),
    session: Session = Depends(get_db_session),
) -> HTMLResponse:
    """Update a transaction's category/exclusion flag inline via HTMX."""
    tx = session.scalar(
        select(Transaction).options(joinedload(Transaction.account)).where(Transaction.id == tx_id)
    )
    if tx is None:
        raise HTTPException(status_code=404, detail="Transaction not found")

    if category not in CATEGORY_LABELS:
        raise HTTPException(status_code=400, detail=f"Unknown category: {category}")

    tx.override_category = category
    tx.is_excluded = is_excluded

    if save_rule:
        pattern = (tx.merchant_name or tx.name).strip()
        if pattern:
            existing_rule = session.scalar(
                select(CategoryRule).where(CategoryRule.match_pattern == pattern)
            )
            if existing_rule is None:
                session.add(
                    CategoryRule(
                        match_pattern=pattern,
                        target_category=category,
                        mark_excluded=is_excluded,
                        priority=50,
                    )
                )
            else:
                existing_rule.target_category = category
                existing_rule.mark_excluded = is_excluded

    session.commit()
    view = TransactionView(
        id=tx.id,
        date=tx.date,
        account_id=tx.account_id,
        account_name=tx.account.name,
        display_name=tx.display_name,
        raw_name=tx.name,
        category=tx.effective_category,
        category_label=category_label(tx.effective_category),
        has_override=tx.override_category is not None,
        amount_cents=tx.amount_cents,
        currency=tx.currency,
        is_excluded=tx.is_excluded,
        pending=tx.pending,
    )
    return container.templates.TemplateResponse(
        request,
        "partials/transaction_row.html",
        {
            "tx": view,
            "category_options": CATEGORY_OPTIONS,
            "saved_notice": "Rule saved" if save_rule else "Saved",
        },
    )


@router.get("/transactions/export.csv")
def export_transactions_csv(
    start: date | None = Query(default=None),
    end: date | None = Query(default=None),
    category: str | None = Query(default=None),
    account_id: int | None = Query(default=None),
    search: str | None = Query(default=None),
    include_excluded: bool = Query(default=True),
    container: AppContainer = Depends(get_container),
    session: Session = Depends(get_db_session),
) -> StreamingResponse:
    """Export filtered transactions as a UTF-8 CSV file."""
    if start is not None and end is not None and start > end:
        raise HTTPException(status_code=400, detail="Start date must be on or before end date.")
    txs = container.reporting.list_transactions(
        session,
        period_start=start,
        period_end=end,
        category=category or None,
        account_id=account_id,
        search=search or None,
        include_excluded=include_excluded,
        limit=10_000,
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        ["Date", "Account", "Merchant", "Category", "Amount", "Currency", "Excluded", "Pending"]
    )
    for tx in txs:
        writer.writerow(
            [
                tx.date.isoformat(),
                _csv_safe(tx.account_name),
                _csv_safe(tx.display_name),
                _csv_safe(tx.category_label),
                str(cents_to_dollars(tx.amount_cents)),
                tx.currency,
                "yes" if tx.is_excluded else "no",
                "yes" if tx.pending else "no",
            ]
        )
    buffer.seek(0)
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=transactions.csv"},
    )
