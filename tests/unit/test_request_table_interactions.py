from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from services.messaging import CollectingReplier
from services.request_table import done_interaction_service
from services.request_table.delete_interaction_service import (
    RequestTableDeleteInteractionService,
)
from services.request_table.done_interaction_service import (
    RequestTableDoneInteractionService,
)
from services.request_table.message_builder import RequestTableMessageBuilder
from services.request_table.models import RequestTableCallbackCommand
from services.request_table.session_store import RequestTableSessionStore
from services.request_table.table_done_service import RequestTableDoneService, TableDoneResult
from tests.fakes import FakeMessenger


class KeyboardStub:
    def processing(self) -> str:
        return "processing"


class ExchangeRequestRepoStub:
    def __init__(self) -> None:
        self.marked: tuple[str, bool] | None = None

    async def get_exchange_request_link(self, *, client_req_id: str) -> dict[str, int] | None:
        if client_req_id != "12345678":
            return None
        return {"request_chat_id": 100, "request_message_id": 200, "table_req_id": 10}

    async def mark_exchange_request_table_done(
        self,
        *,
        table_req_id: str,
        is_table_done: bool,
    ) -> None:
        self.marked = (table_req_id, is_table_done)


class DoneServiceStub:
    parse_table_req_id = staticmethod(RequestTableDoneService.parse_table_req_id)

    def __init__(self) -> None:
        self.clicked_at: datetime | None = None

    async def write_exchange_request_once(
        self, *, table_req_id: str, repo: ExchangeRequestRepoStub,
        deal_service: object, clicked_at: datetime,
    ) -> TableDoneResult:
        assert table_req_id == "10"
        self.clicked_at = clicked_at
        await repo.mark_exchange_request_table_done(
            table_req_id=table_req_id, is_table_done=True
        )
        return TableDoneResult(
            sheet_type="Продажа",
            in_cur="RUB",
            out_cur="USDT",
            in_amt=Decimal("8000"),
            out_amt=Decimal("100"),
            rate=Decimal("80"),
        )

class SheetsGatewayStub:
    async def delete_rows_by_request_id(self, **kwargs: object) -> dict[str, int]:
        return {"Покупка": 1, "Продажа": 2}

    async def get_service_account_email(self) -> str:
        return "service@example.com"


def command(data: str) -> RequestTableCallbackCommand:
    return RequestTableCallbackCommand(
        chat_id=100,
        message_id=200,
        message_text="Заявка: 12345678",
        callback_data=data,
    )


@pytest.mark.parametrize("data", [
    "req:table_done:10",
    "req:table_done:10:RUB:USDT:8000:100:80",
    "req:table_done:RUB:USDT:8000:100:80",
])
async def test_done_interaction_captures_click_time_before_editing_the_keyboard(
    data: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = ExchangeRequestRepoStub()
    messenger = FakeMessenger()
    replier = CollectingReplier()
    done_service = DoneServiceStub()
    clicked_at = datetime(2026, 12, 13, 18, 59, 59, tzinfo=UTC)
    clock = MagicMock(wraps=datetime)
    clock.now.return_value = clicked_at
    monkeypatch.setattr(done_interaction_service, "datetime", clock)
    original_edit = messenger.edit_reply_markup

    async def delayed_edit(**kwargs) -> None:
        clock.now.return_value = datetime(2026, 12, 13, 19, 0, 1, tzinfo=UTC)
        await original_edit(**kwargs)

    monkeypatch.setattr(messenger, "edit_reply_markup", delayed_edit)
    service = RequestTableDoneInteractionService(
        repo=repo,
        request_chat_ids=[100],
        done_service=done_service,
        session_store=RequestTableSessionStore(),
        message_builder=RequestTableMessageBuilder(),
        sheets_gateway=SheetsGatewayStub(),
        keyboards=KeyboardStub(),
    )

    await service.handle(
        command(data),
        messenger=messenger,
        replier=replier,
    )

    assert repo.marked == ("10", True)
    assert done_service.clicked_at == clicked_at
    assert messenger.edits[0].reply_markup == "processing"
    assert RequestTableMessageBuilder.STATUS_LINE_DONE in messenger.edits[1].text
    assert messenger.edits[-1].reply_markup is None
    assert replier.alerts and "Занесена в таблицу" in replier.alerts[-1]


async def test_delete_interaction_uses_messaging_ports() -> None:
    messenger = FakeMessenger()
    replier = CollectingReplier()
    service = RequestTableDeleteInteractionService(
        request_chat_ids=[100],
        session_store=RequestTableSessionStore(),
        message_builder=RequestTableMessageBuilder(),
        sheets_gateway=SheetsGatewayStub(),
        keyboards=KeyboardStub(),
    )

    await service.handle_yes(
        command("req:table_del:yes:10"),
        messenger=messenger,
        replier=replier,
    )

    assert messenger.edits[0].reply_markup == "processing"
    assert "Удалено из таблиц" in (messenger.edits[1].text or "")
    assert replier.alerts == ["Удалено из таблиц: Покупка=1, Продажа=2"]
