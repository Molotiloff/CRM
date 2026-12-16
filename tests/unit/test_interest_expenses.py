from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest

from domain import CurrencyCode, DomainStateError
from domain.user_role import UserRole
from services.capital.interest_expense_models import InterestExpenseEntry
from services.capital.interest_expenses import InterestExpenses, summarize_interest_expenses
from services.capital.models import CapitalActor
from services.capital.payout_models import PayoutMonth
from services.capital.ports import InterestExpenseRepositoryPort

_MARCH = PayoutMonth(date(2024, 3, 1))
_POSTED = datetime(2024, 3, 5, tzinfo=UTC)


def _entry(transaction: int, amount: str, currency: str, rate: str | None = None) -> InterestExpenseEntry:
    return InterestExpenseEntry(
        transaction_id=transaction, owner_id=20, payout_month=_MARCH, posted_at=_POSTED,
        currency=CurrencyCode(currency), amount=Decimal(amount),
        manual_rub_rate=Decimal(rate) if rate is not None else None,
        original_transaction_id=None, original_posted_at=None,
    )


def test_rub_total_rounds_once_after_summing_valued_entries() -> None:
    report = summarize_interest_expenses(_MARCH, (
        _entry(1, "0.00005", "USDT", "90"),
        _entry(2, "0.00005", "USDT", "90"),
        _entry(3, "0.010", "RUB"),
        _entry(4, "5.0", "USDT"),
        _entry(5, "-5.0", "USDT"),
    ))
    assert (report.rub_amount, report.usdt_amount) == (Decimal("0.010"), Decimal("0.00010"))
    assert report.rub_total == Decimal("0.02")
    assert report.unvalued_usdt_count == 2


def test_negative_rub_total_preserves_ledger_precision() -> None:
    report = summarize_interest_expenses(_MARCH, (
        _entry(1, "-9007199254740993.00000001", "USDT", "90.00000001"),
        _entry(2, "0.00000001", "RUB"),
    ))
    assert report.usdt_amount == Decimal("-9007199254740993.00000001")
    assert report.rub_total == Decimal("-810647933016761362.55")


async def test_default_period_follows_yekaterinburg_and_cashiers_cannot_read_the_ledger() -> None:
    repository = Mock(spec=InterestExpenseRepositoryPort)
    repository.get_entries.return_value = ()
    service = InterestExpenses(repository, clock=lambda: datetime(2024, 3, 31, 19, tzinfo=UTC))
    with pytest.raises(DomainStateError):
        await service.report(CapitalActor(telegram_user_id=16, role=UserRole.cashier))
    repository.get_entries.assert_not_awaited()

    report = await service.report(CapitalActor(telegram_user_id=17, role=UserRole.accountant))
    assert report.month.start == date(2024, 4, 1)
    repository.get_entries.assert_awaited_once_with(
        since=datetime(2024, 3, 31, 19, tzinfo=UTC),
        before=datetime(2024, 4, 30, 19, tzinfo=UTC),
    )
