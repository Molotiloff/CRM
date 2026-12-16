from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal, localcontext
from itertools import pairwise

from db_asyncpg.utils import quantize_amount
from domain import CurrencyCode, DomainStateError, DomainValidationError

from .payout_models import (
    EffectiveDay,
    InterestBasis,
    InterestInterval,
    InterestMovement,
    InterestPolicy,
    InterestRounding,
    InterestTerms,
    PayoutMonth,
    ProfitShares,
    ProfitWarning,
    ReportedProfit,
)
from .transfer_models import validate_capital_amount

_RUB = CurrencyCode("RUB")
_MAX_PAYOUT_AMOUNT = Decimal("1e30")


def build_interest_basis(
    month: PayoutMonth, policy: InterestPolicy,
    movements: tuple[InterestMovement, ...], terms: tuple[InterestTerms, ...],
) -> InterestBasis:
    changes: dict[date, Decimal] = defaultdict(Decimal)
    with localcontext(prec=96):
        for movement in movements:
            if not movement.amount.is_finite():
                raise DomainStateError("В истории капитала есть сумма, требующая сверки.")
            if movement.move_at >= month.end:
                continue
            effective = policy.deposits_effective if movement.amount >= 0 else policy.withdrawals_effective
            day = movement.move_at + timedelta(days=1) if effective is EffectiveDay.NEXT_DAY else movement.move_at
            if day < month.end:
                changes[day] += movement.amount

        versions = {term.effective_from: term for term in sorted(terms, key=lambda version: version.id)
                    if term.effective_from < month.end}
        boundaries = sorted({month.start, month.end} | {
            day for day in changes.keys() | versions.keys() if month.start < day < month.end
        })
        balance = sum((amount for day, amount in changes.items() if day < month.start), Decimal(0))
        opening_version = max((day for day in versions if day <= month.start), default=None)
        current = versions[opening_version] if opening_version is not None else None
        intervals: list[InterestInterval] = []
        total = Decimal(0)
        currencies: set[CurrencyCode] = set()
        for start, end in pairwise(boundaries):
            balance += changes.get(start, Decimal(0))
            current = versions.get(start, current)
            if balance < 0 or (balance > 0 and current is None):
                raise DomainStateError("Для расчёта нужны неотрицательные остатки и утверждённые условия на все дни вклада.")
            interval = InterestInterval(start, end, balance, current)
            if intervals and (intervals[-1].balance, intervals[-1].terms) == (balance, current):
                intervals[-1] = replace(intervals[-1], end=end)
            else:
                intervals.append(interval)
            if current is not None:
                currencies.add(current.payout_currency)
                total += balance * current.monthly_fraction * interval.days
    if len(currencies) != 1:
        raise DomainStateError("Для расчётного месяца требуется одна утверждённая валюта выплаты.")
    return InterestBasis(month, tuple(intervals), currencies.pop(), total)


def calculate_interest_payout(
    basis: InterestBasis, *, principal_currency: CurrencyCode, manual_rub_rate: Decimal | None,
    precision: int, rounding: InterestRounding,
) -> Decimal:
    converted = principal_currency != basis.payout_currency
    if converted != (manual_rub_rate is not None):
        raise DomainValidationError("Ручной курс RUB за USDT указывается при смене валюты выплаты.")
    if manual_rub_rate is not None:
        validate_capital_amount(manual_rub_rate, "Курс USDT")
    with localcontext(prec=96):
        amount = basis.weighted_sum / basis.month.days
        if manual_rub_rate is not None:
            amount = amount / manual_rub_rate if principal_currency == _RUB else amount * manual_rub_rate
        if amount >= _MAX_PAYOUT_AMOUNT:
            raise DomainValidationError("Расчётная сумма превышает точность журнала выплат.")
        rounded = (quantize_amount(amount, precision) if rounding is InterestRounding.TOTAL_HALF_UP
                   else amount.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_DOWN))
    validate_payout_amount(rounded, precision=precision)
    return rounded


def validate_payout_amount(amount: Decimal, *, precision: int) -> None:
    if not amount.is_finite() or not 0 <= amount < _MAX_PAYOUT_AMOUNT:
        raise DomainValidationError("Укажите неотрицательную сумму в пределах журнала выплат.")
    with localcontext(prec=40):
        if quantize_amount(amount, precision) != amount:
            raise DomainValidationError(f"Сумма выплаты должна соответствовать точности {precision} знаков.")


def split_profit(
    amount: Decimal, *, currency: CurrencyCode, precision: int, report: ReportedProfit | None,
) -> ProfitShares:
    validate_payout_amount(amount, precision=precision)
    with localcontext(prec=40):
        other = Decimal(int(amount.scaleb(precision)) // 2).scaleb(-precision)
        odd = amount - other
    return ProfitShares(odd, other, profit_warning(amount, currency=currency, report=report))


def profit_warning(
    amount: Decimal, *, currency: CurrencyCode, report: ReportedProfit | None,
) -> ProfitWarning | None:
    if report is None:
        return ProfitWarning.REPORT_UNAVAILABLE
    if report.currency != currency:
        return ProfitWarning.REPORT_CURRENCY_MISMATCH
    if amount > report.amount:
        return ProfitWarning.EXCEEDS_PROFIT
    return None
