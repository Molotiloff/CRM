from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal
from functools import partial
from uuid import uuid4

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.ext import asyncio as sqlalchemy_asyncio

from db_asyncpg.adapters import ClientWalletTransactionRepositoryAdapter
from db_asyncpg.repositories.cash_chat_registry import CashChatRegistryRepo
from db_asyncpg.repositories.cash_vault import CashVaultRepo
from db_asyncpg.repositories.clients import ClientsRepo
from db_asyncpg.repositories.deals import DealRepository
from db_asyncpg.repositories.transactions import TransactionsRepo
from db_asyncpg.uow import AsyncpgUnitOfWork
from domain import DomainStateError, DomainValidationError
from services.accounting.cash_settlement_models import CashSettlementCommand
from services.accounting.cash_settlement_service import CashSettlementError, CashSettlementService
from services.accounting.cash_vault import CashVaultCommand, CashVaultDirection, CashVaultService
from services.accounting.models import CashChatBinding
from tests.db.conftest import balance_of
from tests.db.test_cash_settlement_service import _command, _deal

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


def _settlement(request_id: str, amount: str) -> CashSettlementCommand:
    return replace(
        _command(request_id, Decimal(amount), chat_id=EKB_CHAT, currency="RUB"), use_vault=True,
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


@pytest.mark.parametrize(("kind", "signed_qty"), [("wd", "-250.25"), ("dep", "250.25")])
async def test_vault_cash_request_closes_deal_without_changing_cash(pool, repo, client_id, kind, signed_qty):
    cash_id, vault = await _cash(repo, pool)
    await vault.transfer(_move("700"))
    await repo.add_currency(client_id, "RUB", 2)
    await repo.deposit(client_id=client_id, currency_code="RUB", amount=Decimal("500"))
    deal_id = await _deal(
        pool, client_id=client_id, request_id="Б-789001", kind=kind, amount=Decimal("300"), currency="RUB",
    )
    service = CashSettlementService(partial(AsyncpgUnitOfWork, pool), vault_chat_id=EKB_CHAT)
    request = _settlement("Б-789001", signed_qty)
    first, replay = await asyncio.gather(service.settle(request), service.settle(request))
    assert first.settlement_id == replay.settlement_id
    assert {first.repeated, replay.repeated} == {True, False}
    assert first.cash_transaction_id is None
    assert first.vault_transfer_id == replay.vault_transfer_id
    assert await vault.balance(EKB_CHAT) == Decimal("700") + Decimal(signed_qty)
    assert first.cash_balance == await vault.balance(EKB_CHAT)
    assert await balance_of(repo, cash_id, "RUB") == 300
    assert await balance_of(repo, client_id, "RUB") == Decimal("500") + Decimal(signed_qty)
    with pytest.raises(CashSettlementError, match="уже проведена"):
        await service.settle(replace(request, use_vault=False))
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT status FROM deals WHERE id=$1", deal_id) == "done"
        assert await con.fetchval("SELECT count(*) FROM cash_settlements") == 1
        assert await con.fetchval("SELECT count(*) FROM tg_outbox WHERE kind='deal_status_changed'") == 1
        row = await con.fetchrow(
            "SELECT direction, amount, cash_transaction_id FROM cash_vault_transfers WHERE id=$1",
            first.vault_transfer_id,
        )
        assert tuple(row) == (
            "settlement_deposit" if kind == "dep" else "settlement_withdrawal", Decimal("250.25"), None,
        )


async def test_vault_withdrawal_serializes_with_cash_transfer(pool, repo, client_id):
    cash_id, vault = await _cash(repo, pool)
    await vault.transfer(_move("700"))
    await repo.add_currency(client_id, "RUB", 2)
    await repo.deposit(client_id=client_id, currency_code="RUB", amount=Decimal("600"))
    deal_id = await _deal(
        pool, client_id=client_id, request_id="Б-789002", kind="wd", amount=Decimal("600"), currency="RUB",
    )
    service = CashSettlementService(partial(AsyncpgUnitOfWork, pool), vault_chat_id=EKB_CHAT)
    settlement, transfer = await asyncio.gather(
        service.settle(_settlement("Б-789002", "-600")),
        vault.transfer(replace(_move("600", 12), direction=CashVaultDirection.TO_CASH)),
        return_exceptions=True,
    )
    assert sum(isinstance(result, DomainStateError) for result in (settlement, transfer)) == 1
    assert await vault.balance(EKB_CHAT) == 100
    settled = not isinstance(settlement, BaseException)
    assert await balance_of(repo, cash_id, "RUB") == (300 if settled else 900)
    assert await balance_of(repo, client_id, "RUB") == (0 if settled else 600)
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT status FROM deals WHERE id=$1", deal_id) == ("done" if settled else "new")


async def test_vault_settlement_rolls_back_when_deal_completion_fails(pool, repo, client_id, monkeypatch):
    cash_id, vault = await _cash(repo, pool)
    await repo.add_currency(client_id, "RUB", 2)
    deal_id = await _deal(
        pool, client_id=client_id, request_id="Б-789003", kind="dep", amount=Decimal("300"), currency="RUB",
    )
    service = CashSettlementService(partial(AsyncpgUnitOfWork, pool), vault_chat_id=EKB_CHAT)
    original = DealRepository.change_status

    async def fail_after_status(self, *args, **kwargs):
        await original(self, *args, **kwargs)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(DealRepository, "change_status", fail_after_status)
    with pytest.raises(RuntimeError, match="interrupted"):
        await service.settle(_settlement("Б-789003", "300"))
    assert await vault.balance(EKB_CHAT) == 0
    assert await balance_of(repo, cash_id, "RUB") == 1000
    assert await balance_of(repo, client_id, "RUB") == 0
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT status FROM deals WHERE id=$1", deal_id) == "new"
        for table in ("cash_vault_transfers", "cash_settlements", "tg_outbox"):
            assert await con.fetchval(f"SELECT count(*) FROM {table}") == 0


async def test_vault_command_validates_chat_actor_currency_sign_and_precision(pool, repo, client_id):
    _, vault = await _cash(repo, pool)
    await repo.add_currency(client_id, "RUB", 0)
    await _deal(
        pool, client_id=client_id, request_id="Б-789004", kind="dep", amount=Decimal("50"), currency="RUB",
    )
    service = CashSettlementService(partial(AsyncpgUnitOfWork, pool), vault_chat_id=EKB_CHAT)
    request = _settlement("Б-789004", "50")
    for changed, message in (
        (replace(request, city_chat_id=OTHER_CHAT), "только в чате кассы Екатеринбурга"),
        (replace(request, actor_tg_user_id=None), "Укажите сотрудника"),
        (replace(request, currency="USD"), "только заявки в рублях"),
        (replace(request, signed_qty=Decimal("-50")), "должна быть положительной"),
        (replace(request, signed_qty=Decimal("50.25")), "точность рублёвого счёта клиента"),
    ):
        with pytest.raises(CashSettlementError, match=message):
            await service.settle(changed)
    with pytest.raises(DomainValidationError, match="не более двух знаков"):
        await service.settle(replace(request, signed_qty=Decimal("50.001")))
    assert await vault.balance(EKB_CHAT) == 0
    assert await balance_of(repo, client_id, "RUB") == 0


async def test_0051_preserves_previous_vault_and_cash_history(pool, test_database_url, monkeypatch):
    schema = f"vault_upgrade_{uuid4().hex}"
    settings = {"search_path": schema}
    config = Config("alembic.ini")
    config.attributes.update(sqlalchemy_url=test_database_url, configure_logger=False)
    schema_engine = partial(
        sqlalchemy_asyncio.create_async_engine, connect_args={"server_settings": settings},
    )
    async with pool.acquire() as admin:
        await admin.execute(f"CREATE SCHEMA {schema}")
        try:
            with monkeypatch.context() as patch:
                patch.setattr(sqlalchemy_asyncio, "create_async_engine", schema_engine)
                await asyncio.to_thread(command.upgrade, config, "0050")
                async with asyncpg.create_pool(
                    test_database_url, min_size=1, max_size=2, server_settings=settings,
                ) as history:
                    wallets = ClientWalletTransactionRepositoryAdapter(ClientsRepo(history), TransactionsRepo(history))
                    cash_id, vault = await _cash(wallets, history)
                    await vault.transfer(_move("700"))
                    client_id = await wallets.ensure_client(-10007803, "Клиент")
                    deal_id = await _deal(
                        history, client_id=client_id, request_id="Б-789005", kind="dep",
                        amount=Decimal("100"), currency="RUB",
                    )
                    transaction_id = await wallets.deposit(
                        client_id=cash_id, currency_code="RUB", amount=Decimal("100"),
                    )
                    async with history.acquire() as con:
                        await con.execute(
                            """
                            INSERT INTO cash_settlements (
                                deal_id, request_id, request_kind, city, currency_code, expected_qty,
                                actual_qty, command_chat_id, command_message_id, cash_transaction_id
                            ) VALUES ($1, 'Б-789005', 'dep', 'екб', 'RUB', 100, 100, $2, 501, $3)
                            """,
                            deal_id, EKB_CHAT, transaction_id,
                        )
                    await asyncio.to_thread(command.upgrade, config, "0051")
                    assert await vault.balance(EKB_CHAT) == 700
                    service = CashSettlementService(partial(AsyncpgUnitOfWork, history))
                    result = await service.settle(replace(_settlement("Б-789005", "100"), use_vault=False))
                    assert result.repeated and result.cash_transaction_id == transaction_id
                    assert result.vault_transfer_id is None and result.cash_balance == 400
        finally:
            await admin.execute(f"DROP SCHEMA {schema} CASCADE")
