from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time
from decimal import Decimal

import pytest

from domain import CurrencyCode, DomainStateError, DomainValidationError
from services.capital.payout_calculations import (
    build_interest_basis,
    calculate_interest_payout,
    split_profit,
)
from services.capital.payout_models import (
    ApprovedBy,
    EffectiveDay,
    InterestMovement,
    InterestPolicy,
    InterestRounding,
    InterestTerms,
    MonthlyRateUnit,
    PayoutMonth,
    ProfitWarning,
    ReportedProfit,
)

RUB = CurrencyCode("RUB")
USDT = CurrencyCode("USDT")
FEB = PayoutMonth(date(2024, 2, 1))
APPROVAL = ApprovedBy(115, datetime(2024, 1, 1, tzinfo=UTC))
POLICY = InterestPolicy(
    "Asia/Yekaterinburg", time(3), EffectiveDay.SAME_DAY, EffectiveDay.NEXT_DAY,
    InterestRounding.TOTAL_HALF_UP, APPROVAL,
)


def _terms(ident: int, start: date, rate: str, unit: MonthlyRateUnit, currency: CurrencyCode = RUB) -> InterestTerms:
    return InterestTerms(ident, start, Decimal(rate), unit, currency, APPROVAL)


def test_leap_february_uses_intervals_of_unchanged_balance_and_versioned_rate() -> None:
    first = _terms(1, date(2024, 1, 1), "0.02", MonthlyRateUnit.FRACTION)
    second = _terms(2, date(2024, 2, 15), "3", MonthlyRateUnit.PERCENT)
    basis = build_interest_basis(FEB, POLICY, (
        InterestMovement(date(2024, 1, 31), Decimal(1000)),
        InterestMovement(date(2024, 2, 10), Decimal(200)),
        InterestMovement(date(2024, 2, 20), Decimal(-300)),
        InterestMovement(date(2024, 3, 1), Decimal(10_000)),
    ), (first, second))

    assert FEB.days == 29
    assert POLICY.closes_at(FEB) == datetime(2024, 2, 29, 22, tzinfo=UTC)
    assert [(item.days, item.balance, item.terms) for item in basis.intervals] == [
        (9, 1000, first), (5, 1200, first), (6, 1200, second), (9, 900, second),
    ]
    assert basis.weighted_sum == 759
    assert calculate_interest_payout(
        basis, principal_currency=RUB, manual_rub_rate=None, precision=2, rounding=POLICY.rounding,
    ) == Decimal("26.17")


def test_explicit_movement_days_change_opening_and_closing_balances() -> None:
    terms = (_terms(1, date(2023, 1, 1), "0.028", MonthlyRateUnit.FRACTION),)
    month = PayoutMonth(date(2023, 2, 1))
    policy = replace(POLICY, deposits_effective=EffectiveDay.NEXT_DAY, withdrawals_effective=EffectiveDay.SAME_DAY)
    basis = build_interest_basis(month, policy, (
        InterestMovement(date(2023, 1, 31), Decimal(100)),
        InterestMovement(date(2023, 2, 28), Decimal(-20)),
        InterestMovement(date(2023, 2, 28), Decimal(90)),
    ), terms)
    assert month.days == 28
    assert [(interval.days, interval.balance) for interval in basis.intervals] == [(27, 100), (1, 80)]


@pytest.mark.parametrize(
    ("principal", "payout", "rate", "expected"),
    [(RUB, USDT, "100", "0.37"), (USDT, RUB, "85", "3102.50")],
)
def test_interest_uses_a_manual_rate_in_either_conversion_direction(
    principal: CurrencyCode, payout: CurrencyCode, rate: str, expected: str,
) -> None:
    basis = build_interest_basis(FEB, POLICY, (InterestMovement(date(2024, 1, 1), Decimal(1000)),), (
        _terms(1, date(2024, 1, 1), "0.0365", MonthlyRateUnit.FRACTION, payout),
    ))
    with pytest.raises(DomainValidationError, match="Ручной курс"):
        calculate_interest_payout(basis, principal_currency=principal, manual_rub_rate=None,
                                  precision=2, rounding=POLICY.rounding)
    result = calculate_interest_payout(basis, principal_currency=principal, manual_rub_rate=Decimal(rate),
                                       precision=2, rounding=POLICY.rounding)
    assert result == Decimal(expected)
    if principal == RUB:
        assert calculate_interest_payout(basis, principal_currency=principal, manual_rub_rate=Decimal(rate),
                                         precision=2, rounding=InterestRounding.TOTAL_DOWN) == Decimal("0.36")


def test_interest_requires_approved_terms_covering_positive_balances() -> None:
    with pytest.raises(DomainStateError, match="на все дни вклада"):
        build_interest_basis(FEB, POLICY, (InterestMovement(date(2024, 1, 1), Decimal(1000)),), (
            _terms(1, date(2024, 2, 15), "0.02", MonthlyRateUnit.FRACTION),
        ))


@pytest.mark.parametrize(
    ("reported", "warning"),
    [(None, ProfitWarning.REPORT_UNAVAILABLE), ("0", ProfitWarning.EXCEEDS_PROFIT),
     ("-10", ProfitWarning.EXCEEDS_PROFIT), ("120000.01", None), ("200000", None)],
)
def test_split_allocates_odd_kopeck_without_changing_the_amount_for_reported_profit(
    reported: str | None, warning: ProfitWarning | None,
) -> None:
    report = ReportedProfit(FEB, RUB, Decimal(reported), "Synthetic monthly report") if reported is not None else None
    result = split_profit(Decimal("120000.01"), currency=RUB, precision=2, report=report)
    assert (result.odd_share, result.other_share, result.warning) == (Decimal("60000.01"), Decimal("60000.00"), warning)
    assert result.odd_share + result.other_share == Decimal("120000.01")
