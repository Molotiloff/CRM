from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, time
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from domain import CurrencyCode, DomainStateError, quantize_rub

from .access import require_capital_reader
from .interest_expense_models import InterestExpenseEntry, InterestExpenseReport
from .models import CapitalActor
from .payout_models import PayoutMonth
from .ports import InterestExpenseRepositoryPort

_TIMEZONE = ZoneInfo("Asia/Yekaterinburg")
_RUB = CurrencyCode("RUB")
_USDT = CurrencyCode("USDT")


def interest_expense_day(posted_at: datetime) -> date:
    return posted_at.astimezone(_TIMEZONE).date()


def summarize_interest_expenses(month: PayoutMonth, entries: tuple[InterestExpenseEntry, ...]) -> InterestExpenseReport:
    rub_amount = usdt_amount = valued_usdt_rub = Decimal(0)
    unvalued = 0
    with localcontext(prec=96):
        for entry in entries:
            if entry.currency == _RUB:
                rub_amount += entry.amount
            elif entry.currency == _USDT:
                usdt_amount += entry.amount
                if entry.manual_rub_rate is None:
                    unvalued += 1
                else:
                    valued_usdt_rub += entry.amount * entry.manual_rub_rate
            else:
                raise DomainStateError("В журнале процентов найдена неподдерживаемая валюта.")
        rub_total = quantize_rub(rub_amount + valued_usdt_rub)
    return InterestExpenseReport(month, entries, rub_amount, usdt_amount, rub_total, unvalued)


class InterestExpenses:
    def __init__(
        self, repository: InterestExpenseRepositoryPort, *, clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._repository = repository
        self._now = clock or (lambda: datetime.now(UTC))

    async def report(self, actor: CapitalActor, *, month: PayoutMonth | None = None) -> InterestExpenseReport:
        require_capital_reader(actor)
        period = month or PayoutMonth(interest_expense_day(self._now()).replace(day=1))
        entries = await self._repository.get_entries(
            since=datetime.combine(period.start, time.min, tzinfo=_TIMEZONE),
            before=datetime.combine(period.end, time.min, tzinfo=_TIMEZONE),
        )
        return summarize_interest_expenses(period, entries)
