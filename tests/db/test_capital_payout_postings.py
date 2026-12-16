from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from functools import partial
from uuid import UUID

import asyncpg
import pytest

from db_asyncpg.repositories.clients import ClientsRepo
from db_asyncpg.repositories.tg_outbox import TgOutboxRepository
from db_asyncpg.repositories.transactions import TransactionsRepo
from db_asyncpg.uow import AsyncpgUnitOfWork
from domain import DomainStateError
from services.capital.fixed_interest import CapitalFixedInterest
from services.capital.models import CreateCapitalOwner, PayoutKind
from services.capital.owners import CapitalOwners
from services.capital.payout_corrections import CapitalPayoutCorrections
from services.capital.payout_models import FixedInterestCommand, ProfitSplitCommand
from services.capital.payout_posting import CapitalPayoutPosting
from services.capital.payout_posting_models import (
    FixedPayoutPosting,
    PayoutCorrectionCommand,
    ProfitDistribution,
)
from services.capital.profit_split import CapitalProfitSplit
from services.tg_outbox import DealTelegramSyncService, TgOutboxWorker
from services.tg_outbox.routing import InterestCreditTelegramDelivery, TgOutboxDeliveryRouter
from tests.db.test_capital_payout_previews import (
    ADMIN,
    CLOSED_AT,
    FEB,
    MANAGER,
    RUB,
    USDT,
    _approve_rules,
    _approve_terms,
    _bind_wallet,
    _fixed_owner,
)
from tests.fakes import FakeExchangeKeyboardPresenter, FakeMessenger


async def _fixed_draft(pool: asyncpg.Pool) -> tuple[CapitalFixedInterest, CapitalPayoutPosting, int, FixedInterestCommand, UUID]:
    owner_id, client_id = await _fixed_owner(pool)
    await _approve_rules(pool)
    await _approve_terms(pool, owner_id)
    async with pool.acquire() as con:
        await con.execute("INSERT INTO capital_moves(owner_id, amount, move_at) VALUES ($1, 1000, '2024-01-31')", owner_id)
    factory = partial(AsyncpgUnitOfWork, pool)
    fixed = CapitalFixedInterest(factory, clock=lambda: CLOSED_AT)
    posting = CapitalPayoutPosting(factory, fixed, clock=lambda: CLOSED_AT)
    command = FixedInterestCommand(owner_id, FEB, RUB, Decimal(100), Decimal("0.40"))
    preview = await fixed.preview(MANAGER, command)
    return fixed, posting, client_id, command, preview.draft.id


async def test_fixed_post_is_atomic_and_retries_only_the_frozen_telegram_delivery(pool: asyncpg.Pool) -> None:
    fixed, posting, client_id, command, draft = await _fixed_draft(pool)
    with pytest.raises(DomainStateError, match="Согласуйте"):
        await posting.confirm(MANAGER, preview_id=draft)
    await fixed.approve(MANAGER, preview_id=draft)
    with pytest.raises(DomainStateError, match="другим сотрудником"):
        await posting.confirm(ADMIN, preview_id=draft)
    async with pool.acquire() as con:
        await con.execute("INSERT INTO deals(deal_type, status, profit, deal_at) VALUES ('profit', 'done', -5000, '2024-02-15')")
        original_chat = await con.fetchval("SELECT chat_id FROM clients WHERE id=$1", client_id)

    left, right = await asyncio.gather(
        posting.confirm(MANAGER, preview_id=draft), posting.confirm(MANAGER, preview_id=draft),
    )
    assert left == right
    assert isinstance(left, FixedPayoutPosting)
    assert (left.amount, left.currency) == (Decimal("0.40"), USDT)
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM tg_outbox") == 1
        assert tuple(await con.fetchrow("SELECT amount, balance_after FROM transactions WHERE id=$1", left.wallet_transaction_id)) == (
            Decimal("0.40"), Decimal("0.40"),
        )
        assert tuple(await con.fetchrow("SELECT accrued, paid, wallet_transaction_id FROM capital_payouts")) == (
            Decimal("0.29"), Decimal("0.40"), left.wallet_transaction_id,
        )
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 1

    edited = await fixed.preview(MANAGER, replace(command, approved_amount=Decimal("3.50")))
    await fixed.approve(MANAGER, preview_id=edited.draft.id)
    assert await posting.confirm(MANAGER, preview_id=edited.draft.id) == left
    assert await posting.confirm(MANAGER, preview_id=draft) == left
    await ClientsRepo(pool).update_client_chat_id(client_id=client_id, new_chat_id=original_chat - 1000)

    messenger = FakeMessenger(fail_chats={original_chat})
    queue = TgOutboxRepository(pool)
    worker = TgOutboxWorker(repository=queue, delivery_service=TgOutboxDeliveryRouter(
        DealTelegramSyncService(repository=queue, messenger=messenger, exchange_keyboards=FakeExchangeKeyboardPresenter()),
        InterestCreditTelegramDelivery(messenger),
    ))
    assert await worker.process_once() == 1
    assert messenger.sent == []
    async with pool.acquire() as con:
        assert tuple(await con.fetchrow("SELECT status, attempts FROM tg_outbox")) == ("pending", 1)
        await con.execute("UPDATE tg_outbox SET available_at=NOW()")
    messenger.fail_chats.clear()
    assert await worker.process_once() == 1
    assert await worker.process_once() == 0
    assert [(message.chat_id, message.text) for message in messenger.sent] == [
        (original_chat, "Зачисление процентов\nПериод 02.2024\nСумма 0.40 USDT"),
    ]
    async with pool.acquire() as con:
        assert tuple(await con.fetchrow("SELECT status, attempts FROM tg_outbox")) == ("sent", 2)
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 1


async def test_outbox_write_failure_rolls_back_fixed_payout_and_allows_retry(
    pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixed, posting, client_id, _, draft = await _fixed_draft(pool)
    await fixed.approve(MANAGER, preview_id=draft)
    real_enqueue = TgOutboxRepository.enqueue

    async def fail_after_enqueue(
        self: TgOutboxRepository, *, kind: str, payload: Mapping[str, object], dedup_key: str,
    ) -> None:
        await real_enqueue(self, kind=kind, payload=payload, dedup_key=dedup_key)
        raise RuntimeError("synthetic outbox failure")

    with monkeypatch.context() as patch:
        patch.setattr(TgOutboxRepository, "enqueue", fail_after_enqueue)
        with pytest.raises(RuntimeError, match="synthetic outbox failure"):
            await posting.confirm(MANAGER, preview_id=draft)
    async with pool.acquire() as con:
        assert tuple(await con.fetchrow(
            "SELECT (SELECT COUNT(*) FROM capital_payouts), (SELECT COUNT(*) FROM transactions), "
            "(SELECT COUNT(*) FROM tg_outbox), "
            "(SELECT balance FROM client_accounts WHERE client_id=$1 AND currency_code='USDT')", client_id,
        )) == (0, 0, 0, 0)
    posting_result = await posting.confirm(MANAGER, preview_id=draft)
    assert isinstance(posting_result, FixedPayoutPosting)
    assert posting_result.wallet_transaction_id is not None


async def test_fixed_post_keys_include_principal_currency_and_preserve_legacy_payouts(pool: asyncpg.Pool) -> None:
    fixed, posting, _, command, draft = await _fixed_draft(pool)
    async with pool.acquire() as con:
        await con.execute(
            "INSERT INTO capital_payouts (owner_id, period, accrued, paid) VALUES ($1, $2, 10, 4)",
            command.owner_id, FEB.start,
        )
        await con.execute(
            """
            INSERT INTO capital_moves(owner_id, amount, move_at, kind, currency_code, manual_rub_rate,
                                      source_ref, idempotency_key)
            VALUES ($1, 100, '2024-01-31', 'deposit', 'USDT', 90, 'synthetic:usdt', 'synthetic:usdt')
            """,
            command.owner_id,
        )
        await con.execute(
            """
            INSERT INTO capital_interest_terms (
                owner_id, principal_currency_code, effective_from, monthly_rate, rate_unit,
                payout_currency_code, approved_by_tg_user_id, approved_at
            ) VALUES ($1, 'USDT', '2024-01-01', 2, 'monthly_percent', 'USDT', 115, '2024-01-01 UTC')
            """,
            command.owner_id,
        )
    second = await fixed.preview(MANAGER, FixedInterestCommand(command.owner_id, FEB, USDT))
    for preview_id in (draft, second.draft.id):
        await fixed.approve(MANAGER, preview_id=preview_id)
        assert isinstance(await posting.confirm(MANAGER, preview_id=preview_id), FixedPayoutPosting)
    async with pool.acquire() as con:
        assert [tuple(row) for row in await con.fetch(
            "SELECT kind, principal_currency_code, payout_currency_code, paid FROM capital_payouts ORDER BY id",
        )] == [
            ("legacy", "RUB", "RUB", Decimal(4)),
            ("fixed_interest", "RUB", "USDT", Decimal("0.40")),
            ("fixed_interest", "USDT", "USDT", Decimal("2.00")),
        ]
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 2
        assert await con.fetchval("SELECT COUNT(*) FROM tg_outbox") == 2


async def _approve_split_settings(pool: asyncpg.Pool, odd: int, other: int) -> None:
    async with pool.acquire() as con:
        await con.execute(
            """
            INSERT INTO capital_split_settings (id, odd_share_owner_id, other_owner_id, currency_code, precision,
                                                approved_by_tg_user_id, approved_at)
            VALUES (1, $1, $2, 'RUB', 2, 116, '2024-01-01 UTC')
            """,
            odd, other,
        )


async def test_split_replaces_only_the_pending_recipient_with_a_new_approval(pool: asyncpg.Pool) -> None:
    factory = partial(AsyncpgUnitOfWork, pool)
    owners = CapitalOwners(factory)
    first, missing, replacement = [
        (await owners.create(ADMIN, CreateCapitalOwner(name=name, payout_kind=PayoutKind.PROFIT_SHARE))).owner_id
        for name in ("Synthetic odd share", "Synthetic missing share", "Synthetic replacement")
    ]
    first_wallet = await _bind_wallet(pool, first, "RUB")
    replacement_wallet = await _bind_wallet(pool, replacement, "RUB")
    await _approve_split_settings(pool, first, missing)
    now = CLOSED_AT
    split = CapitalProfitSplit(factory, clock=lambda: now)
    posting = CapitalPayoutPosting(factory, CapitalFixedInterest(factory), clock=lambda: now)
    command = ProfitSplitCommand(FEB, Decimal("120000.01"))
    draft = (await split.preview(MANAGER, command)).draft
    await split.approve(MANAGER, preview_id=draft.id)
    original, duplicate = await asyncio.gather(
        posting.confirm(MANAGER, preview_id=draft.id), posting.confirm(MANAGER, preview_id=draft.id),
    )
    assert isinstance(original, ProfitDistribution)
    assert original == duplicate
    assert original.odd.wallet_transaction_id is not None
    assert original.odd.amount == Decimal("60000.01")
    assert original.other.wallet_transaction_id is None
    assert original.other.posted_at is None

    now += timedelta(days=1)
    async with pool.acquire() as con:
        await con.execute("UPDATE capital_split_settings SET other_owner_id=$1, approved_at=NOW()", replacement)
        await con.execute("UPDATE clients SET chat_id=chat_id-10000 WHERE id=$1", first_wallet)
    assert await posting.confirm(MANAGER, preview_id=draft.id) == original
    with pytest.raises(DomainStateError, match="уже зафиксированы"):
        await split.preview(MANAGER, replace(command, amount=Decimal("120000.02")))

    updated = await split.preview(MANAGER, command)
    assert updated.odd_share_destination.wallet.chat_id == -72000 - first
    assert updated.other_destination.binding.owner_id == replacement
    with pytest.raises(DomainStateError, match="Согласуйте"):
        await posting.confirm(MANAGER, preview_id=updated.draft.id)
    await split.approve(MANAGER, preview_id=updated.draft.id)
    complete = await posting.confirm(MANAGER, preview_id=updated.draft.id)
    assert isinstance(complete, ProfitDistribution)
    assert complete.odd == original.odd
    assert complete.other.owner_id == replacement
    assert complete.other.wallet_transaction_id is not None
    assert await posting.confirm(MANAGER, preview_id=draft.id) == complete
    assert await posting.confirm(MANAGER, preview_id=updated.draft.id) == complete
    async with pool.acquire() as con:
        assert [tuple(row) for row in await con.fetch("SELECT client_id, amount FROM transactions ORDER BY id")] == [
            (first_wallet, Decimal("60000.01")), (replacement_wallet, Decimal("60000.00")),
        ]
        assert await con.fetchval("SELECT COUNT(*) FROM capital_profit_distributions") == 1
        assert await con.fetchval("SELECT COUNT(*) FROM tg_outbox") == 0


async def test_split_retry_posts_only_the_restored_wallet_on_the_existing_approval(pool: asyncpg.Pool) -> None:
    factory = partial(AsyncpgUnitOfWork, pool)
    owners = CapitalOwners(factory)
    odd, other = [
        (await owners.create(ADMIN, CreateCapitalOwner(name=name, payout_kind=PayoutKind.PROFIT_SHARE))).owner_id
        for name in ("Synthetic odd share", "Synthetic other share")
    ]
    await _bind_wallet(pool, odd, "RUB")
    other_wallet = await _bind_wallet(pool, other, "RUB")
    await _approve_split_settings(pool, odd, other)
    now = CLOSED_AT
    split = CapitalProfitSplit(factory, clock=lambda: now)
    posting = CapitalPayoutPosting(factory, CapitalFixedInterest(factory), clock=lambda: now)
    draft = (await split.preview(MANAGER, ProfitSplitCommand(FEB, Decimal("10.01")))).draft
    await split.approve(MANAGER, preview_id=draft.id)

    clients = ClientsRepo(pool)
    assert await clients.remove_currency(other_wallet, "RUB")
    partial_result = await posting.confirm(MANAGER, preview_id=draft.id)
    assert isinstance(partial_result, ProfitDistribution)
    assert partial_result.odd.wallet_transaction_id is not None
    assert partial_result.other.wallet_transaction_id is None

    now += timedelta(days=1)
    async with pool.acquire() as con:
        await con.execute("UPDATE capital_split_settings SET currency_code='USDT', precision=0, approved_at=NOW()")
    await clients.add_currency(other_wallet, "RUB", 2)
    complete = await posting.confirm(MANAGER, preview_id=draft.id)
    assert isinstance(complete, ProfitDistribution)
    assert complete.odd == partial_result.odd
    assert complete.currency == RUB
    assert complete.other.amount == Decimal("5.00")
    assert complete.other.preview_id == draft.id
    assert complete.other.wallet_transaction_id is not None
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 2
        assert await con.fetchval("SELECT COUNT(*) FROM capital_profit_distributions") == 1


async def test_correction_after_wallet_use_keeps_the_original_posting_and_requires_fresh_balance(pool: asyncpg.Pool) -> None:
    fixed, posting, client_id, _, draft = await _fixed_draft(pool)
    await fixed.approve(MANAGER, preview_id=draft)
    original = await posting.confirm(MANAGER, preview_id=draft)
    assert isinstance(original, FixedPayoutPosting)
    assert original.wallet_transaction_id is not None
    corrections = CapitalPayoutCorrections(partial(AsyncpgUnitOfWork, pool), clock=lambda: CLOSED_AT)
    command = PayoutCorrectionCommand(
        original_transaction_id=original.wallet_transaction_id, reason="  Synthetic correction  ", amount_delta=Decimal("-0.40"),
    )
    stale = await corrections.preview(MANAGER, command)
    spend_id = await TransactionsRepo(pool).withdraw(client_id=client_id, currency_code="USDT", amount=Decimal("0.30"))
    with pytest.raises(DomainStateError, match="Исходное зачисление"):
        await corrections.preview(MANAGER, replace(command, original_transaction_id=spend_id))
    with pytest.raises(DomainStateError, match="остаток кошелька изменились"):
        await corrections.confirm(MANAGER, preview_id=stale.id)

    fresh = await corrections.preview(MANAGER, command)
    assert (fresh.balance_before, fresh.balance_after) == (Decimal("0.10"), Decimal("-0.30"))
    assert "отрицательным" in fresh.warning
    assert fresh.command.reason == "Synthetic correction"
    with pytest.raises(DomainStateError, match="другим сотрудником"):
        await corrections.confirm(ADMIN, preview_id=fresh.id)
    first, second = await asyncio.gather(
        corrections.confirm(MANAGER, preview_id=fresh.id), corrections.confirm(MANAGER, preview_id=fresh.id),
    )
    assert first == second
    assert first.wallet_transaction_id is not None
    async with pool.acquire() as con:
        rows = await con.fetch("SELECT id, amount, balance_after FROM transactions ORDER BY id")
        assert [tuple(row) for row in rows] == [
            (original.wallet_transaction_id, Decimal("0.40"), Decimal("0.40")),
            (spend_id, Decimal("-0.30"), Decimal("0.10")),
            (first.wallet_transaction_id, Decimal("-0.40"), Decimal("-0.30")),
        ]
        assert tuple(await con.fetchrow(
            "SELECT original_transaction_id, wallet_transaction_id, reason "
            "FROM capital_payout_corrections WHERE posted_at IS NOT NULL",
        )) == (original.wallet_transaction_id, first.wallet_transaction_id, "Synthetic correction")
        assert await con.fetchval("SELECT paid FROM capital_payouts") == Decimal("0.40")
        assert await con.fetchval("SELECT COUNT(*) FROM tg_outbox") == 1
