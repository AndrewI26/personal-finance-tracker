"""Plaid Link onboarding, token exchange, unlink, and manual sync routes."""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from plaid.core.api_error import ApiError
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from finance_tracker.db.models import CategoryRule, PlaidItem
from finance_tracker.integrations.plaid_client import format_plaid_api_error
from finance_tracker.web.deps import AppContainer, get_container, get_db_session

logger = logging.getLogger(__name__)

router = APIRouter()


class ExchangeTokenPayload(BaseModel):
    """Browser callback payload after a user completes Plaid Link."""

    public_token: str
    institution_id: str | None = None
    institution_name: str = "Wealthsimple"


class SyncResponse(BaseModel):
    """JSON summary returned by manual sync endpoint."""

    items_synced: int
    added: int
    modified: int
    removed: int
    holdings_synced: int


@router.get("/connect", response_class=HTMLResponse)
def connect_page(
    request: Request,
    container: AppContainer = Depends(get_container),
    session: Session = Depends(get_db_session),
) -> HTMLResponse:
    """Display linked institutions, account balances, Plaid Link button, and rules."""
    items = list(
        session.scalars(
            select(PlaidItem).options(joinedload(PlaidItem.accounts)).order_by(PlaidItem.id)
        ).unique()
    )
    rules = list(
        session.scalars(select(CategoryRule).order_by(CategoryRule.priority, CategoryRule.id))
    )
    return container.templates.TemplateResponse(
        request,
        "connect.html",
        {
            "nav_active": "connect",
            "items": items,
            "rules": rules,
            "plaid_configured": container.provider is not None,
            "plaid_env": container.settings.plaid_env,
            "enable_investments": container.settings.enable_investments,
        },
    )


@router.post("/api/plaid/link-token")
def create_link_token(
    container: AppContainer = Depends(get_container),
) -> dict[str, str]:
    """Create a Plaid Link token for browser onboarding."""
    if container.provider is None:
        raise HTTPException(
            status_code=503,
            detail="Plaid credentials are not configured. Set PLAID_CLIENT_ID and PLAID_SECRET.",
        )
    try:
        result = container.provider.create_link_token(
            user_id="primary-owner",
            include_investments=container.settings.enable_investments,
        )
    except ApiError as exc:
        msg = format_plaid_api_error(exc)
        logger.error("Plaid link-token error: %s", msg)
        raise HTTPException(status_code=400, detail=msg) from exc
    return {"link_token": result.link_token, "expiration": result.expiration}


@router.post("/api/plaid/exchange")
def exchange_public_token(
    payload: ExchangeTokenPayload,
    container: AppContainer = Depends(get_container),
    session: Session = Depends(get_db_session),
) -> dict[str, object]:
    """Exchange a Plaid public_token, store encrypted access_token, and run initial sync."""
    if container.provider is None or container.sync_service is None:
        raise HTTPException(
            status_code=503,
            detail="Plaid credentials are not configured.",
        )
    try:
        exchange = container.provider.exchange_public_token(payload.public_token)
    except ApiError as exc:
        msg = format_plaid_api_error(exc)
        logger.error("Plaid token exchange error: %s", msg)
        raise HTTPException(status_code=400, detail=msg) from exc

    encrypted = container.cipher.encrypt(exchange.access_token)

    item = session.scalar(select(PlaidItem).where(PlaidItem.plaid_item_id == exchange.item_id))
    if item is None:
        item = PlaidItem(
            plaid_item_id=exchange.item_id,
            institution_id=payload.institution_id,
            institution_name=payload.institution_name,
            encrypted_access_token=encrypted,
            status="active",
        )
        session.add(item)
        session.flush()
    else:
        item.encrypted_access_token = encrypted
        item.institution_name = payload.institution_name
        item.status = "active"
    session.commit()

    sync_warning: str | None = None
    try:
        summary = container.sync_service.sync_item(session, item)
        sync_payload: dict[str, int] = summary.model_dump()
    except ApiError as exc:
        sync_warning = format_plaid_api_error(exc)
        logger.error("Initial Plaid sync error for %s: %s", item.plaid_item_id, sync_warning)
        sync_payload = {
            "items_synced": 0,
            "added": 0,
            "modified": 0,
            "removed": 0,
            "holdings_synced": 0,
        }

    result: dict[str, object] = {
        "item_id": exchange.item_id,
        "institution_name": item.institution_name,
        "sync": sync_payload,
    }
    if sync_warning is not None:
        result["sync_warning"] = sync_warning
    return result


@router.post("/api/plaid/sync", response_model=SyncResponse)
def trigger_manual_sync(
    container: AppContainer = Depends(get_container),
    session: Session = Depends(get_db_session),
) -> SyncResponse:
    """Trigger an immediate incremental sync across all linked items."""
    if container.sync_service is None:
        raise HTTPException(
            status_code=503,
            detail="Plaid credentials are not configured.",
        )
    try:
        summary = container.sync_service.sync_all(session)
    except ApiError as exc:
        msg = format_plaid_api_error(exc)
        logger.error("Plaid manual sync error: %s", msg)
        raise HTTPException(status_code=400, detail=msg) from exc
    return SyncResponse(**summary.model_dump())


@router.delete("/api/plaid/items/{item_db_id}")
def delete_plaid_item(
    item_db_id: int,
    session: Session = Depends(get_db_session),
) -> dict[str, object]:
    """Remove a linked institution (or demo item) and its local accounts/transactions."""
    item = session.get(PlaidItem, item_db_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Institution not found")
    name = item.institution_name
    session.delete(item)
    session.commit()
    return {"removed": True, "institution_name": name}
