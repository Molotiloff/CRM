from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from domain import DomainStateError
from services.unit_of_work import UnitOfWorkPort


@dataclass(frozen=True, slots=True)
class ExchangeLeg:
    currency: str
    amount: Decimal


async def lock_active_request(unit_of_work: UnitOfWorkPort, request_id: str) -> dict[str, Any]:
    record = await unit_of_work.exchange_requests.lock_exchange_request(client_req_id=request_id)
    if record is None or record.get("status") != "active":
        raise DomainStateError("Заявка уже отменена или связь с ней не найдена")
    return record


def stored_amounts(record: Mapping[str, Any]) -> tuple[ExchangeLeg, ExchangeLeg]:
    return _stored_leg(record, "in"), _stored_leg(record, "out")


def _stored_leg(record: Mapping[str, Any], direction: str) -> ExchangeLeg:
    currency = str(record.get(f"table_{direction}_cur") or "").strip().upper()
    try:
        amount = Decimal(str(record.get(f"table_{direction}_amount")))
    except InvalidOperation:
        amount = Decimal(0)
    if not currency or not amount.is_finite() or amount <= 0:
        raise DomainStateError("В БД нет корректных сумм заявки; требуется сверка")
    return ExchangeLeg(currency, amount)

