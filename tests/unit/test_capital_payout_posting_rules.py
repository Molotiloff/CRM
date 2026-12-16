from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from db_asyncpg.ports.workflows import TgOutboxItem
from domain import CurrencyCode, DomainStateError, DomainValidationError
from services.capital.payout_calculations import split_profit
from services.capital.payout_posting_models import PayoutCorrectionCommand, wallet_balance_after
from services.tg_outbox.events import CAPITAL_INTEREST_CREDITED
from services.tg_outbox.routing import InterestCreditTelegramDelivery, TgOutboxDeliveryRouter
from tests.fakes import FakeMessenger


@pytest.mark.parametrize(("delta", "reason"), [("0", "test"), ("NaN", "test"), ("0.1", " ")])
def test_correction_requires_finite_nonzero_delta_and_a_reason(delta: str, reason: str) -> None:
    with pytest.raises(DomainValidationError):
        PayoutCorrectionCommand(original_transaction_id=1, amount_delta=Decimal(delta), reason=reason)


def test_wallet_balance_validates_precision_and_numeric_capacity() -> None:
    near_limit = Decimal("999999999999999999999999999999.99999997")
    assert wallet_balance_after(near_limit, Decimal("0.00000001"), 8) == Decimal(
        "999999999999999999999999999999.99999998",
    )
    with pytest.raises(DomainStateError, match="предел журнала"):
        wallet_balance_after(near_limit, Decimal("0.00000003"), 8)
    with pytest.raises(DomainValidationError, match="точности счёта"):
        wallet_balance_after(Decimal("1.00"), Decimal("0.001"), 2)


def test_large_split_keeps_the_smallest_unit() -> None:
    split = split_profit(
        Decimal("999999999999999999999999999999.99999999"),
        currency=CurrencyCode("USDT"), precision=8, report=None,
    )
    assert split.odd_share == Decimal("500000000000000000000000000000.00000000")
    assert split.other_share == Decimal("499999999999999999999999999999.99999999")


async def test_interest_event_rejects_bad_routing_data_and_deal_events_keep_their_payload() -> None:
    class DealDelivery:
        def __init__(self) -> None:
            self.items: list[TgOutboxItem] = []

        async def deliver(self, item: TgOutboxItem) -> None:
            self.items.append(item)

    messenger = FakeMessenger()
    deals = DealDelivery()
    router = TgOutboxDeliveryRouter(deals, InterestCreditTelegramDelivery(messenger))
    added_at = datetime(2024, 3, 1, tzinfo=UTC)
    deal = TgOutboxItem(1, "deal_status_changed", {"dealId": 10}, 1, added_at)
    await router.deliver(deal)
    broken = TgOutboxItem(2, CAPITAL_INTEREST_CREDITED, {"chatId": "-111", "amount": "30"}, 1, added_at)
    with pytest.raises(ValueError, match="payload"):
        await router.deliver(broken)
    assert deals.items == [deal]
    assert messenger.sent == []
