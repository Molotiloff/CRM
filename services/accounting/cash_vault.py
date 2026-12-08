from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Protocol

from domain import DomainStateError, DomainValidationError


class CashVaultDirection(StrEnum):
    TO_VAULT = "to_vault"
    TO_CASH = "to_cash"


@dataclass(frozen=True, slots=True)
class CashVaultCommand:
    chat_id: int
    message_id: int
    actor_tg_user_id: int
    direction: CashVaultDirection
    amount: Decimal
    photo_file_id: str | None = None


@dataclass(frozen=True, slots=True)
class CashVaultTransfer:
    cash_balance: Decimal
    vault_balance: Decimal
    repeated: bool = False


class CashVaultRepositoryPort(Protocol):
    async def balance(self, chat_id: int) -> Decimal | None: ...

    async def transfer(self, command: CashVaultCommand) -> CashVaultTransfer: ...


class CashVaultService:
    def __init__(
        self, repository: CashVaultRepositoryPort, *, cash_chat_id: int | None
    ) -> None:
        self._repository = repository
        self._cash_chat_id = cash_chat_id

    def supports(self, chat_id: int) -> bool:
        return chat_id == self._cash_chat_id

    async def balance(self, chat_id: int) -> Decimal | None:
        if not self.supports(chat_id):
            return None
        return await self._repository.balance(chat_id)

    async def transfer(self, command: CashVaultCommand) -> CashVaultTransfer:
        if not self.supports(command.chat_id):
            raise DomainStateError("Хранилище доступно только в чате кассы Екатеринбурга.")
        amount = command.amount
        if (
            not amount.is_finite()
            or not Decimal(0) < amount < Decimal("1e20")
            or amount != amount.quantize(Decimal("0.01"))
        ):
            raise DomainValidationError("Укажите положительную сумму в рублях, не более двух знаков после запятой.")
        if command.direction is CashVaultDirection.TO_VAULT and not (
            command.photo_file_id and command.photo_file_id.strip()
        ):
            raise DomainValidationError("Прикрепите фото денег и укажите /инкас <сумма> в подписи.")
        return await self._repository.transfer(command)
