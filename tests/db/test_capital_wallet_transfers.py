from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial

import asyncpg
import pytest

from db_asyncpg.repositories.capital import CapitalStatementsRepo
from db_asyncpg.repositories.capital_transfers import CapitalTransfersRepo
from db_asyncpg.repositories.clients import ClientsRepo
from db_asyncpg.repositories.transactions import TransactionsRepo
from db_asyncpg.uow import AsyncpgUnitOfWork
from domain import CurrencyCode, DomainStateError, DomainValidationError
from domain.user_role import UserRole
from services.capital.bindings import CapitalWalletBindings
from services.capital.models import CapitalActor, CreateCapitalOwner, PayoutKind
from services.capital.owners import CapitalOwners
from services.capital.statements import CapitalStatements
from services.capital.transfer_models import (
    CapitalTransferCommand,
    CapitalTransferKind,
    CapitalTransferPosting,
    CapitalTransferPreview,
    CapitalTransferResult,
)
from services.capital.transfers import CapitalWalletTransfers

MANAGER = CapitalActor(telegram_user_id=115, role=UserRole.manager)
OTHER = CapitalActor(telegram_user_id=116, role=UserRole.admin)


@pytest.fixture
async def bound_wallet(pool: asyncpg.Pool) -> tuple[int, int]:
    factory = partial(AsyncpgUnitOfWork, pool)
    owner = await CapitalOwners(factory).create(
        MANAGER, CreateCapitalOwner(name="Test capital owner", payout_kind=PayoutKind.FIXED_INTEREST),
    )
    clients = ClientsRepo(pool)
    client_id = await clients.ensure_client(-6701, "Test wallet")
    for code in ("RUB", "USDT"):
        await clients.add_currency(client_id, code, 2)
    async with pool.acquire() as con:
        await con.execute("UPDATE client_accounts SET balance=1000 WHERE client_id=$1", client_id)
    wallets = CapitalWalletBindings(factory)
    preview = await wallets.preview(MANAGER, owner_id=owner.owner_id, client_id=client_id)
    await wallets.confirm(MANAGER, preview)
    return owner.owner_id, client_id


def _command(owner_id: int, code: str = "RUB", amount: str = "1000") -> CapitalTransferCommand:
    return CapitalTransferCommand(
        owner_id=owner_id, kind=CapitalTransferKind.DEPOSIT, currency=CurrencyCode(code),
        amount=Decimal(amount), move_at=date(2026, 8, 26),
        manual_rub_rate=Decimal(85) if code == "USDT" else None, comment="Test capital movement",
    )


async def _balances(pool: asyncpg.Pool, owner_id: int, client_id: int, code: str) -> tuple[Decimal, Decimal]:
    async with pool.acquire() as con:
        row = await con.fetchrow(
            """
            SELECT (SELECT balance FROM client_accounts WHERE client_id=$2 AND currency_code=$3),
                   COALESCE((SELECT balance FROM capital_owner_balances WHERE owner_id=$1 AND currency_code=$3), 0)
            """,
            owner_id, client_id, code,
        )
    return row[0], row[1]


@pytest.mark.parametrize("code", ["RUB", "USDT"])
async def test_deposit_and_full_return_have_only_two_ledger_legs(
    pool: asyncpg.Pool, bound_wallet: tuple[int, int], code: str,
) -> None:
    owner_id, client_id = bound_wallet
    service = CapitalWalletTransfers(partial(AsyncpgUnitOfWork, pool))
    command = _command(owner_id, code)
    deposit = await service.preview(MANAGER, command)
    assert (deposit.wallet_after, deposit.capital_after) == (0, 1000)
    assert await _balances(pool, owner_id, client_id, code) == (1000, 0)
    deposited = await service.confirm(MANAGER, preview_id=deposit.id)
    assert await _balances(pool, owner_id, client_id, code) == (0, 1000)

    withdrawal = await service.preview(MANAGER, replace(
        command, kind=CapitalTransferKind.WITHDRAWAL,
        move_at=date(2026, 8, 27), manual_rub_rate=Decimal(90) if code == "USDT" else None,
    ))
    assert (withdrawal.wallet_after, withdrawal.capital_after) == (1000, 0)
    returned = await service.confirm(MANAGER, preview_id=withdrawal.id)
    other_code = "USDT" if code == "RUB" else "RUB"
    assert await _balances(pool, owner_id, client_id, code) == (1000, 0)
    assert await _balances(pool, owner_id, client_id, other_code) == (1000, 0)

    async with pool.acquire() as con:
        rows = await con.fetch(
            """
            SELECT m.id, t.id, a.currency_code, m.currency_code, t.amount, m.amount, t.balance_after,
                   m.move_at, m.rub_rate, m.rub_valuation, m.actor_tg_user_id, m.source_ref
            FROM capital_moves m JOIN transactions t ON t.id=m.wallet_transaction_id
            JOIN client_accounts a ON a.id=t.account_id ORDER BY m.id
            """
        )
        assert [tuple(row) for row in rows] == [
            (deposited.posting.movement_id, deposited.posting.wallet_transaction_id, code, code,
             -1000, 1000, 0, date(2026, 8, 26), 85 if code == "USDT" else 1,
             85000 if code == "USDT" else None, 115, f"wallet_transaction:{deposited.posting.wallet_transaction_id}"),
            (returned.posting.movement_id, returned.posting.wallet_transaction_id, code, code,
             1000, -1000, 1000, date(2026, 8, 27), 90 if code == "USDT" else 1,
             None, 115, f"wallet_transaction:{returned.posting.wallet_transaction_id}"),
        ]
        counts = await con.fetchrow(
            "SELECT (SELECT COUNT(*) FROM transactions), (SELECT COUNT(*) FROM capital_moves), "
            "(SELECT COUNT(*) FROM cash_desk_moves), (SELECT COUNT(*) FROM deals), "
            "(SELECT COUNT(*) FROM firm_position_moves)"
        )
        assert tuple(counts) == (2, 2, 0, 0, 0)
    statement = await CapitalStatements(CapitalStatementsRepo(pool)).work(MANAGER, owner_id=owner_id)
    assert [move.rub_valuation for move in statement.movements] == [None, 85000 if code == "USDT" else None]
    assert await service.confirm(MANAGER, preview_id=deposit.id) == deposited


async def test_parallel_replay_returns_original_result_and_edits_need_a_new_preview(
    pool: asyncpg.Pool, bound_wallet: tuple[int, int],
) -> None:
    owner_id, client_id = bound_wallet
    factory = partial(AsyncpgUnitOfWork, pool)
    service = CapitalWalletTransfers(factory)
    command = _command(owner_id, amount="250")
    original = await service.preview(MANAGER, command)
    edit = await service.preview(MANAGER, replace(command, amount=Decimal(251)))
    assert edit.id != original.id

    restarted_service = CapitalWalletTransfers(factory)
    first, repeated = await asyncio.gather(
        service.confirm(MANAGER, preview_id=original.id),
        restarted_service.confirm(MANAGER, preview_id=original.id),
    )
    assert first == repeated
    assert first.preview.command == command
    assert await _balances(pool, owner_id, client_id, "RUB") == (750, 250)
    with pytest.raises(DomainStateError, match="новый предпросмотр"):
        await service.confirm(MANAGER, preview_id=edit.id)
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 1
        assert await con.fetchval("SELECT COUNT(*) FROM capital_moves") == 1


@pytest.mark.parametrize("kind", [CapitalTransferKind.DEPOSIT, CapitalTransferKind.WITHDRAWAL])
async def test_parallel_debits_cannot_overdraw_either_side(
    pool: asyncpg.Pool, bound_wallet: tuple[int, int], kind: CapitalTransferKind,
) -> None:
    owner_id, client_id = bound_wallet
    service = CapitalWalletTransfers(partial(AsyncpgUnitOfWork, pool))
    if kind is CapitalTransferKind.WITHDRAWAL:
        deposit = await service.preview(MANAGER, _command(owner_id))
        await service.confirm(MANAGER, preview_id=deposit.id)
    command = replace(_command(owner_id, amount="700"), kind=kind)
    first = await service.preview(MANAGER, command)
    second = await service.preview(OTHER, command)
    results = await asyncio.gather(
        service.confirm(MANAGER, preview_id=first.id), service.confirm(OTHER, preview_id=second.id),
        return_exceptions=True,
    )
    assert sum(isinstance(result, CapitalTransferResult) for result in results) == 1
    assert sum(isinstance(result, DomainStateError) for result in results) == 1
    expected = (300, 700) if kind is CapitalTransferKind.DEPOSIT else (700, 300)
    assert await _balances(pool, owner_id, client_id, "RUB") == expected
    with pytest.raises(DomainStateError, match="Недостаточно средств"):
        await service.preview(MANAGER, command)


async def test_capital_confirmation_waits_for_an_ordinary_wallet_debit(
    pool: asyncpg.Pool, bound_wallet: tuple[int, int],
) -> None:
    owner_id, client_id = bound_wallet
    service = CapitalWalletTransfers(partial(AsyncpgUnitOfWork, pool))
    preview = await service.preview(MANAGER, _command(owner_id, amount="700"))

    async def confirm() -> None:
        with pytest.raises(DomainStateError, match="Остатки или реквизиты изменились"):
            await service.confirm(MANAGER, preview_id=preview.id)

    async with asyncio.TaskGroup() as tasks:
        async with pool.acquire() as external, pool.acquire() as observer:
            async with external.transaction():
                await TransactionsRepo(pool, connection=external).withdraw(
                    client_id=client_id, currency_code="RUB", amount=Decimal(600),
                    source="ordinary_wallet_test",
                )
                tasks.create_task(confirm())
                pid = external.get_server_pid()
                async with asyncio.timeout(5):
                    while not await observer.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE datname=current_database() AND $1=ANY(pg_blocking_pids(pid)))",
                        pid,
                    ):
                        await asyncio.sleep(0.01)

    assert await _balances(pool, owner_id, client_id, "RUB") == (400, 0)
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 1


async def test_second_write_failure_rolls_back_wallet_and_allows_retry(
    pool: asyncpg.Pool, bound_wallet: tuple[int, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id, client_id = bound_wallet
    service = CapitalWalletTransfers(partial(AsyncpgUnitOfWork, pool))
    preview = await service.preview(MANAGER, _command(owner_id, amount="200"))
    complete = CapitalTransfersRepo.complete

    async def invalid_link(
        repo: CapitalTransfersRepo, preview: CapitalTransferPreview, *, wallet_transaction_id: int,
        idempotency_key: str,
    ) -> CapitalTransferPosting:
        return await complete(repo, preview, wallet_transaction_id=-wallet_transaction_id, idempotency_key=idempotency_key)

    with monkeypatch.context() as patch:
        patch.setattr(CapitalTransfersRepo, "complete", invalid_link)
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await service.confirm(MANAGER, preview_id=preview.id)
    assert await _balances(pool, owner_id, client_id, "RUB") == (1000, 0)
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 0
        assert await con.fetchval("SELECT movement_id FROM capital_wallet_transfer_previews WHERE id=$1", preview.id) is None
    await service.confirm(MANAGER, preview_id=preview.id)
    assert await _balances(pool, owner_id, client_id, "RUB") == (800, 200)


async def test_confirmation_revalidates_actor_expiry_and_wallet_binding(
    pool: asyncpg.Pool, bound_wallet: tuple[int, int],
) -> None:
    owner_id, client_id = bound_wallet
    factory = partial(AsyncpgUnitOfWork, pool)
    now = datetime(2026, 8, 26, 9, tzinfo=UTC)
    service = CapitalWalletTransfers(factory, clock=lambda: now)
    command = _command(owner_id)
    preview = await service.preview(MANAGER, command)
    with pytest.raises(DomainStateError, match="другим сотрудником"):
        await service.confirm(OTHER, preview_id=preview.id)
    with pytest.raises(DomainStateError, match="менеджера или админа"):
        await service.confirm(replace(MANAGER, role=None), preview_id=preview.id)
    now += timedelta(minutes=15)
    with pytest.raises(DomainStateError, match="Срок предпросмотра истёк"):
        await service.confirm(MANAGER, preview_id=preview.id)

    preview = await service.preview(MANAGER, command)
    clients = ClientsRepo(pool)
    other_wallet = await clients.ensure_client(-6799, "Other wallet")
    wallets = CapitalWalletBindings(factory)
    for target in (other_wallet, client_id):
        binding_preview = await wallets.preview(MANAGER, owner_id=owner_id, client_id=target)
        await wallets.confirm(MANAGER, binding_preview)
    with pytest.raises(DomainStateError, match="Привязка основного кошелька изменилась"):
        await service.confirm(MANAGER, preview_id=preview.id)
    assert await _balances(pool, owner_id, client_id, "RUB") == (1000, 0)


async def test_capital_transfer_rechecks_account_precision_activity_and_cash_scope(
    pool: asyncpg.Pool, bound_wallet: tuple[int, int],
) -> None:
    owner_id, client_id = bound_wallet
    service = CapitalWalletTransfers(partial(AsyncpgUnitOfWork, pool))
    clients = ClientsRepo(pool)
    command = _command(owner_id, amount="100.01")
    preview = await service.preview(MANAGER, command)
    await clients.add_currency(client_id, "RUB", 1)
    with pytest.raises(DomainStateError, match="новый предпросмотр"):
        await service.confirm(MANAGER, preview_id=preview.id)
    with pytest.raises(DomainValidationError, match="точности счёта"):
        await service.preview(MANAGER, command)

    preview = await service.preview(MANAGER, _command(owner_id, amount="100"))
    await clients.remove_currency(client_id, "RUB")
    with pytest.raises(DomainStateError, match="нет активного счёта RUB"):
        await service.confirm(MANAGER, preview_id=preview.id)
    await clients.add_currency(client_id, "RUB", 2)
    async with pool.acquire() as con:
        await con.execute(
            """
            INSERT INTO cash_chat_registry (chat_id, client_id, city, location_name, cash_currency_codes)
            VALUES (-6701, $1, 'екб', 'Test cash', ARRAY['RUB'])
            """,
            client_id,
        )
    with pytest.raises(DomainStateError, match="как касса"):
        await service.confirm(MANAGER, preview_id=preview.id)
    assert await _balances(pool, owner_id, client_id, "RUB") == (1000, 0)
