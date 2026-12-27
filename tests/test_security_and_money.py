"""Unit tests for Fernet encryption and exact Decimal/cents money helpers."""

from decimal import Decimal

import pytest
from cryptography.fernet import InvalidToken

from finance_tracker.money import cents_to_dollars, dollars_to_cents, format_cad
from finance_tracker.security import TokenCipher


def test_fernet_roundtrip(cipher: TokenCipher) -> None:
    token = "access-sandbox-12345-secret"
    encrypted = cipher.encrypt(token)
    assert encrypted != token
    assert cipher.decrypt(encrypted) == token


def test_fernet_rejects_wrong_key() -> None:
    c1 = TokenCipher(TokenCipher.generate_key())
    c2 = TokenCipher(TokenCipher.generate_key())
    encrypted = c1.encrypt("super-secret")
    with pytest.raises(InvalidToken):
        c2.decrypt(encrypted)


def test_dollars_to_cents_exact_rounding() -> None:
    assert dollars_to_cents(Decimal("19.99")) == 1999
    assert dollars_to_cents(Decimal("0.1") + Decimal("0.2")) == 30
    assert dollars_to_cents(Decimal("10.005")) == 1001
    assert dollars_to_cents(Decimal("-21.99")) == -2199


def test_cents_to_dollars_and_format() -> None:
    assert cents_to_dollars(123456) == Decimal("1234.56")
    assert format_cad(123456) == "$1,234.56"
    assert format_cad(4210, signed=True) == "+$42.10"
    assert format_cad(-4210, signed=True) == "-$42.10"
    assert format_cad(0, signed=True) == "$0.00"
