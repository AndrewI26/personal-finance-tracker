"""Strongly typed Plaid client adapter built on plaid-python v49."""

from __future__ import annotations

import datetime as dt
import logging
import math
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Literal, Protocol, cast

from plaid.client import Plaid
from plaid.core.api_error import ApiError
from plaid.environment import PlaidEnvironment
from plaid.types.account_base import AccountBase
from plaid.types.investment_account import InvestmentAccount
from plaid.types.transaction import Transaction as PlaidSdkTransaction
from pydantic import BaseModel, Field

from finance_tracker.money import dollars_to_cents

logger = logging.getLogger(__name__)


def _extract_plaid_error_fields(exc: ApiError) -> tuple[str | None, str | None, str | None]:
    """Extract (error_code, error_message, display_message) from dict or PlaidError model."""
    body = exc.body
    if isinstance(body, dict):
        return (
            body.get("error_code"),
            body.get("error_message"),
            body.get("display_message"),
        )
    if body is not None:
        return (
            getattr(body, "error_code", None),
            getattr(body, "error_message", None),
            getattr(body, "display_message", None),
        )
    return None, None, None


def format_plaid_api_error(exc: ApiError) -> str:
    """Extract a concise human-readable message from a plaid-python v49 ApiError."""
    error_code, error_msg, display_msg = _extract_plaid_error_fields(exc)
    if isinstance(display_msg, str) and display_msg.strip():
        return display_msg
    if error_code and error_msg:
        return f"{error_code}: {error_msg}"
    if error_msg:
        return str(error_msg)
    return "Plaid request failed. Check your server logs and credentials."


class LinkTokenResult(BaseModel):
    """Result from creating a Plaid Link token."""

    link_token: str
    expiration: str


class ExchangeTokenResult(BaseModel):
    """Result from exchanging a Plaid public_token for a persistent access_token."""

    access_token: str
    item_id: str


class PlaidAccountDTO(BaseModel):
    """Normalized bank, credit card, or investment account snapshot."""

    plaid_account_id: str
    name: str
    official_name: str | None = None
    type: str
    subtype: str | None = None
    mask: str | None = None
    currency: str = "CAD"
    current_balance_cents: int = 0
    available_balance_cents: int | None = None


class PlaidTransactionDTO(BaseModel):
    """Normalized transaction DTO using integer cents (+ outflow, - inflow/refund)."""

    plaid_transaction_id: str
    plaid_account_id: str
    date: dt.date
    authorized_date: dt.date | None = None
    name: str
    merchant_name: str | None = None
    amount_cents: int
    currency: str = "CAD"
    primary_category: str = "OTHER"
    detailed_category: str = "OTHER"
    pending: bool = False
    pending_transaction_id: str | None = None


class PlaidSyncBatch(BaseModel):
    """Single page returned from Plaid /transactions/sync."""

    accounts: list[PlaidAccountDTO] = Field(default_factory=list)
    added: list[PlaidTransactionDTO] = Field(default_factory=list)
    modified: list[PlaidTransactionDTO] = Field(default_factory=list)
    removed_ids: list[str] = Field(default_factory=list)
    next_cursor: str
    has_more: bool


class PlaidHoldingDTO(BaseModel):
    """Normalized investment holding snapshot."""

    plaid_account_id: str
    security_id: str
    security_name: str
    ticker_symbol: str | None = None
    quantity: Decimal
    institution_value_cents: int
    cost_basis_cents: int | None = None
    currency: str = "CAD"
    as_of_date: dt.date


class PlaidInvestmentTransactionDTO(BaseModel):
    """Normalized historical investment transaction DTO."""

    plaid_investment_transaction_id: str
    plaid_account_id: str
    security_id: str | None = None
    ticker_symbol: str | None = None
    date: dt.date
    name: str
    type: str
    subtype: str | None = None
    quantity: Decimal
    amount_cents: int
    price_cents: int = 0
    currency: str = "CAD"


class FinanceProvider(Protocol):
    """Abstract interface for banking/transaction providers."""

    def create_link_token(self, user_id: str, include_investments: bool = False) -> LinkTokenResult:
        """Create a short-lived Link token to launch Plaid Link in the browser."""
        ...

    def exchange_public_token(self, public_token: str) -> ExchangeTokenResult:
        """Exchange a Link public_token for a persistent access_token and item_id."""
        ...

    def sync_transactions(self, access_token: str, cursor: str | None = None) -> PlaidSyncBatch:
        """Fetch an incremental page of account & transaction changes."""
        ...

    def get_investment_holdings(
        self, access_token: str
    ) -> tuple[list[PlaidAccountDTO], list[PlaidHoldingDTO]]:
        """Fetch investment accounts and holdings snapshots for a linked item."""
        ...

    def get_investment_transactions(
        self, access_token: str, start_date: dt.date, end_date: dt.date
    ) -> list[PlaidInvestmentTransactionDTO]:
        """Fetch historical investment transactions within [start_date, end_date]."""
        ...


def _to_cents(value: float | int | Decimal | None) -> int:
    if value is None:
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    dec = Decimal(str(value))
    if not dec.is_finite():
        return 0
    return dollars_to_cents(dec)


def _parse_date(raw: str | dt.date | dt.datetime | None) -> dt.date | None:
    if raw is None:
        return None
    if isinstance(raw, dt.datetime):
        return raw.date()
    if isinstance(raw, dt.date):
        return raw
    return dt.date.fromisoformat(raw)


def _map_account(acct: AccountBase | InvestmentAccount) -> PlaidAccountDTO:
    balances = acct.balances
    currency = balances.iso_currency_code or balances.unofficial_currency_code or "CAD"
    available_cents = _to_cents(balances.available) if balances.available is not None else None
    return PlaidAccountDTO(
        plaid_account_id=acct.account_id,
        name=acct.name,
        official_name=acct.official_name,
        type=str(acct.type),
        subtype=str(acct.subtype) if acct.subtype is not None else None,
        mask=acct.mask,
        currency=currency,
        current_balance_cents=_to_cents(balances.current),
        available_balance_cents=available_cents,
    )


def _map_transaction(tx: PlaidSdkTransaction) -> PlaidTransactionDTO:
    pfc = tx.personal_finance_category
    primary = pfc.primary if pfc is not None and pfc.primary else "OTHER"
    detailed = pfc.detailed if pfc is not None and pfc.detailed else primary
    tx_date = _parse_date(tx.date)
    if tx_date is None:
        raise ValueError(f"Plaid transaction {tx.transaction_id} is missing a date")
    currency = tx.iso_currency_code or tx.unofficial_currency_code or "CAD"
    return PlaidTransactionDTO(
        plaid_transaction_id=tx.transaction_id,
        plaid_account_id=tx.account_id,
        date=tx_date,
        authorized_date=_parse_date(tx.authorized_date),
        name=tx.name or tx.original_description or "Transaction",
        merchant_name=tx.merchant_name,
        amount_cents=_to_cents(tx.amount),
        currency=currency,
        primary_category=primary,
        detailed_category=detailed,
        pending=bool(tx.pending),
        pending_transaction_id=tx.pending_transaction_id,
    )


class PlaidClient:
    """Concrete FinanceProvider wrapping the official plaid-python v49 SDK."""

    def __init__(
        self,
        *,
        client_id: str,
        secret: str,
        environment: Literal["sandbox", "production"] = "sandbox",
        country_codes: Sequence[str] = ("CA",),
        client_name: str = "Personal Finance Tracker",
    ) -> None:
        env = (
            PlaidEnvironment.PRODUCTION if environment == "production" else PlaidEnvironment.SANDBOX
        )
        self._client = Plaid(client_id=client_id, secret=secret, environment=env, timeout=30.0)
        self._country_codes = list(country_codes)
        self._client_name = client_name

    def create_link_token(self, user_id: str, include_investments: bool = False) -> LinkTokenResult:
        products: list[str] = ["transactions"]
        optional_products: list[str] | None = ["investments"] if include_investments else None
        kwargs: dict[str, Any] = {
            "client_name": self._client_name,
            "language": "en",
            "country_codes": cast(Any, self._country_codes),
            "user": {"client_user_id": user_id},
            "products": cast(Any, products),
        }
        if optional_products is not None:
            kwargs["optional_products"] = cast(Any, optional_products)
        try:
            response = self._client.link.create_token(**kwargs)
        except ApiError as exc:
            error_code, _, _ = _extract_plaid_error_fields(exc)
            if optional_products is not None and error_code in (
                "INVALID_PRODUCT",
                "PRODUCTS_NOT_SUPPORTED",
            ):
                logger.warning(
                    "Plaid Investments product not enabled; retrying Link token "
                    "with transactions only."
                )
                kwargs.pop("optional_products", None)
                response = self._client.link.create_token(**kwargs)
            else:
                raise
        expiration = (
            response.expiration.isoformat()
            if isinstance(response.expiration, dt.datetime)
            else str(response.expiration)
        )
        return LinkTokenResult(link_token=response.link_token, expiration=expiration)

    def exchange_public_token(self, public_token: str) -> ExchangeTokenResult:
        response = self._client.item.exchange_public_token(public_token=public_token)
        return ExchangeTokenResult(access_token=response.access_token, item_id=response.item_id)

    def sync_transactions(self, access_token: str, cursor: str | None = None) -> PlaidSyncBatch:
        if cursor is not None:
            response = self._client.transactions.sync(access_token=access_token, cursor=cursor)
        else:
            response = self._client.transactions.sync(access_token=access_token)
        removed_ids = [item.transaction_id for item in response.removed if item.transaction_id]
        return PlaidSyncBatch(
            accounts=[_map_account(a) for a in response.accounts],
            added=[_map_transaction(t) for t in response.added],
            modified=[_map_transaction(t) for t in response.modified],
            removed_ids=removed_ids,
            next_cursor=response.next_cursor,
            has_more=bool(response.has_more),
        )

    def get_investment_holdings(
        self, access_token: str
    ) -> tuple[list[PlaidAccountDTO], list[PlaidHoldingDTO]]:
        response = self._client.investments.get_holdings(access_token=access_token)
        securities = {sec.security_id: sec for sec in response.securities}
        today = dt.date.today()
        holdings: list[PlaidHoldingDTO] = []
        for holding in response.holdings:
            sec = securities.get(holding.security_id)
            sec_name = (
                (sec.name if sec and sec.name else None)
                or (sec.ticker_symbol if sec and sec.ticker_symbol else None)
                or holding.security_id
            )
            ticker = sec.ticker_symbol if sec is not None else None
            currency = (
                holding.iso_currency_code
                or holding.unofficial_currency_code
                or (sec.iso_currency_code if sec is not None else None)
                or "CAD"
            )
            as_of = _parse_date(holding.institution_price_as_of) or today
            cost_basis_cents = (
                _to_cents(holding.cost_basis) if holding.cost_basis is not None else None
            )
            holdings.append(
                PlaidHoldingDTO(
                    plaid_account_id=holding.account_id,
                    security_id=holding.security_id,
                    security_name=sec_name,
                    ticker_symbol=ticker,
                    quantity=Decimal(str(holding.quantity))
                    if holding.quantity is not None
                    else Decimal("0"),
                    institution_value_cents=_to_cents(holding.institution_value),
                    cost_basis_cents=cost_basis_cents,
                    currency=currency,
                    as_of_date=as_of,
                )
            )
        return [_map_account(a) for a in response.accounts], holdings

    def get_investment_transactions(
        self, access_token: str, start_date: dt.date, end_date: dt.date
    ) -> list[PlaidInvestmentTransactionDTO]:
        pager = self._client.investments.get_transactions(
            access_token=access_token,
            start_date=start_date,
            end_date=end_date,
        )
        ticker_by_sec_id: dict[str, str | None] = {}
        currency_by_sec_id: dict[str, str | None] = {}
        raw_items: list[Any] = []
        for page in pager.iter_pages():
            resp = page.response
            for sec in getattr(resp, "securities", None) or []:
                ticker_by_sec_id[sec.security_id] = sec.ticker_symbol
                currency_by_sec_id[sec.security_id] = (
                    sec.iso_currency_code or sec.unofficial_currency_code
                )
            if page.items:
                raw_items.extend(page.items)

        results: list[PlaidInvestmentTransactionDTO] = []
        for tx in raw_items:
            tx_date = _parse_date(tx.date)
            if tx_date is None:
                continue
            sec_id: str | None = tx.security_id
            currency = (
                tx.iso_currency_code
                or tx.unofficial_currency_code
                or (currency_by_sec_id.get(sec_id) if sec_id else None)
                or "CAD"
            )
            qty = Decimal(str(tx.quantity)) if tx.quantity is not None else Decimal("0")
            results.append(
                PlaidInvestmentTransactionDTO(
                    plaid_investment_transaction_id=tx.investment_transaction_id,
                    plaid_account_id=tx.account_id,
                    security_id=sec_id,
                    ticker_symbol=ticker_by_sec_id.get(sec_id) if sec_id else None,
                    date=tx_date,
                    name=tx.name or str(tx.type or "Investment transaction"),
                    type=str(tx.type or "other"),
                    subtype=str(tx.subtype) if tx.subtype is not None else None,
                    quantity=qty,
                    amount_cents=_to_cents(tx.amount),
                    price_cents=_to_cents(tx.price),
                    currency=currency,
                )
            )
        return results
