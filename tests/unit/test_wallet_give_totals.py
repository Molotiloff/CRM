from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, Mock

import pytest

from services.admin_client import NonZeroWalletQueryService
from services.rate_order.models import TopOfBook
from services.rate_order.rapira_ws_service import RapiraWsService


@pytest.mark.parametrize(("rub", "usdt", "ask", "bid", "expected"), [
    (80000, 1000, 80, 79, "2’000.00 usdt\n159’000.00 руб"),
    (-80000, 900, 80, 79, "-100.00 usdt\n-8’900.00 руб"),
    (80000, -1000, 80, 79, "0.00 usdt\n1’000.00 руб"),
    (80000, 1000, None, 79, "— usdt (нет курса Rapira)\n159’000.00 руб"),
    (0, 1000, None, None, "1’000.00 usdt\n— руб (нет курса Rapira)"),
    (0, 0, None, None, "0.00 usdt\n0.00 руб"),
])
async def test_wallet_totals(rub, usdt, ask, bid, expected):
    repo = AsyncMock()
    repo.snapshot_wallet.return_value = [
        {"currency_code": code, "balance": amount, "precision": 2}
        for code, amount in [("RUB", rub), ("USDT", usdt), ("EUR", 123)]
    ]
    quotes = Mock(return_value=TopOfBook(ask=Decimal(ask) if ask else None, bid=Decimal(bid) if bid else None))
    service = NonZeroWalletQueryService(repo, quotes)
    message = await service.build_wallet_message(command_text="/дай@testbot", chat_id=1, chat_name="<Test>")
    assert "&lt;Test&gt;" in message
    assert "123.00 евро" in message
    assert f"Общий баланс:\n{expected}\nУчтены только RUB и USDT." in message
    quotes.assert_called_once_with()


async def test_rapira_top_uses_best_live_level_on_each_side(monkeypatch):
    from services.rate_order import rapira_ws_service

    start = datetime.now(UTC)
    clock = Mock()
    clock.now.return_value = start
    monkeypatch.setattr(rapira_ws_service, "datetime", clock)
    ws = RapiraWsService()

    async def depth(side, prices):
        await ws._handle_depth_payload({
            "symbol": "USDT/RUB", "direction": side,
            "items": [{"price": p, "amount": "10"} for p in prices],
        })

    await depth("SELL", ["82", "NaN", "0", "80"])
    await depth("BUY", ["77", "79"])
    assert ws.fresh_top_of_book() == TopOfBook(ask=Decimal(80), bid=Decimal(79))
    clock.now.return_value = start + timedelta(minutes=6)
    await depth("BUY", ["78"])
    assert ws.fresh_top_of_book() == TopOfBook(ask=None, bid=Decimal(78))
    ws._reset()
    assert ws.fresh_top_of_book() == TopOfBook(ask=None, bid=None)
