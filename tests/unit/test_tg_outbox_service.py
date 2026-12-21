from __future__ import annotations

from datetime import UTC, datetime

import pytest

from db_asyncpg.repositories.tg_outbox import TgOutboxItem
from services.tg_outbox import DealTelegramSyncService
from telegram_adapters.exchange_keyboards import AiogramExchangeKeyboardPresenter
from tests.fakes import FakeMessenger


def _sync_service(*, repository, messenger):
    return DealTelegramSyncService(
        repository=repository,
        messenger=messenger,
        exchange_keyboards=AiogramExchangeKeyboardPresenter(),
    )


@pytest.mark.asyncio
async def test_exchange_status_edits_both_cards_and_notifies_client() -> None:
    messenger = FakeMessenger()
    service = _sync_service(
        repository=FakeDeliveryRepository(),
        messenger=messenger,
    )

    await service.deliver(_item(status="fixed", payload={"rate": "95.5"}))

    assert {(edit.chat_id, edit.message_id) for edit in messenger.edits} == {
        (-100500, 101),
        (-777001, 202),
    }
    assert all(not edit.preserve_reply_markup for edit in messenger.edits)
    assert [
        edit.reply_markup.inline_keyboard[0][0].callback_data for edit in messenger.edits
    ] == ["req_cancel:12345678:5051", "req:table_done:5051"]
    assert all("Курс зафиксирован" in (edit.text or "") for edit in messenger.edits)
    assert len(messenger.sent_to(-100500)) == 1
    assert "Новый статус" in messenger.sent_to(-100500)[0].text


@pytest.mark.asyncio
async def test_next_nonterminal_status_edits_first_notification() -> None:
    messenger = FakeMessenger()
    repository = FakeDeliveryRepository()
    repository.source = "crm"
    service = _sync_service(repository=repository, messenger=messenger)

    await service.deliver(_item(status="fixed"))
    first_message = messenger.sent_to(-100500)[0]
    await service.deliver(_item(status="awaiting_payment"))

    assert len(messenger.sent_to(-100500)) == 1
    status_edit = next(
        edit for edit in messenger.edits
        if edit.chat_id == -100500 and edit.message_id == first_message.message_id
    )
    assert "Ожидаем оплату" in (status_edit.text or "")
    assert repository.status_message_id == first_message.message_id


@pytest.mark.asyncio
async def test_nonterminal_status_recovers_earlier_notification_from_archive() -> None:
    messenger = FakeMessenger()
    repository = FakeDeliveryRepository()
    repository.source = "crm"
    repository.archived_message_id = 1960
    service = _sync_service(repository=repository, messenger=messenger)

    await service.deliver(_item(status="awaiting_payment"))

    assert messenger.sent_to(-100500) == []
    assert repository.status_message_id == 1960
    assert any(
        edit.chat_id == -100500
        and edit.message_id == 1960
        and "Ожидаем оплату" in (edit.text or "")
        for edit in messenger.edits
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["tg_bot", "crm"])
async def test_exchange_completion_only_edits_cards(source: str) -> None:
    messenger = FakeMessenger()
    repository = FakeDeliveryRepository()
    repository.source = source
    service = _sync_service(repository=repository, messenger=messenger)

    await service.deliver(_item(status="done"))

    assert messenger.sent_to(-100500) == []
    assert repository.status_message_id is None
    assert {(edit.chat_id, edit.message_id) for edit in messenger.edits} == {
        (-100500, 101),
        (-777001, 202),
    }
    client_card = next(edit for edit in messenger.edits if edit.chat_id == -100500)
    assert client_card.text == (
        "<b>Заявка</b>: <code>12345678</code>\n"
        "-----\n"
        "<b>Получаем</b>: <code>100.00 usdt</code>\n"
        "<b>Курс</b>: <code>95.5</code>\n"
        "<b>Отдаём</b>: <code>9’550.00 rub</code>"
    )


@pytest.mark.parametrize("source", ["tg_bot", "crm"])
@pytest.mark.parametrize("status", ["new", "done"])
@pytest.mark.parametrize("stored,display", [
    ("86.65000000", "86.65"),
    ("70.00000000", "70"),
    ("100.00000000", "100"),
    ("86.87491955", "86.87491955"),
])
async def test_exchange_status_card_formats_stored_rate_without_changing_amounts(source, status, stored, display):
    messenger = FakeMessenger()
    repository = FakeDeliveryRepository()
    repository.source = source
    repository.rate = stored
    service = _sync_service(repository=repository, messenger=messenger)

    await service.deliver(_item(status=status))

    card = next(edit for edit in messenger.edits if edit.chat_id == -100500)
    assert f"<b>Курс</b>: <code>{display}</code>" in card.text
    assert "<code>100.00 usdt</code>" in card.text
    assert "<code>9’550.00 rub</code>" in card.text
    assert repository.rate == stored


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "event_status"), [("deal_status_changed", "done"), ("deal_source_updated", "new")]
)
async def test_exchange_cards_use_current_terms_and_status_when_deal_snapshot_is_stale(
    kind: str, event_status: str
) -> None:
    class StaleBodyRepository(FakeDeliveryRepository):
        current_status = "done"

        async def get_deal_delivery_context(self, deal_id: int):
            context = await super().get_deal_delivery_context(deal_id)
            context.update({
                "exchange_recv_code": "USDT",
                "exchange_recv_amount": "150.25000000",
                "exchange_pay_code": "RUB",
                "exchange_pay_amount": "13700.00000000",
                "exchange_rate": "91.18000000",
            })
            return context

    messenger = FakeMessenger()
    service = _sync_service(repository=StaleBodyRepository(), messenger=messenger)

    await service.deliver(_item(status=event_status, kind=kind))

    client_card = next(edit for edit in messenger.edits if edit.chat_id == -100500)
    assert "150.25 usdt" in client_card.text
    assert "13’700.00 rub" in client_card.text
    assert "91.18" in client_card.text
    assert "<b>Статус</b>" not in client_card.text
    assert "9’550.00" not in client_card.text


@pytest.mark.asyncio
async def test_delayed_older_status_cannot_replace_completed_notification() -> None:
    messenger = FakeMessenger()
    repository = FakeDeliveryRepository()
    repository.current_status = "done"
    service = _sync_service(repository=repository, messenger=messenger)

    await service.deliver(_item(status="awaiting_payment"))

    assert messenger.sent == []
    assert messenger.edits == []


@pytest.mark.asyncio
async def test_terminal_status_strips_card_keyboards() -> None:
    messenger = FakeMessenger()
    service = _sync_service(
        repository=FakeDeliveryRepository(),
        messenger=messenger,
    )

    await service.deliver(_item(status="done"))

    assert messenger.edits
    assert all(not edit.preserve_reply_markup for edit in messenger.edits)
    assert all(edit.reply_markup is None for edit in messenger.edits)
    client_edit = next(edit for edit in messenger.edits if edit.chat_id == -100500)
    request_edit = next(edit for edit in messenger.edits if edit.chat_id == -777001)
    assert "<b>Статус</b>" not in (client_edit.text or "")
    assert "<b>Статус CRM</b>: <code>Сделка завершена</code>" in (request_edit.text or "")


@pytest.mark.asyncio
async def test_cash_status_uses_saved_card_texts() -> None:
    messenger = FakeMessenger()
    service = _sync_service(
        repository=FakeCashDeliveryRepository(),
        messenger=messenger,
    )

    await service.deliver(_item(status="awaiting_payment"))

    assert {(edit.chat_id, edit.message_id) for edit in messenger.edits} == {
        (-100500, 303),
        (-777101, 404),
    }
    assert all("Ожидаем оплату" in (edit.text or "") for edit in messenger.edits)
    assert len(messenger.sent_to(-100500)) == 1


@pytest.mark.asyncio
async def test_cash_completion_notification_contains_actual_receipt_amount() -> None:
    messenger = FakeMessenger()
    service = _sync_service(
        repository=FakeCashDeliveryRepository(),
        messenger=messenger,
    )

    await service.deliver(
        _item(
            status="done",
            payload={
                "cashSettlementId": 9,
                "actualQty": "125",
                "currency": "USD",
            },
        )
    )

    client_edit = next(edit for edit in messenger.edits if edit.chat_id == -100500)
    request_edit = next(edit for edit in messenger.edits if edit.chat_id == -777101)
    assert "<b>Статус</b>: <code>Проведена</code>" in (client_edit.text or "")
    assert "Статус CRM" not in (client_edit.text or "")
    assert "Фактически проведено" not in (client_edit.text or "")
    assert "Фактически проведено" in (request_edit.text or "")
    assert "125 USD" in messenger.sent_to(-100500)[0].text


@pytest.mark.asyncio
async def test_cash_ready_status_is_short_in_client_card() -> None:
    messenger = FakeMessenger()
    service = _sync_service(
        repository=FakeCashDeliveryRepository(),
        messenger=messenger,
    )

    await service.deliver(_item(status="ready_for_cash_settlement"))

    client_edit = next(edit for edit in messenger.edits if edit.chat_id == -100500)
    request_edit = next(edit for edit in messenger.edits if edit.chat_id == -777101)
    assert "<b>Статус</b>: <code>Готово к расчету</code>" in (
        client_edit.text or ""
    )
    assert "Статус CRM" not in (client_edit.text or "")
    assert "Готово к расчету" in (request_edit.text or "")


@pytest.mark.asyncio
async def test_source_update_refreshes_cards_without_status_notification() -> None:
    messenger = FakeMessenger()
    service = _sync_service(
        repository=FakeDeliveryRepository(),
        messenger=messenger,
    )

    await service.deliver(_item(status="fixed", kind="deal_source_updated"))

    assert {(edit.chat_id, edit.message_id) for edit in messenger.edits} == {
        (-100500, 101),
        (-777001, 202),
    }
    assert messenger.sent == []
    request_card = next(edit for edit in messenger.edits if edit.chat_id == -777001)
    button = request_card.reply_markup.inline_keyboard[0][0]
    assert (button.text, button.callback_data) == ("Занести в таблицу", "req:table_done:5051")


@pytest.mark.parametrize("status", ["new", "done"])
async def test_source_update_of_shared_request_card_preserves_work_chat_behavior(status: str) -> None:
    class SharedRequestRepository(FakeDeliveryRepository):
        async def get_deal_delivery_context(self, deal_id: int):
            context = await super().get_deal_delivery_context(deal_id)
            context["exchange_client_chat_id"] = context["exchange_request_chat_id"]
            context["exchange_client_message_id"] = context["exchange_request_message_id"]
            return context

    messenger = FakeMessenger()
    service = _sync_service(repository=SharedRequestRepository(), messenger=messenger)
    await service.deliver(_item(status=status, kind="deal_source_updated"))

    (card,) = messenger.edits
    assert (card.chat_id, card.message_id) == (-777001, 202)
    if status == "new":
        assert [button.callback_data for button in card.reply_markup.inline_keyboard[0]] == [
            "req:table_done:5051", "req_cancel:12345678:5051",
        ]
    else:
        assert card.reply_markup is None
        assert "<b>Статус CRM</b>: <code>Сделка завершена</code>" in card.text


@pytest.mark.asyncio
async def test_balance_shortage_notifies_request_chat() -> None:
    messenger = FakeMessenger()
    service = _sync_service(
        repository=FakeDeliveryRepository(),
        messenger=messenger,
    )

    await service.deliver(
        _item(
            status="balance_check",
            payload={
                "insufficientUsdt": True,
                "actCurrentUsdt": "-25",
                "shortageUsdt": "25",
                "requestChatId": -777001,
            },
        )
    )

    request_notifications = messenger.sent_to(-777001)
    assert len(request_notifications) == 1
    assert "На откуп" in request_notifications[0].text
    assert "25 USDT" in request_notifications[0].text


class FakeDeliveryRepository:
    status_message_id: int | None = None
    archived_message_id: int | None = None
    current_status: str | None = None
    source: str = "tg_bot"
    rate: str = "95.5"

    async def find_archived_deal_status_message(
        self, chat_id: int, request_id: str
    ) -> int | None:
        assert (chat_id, request_id) == (-100500, "12345678")
        return self.archived_message_id

    async def get_deal_status_message(self, deal_id: int, chat_id: int) -> int | None:
        assert (deal_id, chat_id) == (7, -100500)
        return self.status_message_id

    async def save_deal_status_message(
        self, deal_id: int, chat_id: int, message_id: int
    ) -> None:
        assert (deal_id, chat_id) == (7, -100500)
        self.status_message_id = message_id

    async def get_deal_delivery_context(self, deal_id: int):
        assert deal_id == 7
        return {
            "id": 7,
            "status": self.current_status,
            "source": self.source,
            "deal_no": 100007,
            "source_kind": "exchange",
            "client_chat_id": -100500,
            "exchange_client_chat_id": -100500,
            "exchange_client_message_id": 101,
            "exchange_request_chat_id": -777001,
            "exchange_request_message_id": 202,
            "exchange_table_req_id": "5051",
            "exchange_request_text": "<b>Заявка</b>: <code>12345678</code>",
            "body": {
                "client_req_id": "12345678",
                "recv_code": "USDT",
                "recv_amount": "100.00",
                "pay_code": "RUB",
                "pay_amount": "9550.00",
                "rate": self.rate,
            },
        }


class FakeCashDeliveryRepository:
    status_message_id: int | None = None

    async def find_archived_deal_status_message(
        self, chat_id: int, request_id: str
    ) -> int | None:
        assert (chat_id, request_id) == (-100500, "Б-123456")
        return None

    async def get_deal_status_message(self, deal_id: int, chat_id: int) -> int | None:
        assert (deal_id, chat_id) == (7, -100500)
        return self.status_message_id

    async def save_deal_status_message(
        self, deal_id: int, chat_id: int, message_id: int
    ) -> None:
        assert (deal_id, chat_id) == (7, -100500)
        self.status_message_id = message_id

    async def get_deal_delivery_context(self, deal_id: int):
        assert deal_id == 7
        return {
            "id": 7,
            "deal_no": 100007,
            "source_kind": "cash",
            "client_chat_id": -100500,
            "cash_request_chat_id": -777101,
            "cash_request_message_id": 404,
            "body": {
                "req_id": "Б-123456",
                "telegram_client_chat_id": -100500,
                "telegram_client_message_id": 303,
                "telegram_client_text": "Заявка на внесение: Б-123456",
                "telegram_request_text": "Заявка на внесение: Б-123456\nКлиент: Тест",
            },
        }


def _item(
    *,
    status: str,
    payload: dict | None = None,
    kind: str = "deal_status_changed",
) -> TgOutboxItem:
    return TgOutboxItem(
        id=1,
        kind=kind,
        payload={
            "dealId": 7,
            ("newStatus" if kind == "deal_status_changed" else "status"): status,
            "eventPayload": payload or {},
        },
        attempts=1,
        created_at=datetime.now(UTC),
    )
