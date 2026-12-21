from decimal import Decimal, InvalidOperation

import pytest

from services.expression_calculator import (
    CalcError,
    evaluate,
    expand_k_suffix,
    parse_amount_literal,
)


@pytest.mark.parametrize(("raw", "amount"), [
    ("11кк", "11000000"),
    ("1,5кК", "1500000"),
    ("-2.25KK", "-2250000"),
    ("250k", "250000"),
    ("0,00000001кк", "0.01"),
    ("12,34", "12.34"),
    ("123456789012345678901234567890к", "123456789012345678901234567890000"),
])
def test_amount_literal_reuses_k_expansion_without_rounding(raw: str, amount: str) -> None:
    assert parse_amount_literal(raw) == Decimal(amount)


@pytest.mark.parametrize("raw", ["1кк2", "1e3кк", "1кк.5", "1кк+2кк"])
def test_amount_literal_rejects_malformed_numbers_and_expressions(raw: str) -> None:
    with pytest.raises(InvalidOperation):
        parse_amount_literal(raw)


def test_calculator_still_allows_shorthand_inside_expressions() -> None:
    assert evaluate("1,5кк / 100 + 2k") == Decimal("17000")
    with pytest.raises(CalcError):
        evaluate("1кк2")


def test_xe_expansion_preserves_currency_codes_and_operators() -> None:
    assert expand_k_suffix("RUB USD 1,5кк-0,3%") == "RUB USD 1500000-0,3%"
