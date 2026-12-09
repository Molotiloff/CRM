# handlers/nonzero.py
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from services.accounting.cash_vault import CashVaultService
from services.admin_client import NonZeroWalletQueryService
from services.wallets.compact_formatter import format_wallet_compact, format_wallet_message
from telegram_adapters.message_context import get_chat_name

# выписки (общий модуль)
from telegram_adapters.statements import handle_stmt_callback, statements_kb


class NonZeroHandler:
    """
    /дай — показать все счета с ненулевым балансом (включая отрицательные),
           в «компактном» формате (все валюты отображаются по-русски).
    /дай <валюта> — показать баланс по конкретной валюте (даже если он нулевой),
           с тем же компактным выравниванием.
    Под ответом — кнопки «Выписка за месяц» и «Выписка за всё время».
    """
    def __init__(
        self,
        service: NonZeroWalletQueryService,
        admin_chat_ids=None,
        admin_user_ids=None,
        *,
        silent_chat_ids: set[int] | None = None,
        cash_vault: CashVaultService | None = None,
    ) -> None:
        self.service = service
        self.silent_chat_ids = set(silent_chat_ids or ())
        self.cash_vault = cash_vault
        self.router = Router()
        self._register()

    async def _cmd_give(self, message: Message) -> None:
        command = message.text or ""
        await message.answer(
            await self.service.build_wallet_message(
                command_text=command,
                chat_id=message.chat.id,
                chat_name=get_chat_name(message),
            ),
            parse_mode="HTML",
            reply_markup=None if message.chat.id in self.silent_chat_ids else statements_kb(),
        )
        if self.cash_vault is not None and len(command.split()) == 1:
            balance = await self.cash_vault.balance(message.chat.id)
            if balance is not None:
                compact = format_wallet_compact(
                    [{"currency_code": "RUB", "balance": balance, "precision": 2}],
                    only_nonzero=False,
                )
                await message.answer(
                    format_wallet_message("Хранилище:", compact),
                    parse_mode="HTML",
                )

    async def _cb_statement(self, cq: CallbackQuery) -> None:
        # делегируем общий обработчик выписок
        await handle_stmt_callback(cq, self.service.repo)

    def _register(self) -> None:
        self.router.message.register(self._cmd_give, Command("дай"))
        # поддержка формы с аргументом по regex
        self.router.message.register(
            self._cmd_give,
            F.text.regexp(r"(?iu)^/дай(?:@\w+)?(?:\s+\S+)?\s*$"),
        )
        # обработка коллбэков выписок
        self.router.callback_query.register(self._cb_statement, F.data.in_({"stmt:month", "stmt:all"}))
