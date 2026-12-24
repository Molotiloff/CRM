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
from handlers.wallets import WalletsHandler
from services.accounting.cash_settlement_models import CashSettlementResult
from services.accounting.cash_vault import CashVaultDirection, CashVaultService, CashVaultTransfer
from services.admin_client import NonZeroWalletQueryService
from services.rate_order.models import TopOfBook
from services.wallets.command_parser import WalletCommandParser
from telegram_adapters import ChatLockRegistry, CityCashMediaStore

EKB_CHAT = -10007801


@pytest.mark.parametrize(
    ("text", "photo", "chat_id", "user_id", "manager", "direction", "expected_amount", "expected_error"),
    [
        ("/инкас 100,50", True, EKB_CHAT, 42, False, CashVaultDirection.TO_VAULT, "100.50", None),
        ("/касса 25", False, EKB_CHAT, 44, True, CashVaultDirection.TO_CASH, "25", None),
        ("/инкас 100", False, EKB_CHAT, 42, False, CashVaultDirection.TO_VAULT, "100", None),
        ("/инкас 11кк", False, EKB_CHAT, 42, False, CashVaultDirection.TO_VAULT, "11000000", None),
        ("/касса 1,5KK", True, EKB_CHAT, 44, True, CashVaultDirection.TO_CASH, "1500000", None),
        ("/касса 25", False, -10007802, 42, False, None, None, "только в чате кассы Екатеринбурга"),
        ("/касса 25", False, EKB_CHAT, 44, False, None, None, "только для менеджеров"),
        ("/касса -25кк", False, EKB_CHAT, 42, False, None, None, "Использование"),
        ("/касса 0кк", False, EKB_CHAT, 42, False, None, None, "положительную сумму"),
        ("/инкас 2,345", True, EKB_CHAT, 42, False, None, None, "Использование"),
        ("/инкас 1кк2", False, EKB_CHAT, 42, False, None, None, "Использование"),
        ("/инкас 1кк+2кк", False, EKB_CHAT, 42, False, None, None, "Использование"),
    ],
)
async def test_vault_commands_dispatch_from_text_and_photo(
    text, photo, chat_id, user_id, manager, direction, expected_amount, expected_error, monkeypatch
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
        assert command.amount == Decimal(expected_amount)
        assert command.actor_tg_user_id == user_id
        assert command.photo_file_id == ("photo" if photo else None)
        assert "Хранилище" in answer.call_args.args[0]


@pytest.mark.parametrize(
    ("chat_id", "text", "balance", "vault_text"),
    [
        (EKB_CHAT, "/дай", Decimal("0"), "<code>Хранилище:\n\n  0.00 руб</code>"),
        (EKB_CHAT, "/дай", Decimal("4321.50"), "<code>Хранилище:\n\n  4’321.50 руб</code>"),
        (EKB_CHAT, "/дай RUB", Decimal("0"), None),
        (-10007802, "/дай", Decimal("0"), None),
    ],
)
async def test_only_plain_give_in_ekb_has_a_second_message(chat_id, text, balance, vault_text) -> None:
    vault_repo = SimpleNamespace(balance=AsyncMock(return_value=balance))
    wallet_repo = SimpleNamespace(
        ensure_client=AsyncMock(return_value=1),
        snapshot_wallet=AsyncMock(return_value=[{"currency_code": "RUB", "balance": "1234.56", "precision": 2}]),
    )
    handler = NonZeroHandler(
        NonZeroWalletQueryService(wallet_repo, lambda: TopOfBook(ask=Decimal(80), bid=Decimal(79))),
        cash_vault=CashVaultService(vault_repo, cash_chat_id=EKB_CHAT),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, title="Касса"), text=text, answer=AsyncMock(),
    )
    await handler._cmd_give(message)
    expected = "Средств у Касса:\n\n  1’234.56 руб"
    if text == "/дай":
        expected += "\n\n------------\nОбщий баланс:\n15.43 usdt\n1’234.56 руб"
    assert message.answer.call_args_list[0].args[0] == f"<code>{expected}</code>"
    if vault_text is not None:
        assert len(message.answer.call_args_list) == 2
        assert message.answer.call_args.args == (vault_text,)
        assert message.answer.call_args.kwargs == {"parse_mode": "HTML"}
    else:
        assert len(message.answer.call_args_list) == 1
        vault_repo.balance.assert_not_awaited()


@pytest.mark.parametrize("text", ["/инкас 100", "/касса 100", "/ИНКАС@skyex_bot 100", "/хр 50 Б-123456"])
def test_vault_commands_never_enter_currency_adjustment(text) -> None:
    assert WalletCommandParser().parse_currency_change(text, chat_id=EKB_CHAT) is None


@pytest.mark.parametrize(
    ("text", "chat_id", "manager", "anonymous", "error"),
    [
        ("/хр -50,25 Б-123456", EKB_CHAT, True, False, None),
        ("/ХР", EKB_CHAT, True, False, "Использование"),
        ("/хр 50", EKB_CHAT, True, False, "Использование"),
        ("/хр 50 Клиент", EKB_CHAT, True, False, "Использование"),
        ("/хр 50 Б-123456", -10007802, True, False, "только в чате кассы Екатеринбурга"),
        ("/хр 50 Б-123456", EKB_CHAT, False, False, "только для менеджеров"),
        ("/хр 50 Б-123456", EKB_CHAT, True, True, "от своего аккаунта"),
    ],
)
async def test_vault_request_routes_only_authorized_ekb_cash_commands(
    text, chat_id, manager, anonymous, error, monkeypatch,
) -> None:
    cities = {"екб": EKB_CHAT, "тюм": -10007802}
    interaction = SimpleNamespace(
        wallet_service=WalletCommandParser(city_cash_chats=cities),
        build_currency_change_response=AsyncMock(),
    )
    settlement = SimpleNamespace(settle=AsyncMock(return_value=CashSettlementResult(
        settlement_id=1, deal_id=2, client_id=3, client_chat_id=-10007901, client_name="Клиент",
        request_id="Б-123456", request_kind="wd", actual_qty=Decimal("50.25"), currency="RUB",
        cash_transaction_id=None, cash_balance=Decimal("149.75"), cash_precision=2,
        client_transaction_id=None, position_move_id=None, repeated=False, vault_transfer_id=4,
    )))
    handler = WalletsHandler(
        repo=SimpleNamespace(is_manager=AsyncMock(return_value=manager)),
        interaction_service=interaction,
        city_cash_media_store=CityCashMediaStore(),
        chat_locks=ChatLockRegistry(),
        city_cash_chats=cities,
        cash_settlement_service=settlement,
    )
    dispatcher = Dispatcher()
    dispatcher.include_router(handler.router)
    answer = AsyncMock()
    monkeypatch.setattr(Message, "answer", answer)
    chat = Chat(id=chat_id, type="supergroup", title="Касса")
    message = Message(
        message_id=10, date=datetime.now(UTC), chat=chat, text=text,
        from_user=User(id=44, is_bot=False, first_name="Manager"),
        sender_chat=chat if anonymous else None,
    )
    async with Bot("12345:test").context() as bot:
        await dispatcher.feed_update(bot, Update(update_id=1, message=message))

    interaction.build_currency_change_response.assert_not_awaited()
    if error is not None:
        settlement.settle.assert_not_awaited()
        answer.assert_awaited_once()
        assert error in answer.call_args.args[0]
    else:
        settlement.settle.assert_awaited_once()
        request = settlement.settle.call_args.args[0]
        assert request.use_vault
        assert (request.signed_qty, request.currency, request.request_id) == (Decimal("-50.25"), "RUB", "Б-123456")
        assert "Баланс хранилища после заявки: 149.75 rub" in answer.call_args.args[0]
