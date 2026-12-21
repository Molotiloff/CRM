"""Exchange use-cases через execute_core — без Telegram (C0.3).

Проверяем связку целиком: деньги (balance_service) + персист линка
(exchange_request_links) + маршрутизация сообщений через MessengerPort.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial

import pytest

from db_asyncpg.repositories.deals import DealRepository
from db_asyncpg.repositories.exchange_requests import ExchangeRequestsRepo
from db_asyncpg.repositories.tg_outbox import TgOutboxRepository
from db_asyncpg.uow import AsyncpgUnitOfWork
from services.crm import DealEventBus, DealListFilter, DealService, TelegramDealRegistrar
from services.crm.deal_service import DealStatusCommand
from services.exchange.accept_short_service import (
    AcceptShortCommand,
    AcceptShortService,
    ExchangeReplyContext,
)
from services.exchange.balance_service import ExchangeBalanceService
from services.exchange.calculator import ExchangeCalculator
from services.exchange.cancel_exchange_request import CancelExchangeParams, CancelExchangeRequest
from services.exchange.create_exchange_request import CreateExchangeParams, CreateExchangeRequest
from services.exchange.edit_exchange_request import EditExchangeParams, EditExchangeRequest
from services.exchange.source_link_service import ExchangeSourceLinkService
from services.exchange.text_builder import ExchangeTextBuilder
from services.messaging import ClientChatReplier, CollectingReplier
from services.tg_outbox import DealTelegramSyncService
from telegram_adapters.exchange_keyboards import AiogramExchangeKeyboardPresenter
from tests.db.conftest import balance_of, tx_rows
from tests.fakes import FakeExchangeKeyboardPresenter, FakeMessenger

CLIENT_CHAT = -100500
REQUEST_CHAT = -777001


def _common_deps(repo, pool, exchange_requests_repo) -> dict:
    unit_of_work_factory = partial(AsyncpgUnitOfWork, pool)
    return {
        "repo": repo,
        "request_chat_id": REQUEST_CHAT,
        "balance_service": ExchangeBalanceService(unit_of_work_factory),
        "calculator": ExchangeCalculator(),
        "text_builder": ExchangeTextBuilder(),
        "source_links": ExchangeSourceLinkService(exchange_requests_repo),
        "act_counter_service": None,
        "unit_of_work_factory": unit_of_work_factory,
        "keyboards": FakeExchangeKeyboardPresenter(),
    }


def _deal_registrar(pool) -> TelegramDealRegistrar:
    return TelegramDealRegistrar(
        DealService(DealRepository(pool), DealEventBus()), default_city="екб"
    )


@pytest.fixture
def create_uc(pool, cash_request_repo, exchange_requests_repo) -> CreateExchangeRequest:
    return CreateExchangeRequest(**_common_deps(cash_request_repo, pool, exchange_requests_repo))


@pytest.fixture
def cancel_uc(pool, cash_request_repo, exchange_requests_repo) -> CancelExchangeRequest:
    return CancelExchangeRequest(**_common_deps(cash_request_repo, pool, exchange_requests_repo))


@pytest.fixture
def edit_uc(pool, cash_request_repo, exchange_requests_repo) -> EditExchangeRequest:
    return EditExchangeRequest(**_common_deps(cash_request_repo, pool, exchange_requests_repo))


def _create_params(**overrides) -> CreateExchangeParams:
    defaults = {
        "chat_id": CLIENT_CHAT,
        "chat_name": "Тестовый чат",
        "source_message_id": 11,
        "recv_code": "usdt",
        "recv_amount_expr": "100",
        "pay_code": "rub",
        "pay_amount_expr": "9000",
        "creator_name": "Менеджер",
    }
    defaults.update(overrides)
    return CreateExchangeParams(**defaults)


# Плоский текст карточки — как его отдаёт Telegram в message.text (без HTML)
PLAIN_CARD = "Заявка: 12345678\nПолучаем: 100 usdt\nКурс: 90\nОтдаём: 9 000 rub"


class TestCreateCore:
    async def test_crm_creation_uses_db_time(
        self, cash_request_repo, exchange_requests_repo, pool, client_id,
    ) -> None:
        service = AcceptShortService(
            **_common_deps(cash_request_repo, pool, exchange_requests_repo),
            deal_registrar=_deal_registrar(pool),
        )
        result = await service.create_request(
            _create_params(source="crm"), messenger=FakeMessenger(),
            replier=CollectingReplier(),
        )
        assert result.ok and result.req_id
        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=result.req_id)
        deal = await DealRepository(pool).get_by_exchange_request_id(result.req_id)
        assert link is not None and deal is not None
        assert link["created_at"] == deal.created_at

    @pytest.mark.parametrize(
        ("receive_code", "receive_expr", "pay_code", "pay_expr", "rub_balance", "thb_balance"),
        [
            ("rub", "1000", "thb", "1000/2.7", Decimal("-1000"), Decimal("370.37")),
            ("thb", "1000", "rub", "1000*2.7", Decimal("2700"), Decimal("-1000")),
        ],
    )
    async def test_thb_rub_exchange_posts_both_client_balances(
        self,
        create_uc,
        repo,
        client_id,
        receive_code: str,
        receive_expr: str,
        pay_code: str,
        pay_expr: str,
        rub_balance: Decimal,
        thb_balance: Decimal,
    ) -> None:
        await repo.add_currency(client_id, "THB", 2)

        result = await create_uc.execute_core(
            _create_params(
                recv_code=receive_code,
                recv_amount_expr=receive_expr,
                pay_code=pay_code,
                pay_amount_expr=pay_expr,
                recv_is_deposit=False,
                pay_is_withdraw=False,
            ),
            messenger=FakeMessenger(),
            replier=CollectingReplier(),
        )

        assert result.ok and result.req_id
        assert await balance_of(repo, client_id, "RUB") == rub_balance
        assert await balance_of(repo, client_id, "THB") == thb_balance

    async def test_happy_path(self, create_uc, repo, exchange_requests_repo, client_id) -> None:
        messenger = FakeMessenger()
        replier = CollectingReplier()
        result = await create_uc.execute_core(
            _create_params(), messenger=messenger, replier=replier
        )

        assert result.ok and result.req_id and result.table_req_id
        assert await balance_of(repo, client_id, "USDT") == Decimal("100.00")
        assert await balance_of(repo, client_id, "RUB") == Decimal("-9000.00")

        # карточка клиенту + копия в чат заявок
        client_cards = messenger.sent_to(CLIENT_CHAT)
        request_cards = messenger.sent_to(REQUEST_CHAT)
        assert len(client_cards) == 1 and client_cards[0].reply_markup is not None
        assert len(request_cards) == 1
        assert "Получаем" in request_cards[0].text

        # линк заявки сохранён
        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=result.req_id)
        assert link is not None
        assert str(link["table_req_id"]) == str(result.table_req_id)
        assert Decimal(str(link["table_in_amount"])) == Decimal("100.00")
        assert Decimal(str(link["table_out_amount"])) == Decimal("9000.00")
        assert link["status"] == "active"

        # инициатору — сводка по кошельку
        assert any("Средств у" in r for r in replier.replies)

    async def test_happy_path_mirrors_exchange_to_crm_once(
        self, cash_request_repo, exchange_requests_repo, pool, client_id
    ) -> None:
        uc = CreateExchangeRequest(
            **_common_deps(cash_request_repo, pool, exchange_requests_repo),
            deal_registrar=_deal_registrar(pool),
        )
        params = _create_params(source_message_id=901)

        first = await uc.execute_core(
            params, messenger=FakeMessenger(), replier=CollectingReplier()
        )
        second = await uc.execute_core(
            params, messenger=FakeMessenger(), replier=CollectingReplier()
        )
        deals = await DealRepository(pool).list_deals(DealListFilter(client_id=client_id))

        assert first.ok and second.ok
        assert len(deals) == 1
        assert deals[0].source == "tg_bot"
        assert deals[0].source_kind == "exchange"
        assert deals[0].exchange_client_req_id == first.req_id

        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=first.req_id)
        assert link is not None
        assert deals[0].body.get("table_req_id") == int(link["table_req_id"])

        changed = await DealRepository(pool).change_status(
            deals[0].id,
            DealStatusCommand(status="fixed", actor_user_id=None, payload={"rate": "90"}),
        )
        assert changed is not None and changed[1] is True
        async with pool.acquire() as con:
            outbox = await con.fetchrow(
                "SELECT kind, payload FROM tg_outbox WHERE kind = 'deal_status_changed'"
            )
        assert outbox is not None
        payload = json.loads(outbox["payload"])
        assert payload["dealId"] == deals[0].id
        delivery_context = await TgOutboxRepository(pool).get_deal_delivery_context(
            payload["dealId"]
        )
        assert delivery_context is not None
        assert delivery_context["source_kind"] == "exchange"
        assert delivery_context["exchange_client_message_id"] == link["client_message_id"]
        assert delivery_context["exchange_request_message_id"] == link["request_message_id"]

    async def test_firm_usdt_sale_enqueues_without_position_or_wallet_fact_write(
        self, cash_request_repo, exchange_requests_repo, pool, client_id
    ) -> None:
        uc = CreateExchangeRequest(
            **_common_deps(cash_request_repo, pool, exchange_requests_repo),
            deal_registrar=_deal_registrar(pool),
        )

        result = await uc.execute_core(
            _create_params(
                source_message_id=903,
                recv_code="rub",
                recv_amount_expr="9000",
                pay_code="usdt",
                pay_amount_expr="100",
            ),
            messenger=FakeMessenger(),
            replier=CollectingReplier(),
        )

        assert result.ok is True
        async with pool.acquire() as con:
            queue = await con.fetchrow(
                """
                SELECT q.request_kind, q.qty, q.status, d.deal_type
                FROM usdt_fulfillment_queue q
                JOIN deals d ON d.id = q.deal_id
                """
            )
            assert await con.fetchval("SELECT COUNT(*) FROM firm_position_moves") == 0
            assert await con.fetchval("SELECT COUNT(*) FROM firm_wallet_fact_snapshots") == 0
        assert queue["request_kind"] == "sale"
        assert queue["qty"] == Decimal("100")
        assert queue["status"] == "queued"
        assert queue["deal_type"] == "sale"

    async def test_balance_usd_purchase_does_not_touch_cash_or_position(
        self, cash_request_repo, exchange_requests_repo, pool, repo, client_id
    ) -> None:
        await repo.add_currency(client_id, "USD", 2)
        uc = CreateExchangeRequest(
            **_common_deps(cash_request_repo, pool, exchange_requests_repo),
            deal_registrar=_deal_registrar(pool),
        )

        result = await uc.execute_core(
            _create_params(
                source_message_id=904,
                recv_code="usd",
                recv_amount_expr="125",
                pay_code="rub",
                pay_amount_expr="1000",
            ),
            messenger=FakeMessenger(),
            replier=CollectingReplier(),
        )

        assert result.ok
        assert await balance_of(repo, client_id, "USD") == Decimal("125")
        assert await balance_of(repo, client_id, "RUB") == Decimal("-1000")
        async with pool.acquire() as connection:
            assert await connection.fetchval("SELECT COUNT(*) FROM firm_position_moves") == 0
            assert await connection.fetchval(
                """
                SELECT COUNT(*)
                FROM transactions t
                JOIN client_accounts a ON a.id = t.account_id
                JOIN cash_chat_registry c ON c.client_id = a.client_id
                """
            ) == 0

    async def test_validation_error_no_side_effects(self, create_uc, repo, client_id) -> None:
        messenger = FakeMessenger()
        replier = CollectingReplier()
        result = await create_uc.execute_core(
            _create_params(recv_code="xyz"), messenger=messenger, replier=replier
        )
        assert not result.ok
        assert any("Счёт XYZ не найден" in r for r in replier.replies)
        assert messenger.sent == []
        assert await balance_of(repo, client_id, "USDT") == Decimal("0.00")

    async def test_client_card_failure_still_posts_request_copy(
        self, create_uc, repo, exchange_requests_repo, client_id
    ) -> None:
        # Клиентский чат недоступен: деньги применены, копия в чат заявок ушла
        messenger = FakeMessenger(fail_chats={CLIENT_CHAT})
        replier = CollectingReplier()
        result = await create_uc.execute_core(
            _create_params(), messenger=messenger, replier=replier
        )
        assert result.ok
        assert await balance_of(repo, client_id, "USDT") == Decimal("100.00")
        assert len(messenger.sent_to(REQUEST_CHAT)) == 1
        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=result.req_id)
        assert link is not None and link["request_chat_id"] == REQUEST_CHAT

    async def test_source_link_failure_rolls_back_money_before_telegram(
        self, create_uc, repo, client_id, monkeypatch
    ) -> None:
        async def fail_upsert(*args, **kwargs) -> None:
            raise RuntimeError("source link unavailable")

        monkeypatch.setattr(
            ExchangeRequestsRepo,
            "upsert_exchange_request_link",
            fail_upsert,
        )
        messenger = FakeMessenger()
        result = await create_uc.execute_core(
            _create_params(), messenger=messenger, replier=CollectingReplier()
        )

        assert result.ok is False
        assert await balance_of(repo, client_id, "USDT") == Decimal("0.00")
        assert await balance_of(repo, client_id, "RUB") == Decimal("0.00")
        assert messenger.sent == []

    async def test_crm_deal_failure_rolls_back_ledger_and_source(
        self,
        cash_request_repo,
        exchange_requests_repo,
        pool,
        repo,
        client_id,
        monkeypatch,
    ) -> None:
        async def fail_deal(*args, **kwargs) -> None:
            raise RuntimeError("deal unavailable")

        monkeypatch.setattr(DealRepository, "create_deal_idempotent", fail_deal)
        uc = CreateExchangeRequest(
            **_common_deps(cash_request_repo, pool, exchange_requests_repo),
            deal_registrar=_deal_registrar(pool),
        )

        result = await uc.execute_core(
            _create_params(source_message_id=902),
            messenger=FakeMessenger(),
            replier=CollectingReplier(),
        )

        assert result.ok is False
        assert await balance_of(repo, client_id, "USDT") == Decimal("0.00")
        assert await balance_of(repo, client_id, "RUB") == Decimal("0.00")
        async with pool.acquire() as con:
            assert await con.fetchval("SELECT COUNT(*) FROM exchange_request_links") == 0


class TestCancelCore:
    @pytest.mark.parametrize("with_deal", [False, True])
    async def test_cancel_request_chat_origin_reverts_usdt_once(
        self, pool, cash_request_repo, exchange_requests_repo, cancel_uc, repo, with_deal
    ) -> None:
        client_id = await repo.ensure_client(chat_id=REQUEST_CHAT, name="Заявочный чат")
        await repo.add_currency(client_id, "USDT", 2)
        await repo.add_currency(client_id, "RUB", 2)
        service = AcceptShortService(
            **_common_deps(cash_request_repo, pool, exchange_requests_repo),
            deal_registrar=_deal_registrar(pool) if with_deal else None,
        )
        created_messages = FakeMessenger()
        created = await service.create_request(
            _create_params(
                chat_id=REQUEST_CHAT,
                chat_name="Заявочный чат",
                recv_code="USDT",
                recv_amount_expr="18к",
                pay_code="RUB",
                pay_amount_expr="18к*87",
            ),
            messenger=created_messages,
            replier=CollectingReplier(),
        )
        assert created.ok
        assert await balance_of(repo, client_id, "USDT") == Decimal("18000")
        assert await balance_of(repo, client_id, "RUB") == Decimal("0")
        card = created_messages.sent_to(REQUEST_CHAT)[0]
        params = CancelExchangeParams(
            chat_id=REQUEST_CHAT,
            chat_name="Заявочный чат",
            card_message_id=card.message_id,
            card_text=f"Заявка: {created.req_id}\nПолучаем: 18 000 usdt\nОтдаём: 1 566 000 rub",
            req_id=created.req_id,
        )
        messenger = FakeMessenger()
        result = await cancel_uc.execute_core(
            params, messenger=messenger, replier=CollectingReplier()
        )
        assert result.ok
        assert await balance_of(repo, client_id, "USDT") == Decimal("0")
        assert await balance_of(repo, client_id, "RUB") == Decimal("0")
        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=created.req_id)
        assert link["status"] == "cancelled"
        assert len(messenger.edits) == 1
        assert "Заявка отменена" in messenger.edits[0].text
        assert messenger.edits[0].reply_markup is None
        repeated = await cancel_uc.execute_core(
            params, messenger=FakeMessenger(), replier=CollectingReplier()
        )
        assert not repeated.ok
        assert await balance_of(repo, client_id, "USDT") == Decimal("0")

    async def _create(self, create_uc) -> tuple[str, FakeMessenger]:
        messenger = FakeMessenger()
        result = await create_uc.execute_core(
            _create_params(), messenger=messenger, replier=CollectingReplier()
        )
        assert result.ok
        return result.req_id, messenger

    async def test_cancel_reverts_and_marks_link(
        self, create_uc, cancel_uc, repo, exchange_requests_repo, client_id
    ) -> None:
        req_id, create_messenger = await self._create(create_uc)
        card = create_messenger.sent_to(CLIENT_CHAT)[0]

        messenger = FakeMessenger()
        replier = CollectingReplier()
        result = await cancel_uc.execute_core(
            CancelExchangeParams(
                chat_id=CLIENT_CHAT,
                chat_name="Тестовый чат",
                card_message_id=card.message_id,
                card_text=f"Заявка: {req_id}\nПолучаем: 50 usdt\nОтдаём: 4 500 rub",
                req_id=req_id,
            ),
            messenger=messenger,
            replier=replier,
        )

        assert result.ok
        assert await balance_of(repo, client_id, "USDT") == Decimal("0.00")
        assert await balance_of(repo, client_id, "RUB") == Decimal("0.00")

        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=req_id)
        assert link is not None and link["status"] == "cancelled"

        # карточка клиента аннотирована, копия в чате заявок помечена отменённой
        client_edit = next(e for e in messenger.edits if e.chat_id == CLIENT_CHAT)
        assert "Отмена" in (client_edit.text or "")
        request_edit = next(e for e in messenger.edits if e.chat_id == REQUEST_CHAT)
        assert "Заявка отменена" in (request_edit.text or "")

        assert any("отменена" in r for r in replier.replies)
        assert "Заявка отменена" in replier.alerts

    @pytest.mark.parametrize("cancel_in_request_chat", [False, True])
    async def test_crm_created_exchange_cancelled_in_telegram_reverts_original_legs(
        self,
        pool,
        cash_request_repo,
        exchange_requests_repo,
        cancel_uc,
        repo,
        client_id,
        cancel_in_request_chat: bool,
    ) -> None:
        await repo.add_currency(client_id, "EUR", 2)
        accept_short = AcceptShortService(
            **_common_deps(cash_request_repo, pool, exchange_requests_repo),
            deal_registrar=_deal_registrar(pool),
        )
        created_messages = FakeMessenger()
        created = await accept_short.create_request(
            _create_params(
                source="crm",
                recv_code="RUB",
                recv_amount_expr="1",
                pay_code="EUR",
                pay_amount_expr="1",
            ),
            messenger=created_messages,
            replier=ClientChatReplier(created_messages, CLIENT_CHAT),
        )
        assert created.ok and created.req_id
        assert await balance_of(repo, client_id, "RUB") == Decimal("-1.00")
        assert await balance_of(repo, client_id, "EUR") == Decimal("1.00")
        assert "Средств у" in created_messages.sent_to(CLIENT_CHAT)[1].text

        card_chat = REQUEST_CHAT if cancel_in_request_chat else CLIENT_CHAT
        card = created_messages.sent_to(card_chat)[0]
        cancelled = await cancel_uc.execute_core(
            CancelExchangeParams(
                chat_id=card_chat,
                chat_name="Заявочный чат" if cancel_in_request_chat else "Тестовый чат",
                card_message_id=card.message_id,
                card_text=(
                    f"Заявка: {created.req_id}\nПолучаем: 1 rub\n"
                    "Курс: 1\nОтдаём: 1 eur"
                ),
                req_id=created.req_id,
                recv_is_deposit=False,
                pay_is_withdraw=False,
            ),
            messenger=FakeMessenger(),
            replier=CollectingReplier(),
        )

        deal = await DealRepository(pool).get_by_exchange_request_id(created.req_id)
        assert cancelled.ok
        assert deal is not None and deal.status == "canceled"
        assert await balance_of(repo, client_id, "RUB") == Decimal("0.00")
        assert await balance_of(repo, client_id, "EUR") == Decimal("0.00")
        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=created.req_id)
        assert link is not None and link["status"] == "cancelled"
        async with pool.acquire() as connection:
            outbox = await connection.fetchval(
                "SELECT count(*) FROM tg_outbox WHERE kind='deal_status_changed'"
            )
            client_name = await connection.fetchval(
                "SELECT name FROM clients WHERE id=$1", client_id
            )
        assert outbox == 1
        assert client_name == "Тестовый чат"

        repeated = await cancel_uc.execute_core(
            CancelExchangeParams(
                chat_id=card_chat,
                chat_name="Тестовый чат",
                card_message_id=card.message_id,
                card_text=(
                    f"Заявка: {created.req_id}\nПолучаем: 1 rub\n"
                    "Курс: 1\nОтдаём: 1 eur"
                ),
                req_id=created.req_id,
                recv_is_deposit=False,
                pay_is_withdraw=False,
            ),
            messenger=FakeMessenger(),
            replier=CollectingReplier(),
        )
        assert not repeated.ok
        assert await balance_of(repo, client_id, "RUB") == Decimal("0.00")
        assert await balance_of(repo, client_id, "EUR") == Decimal("0.00")

    async def test_unparsable_card_rejected(self, cancel_uc, repo, client_id) -> None:
        replier = CollectingReplier()
        result = await cancel_uc.execute_core(
            CancelExchangeParams(
                chat_id=CLIENT_CHAT,
                chat_name="Тестовый чат",
                card_message_id=1,
                card_text="мусор",
                req_id="1",
            ),
            messenger=FakeMessenger(),
            replier=replier,
        )
        assert not result.ok
        assert "Не удалось распознать заявку" in replier.alerts

    async def test_status_failure_rolls_back_cancel_before_telegram(
        self, create_uc, cancel_uc, repo, exchange_requests_repo, client_id, monkeypatch
    ) -> None:
        req_id, create_messenger = await self._create(create_uc)
        card = create_messenger.sent_to(CLIENT_CHAT)[0]

        async def fail_status(*args, **kwargs) -> bool:
            raise RuntimeError("source status unavailable")

        monkeypatch.setattr(
            ExchangeRequestsRepo,
            "claim_exchange_request_cancellation",
            fail_status,
        )
        messenger = FakeMessenger()
        result = await cancel_uc.execute_core(
            CancelExchangeParams(
                chat_id=CLIENT_CHAT,
                chat_name="Тестовый чат",
                card_message_id=card.message_id,
                card_text=PLAIN_CARD.replace("12345678", req_id),
                req_id=req_id,
            ),
            messenger=messenger,
            replier=CollectingReplier(),
        )

        assert result.ok is False
        assert await balance_of(repo, client_id, "USDT") == Decimal("100.00")
        assert await balance_of(repo, client_id, "RUB") == Decimal("-9000.00")
        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=req_id)
        assert link is not None and link["status"] == "active"
        assert messenger.edits == []


class TestEditCore:
    async def test_sale_edits_after_table_completion_ignore_old_card_and_replays(
        self, pool, cash_request_repo, exchange_requests_repo, repo, client_id
    ) -> None:
        service = AcceptShortService(
            **_common_deps(cash_request_repo, pool, exchange_requests_repo),
            deal_registrar=_deal_registrar(pool),
        )
        messenger = FakeMessenger()
        sent_at = datetime(2026, 12, 13, 18, 59, 59, tzinfo=UTC)
        created = await service.create_request(
            _create_params(
                recv_code="RUB",
                recv_amount_expr="153500",
                pay_code="USDT",
                pay_amount_expr="153500/87.95",
                created_at=sent_at,
                recv_is_deposit=False,
                pay_is_withdraw=False,
            ),
            messenger=messenger,
            replier=CollectingReplier(),
        )
        assert created.ok
        card = messenger.sent_to(CLIENT_CHAT)[0]
        stale_reply = ExchangeReplyContext(
            card.message_id,
            f"Заявка: {created.req_id}\nПолучаем: 153 500 rub\nОтдаём: 1 745.31 usdt",
            authored_by_bot=True,
        )

        async def edit(message_id: int, amount: int) -> None:
            await service.execute_command(
                AcceptShortCommand(
                    chat_id=CLIENT_CHAT, chat_name="Тестовый чат",
                    message_id=message_id, text=f"/пр {amount} от {amount}/87.6",
                    actor_name="Менеджер", reply=stale_reply,
                    sent_at=datetime(2026, 12, 13, 19, 0, tzinfo=UTC),
                ),
                messenger=messenger,
                replier=CollectingReplier(),
            )

        await edit(21, 152900)
        assert await balance_of(repo, client_id, "RUB") == Decimal("-152900")
        assert await balance_of(repo, client_id, "USDT") == Decimal("1745.43")
        await edit(22, 152900)  # No balance movement, but this command still must not replay.
        original = await exchange_requests_repo.get_exchange_request_link(
            client_req_id=str(created.req_id)
        )
        assert original is not None and original["created_at"] == sent_at

        outbox = TgOutboxRepository(pool)
        telegram = DealTelegramSyncService(
            repository=outbox,
            messenger=messenger,
            exchange_keyboards=AiogramExchangeKeyboardPresenter(),
        )
        for update in await outbox.claim_batch():
            assert update.kind == "deal_source_updated"
            await telegram.deliver(update)
        request_card = next(edit for edit in reversed(messenger.edits) if edit.chat_id == REQUEST_CHAT)
        assert "152’900.00 rub" in request_card.text
        assert request_card.reply_markup.inline_keyboard[0][0].callback_data == (
            f"req:table_done:{created.table_req_id}"
        )

        await exchange_requests_repo.mark_exchange_request_table_done(
            table_req_id=str(created.table_req_id)
        )
        deals = DealRepository(pool)
        completed = await deals.complete_exchange_after_table(
            str(created.table_req_id), actor_user_id=None,
        )
        assert completed is not None and completed.status == "done"
        status_event = next(item for item in await outbox.claim_batch()
                            if item.kind == "deal_status_changed")
        await telegram.deliver(status_event)
        client_card = next(edit for edit in reversed(messenger.edits) if edit.chat_id == CLIENT_CHAT)
        assert "152’900.00 rub" in client_card.text
        assert "1’745.43 usdt" in client_card.text
        assert "<b>Статус</b>" not in client_card.text
        assert client_card.text.endswith("1’745.43 usdt</code>")
        assert client_card.reply_markup is None
        request_card = next(edit for edit in reversed(messenger.edits) if edit.chat_id == REQUEST_CHAT)
        assert request_card.reply_markup is None
        assert "<b>Статус CRM</b>: <code>Сделка завершена</code>" in request_card.text

        # The command may still reference an outdated copy, even after a status refresh.
        await edit(23, 159550)
        assert await balance_of(repo, client_id, "RUB") == Decimal("-159550")
        assert await balance_of(repo, client_id, "USDT") == Decimal("1821.35")
        await edit(24, 157200)
        assert await balance_of(repo, client_id, "RUB") == Decimal("-157200")
        assert await balance_of(repo, client_id, "USDT") == Decimal("1794.52")
        latest = await deals.get_deal(completed.id)
        assert latest is not None
        assert Decimal(latest.body.get("recv_amount")) == Decimal("157200")
        assert latest.status == "done"
        assert Decimal(latest.body.get("pay_amount")) == Decimal("1794.52")
        client_card = next(edit for edit in reversed(messenger.edits) if edit.chat_id == CLIENT_CHAT)
        assert "157’200.00 rub" in client_card.text
        assert "<b>Статус</b>" not in client_card.text
        assert client_card.reply_markup is None
        request_card = next(edit for edit in reversed(messenger.edits) if edit.chat_id == REQUEST_CHAT)
        assert "<b>Статус CRM</b>: <code>Сделка завершена</code>" in request_card.text

        before = await tx_rows(pool, client_id)
        edit_count = len(messenger.edits)
        await edit(21, 152900)
        await edit(22, 152900)
        assert await tx_rows(pool, client_id) == before
        assert len(messenger.edits) == edit_count

    async def test_parallel_edits_use_the_last_committed_amounts(
        self, create_uc, edit_uc, pool, repo, exchange_requests_repo, client_id
    ) -> None:
        messenger = FakeMessenger()
        created = await create_uc.execute_core(
            _create_params(), messenger=messenger, replier=CollectingReplier(),
        )
        card = messenger.sent_to(CLIENT_CHAT)[0]

        async def edit(message_id: int, amount: str):
            return await edit_uc.execute_core(
                EditExchangeParams(
                    chat_id=CLIENT_CHAT, chat_name="Тестовый чат",
                    edit_req_id=created.req_id, target_bot_msg_id=card.message_id,
                    cmd_msg_id=message_id, recv_code="USDT", pay_code="RUB",
                    recv_amount=Decimal(amount), pay_amount=Decimal(amount) * 90,
                    recv_prec=2, pay_prec=2, rate_str="90",
                ),
                messenger=FakeMessenger(), replier=CollectingReplier(),
            )

        results = await asyncio.gather(edit(25, "110"), edit(26, "125"))
        assert all(result.ok for result in results)
        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=created.req_id)
        assert await balance_of(repo, client_id, "USDT") == link["table_in_amount"]
        assert await balance_of(repo, client_id, "RUB") == -link["table_out_amount"]
        assert len(await tx_rows(pool, client_id)) == 6

    async def test_edit_amounts_updates_money_cards_and_link(
        self, create_uc, edit_uc, repo, exchange_requests_repo, client_id
    ) -> None:
        create_messenger = FakeMessenger()
        created = await create_uc.execute_core(
            _create_params(), messenger=create_messenger, replier=CollectingReplier()
        )
        assert created.ok
        card = create_messenger.sent_to(CLIENT_CHAT)[0]

        messenger = FakeMessenger()
        replier = CollectingReplier()
        result = await edit_uc.execute_core(
            EditExchangeParams(
                chat_id=CLIENT_CHAT,
                chat_name="Тестовый чат",
                edit_req_id=created.req_id,
                target_bot_msg_id=card.message_id,
                cmd_msg_id=21,
                recv_code="USDT",
                pay_code="RUB",
                recv_amount=Decimal("150.00"),
                pay_amount=Decimal("13500.00"),
                recv_prec=2,
                pay_prec=2,
                rate_str="90",
                creator_name="Менеджер",
            ),
            messenger=messenger,
            replier=replier,
        )

        assert result.ok
        assert await balance_of(repo, client_id, "USDT") == Decimal("150.00")
        assert await balance_of(repo, client_id, "RUB") == Decimal("-13500.00")

        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=created.req_id)
        assert link is not None
        assert Decimal(str(link["table_in_amount"])) == Decimal("150.00")
        assert Decimal(str(link["table_out_amount"])) == Decimal("13500.00")

        # правки: карточка клиента + копия в чате заявок; плюс уведомление «изменена»
        assert any(
            e.chat_id == CLIENT_CHAT and e.message_id == card.message_id for e in messenger.edits
        )
        assert any(e.chat_id == REQUEST_CHAT for e in messenger.edits)
        assert any("была изменена" in s.text for s in messenger.sent_to(REQUEST_CHAT))
        assert any("Средств у" in r for r in replier.replies)

    async def test_card_edit_failure_reports_error(
        self, create_uc, edit_uc, repo, client_id
    ) -> None:
        create_messenger = FakeMessenger()
        created = await create_uc.execute_core(
            _create_params(), messenger=create_messenger, replier=CollectingReplier()
        )
        card = create_messenger.sent_to(CLIENT_CHAT)[0]

        replier = CollectingReplier()
        result = await edit_uc.execute_core(
            EditExchangeParams(
                chat_id=CLIENT_CHAT,
                chat_name="Тестовый чат",
                edit_req_id=created.req_id,
                target_bot_msg_id=card.message_id,
                cmd_msg_id=22,
                recv_code="USDT",
                pay_code="RUB",
                recv_amount=Decimal("150.00"),
                pay_amount=Decimal("13500.00"),
                recv_prec=2,
                pay_prec=2,
                rate_str="90",
            ),
            messenger=FakeMessenger(fail_chats={CLIENT_CHAT}),
            replier=replier,
        )
        assert not result.ok
        assert any("Не удалось изменить заявку" in r for r in replier.replies)
        # деньги при этом уже пересчитаны (как и в текущем боте: дельта — до правки карточки)
        assert await balance_of(repo, client_id, "USDT") == Decimal("150.00")

    async def test_source_link_failure_rolls_back_edit_before_telegram(
        self, create_uc, edit_uc, repo, exchange_requests_repo, client_id, monkeypatch
    ) -> None:
        create_messenger = FakeMessenger()
        created = await create_uc.execute_core(
            _create_params(), messenger=create_messenger, replier=CollectingReplier()
        )
        card = create_messenger.sent_to(CLIENT_CHAT)[0]

        async def fail_upsert(*args, **kwargs) -> None:
            raise RuntimeError("source link unavailable")

        monkeypatch.setattr(
            ExchangeRequestsRepo,
            "upsert_exchange_request_link",
            fail_upsert,
        )
        messenger = FakeMessenger()
        result = await edit_uc.execute_core(
            EditExchangeParams(
                chat_id=CLIENT_CHAT,
                chat_name="Тестовый чат",
                edit_req_id=created.req_id,
                target_bot_msg_id=card.message_id,
                cmd_msg_id=23,
                recv_code="USDT",
                pay_code="RUB",
                recv_amount=Decimal("150.00"),
                pay_amount=Decimal("13500.00"),
                recv_prec=2,
                pay_prec=2,
                rate_str="90",
            ),
            messenger=messenger,
            replier=CollectingReplier(),
        )

        assert result.ok is False
        assert await balance_of(repo, client_id, "USDT") == Decimal("100.00")
        assert await balance_of(repo, client_id, "RUB") == Decimal("-9000.00")
        link = await exchange_requests_repo.get_exchange_request_link(client_req_id=created.req_id)
        assert link is not None
        assert Decimal(str(link["table_in_amount"])) == Decimal("100.00")
        assert messenger.edits == []
