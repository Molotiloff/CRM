from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial

import asyncpg
import pytest

from db_asyncpg.repositories.clients import ClientsRepo
from db_asyncpg.uow import AsyncpgUnitOfWork
from domain import CurrencyCode, DomainStateError
from domain.user_role import UserRole
from services.capital.bindings import CapitalWalletBindings
from services.capital.direct_facts import CapitalDirectFacts
from services.capital.direct_models import CapitalFactTerms, ManualCapitalFact
from services.capital.direct_transfers import CapitalDirectTransfers
from services.capital.fixed_interest import CapitalFixedInterest
from services.capital.models import CapitalActor, CreateCapitalOwner, PayoutKind
from services.capital.owners import CapitalOwners
from services.capital.payout_models import (
    FixedInterestCommand,
    PayoutMonth,
    ProfitSplitCommand,
    ProfitWarning,
    ReportedProfit,
)
from services.capital.profit_split import CapitalProfitSplit
from services.capital.transfer_models import CapitalTransferCommand, CapitalTransferKind
from services.capital.transfers import CapitalWalletTransfers

MANAGER = CapitalActor(telegram_user_id=115, role=UserRole.manager)
ADMIN = CapitalActor(telegram_user_id=116, role=UserRole.admin)
RUB = CurrencyCode("RUB")
USDT = CurrencyCode("USDT")
FEB = PayoutMonth(date(2024, 2, 1))
CLOSED_AT = datetime(2024, 2, 29, 22, tzinfo=UTC)


async def _bind_wallet(pool: asyncpg.Pool, owner_id: int, *currencies: str) -> int:
    clients = ClientsRepo(pool)
    client_id = await clients.ensure_client(-72000 - owner_id, f"Synthetic wallet {owner_id}")
    for currency in currencies:
        await clients.add_currency(client_id, currency, 2)
    wallets = CapitalWalletBindings(partial(AsyncpgUnitOfWork, pool))
    preview = await wallets.preview(MANAGER, owner_id=owner_id, client_id=client_id)
    await wallets.confirm(MANAGER, preview)
    return client_id


async def _fixed_owner(pool: asyncpg.Pool) -> tuple[int, int]:
    owner = await CapitalOwners(partial(AsyncpgUnitOfWork, pool)).create(
        MANAGER, CreateCapitalOwner(name="Synthetic interest recipient", payout_kind=PayoutKind.FIXED_INTEREST),
    )
    return owner.owner_id, await _bind_wallet(pool, owner.owner_id, "RUB", "USDT")


async def _approve_rules(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as con:
        await con.execute(
            """
            INSERT INTO capital_interest_policy (
                id, timezone, day_start, deposits_effective, withdrawals_effective, rounding,
                approved_by_tg_user_id, approved_at
            ) VALUES (1, 'Asia/Yekaterinburg', '03:00', 'same_day', 'next_day', 'total_half_up', 115, '2024-01-01 UTC')
            """
        )


async def _approve_terms(pool: asyncpg.Pool, owner_id: int, rate: str = "2.9") -> None:
    async with pool.acquire() as con:
        await con.execute(
            """
            INSERT INTO capital_interest_terms (
                owner_id, principal_currency_code, effective_from, monthly_rate, rate_unit,
                payout_currency_code, approved_by_tg_user_id, approved_at
            ) VALUES ($1, 'RUB', '2024-01-01', $2, 'monthly_percent', 'USDT', 115, '2024-01-01 UTC')
            """,
            owner_id, Decimal(rate),
        )


async def _assert_no_payout_postings(pool: asyncpg.Pool, *, wallet_transactions: int = 0, capital_moves: int = 0) -> None:
    async with pool.acquire() as con:
        counts = await con.fetchrow(
            "SELECT (SELECT COUNT(*) FROM capital_payouts), (SELECT COUNT(*) FROM transactions), "
            "(SELECT COUNT(*) FROM capital_moves), (SELECT COUNT(*) FROM tg_outbox)"
        )
        assert tuple(counts) == (0, wallet_transactions, capital_moves, 0)


async def test_fixed_interest_is_blocked_without_approved_rules_and_terms(pool: asyncpg.Pool) -> None:
    owner_id, _ = await _fixed_owner(pool)
    service = CapitalFixedInterest(partial(AsyncpgUnitOfWork, pool), clock=lambda: CLOSED_AT)
    command = FixedInterestCommand(owner_id, FEB, RUB, Decimal(100))
    async with pool.acquire() as con:
        await con.execute("UPDATE capital_owners SET monthly_rate=0.1 WHERE id=$1", owner_id)
        await con.execute("INSERT INTO capital_moves(owner_id, amount, move_at) VALUES ($1, 1000, '2024-01-31')", owner_id)

    with pytest.raises(DomainStateError, match="расчётного дня"):
        await service.preview(MANAGER, command)
    await _approve_rules(pool)
    with pytest.raises(DomainStateError, match="утверждённые условия"):
        await service.preview(MANAGER, command)
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM capital_payout_previews") == 0
    await _assert_no_payout_postings(pool, capital_moves=1)


async def test_fixed_interest_reads_both_routes_and_ignores_profit_and_loss(pool: asyncpg.Pool) -> None:
    owner_id, client_id = await _fixed_owner(pool)
    await _approve_rules(pool)
    await _approve_terms(pool, owner_id)
    factory = partial(AsyncpgUnitOfWork, pool)
    async with pool.acquire() as con:
        await con.execute("UPDATE client_accounts SET balance=1000 WHERE client_id=$1 AND currency_code='RUB'", client_id)

    wallets = CapitalWalletTransfers(factory)
    first = await wallets.preview(MANAGER, CapitalTransferCommand(
        owner_id=owner_id, kind=CapitalTransferKind.DEPOSIT, currency=RUB, amount=Decimal(1000), move_at=date(2024, 1, 31),
    ))
    await wallets.confirm(MANAGER, preview_id=first.id)
    direct = CapitalDirectTransfers(factory)
    fact = await CapitalDirectFacts(factory).register_manual(MANAGER, ManualCapitalFact(
        reference="synthetic-payout-basis", evidence="Synthetic receipt", external_unposted_confirmed=True,
        terms=CapitalFactTerms(CapitalTransferKind.DEPOSIT, RUB, Decimal(500), date(2024, 2, 15)),
    ))
    second = await direct.preview(MANAGER, CapitalTransferCommand(
        owner_id=owner_id, kind=CapitalTransferKind.DEPOSIT, currency=RUB, amount=Decimal(500), move_at=date(2024, 2, 15),
    ), fact_ref=fact.observation.source_ref)
    await direct.confirm(MANAGER, operation_id=second.id)

    now = CLOSED_AT - timedelta(microseconds=1)
    fixed = CapitalFixedInterest(factory, clock=lambda: now)
    command = FixedInterestCommand(owner_id, FEB, RUB, Decimal(100), Decimal("0.40"))
    with pytest.raises(DomainStateError, match="месяц ещё не закрыт"):
        await fixed.preview(MANAGER, command)
    now = CLOSED_AT
    async with pool.acquire() as con:
        deal_id = await con.fetchval("INSERT INTO deals(deal_type, status, profit, deal_at) "
                                     "VALUES ('profit', 'done', 5000, '2024-02-15') RETURNING id")
    preview = await fixed.preview(MANAGER, command)
    assert [(entry.days, entry.balance) for entry in preview.basis.intervals] == [(14, 1000), (15, 1500)]
    assert preview.draft.payout_currency == USDT
    assert (preview.draft.calculated_amount, preview.draft.approved_amount) == (Decimal("0.37"), Decimal("0.40"))
    async with pool.acquire() as con:
        await con.execute("UPDATE deals SET profit=-5000 WHERE id=$1", deal_id)
    with pytest.raises(DomainStateError, match="другим сотрудником"):
        await fixed.approve(ADMIN, preview_id=preview.draft.id)
    approved = await fixed.approve(MANAGER, preview_id=preview.draft.id)
    assert approved.approved_at == CLOSED_AT
    assert await fixed.approve(MANAGER, preview_id=preview.draft.id) == approved
    await _assert_no_payout_postings(pool, wallet_transactions=1, capital_moves=2)


async def test_edits_and_term_changes_invalidate_older_approval_candidates(pool: asyncpg.Pool) -> None:
    owner_id, _ = await _fixed_owner(pool)
    await _approve_rules(pool)
    await _approve_terms(pool, owner_id)
    async with pool.acquire() as con:
        await con.execute("INSERT INTO capital_moves(owner_id, amount, move_at) VALUES ($1, 1000, '2024-01-31')", owner_id)
    fixed = CapitalFixedInterest(partial(AsyncpgUnitOfWork, pool), clock=lambda: CLOSED_AT)
    command = FixedInterestCommand(owner_id, FEB, RUB, Decimal(100), Decimal("0.30"))
    first = await fixed.preview(MANAGER, command)
    revised = await fixed.preview(MANAGER, replace(command, manual_rub_rate=Decimal(80), approved_amount=Decimal("0.40")))
    assert first.draft.id != revised.draft.id
    with pytest.raises(DomainStateError, match="уже заменён"):
        await fixed.approve(MANAGER, preview_id=first.draft.id)

    await _approve_terms(pool, owner_id, "3.5")
    with pytest.raises(DomainStateError, match="изменились"):
        await fixed.approve(MANAGER, preview_id=revised.draft.id)
    left, right = await asyncio.gather(fixed.preview(MANAGER, command), fixed.preview(ADMIN, command))
    assert left.basis.intervals[0].terms.monthly_rate == right.basis.intervals[0].terms.monthly_rate == Decimal("3.5")
    async with pool.acquire() as con:
        rows = await con.fetch("SELECT id, approved_at, superseded_at FROM capital_payout_previews")
        assert all(row["approved_at"] is None for row in rows)
        assert len([row for row in rows if row["superseded_at"] is None]) == 1
    await _assert_no_payout_postings(pool, capital_moves=1)


async def test_split_uses_approved_ids_and_profit_warning_does_not_block_approval(pool: asyncpg.Pool) -> None:
    factory = partial(AsyncpgUnitOfWork, pool)
    service = CapitalProfitSplit(factory, clock=lambda: CLOSED_AT)
    command = ProfitSplitCommand(FEB, Decimal("120000.01"))
    with pytest.raises(DomainStateError, match="утвердить получателей"):
        await service.preview(MANAGER, command)
    owners = CapitalOwners(factory)
    odd = await owners.create(ADMIN, CreateCapitalOwner(name="Synthetic odd share", payout_kind=PayoutKind.PROFIT_SHARE))
    other = await owners.create(ADMIN, CreateCapitalOwner(name="Synthetic other share", payout_kind=PayoutKind.PROFIT_SHARE))
    first_wallet = await _bind_wallet(pool, odd.owner_id, "RUB")
    async with pool.acquire() as con:
        await con.execute(
            """
            INSERT INTO capital_split_settings (id, odd_share_owner_id, other_owner_id, currency_code, precision,
                                                approved_by_tg_user_id, approved_at)
            VALUES (1, $1, $2, 'RUB', 2, 116, '2024-01-01 UTC')
            """,
            odd.owner_id, other.owner_id,
        )
    missing = await service.preview(MANAGER, command)
    assert missing.shares.warning is ProfitWarning.REPORT_UNAVAILABLE
    assert missing.odd_share_destination.binding.client_id == first_wallet
    assert missing.other_destination.binding.owner_id == other.owner_id
    assert missing.other_destination.account_id is None
    assert json.loads(missing.draft.snapshot)["report"] is None

    reported = replace(command, report=ReportedProfit(FEB, RUB, Decimal(0), "Synthetic monthly report"))
    preview = await service.preview(MANAGER, reported)
    assert preview.shares.warning is ProfitWarning.EXCEEDS_PROFIT
    assert (preview.shares.odd_share, preview.shares.other_share) == (Decimal("60000.01"), Decimal("60000.00"))
    approved = await service.approve(MANAGER, preview_id=preview.draft.id)
    assert approved.approved_amount == command.amount
    assert approved.approved_at == CLOSED_AT
    assert json.loads(approved.snapshot)["warning"] == ProfitWarning.EXCEEDS_PROFIT

    await _bind_wallet(pool, other.owner_id, "RUB")
    with pytest.raises(DomainStateError, match="получатель изменились"):
        await service.approve(MANAGER, preview_id=preview.draft.id)
    await _assert_no_payout_postings(pool)
