"""Exact currency conversion and formatting helpers using Decimal and integer cents."""

from decimal import ROUND_HALF_UP, Decimal

_CENTS_FACTOR = Decimal("100")
_CENT_QUANT = Decimal("0.01")


def dollars_to_cents(amount: Decimal) -> int:
    """Convert a Decimal dollar amount to integer cents using half-up rounding."""
    quantized = amount.quantize(_CENT_QUANT, rounding=ROUND_HALF_UP)
    return int(quantized * _CENTS_FACTOR)


def cents_to_dollars(cents: int) -> Decimal:
    """Convert integer cents to a quantized Decimal dollar amount."""
    return (Decimal(cents) / _CENTS_FACTOR).quantize(_CENT_QUANT, rounding=ROUND_HALF_UP)


def format_cad(cents: int, currency: str = "CAD", signed: bool = False) -> str:
    """Format integer cents as a human-readable currency string (e.g. $1,234.56)."""
    dollars = cents_to_dollars(abs(cents))
    sign = ""
    if cents < 0:
        sign = "-"
    elif signed and cents > 0:
        sign = "+"
    symbol = "$" if currency in ("CAD", "USD") else f"{currency} "
    return f"{sign}{symbol}{dollars:,.2f}"
