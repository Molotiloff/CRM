from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal

import pytest

from db_asyncpg.repositories.cash_chat_registry import CashChatRegistryRepo
from db_asyncpg.repositories.cash_vault import CashVaultRepo
from db_asyncpg.repositories.transactions import TransactionsRepo
from domain import DomainStateError
from services.accounting.cash_vault import CashVaultCommand, CashVaultDirection, CashVaultService
from services.accounting.models import CashChatBinding
from tests.db.conftest import balance_of

EKB_CHAT = -10007801
OTHER_CHAT = -10007802


async def _cash(repo, pool, *, rub_precision: int = 2):
    client_id = await repo.ensure_client(EKB_CHAT, "Касса Екб")
    await repo.ensure_client(OTHER_CHAT, "Другая касса")
    await repo.add_currency(client_id, "RUB", rub_precision)
    await repo.add_currency(client_id, "USD", 2)
    await repo.deposit(client_id=client_id, currency_code="RUB", amount=1000)
    await repo.deposit(client_id=client_id, currency_code="USD", amount=12)
    await CashChatRegistryRepo(pool).sync_configured((
        CashChatBinding(city="екб", chat_id=EKB_CHAT, location_name="Офис Екб"),
        CashChatBinding(city="тюм", chat_id=OTHER_CHAT, location_name="Офис Тюм"),
    ))
    return client_id, CashVaultService(CashVaultRepo(pool), cash_chat_id=EKB_CHAT)


def _move(amount: str = "700.25", message_id: int = 11) -> CashVaultCommand:
    return CashVaultCommand(
        chat_id=EKB_CHAT,
        message_id=message_id,
        actor_tg_user_id=42,
        direction=CashVaultDirection.TO_VAULT,
        amount=Decimal(amount),
        photo_file_id="telegram-photo",
    )


@pytest.mark.parametrize("photo_id", [None, "telegram-photo"])
async def test_vault_round_trip_preserves_rubles_and_records_cash_postings(pool, repo, photo_id) -> None:
    client_id, service = await _cash(repo, pool)
    assert await service.balance(EKB_CHAT) == Decimal(0)
    command = replace(_move(), photo_file_id=photo_id)
    first = await service.transfer(command)
    assert (first.cash_balance, first.vault_balance) == (Decimal("299.75"), Decimal("700.25"))

    return_command = replace(
        _move("200.25", 12), direction=CashVaultDirection.TO_CASH, photo_file_id=None
    )
    second = await service.transfer(return_command)
    assert (second.cash_balance, second.vault_balance) == (Decimal("500"), Decimal("500"))
    assert await service.balance(EKB_CHAT) == Decimal("500")
    assert (await service.transfer(command)).repeated  # Replay an old message after another move.
    with pytest.raises(DomainStateError, match="уже проводилось"):
        await service.transfer(replace(command, amount=Decimal("701.00")))

    assert await balance_of(repo, client_id, "RUB") == Decimal("500")
    assert await balance_of(repo, client_id, "USD") == Decimal("12")
    assert await service.balance(OTHER_CHAT) is None
    assert await CashVaultRepo(pool).balance(OTHER_CHAT) is None
    with pytest.raises(DomainStateError, match="активная касса"):
        await CashVaultRepo(pool).transfer(replace(_move(), chat_id=OTHER_CHAT))

    async with pool.acquire() as con:
        rows = await con.fetch(
            """SELECT m.actor_tg_user_id, m.photo_file_id, t.amount, t.source, m.vault_balance_after
               FROM cash_vault_transfers m JOIN transactions t ON t.id = m.cash_transaction_id
               ORDER BY m.id"""
        )
    assert [tuple(row) for row in rows] == [
        (42, photo_id, Decimal("-700.25"), "cash_vault", Decimal("700.25")),
        (42, None, Decimal("200.25"), "cash_vault", Decimal("500")),
    ]


async def test_vault_does_not_allow_negative_balances_or_rounded_transfers(pool, repo) -> None:
    client_id, service = await _cash(repo, pool, rub_precision=0)
    with pytest.raises(DomainStateError, match="точность"):
        await service.transfer(_move("100.01"))
    with pytest.raises(DomainStateError, match="рублей в кассе"):
        await service.transfer(_move("1001"))
    with pytest.raises(DomainStateError, match="рублей в хранилище"):
        await service.transfer(replace(
            _move("1"), direction=CashVaultDirection.TO_CASH, photo_file_id=None
        ))
    assert await balance_of(repo, client_id, "RUB") == Decimal("1000")
    assert await service.balance(EKB_CHAT) == Decimal(0)


async def test_concurrent_moves_share_the_same_available_cash(pool, repo) -> None:
    client_id, service = await _cash(repo, pool)
    results = await asyncio.gather(
        service.transfer(_move("800", 1)),
        service.transfer(_move("800", 2)),
        return_exceptions=True,
    )
    assert sum(isinstance(result, DomainStateError) for result in results) == 1
    assert sum(not isinstance(result, BaseException) for result in results) == 1
    assert await balance_of(repo, client_id, "RUB") == Decimal("200")
    assert await service.balance(EKB_CHAT) == Decimal("800")


async def test_failure_after_cash_posting_rolls_back_both_sides(pool, repo, monkeypatch) -> None:
    client_id, service = await _cash(repo, pool)
    original = TransactionsRepo.withdraw

    async def fail_after_withdraw(self, **kwargs):
        await original(self, **kwargs)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(TransactionsRepo, "withdraw", fail_after_withdraw)
    with pytest.raises(RuntimeError, match="interrupted"):
        await service.transfer(_move())
    assert await balance_of(repo, client_id, "RUB") == Decimal("1000")
    assert await service.balance(EKB_CHAT) == Decimal(0)
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM transactions WHERE source = 'cash_vault'") == 0
