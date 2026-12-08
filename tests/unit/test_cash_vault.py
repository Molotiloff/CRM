from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Chat, Message, PhotoSize, Update, User

from handlers.cash_vault import CashVaultHandler
from handlers.nonzero import NonZeroHandler
from services.accounting.cash_vault import CashVaultDirection, CashVaultService, CashVaultTransfer
from services.wallets.command_parser import WalletCommandParser

EKB_CHAT = -10007801


@pytest.mark.parametrize(
    ("text", "photo", "chat_id", "user_id", "manager", "direction", "expected_error"),
    [
        ("/инкас 100,50", True, EKB_CHAT, 42, False, CashVaultDirection.TO_VAULT, None),
        ("/касса 25", False, EKB_CHAT, 44, True, CashVaultDirection.TO_CASH, None),
        ("/инкас 100", False, EKB_CHAT, 42, False, None, "Прикрепите фото"),
        ("/касса 25", False, -10007802, 42, False, None, "только в чате кассы Екатеринбурга"),
        ("/касса 25", False, EKB_CHAT, 44, False, None, "только для менеджеров"),
        ("/касса -25", False, EKB_CHAT, 42, False, None, "Использование"),
        ("/касса 0", False, EKB_CHAT, 42, False, None, "положительную сумму"),
        ("/инкас 2,345", True, EKB_CHAT, 42, False, None, "Использование"),
    ],
)
async def test_vault_commands_dispatch_from_text_and_photo(
    text, photo, chat_id, user_id, manager, direction, expected_error, monkeypatch
) -> None:
    repository = SimpleNamespace(transfer=AsyncMock(
        return_value=CashVaultTransfer(Decimal("1000"), Decimal("500"))
    ))
    managers = SimpleNamespace(is_manager=AsyncMock(return_value=manager))
    service = CashVaultService(repository, cash_chat_id=EKB_CHAT)
    handler = CashVaultHandler(managers, service, admin_user_ids=[42])
    dispatcher = Dispatcher()
    dispatcher.include_router(handler.router)
    answer = AsyncMock()
    monkeypatch.setattr(Message, "answer", answer)
    attachment = PhotoSize(file_id="photo", file_unique_id="unique", width=500, height=500)
    message = Message(
        message_id=10,
        date=datetime.now(UTC),
        chat=Chat(id=chat_id, type="group", title="Касса"),
        from_user=User(id=user_id, is_bot=False, first_name="Manager"),
        text=None if photo else text,
        caption=text if photo else None,
        photo=[attachment] if photo else None,
    )
    async with Bot("12345:test").context() as bot:
        await dispatcher.feed_update(bot, Update(update_id=1, message=message))

    answer.assert_awaited_once()
    if expected_error is not None:
        assert expected_error in answer.call_args.args[0]
        repository.transfer.assert_not_awaited()
    else:
        repository.transfer.assert_awaited_once()
        command = repository.transfer.call_args.args[0]
        assert command.direction == direction
        assert command.amount == (Decimal("100.50") if photo else Decimal("25"))
        assert command.actor_tg_user_id == user_id
        assert command.photo_file_id == ("photo" if photo else None)
        assert "Хранилище" in answer.call_args.args[0]


@pytest.mark.parametrize(
    ("chat_id", "text", "vault_message"),
    [(EKB_CHAT, "/дай", True), (EKB_CHAT, "/дай RUB", False), (-10007802, "/дай", False)],
)
async def test_only_plain_give_in_ekb_has_a_second_message(chat_id, text, vault_message) -> None:
    vault_repo = SimpleNamespace(balance=AsyncMock(return_value=Decimal(0)))
    handler = NonZeroHandler(
        SimpleNamespace(build_wallet_message=AsyncMock(return_value="Обычный кошелёк")),
        cash_vault=CashVaultService(vault_repo, cash_chat_id=EKB_CHAT),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, title="Касса"), text=text, answer=AsyncMock(),
    )
    await handler._cmd_give(message)
    assert message.answer.call_args_list[0].args[0] == "Обычный кошелёк"
    if vault_message:
        assert len(message.answer.call_args_list) == 2
        assert "Хранилище" in message.answer.call_args.args[0]
        assert "0.00 RUB" in message.answer.call_args.args[0]
    else:
        assert len(message.answer.call_args_list) == 1
        vault_repo.balance.assert_not_awaited()


@pytest.mark.parametrize("text", ["/инкас 100", "/касса 100", "/ИНКАС@skyex_bot 100"])
def test_vault_commands_never_enter_currency_adjustment(text) -> None:
    assert WalletCommandParser().parse_currency_change(text, chat_id=EKB_CHAT) is None
