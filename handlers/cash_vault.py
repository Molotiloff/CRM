from __future__ import annotations

import re
from collections.abc import Iterable
from decimal import Decimal

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import Message

from db_asyncpg.ports.administration import ManagerRepositoryPort
from domain import DomainStateError, DomainValidationError
from services.accounting.cash_vault import (
    CASH_VAULT_CHAT_ERROR,
    CashVaultCommand,
    CashVaultDirection,
    CashVaultService,
)
from services.expression_calculator import expand_k_suffix
from services.number_formatting import format_amount_core
from telegram_adapters.auth import require_manager_or_admin_message

_AMOUNT_RE = re.compile(r"[0-9]{1,20}(?:[.,][0-9]{1,2})?")


class CashVaultHandler:
    def __init__(
        self,
        repository: ManagerRepositoryPort,
        service: CashVaultService,
        *,
        admin_user_ids: Iterable[int] = (),
    ) -> None:
        self._repository = repository
        self._service = service
        self._admin_user_ids = frozenset(admin_user_ids)
        self.router = Router()
        self.router.message.register(self._transfer, Command("инкас", "касса", ignore_case=True))

    async def _transfer(self, message: Message, command: CommandObject) -> None:
        if message.chat.type not in {"group", "supergroup"} or not self._service.supports(message.chat.id):
            await message.answer(CASH_VAULT_CHAT_ERROR)
            return
        user = message.from_user
        if user is None or user.is_bot or message.sender_chat is not None:
            await message.answer("Отправьте команду от своего аккаунта менеджера или админа.")
            return
        if not await require_manager_or_admin_message(
            self._repository, message, admin_chat_ids=(), admin_user_ids=self._admin_user_ids
        ):
            return

        args = expand_k_suffix((command.args or "").strip())
        to_vault = command.command.casefold() == "инкас"
        if _AMOUNT_RE.fullmatch(args) is None:
            name = "/инкас" if to_vault else "/касса"
            await message.answer(f"Использование: {name} <сумма>. Например: {name} 10000,50 или {name} 1,5кк.")
            return
        amount = Decimal(args.replace(",", "."))
        try:
            result = await self._service.transfer(
                CashVaultCommand(
                    chat_id=message.chat.id,
                    message_id=message.message_id,
                    actor_tg_user_id=user.id,
                    direction=CashVaultDirection.TO_VAULT if to_vault else CashVaultDirection.TO_CASH,
                    amount=amount,
                    photo_file_id=message.photo[-1].file_id if message.photo else None,
                )
            )
        except (DomainStateError, DomainValidationError) as exc:
            await message.answer(str(exc))
            return
        if result.repeated:
            await message.answer("Это перемещение уже проведено. Текущие остатки: /дай.")
            return

        title = "Касса → Хранилище" if to_vault else "Хранилище → Касса"
        await message.answer(
            f"<b>{title}</b>: <code>{format_amount_core(amount, 2)} RUB</code>\n\n"
            f"Касса: <code>{format_amount_core(result.cash_balance, 2)} RUB</code>\n"
            f"Хранилище: <code>{format_amount_core(result.vault_balance, 2)} RUB</code>",
            parse_mode="HTML",
        )
