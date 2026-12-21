from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from functools import partial

import asyncpg
import pytest

from app.container import CapitalServices
from db_asyncpg.repositories.capital import CapitalStatementsRepo
from db_asyncpg.repositories.capital_interest_expenses import CapitalInterestExpensesRepo
from db_asyncpg.repositories.clients import ClientsRepo
from db_asyncpg.uow import AsyncpgUnitOfWork
from domain import CurrencyCode, DomainStateError
from domain.user_role import UserRole
from services.capital.bindings import CapitalStatementBindings, CapitalWalletBindings
from services.capital.direct_facts import CapitalDirectFacts
from services.capital.direct_transfers import CapitalDirectTransfers
from services.capital.fixed_interest import CapitalFixedInterest
from services.capital.interest_expenses import InterestExpenses
from services.capital.interest_settings import CapitalInterestSettings
from services.capital.models import CapitalActor, CapitalBalance, CreateCapitalOwner, PayoutKind
from services.capital.owners import CapitalOwners
from services.capital.payout_corrections import CapitalPayoutCorrections
from services.capital.payout_posting import CapitalPayoutPosting
from services.capital.profit_split import CapitalProfitSplit
from services.capital.statements import CapitalStatements
from services.capital.transfers import CapitalWalletTransfers

MANAGER = CapitalActor(telegram_user_id=115, role=UserRole.manager)
ADMIN = CapitalActor(telegram_user_id=116, role=UserRole.admin)


@pytest.fixture
def capital(pool: asyncpg.Pool) -> CapitalServices:
    factory = partial(AsyncpgUnitOfWork, pool)
    fixed_interest = CapitalFixedInterest(factory)
    return CapitalServices(
        owners=CapitalOwners(factory),
        wallets=CapitalWalletBindings(factory),
        statement_access=CapitalStatementBindings(factory),
        statements=CapitalStatements(CapitalStatementsRepo(pool)),
        interest_expenses=InterestExpenses(CapitalInterestExpensesRepo(pool)),
        interest_settings=CapitalInterestSettings(factory),
        transfers=CapitalWalletTransfers(factory),
        direct_facts=CapitalDirectFacts(factory),
        direct_transfers=CapitalDirectTransfers(factory),
        fixed_interest=fixed_interest,
        profit_split=CapitalProfitSplit(factory),
        payout_posting=CapitalPayoutPosting(factory, fixed_interest),
        payout_corrections=CapitalPayoutCorrections(factory),
    )


def _owner(name: str) -> CreateCapitalOwner:
    return CreateCapitalOwner(name=name, payout_kind=PayoutKind.FIXED_INTEREST)


async def test_capital_owner_creation_uses_ids_and_search_only_suggests_matches(
    capital: CapitalServices, pool: asyncpg.Pool,
) -> None:
    first = await capital.owners.create(MANAGER, _owner(" Альфа "))
    second = await capital.owners.create(ADMIN, _owner("Альфа Б"))
    assert first.name == "Альфа"
    assert first.wallet_binding.client_id is None
    assert first.wallet_binding.version == 0
    assert first.payout_kind == PayoutKind.FIXED_INTEREST
    assert first.owner_id != second.owner_id
    assert await capital.owners.search(MANAGER, "аЛЬФА") == (first, second)

    with pytest.raises(DomainStateError, match="уже существует"):
        await capital.owners.create(MANAGER, _owner("Альфа"))
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM capital_owners") == 2
        assert await con.fetchval("SELECT COUNT(*) FROM capital_moves") == 0
        assert await con.fetchval("SELECT COUNT(*) FROM capital_payouts") == 0
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 0


async def test_wallet_rebinding_records_history_and_rejects_an_old_preview_after_switch_back(
    capital: CapitalServices, pool: asyncpg.Pool,
) -> None:
    owner = await capital.owners.create(MANAGER, _owner("Owner"))
    clients = ClientsRepo(pool)
    first = await clients.ensure_client(-6101, "First wallet")
    second = await clients.ensure_client(-6102, "Second wallet")
    async with pool.acquire() as con:
        await con.execute("INSERT INTO capital_moves (owner_id, amount) VALUES ($1, 500)", owner.owner_id)
        await con.execute(
            "INSERT INTO capital_payouts (owner_id, period, accrued, paid) VALUES ($1, '2026-08-01', 25, 20)",
            owner.owner_id,
        )
    original_statement = await capital.statements.work(MANAGER, owner_id=owner.owner_id)
    preview = await capital.wallets.preview(MANAGER, owner_id=owner.owner_id, client_id=first)
    assert (preview.target.client_id, preview.target.chat_id, preview.target.name) == (first, -6101, "First wallet")
    with pytest.raises(DomainStateError, match="другим сотрудником"):
        await capital.wallets.confirm(ADMIN, preview)
    initial = await capital.wallets.confirm(MANAGER, preview)
    stale = await capital.wallets.preview(MANAGER, owner_id=owner.owner_id, client_id=second)

    for client_id in (second, first):
        choice = await capital.wallets.preview(ADMIN, owner_id=owner.owner_id, client_id=client_id)
        current = await capital.wallets.confirm(ADMIN, choice)

    assert (initial.client_id, initial.version) == (first, 1)
    assert (current.client_id, current.version) == (first, 3)
    with pytest.raises(DomainStateError, match="новый предпросмотр"):
        await capital.wallets.confirm(MANAGER, stale)
    with pytest.raises(DomainStateError, match="новый предпросмотр"):
        initial.require_current(current)
    same = await capital.wallets.preview(ADMIN, owner_id=owner.owner_id, client_id=first)
    assert await capital.wallets.confirm(ADMIN, same) == current

    async with pool.acquire() as con:
        history = await con.fetch(
            "SELECT version, previous_client_id, client_id, changed_by_tg_user_id "
            "FROM capital_wallet_binding_history WHERE owner_id=$1 ORDER BY version",
            owner.owner_id,
        )
        assert [tuple(row) for row in history] == [(1, None, first, 115), (2, first, second, 116), (3, second, first, 116)]
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 0
    assert await capital.statements.work(MANAGER, owner_id=owner.owner_id) == original_statement


async def test_wallet_confirmation_rechecks_target_and_serializes_parallel_rebinding(
    capital: CapitalServices, pool: asyncpg.Pool,
) -> None:
    owner = await capital.owners.create(MANAGER, _owner("Owner"))
    clients = ClientsRepo(pool)
    invalid = await clients.ensure_client(-6200, "To close")
    inactive = await capital.wallets.preview(MANAGER, owner_id=owner.owner_id, client_id=invalid)
    await clients.remove_client(-6200)
    with pytest.raises(DomainStateError, match="кошелёк не найден"):
        await capital.wallets.confirm(MANAGER, inactive)
    with pytest.raises(DomainStateError, match="кошелёк не найден"):
        await capital.wallets.preview(MANAGER, owner_id=owner.owner_id, client_id=-1000)

    first = await clients.ensure_client(-6201, "First wallet")
    first_preview = await capital.wallets.preview(MANAGER, owner_id=owner.owner_id, client_id=first)
    await clients.update_client_chat_id(client_id=first, new_chat_id=-6211)
    with pytest.raises(DomainStateError, match="Реквизиты кошелька изменились"):
        await capital.wallets.confirm(MANAGER, first_preview)

    second = await clients.ensure_client(-6202, "Second wallet")
    first_preview = await capital.wallets.preview(MANAGER, owner_id=owner.owner_id, client_id=first)
    second_preview = await capital.wallets.preview(ADMIN, owner_id=owner.owner_id, client_id=second)
    winners = await asyncio.gather(
        capital.wallets.confirm(MANAGER, first_preview),
        capital.wallets.confirm(ADMIN, second_preview),
        return_exceptions=True,
    )
    assert sum(isinstance(result, DomainStateError) for result in winners) == 1
    successful = [result for result in winners if not isinstance(result, BaseException)]
    assert len(successful) == 1
    async with pool.acquire() as con:
        current = await con.fetchrow(
            "SELECT main_wallet_client_id, wallet_binding_version FROM capital_owners WHERE id=$1", owner.owner_id,
        )
        assert tuple(current) == (successful[0].client_id, 1)
        assert await con.fetchval("SELECT COUNT(*) FROM capital_wallet_binding_history WHERE owner_id=$1", owner.owner_id) == 1


async def test_personal_statement_is_scoped_to_confirmed_telegram_identity(
    capital: CapitalServices, pool: asyncpg.Pool,
) -> None:
    first = await capital.owners.create(MANAGER, _owner("First owner"))
    other = await capital.owners.create(MANAGER, _owner("Other owner"))
    async with pool.acquire() as con:
        await con.execute(
            "INSERT INTO capital_moves (owner_id, amount, move_at) VALUES ($1, 500, '2026-08-01'), ($2, 222, '2026-08-01')",
            first.owner_id, other.owner_id,
        )
        await con.execute(
            """
            INSERT INTO capital_moves (owner_id, amount, move_at, currency_code, kind, manual_rub_rate, source_ref, idempotency_key)
            VALUES ($1, 100, '2026-08-02', 'USDT', 'deposit', 85, 'manual:610', 'capital:610')
            """,
            first.owner_id,
        )
        await con.execute(
            "INSERT INTO capital_payouts (owner_id, period, accrued, paid) VALUES ($1, '2026-08-01', 25, 20)",
            first.owner_id,
        )
    statements = capital.statements
    with pytest.raises(DomainStateError, match="Личная выписка недоступна"):
        await statements.personal(611)
    before = await capital.statement_access.preview(MANAGER, owner_id=first.owner_id, telegram_user_id=611)
    with pytest.raises(DomainStateError, match="Личная выписка недоступна"):
        await statements.personal(611, owner_id=first.owner_id)
    access = await capital.statement_access.confirm(MANAGER, before)
    assert (access.owner_id, access.telegram_user_id, access.version) == (first.owner_id, 611, 1)
    own = await statements.personal(611)
    assert own == await statements.work(MANAGER, owner_id=first.owner_id)
    assert own.balances == (CapitalBalance(CurrencyCode("RUB"), Decimal(500)), CapitalBalance(CurrencyCode("USDT"), Decimal(100)))
    assert [(move.currency.value, move.move_at) for move in own.movements] == [
        ("USDT", date(2026, 8, 2)), ("RUB", date(2026, 8, 1)),
    ]
    assert len(own.payouts) == 1 and own.payouts[0].paid == Decimal(20)
    assert (await statements.work(ADMIN, owner_id=other.owner_id)).balances[0].amount == Decimal(222)
    with pytest.raises(DomainStateError, match="Личная выписка недоступна"):
        await statements.personal(611, owner_id=other.owner_id)
    viewer = CapitalActor(telegram_user_id=611, role=None)
    with pytest.raises(DomainStateError, match="менеджера или админа"):
        await capital.statement_access.confirm(viewer, before)
    with pytest.raises(DomainStateError, match="менеджера или админа"):
        await statements.work(viewer, owner_id=first.owner_id)

    assert (await capital.owners.search(MANAGER, "First owner"))[0].wallet_binding == first.wallet_binding
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM capital_wallet_binding_history") == 0
        await con.execute("UPDATE capital_owners SET is_active=FALSE WHERE id=$1", first.owner_id)
    with pytest.raises(DomainStateError, match="Личная выписка недоступна"):
        await statements.personal(611)
    with pytest.raises(DomainStateError, match="Действующий вкладчик не найден"):
        await statements.work(MANAGER, owner_id=first.owner_id)
    with pytest.raises(DomainStateError, match="отсутствует или неактивен"):
        await capital.statement_access.preview(MANAGER, owner_id=first.owner_id, telegram_user_id=612)
    remove = await capital.statement_access.preview(MANAGER, owner_id=first.owner_id, telegram_user_id=None)
    assert (await capital.statement_access.confirm(MANAGER, remove)).telegram_user_id is None


async def test_personal_access_unique_across_owners_and_revocable(capital: CapitalServices) -> None:
    first = await capital.owners.create(MANAGER, _owner("First owner"))
    second = await capital.owners.create(MANAGER, _owner("Second owner"))
    access = capital.statement_access
    left = await access.preview(MANAGER, owner_id=first.owner_id, telegram_user_id=612)
    right = await access.preview(ADMIN, owner_id=second.owner_id, telegram_user_id=612)
    results = await asyncio.gather(access.confirm(MANAGER, left), access.confirm(ADMIN, right), return_exceptions=True)
    conflicts = [result for result in results if isinstance(result, DomainStateError)]
    successes = [result for result in results if not isinstance(result, BaseException)]
    assert len(conflicts) == len(successes) == 1
    assert "уже привязан" in str(conflicts[0])
    assigned = successes[0].owner_id
    unassigned = second.owner_id if assigned == first.owner_id else first.owner_id
    stale = await access.preview(ADMIN, owner_id=assigned, telegram_user_id=613)
    remove = await access.preview(ADMIN, owner_id=assigned, telegram_user_id=None)
    revoked = await access.confirm(ADMIN, remove)
    assert (revoked.telegram_user_id, revoked.version) == (None, 2)
    with pytest.raises(DomainStateError, match="новый предпросмотр"):
        await access.confirm(ADMIN, stale)
    with pytest.raises(DomainStateError, match="Личная выписка недоступна"):
        await capital.statements.personal(612)
    choice = await access.preview(ADMIN, owner_id=unassigned, telegram_user_id=612)
    await access.confirm(ADMIN, choice)
    assert (await capital.statements.personal(612)).owner_id == unassigned
