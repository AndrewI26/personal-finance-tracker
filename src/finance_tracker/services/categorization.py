"""Category normalization, labels, default transfer exclusion, and rule matching."""

from __future__ import annotations

from collections.abc import Sequence

from finance_tracker.db.models import CategoryRule

CATEGORY_LABELS: dict[str, str] = {
    "FOOD_AND_DRINK": "Food & Drink",
    "GROCERIES": "Groceries",
    "TRANSPORTATION": "Transportation",
    "RENT_AND_UTILITIES": "Rent & Utilities",
    "HOME_IMPROVEMENT": "Home Improvement",
    "GENERAL_MERCHANDISE": "Shopping",
    "ENTERTAINMENT": "Entertainment",
    "PERSONAL_CARE": "Personal Care",
    "MEDICAL": "Healthcare",
    "TRAVEL": "Travel",
    "GENERAL_SERVICES": "Services",
    "SUBSCRIPTIONS": "Subscriptions",
    "GOVERNMENT_AND_NON_PROFIT": "Taxes & Government",
    "BANK_FEES": "Bank Fees",
    "LOAN_PAYMENTS": "Loan Payments",
    "TRANSFER_IN": "Transfer In",
    "TRANSFER_OUT": "Transfer Out",
    "INCOME": "Income",
    "OTHER": "Other",
}

CATEGORY_OPTIONS: list[tuple[str, str]] = [
    (code, label)
    for code, label in CATEGORY_LABELS.items()
    if code not in ("TRANSFER_IN", "TRANSFER_OUT", "INCOME")
] + [
    ("TRANSFER_IN", "Transfer In"),
    ("TRANSFER_OUT", "Transfer Out"),
    ("INCOME", "Income"),
]

_EXCLUDED_PRIMARY_CATEGORIES: frozenset[str] = frozenset(
    {
        "TRANSFER_IN",
        "TRANSFER_OUT",
        "INCOME",
    }
)

_EXCLUDED_DETAILED_PREFIXES: tuple[str, ...] = (
    "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT",
    "TRANSFER_IN_",
    "TRANSFER_OUT_",
)


CATEGORY_TONES: dict[str, str] = {
    "GROCERIES": "emerald",
    "FOOD_AND_DRINK": "amber",
    "TRANSPORTATION": "sky",
    "RENT_AND_UTILITIES": "indigo",
    "HOME_IMPROVEMENT": "teal",
    "GENERAL_MERCHANDISE": "rose",
    "ENTERTAINMENT": "violet",
    "SUBSCRIPTIONS": "purple",
    "PERSONAL_CARE": "pink",
    "MEDICAL": "red",
    "TRAVEL": "cyan",
    "GENERAL_SERVICES": "blue",
    "GOVERNMENT_AND_NON_PROFIT": "orange",
    "BANK_FEES": "orange",
    "LOAN_PAYMENTS": "orange",
    "INCOME": "mint",
    "TRANSFER_IN": "stone",
    "TRANSFER_OUT": "stone",
    "OTHER": "stone",
}


def category_label(code: str) -> str:
    """Convert an internal/Plaid category code into a friendly display label."""
    if code in CATEGORY_LABELS:
        return CATEGORY_LABELS[code]
    return code.replace("_", " ").title()


def category_tone(code: str) -> str:
    """Return the semantic badge color tone key for a category code."""
    return CATEGORY_TONES.get(code.upper(), "stone")


def should_exclude_by_default(primary_category: str, detailed_category: str) -> bool:
    """Return True if a transaction is an internal transfer, CC payment, or income."""
    upper_primary = primary_category.upper()
    upper_detailed = detailed_category.upper()
    if upper_primary in _EXCLUDED_PRIMARY_CATEGORIES:
        return True
    return upper_detailed.startswith(_EXCLUDED_DETAILED_PREFIXES)


def apply_category_rules(
    merchant_or_name: str,
    rules: Sequence[CategoryRule],
) -> tuple[str | None, bool | None]:
    """Match a merchant/description against ordered substring rules.

    Returns (target_category, mark_excluded) for the first matching rule,
    or (None, None) when no rule matches.
    """
    haystack = merchant_or_name.casefold()
    ordered = sorted(rules, key=lambda r: (r.priority, r.id or 0))
    for rule in ordered:
        pattern = rule.match_pattern.strip().casefold()
        if pattern and pattern in haystack:
            return rule.target_category, rule.mark_excluded
    return None, None
