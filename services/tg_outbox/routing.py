from __future__ import annotations

from datetime import date
from decimal import Decimal, localcontext
from typing import Protocol

from db_asyncpg.ports.workflows import TgOutboxItem
from services.messaging import MessengerPort
from services.number_formatting import format_amount_core

from .events import CAPITAL_INTEREST_CREDITED


class TgOutboxDeliveryPort(Protocol):
    async def deliver(self, item: TgOutboxItem) -> None: ...


class InterestCreditTelegramDelivery:
    def __init__(self, messenger: MessengerPort) -> None:
        self._messenger = messenger

    async def deliver(self, item: TgOutboxItem) -> None:
        chat_id, amount, precision, currency, period = (
            item.payload.get(key) for key in ("chatId", "amount", "precision", "currency", "period")
        )
        if (
            type(chat_id) is not int or chat_id == 0 or type(precision) is not int or not 0 <= precision <= 8
            or not isinstance(amount, str) or currency not in ("RUB", "USDT") or not isinstance(period, str)
        ):
            raise ValueError("Invalid interest credit outbox payload")
        month = date.fromisoformat(f"{period}-01")
        value = Decimal(amount)
        if not value.is_finite() or not 0 < value < Decimal("1e30"):
            raise ValueError("Invalid interest credit amount")
        with localcontext(prec=40):
            formatted = format_amount_core(value, precision)
        await self._messenger.send(
            chat_id, f"Зачисление процентов\nПериод {month:%m.%Y}\nСумма {formatted} {currency}",
        )


class TgOutboxDeliveryRouter:
    def __init__(self, deals: TgOutboxDeliveryPort, interest: TgOutboxDeliveryPort) -> None:
        self._deals = deals
        self._interest = interest

    async def deliver(self, item: TgOutboxItem) -> None:
        delivery = self._interest if item.kind == CAPITAL_INTEREST_CREDITED else self._deals
        await delivery.deliver(item)
