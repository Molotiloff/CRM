from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial

import asyncpg
import pytest

from db_asyncpg.repositories.capital_direct_operations import CapitalDirectOperationsRepo
from db_asyncpg.repositories.cash_vault import CashVaultRepo
from db_asyncpg.repositories.clients import ClientsRepo
from db_asyncpg.repositories.payment_watch import PaymentWatchRepo
from db_asyncpg.repositories.transactions import TransactionsRepo
from db_asyncpg.uow import AsyncpgUnitOfWork
from domain import CurrencyCode, DomainStateError
from domain.user_role import UserRole
from services.accounting import (
    ManualCashAccountCode,
    ManualCashOperation,
    ManualCashService,
    RecordManualCashMove,
    ReverseManualCashMove,
)
from services.accounting.cash_vault import CashVaultCommand, CashVaultDirection, CashVaultService
from services.capital.bindings import CapitalWalletBindings
from services.capital.direct_facts import CapitalDirectFacts
from services.capital.direct_models import (
    CancelDirectWithdrawal,
    CapitalFactTerms,
    DirectCapitalOperation,
    DirectCapitalState,
    ManualCapitalFact,
    RecordedFactKind,
    RecordedFactRef,
)
from services.capital.direct_transfers import CapitalDirectTransfers
from services.capital.models import CapitalActor, CreateCapitalOwner, PayoutKind
from services.capital.owners import CapitalOwners
from services.capital.transfer_models import CapitalTransferCommand, CapitalTransferKind
from services.capital.transfers import CapitalWalletTransfers
from tests.db.test_cash_settlement_service import CASH_CHAT, _cash, _command, _deal, _service

MANAGER = CapitalActor(telegram_user_id=115, role=UserRole.manager)
ADMIN = CapitalActor(telegram_user_id=116, role=UserRole.admin)
DAY = date(2026, 8, 26)
DEPOSIT = CapitalTransferKind.DEPOSIT
WITHDRAWAL = CapitalTransferKind.WITHDRAWAL


@pytest.fixture
async def owner_id(pool: asyncpg.Pool) -> int:
    owner = await CapitalOwners(partial(AsyncpgUnitOfWork, pool)).create(
        MANAGER, CreateCapitalOwner(name="Direct capital owner", payout_kind=PayoutKind.FIXED_INTEREST),
    )
    return owner.owner_id


def _transfer(owner_id: int, amount: str, *, kind: CapitalTransferKind = DEPOSIT, code: str = "RUB") -> CapitalTransferCommand:
    return CapitalTransferCommand(
        owner_id=owner_id, kind=kind, currency=CurrencyCode(code), amount=Decimal(amount), move_at=DAY,
        manual_rub_rate=Decimal(85 if kind is DEPOSIT else 90) if code == "USDT" else None,
    )


def _manual(reference: str, command: CapitalTransferCommand) -> ManualCapitalFact:
    return ManualCapitalFact(
        reference=reference, evidence="Verified external receipt", external_unposted_confirmed=True,
        terms=CapitalFactTerms(command.kind, command.currency, command.amount, DAY),
    )


async def _deposit(pool: asyncpg.Pool, command: CapitalTransferCommand, reference: str) -> DirectCapitalOperation:
    factory = partial(AsyncpgUnitOfWork, pool)
    fact = await CapitalDirectFacts(factory).register_manual(MANAGER, _manual(reference, command))
    service = CapitalDirectTransfers(factory)
    preview = await service.preview(MANAGER, command, fact_ref=fact.observation.source_ref)
    return await service.confirm(MANAGER, operation_id=preview.id)


async def test_manual_income_is_full_unique_and_replayed_by_operation_id(pool: asyncpg.Pool, owner_id: int) -> None:
    factory = partial(AsyncpgUnitOfWork, pool)
    facts, service = CapitalDirectFacts(factory), CapitalDirectTransfers(factory)
    command = _transfer(owner_id, "100")
    manual = _manual("receipt-1", command)
    first = await facts.register_manual(MANAGER, manual)
    assert await facts.register_manual(ADMIN, manual) == first
    key = first.observation.source_ref
    with pytest.raises(DomainStateError, match="с другими данными"):
        await facts.register_manual(ADMIN, _manual("receipt-1", _transfer(owner_id, "60")))
    with pytest.raises(DomainStateError, match="полной суммой"):
        await service.preview(MANAGER, _transfer(owner_id, "60"), fact_ref=key)

    preview = await service.preview(MANAGER, command, fact_ref=key)
    first, repeat = await asyncio.gather(
        service.confirm(MANAGER, operation_id=preview.id),
        CapitalDirectTransfers(factory).confirm(MANAGER, operation_id=preview.id),
    )
    assert first == repeat and first.state is DirectCapitalState.POSTED
    duplicate = await service.preview(ADMIN, command, fact_ref=key)
    collision = await service.confirm(ADMIN, operation_id=duplicate.id)
    assert collision.state is DirectCapitalState.REVIEW and collision.movement_id is None
    async with pool.acquire() as con:
        entries = await con.fetch("SELECT amount, source_ref, actor_tg_user_id, wallet_transaction_id FROM capital_moves")
        assert [tuple(row) for row in entries] == [(100, key, 115, None)]
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 0
        assert await con.fetchval("SELECT COUNT(*) FROM cash_desk_moves") == 0


async def test_parallel_reservations_block_wallet_withdrawals_until_safe_cancellation(
    pool: asyncpg.Pool, owner_id: int,
) -> None:
    factory = partial(AsyncpgUnitOfWork, pool)
    await _deposit(pool, _transfer(owner_id, "100"), "opening-receipt")
    clients = ClientsRepo(pool)
    client_id = await clients.ensure_client(-6801, "Test wallet")
    await clients.add_currency(client_id, "RUB", 2)
    wallets = CapitalWalletBindings(factory)
    await wallets.confirm(MANAGER, await wallets.preview(MANAGER, owner_id=owner_id, client_id=client_id))
    wallet_transfers = CapitalWalletTransfers(factory)
    wallet_command = _transfer(owner_id, "70", kind=WITHDRAWAL)
    wallet_preview = await wallet_transfers.preview(MANAGER, wallet_command)

    now = datetime.now(UTC)
    service = CapitalDirectTransfers(factory, clock=lambda: now)
    direct_command = _transfer(owner_id, "80", kind=WITHDRAWAL)
    one = await service.preview(MANAGER, direct_command)
    two = await service.preview(ADMIN, direct_command)
    results = await asyncio.gather(
        service.confirm(MANAGER, operation_id=one.id), service.confirm(ADMIN, operation_id=two.id),
        return_exceptions=True,
    )
    reserved = [item for item in results if isinstance(item, DirectCapitalOperation)]
    assert len(reserved) == 1 and reserved[0].state is DirectCapitalState.RESERVED
    assert sum(isinstance(item, DomainStateError) for item in results) == 1
    with pytest.raises(DomainStateError, match="новый предпросмотр"):
        await wallet_transfers.confirm(MANAGER, preview_id=wallet_preview.id)

    now += timedelta(days=1)
    with pytest.raises(DomainStateError, match="с учётом резервов"):
        await wallet_transfers.preview(MANAGER, wallet_command)
    evidence = CancelDirectWithdrawal(
        operation_id=reserved[0].id, no_issuance_confirmed=True, no_payment_in_progress_confirmed=False,
        reason="Payment status requires verification",
    )
    assert (await service.cancel(MANAGER, evidence)).state is DirectCapitalState.REVIEW
    with pytest.raises(DomainStateError, match="с учётом резервов"):
        await wallet_transfers.preview(MANAGER, wallet_command)
    cancelled = await service.cancel(ADMIN, replace(
        evidence, no_payment_in_progress_confirmed=True, reason="Cashier confirmed nothing was issued or dispatched",
    ))
    assert cancelled.state is DirectCapitalState.CANCELLED
    assert (await wallet_transfers.preview(MANAGER, wallet_command)).capital_reserved_before == 0
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM capital_moves") == 1
        assert await con.fetchval("SELECT changed.actor_tg_user_id FROM capital_direct_operation_events changed "
                                  "WHERE state='cancelled' AND reason IS NOT NULL AND created_at IS NOT NULL") == 116


@pytest.mark.parametrize("wrong_currency", [False, True])
async def test_disputed_issue_keeps_reserve_then_verified_full_issue_and_new_deposit(
    pool: asyncpg.Pool, owner_id: int, wrong_currency: bool,
) -> None:
    factory = partial(AsyncpgUnitOfWork, pool)
    facts, service = CapitalDirectFacts(factory), CapitalDirectTransfers(factory)
    await _deposit(pool, _transfer(owner_id, "1000", code="USDT"), "ab" * 32)
    issue = _transfer(owner_id, "1000", kind=WITHDRAWAL, code="USDT")
    slot = await service.preview(MANAGER, issue)
    await service.confirm(MANAGER, operation_id=slot.id)
    mismatch = _transfer(owner_id, "1000" if wrong_currency else "999", kind=WITHDRAWAL,
                         code="RUB" if wrong_currency else "USDT")
    wrong = await facts.register_manual(ADMIN, _manual("receipt-wrong" if wrong_currency else "cd" * 32, mismatch))
    wrong_key = wrong.observation.source_ref
    review = await service.confirm_issue(ADMIN, operation_id=slot.id, fact_ref=wrong_key)
    assert review.state is DirectCapitalState.REVIEW and review.movement_id is None
    assert "Валюта или сумма" in review.reason
    assert await service.confirm_issue(ADMIN, operation_id=slot.id, fact_ref=wrong_key) == review
    async with AsyncpgUnitOfWork(pool) as unit:
        funds = await unit.capital_transfers.get_funds(owner_id, "USDT")
        assert (funds.balance, funds.reserved) == (1000, 1000)

    proper = await facts.register_manual(ADMIN, _manual("ef" * 32, issue))
    key = proper.observation.source_ref
    posted = await service.confirm_issue(ADMIN, operation_id=slot.id, fact_ref=key, review_note="Verified full issue")
    assert posted.state is DirectCapitalState.POSTED
    assert await service.confirm_issue(ADMIN, operation_id=slot.id, fact_ref=key) == posted
    new = await _deposit(pool, _transfer(owner_id, "25", code="USDT"), "01" * 32)
    assert new.state is DirectCapitalState.POSTED
    async with AsyncpgUnitOfWork(pool) as unit:
        funds = await unit.capital_transfers.get_funds(owner_id, "USDT")
        assert (funds.balance, funds.reserved) == (25, 0)
    async with pool.acquire() as con:
        rows = await con.fetch("SELECT amount, currency_code, rub_rate, rub_valuation FROM capital_moves ORDER BY id")
        assert [tuple(row) for row in rows] == [(1000, "USDT", 85, 85000), (-1000, "USDT", 90, None), (25, "USDT", 85, 2125)]
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 0


@pytest.mark.parametrize("credited_to_wallet", [False, True])
async def test_cash_settlement_links_the_fact_but_rejects_an_existing_wallet_credit(
    pool: asyncpg.Pool, owner_id: int, client_id: int, credited_to_wallet: bool,
) -> None:
    factory = partial(AsyncpgUnitOfWork, pool)
    if not credited_to_wallet:
        async with pool.acquire() as con:
            await con.execute("UPDATE clients SET client_group='internal_wallet' WHERE id=$1", client_id)
    cash_id = await _cash(pool, chat_id=CASH_CHAT, city="екб", code="RUB")
    await _deal(pool, client_id=client_id, request_id="B-68004", kind="dep", amount=Decimal(80), currency="RUB")
    cash_fact = await _service(pool).settle(_command("B-68004", Decimal(80), currency="RUB"))
    ref = RecordedFactRef(RecordedFactKind.CASH_SETTLEMENT, cash_fact.settlement_id)
    facts = CapitalDirectFacts(factory)
    with pytest.raises(DomainStateError, match="уже есть в журнале"):
        await facts.register_manual(MANAGER, _manual("B-68004", _transfer(owner_id, "80")))
    if credited_to_wallet:
        assert cash_fact.client_transaction_id is not None
        with pytest.raises(DomainStateError, match="уже учтён"):
            await facts.register_recorded(MANAGER, ref)
    else:
        fact = await facts.register_recorded(MANAGER, ref)
        assert fact.observation.recorded == ref
        service = CapitalDirectTransfers(factory)
        preview = await service.preview(MANAGER, _transfer(owner_id, "80"), fact_ref=fact.observation.source_ref)
        assert (await service.confirm(MANAGER, operation_id=preview.id)).state is DirectCapitalState.POSTED
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT balance FROM client_accounts WHERE client_id=$1 AND currency_code='RUB'", cash_id) == 80
        assert await con.fetchval("SELECT COUNT(*) FROM capital_moves") == (0 if credited_to_wallet else 1)
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == (2 if credited_to_wallet else 1)


async def test_recorded_cash_reversal_flags_the_fact_without_reversing_capital(pool: asyncpg.Pool, owner_id: int) -> None:
    factory = partial(AsyncpgUnitOfWork, pool)
    async with pool.acquire() as con:
        actor_id = await con.fetchval(
            "INSERT INTO users(tg_user_id, display_name, role) VALUES (910049, 'Test accountant', 'accountant') RETURNING id"
        )
        await con.execute("INSERT INTO cash_desks(city, name, currency_code) VALUES ('мск', 'BS', 'RUB') ON CONFLICT DO NOTHING")
    cash = ManualCashService(factory)
    inflow = await cash.record(RecordManualCashMove(
        account_code=ManualCashAccountCode.BS, operation=ManualCashOperation.INFLOW,
        amount=Decimal(100), effective_at=DAY, comment="Verified external cash", actor_user_id=actor_id,
        idempotency_key="capital-cash-source:test",
    ))
    ref = RecordedFactRef(RecordedFactKind.CASH_DESK_MOVE, inflow.id)
    facts, service = CapitalDirectFacts(factory), CapitalDirectTransfers(factory)
    fact = await facts.register_recorded(MANAGER, ref)
    key = fact.observation.source_ref
    preview = await service.preview(MANAGER, _transfer(owner_id, "100"), fact_ref=key)
    posted = await service.confirm(MANAGER, operation_id=preview.id)
    reversal = await cash.reverse(ReverseManualCashMove(
        move_id=inflow.id, comment="Cash receipt voided", actor_user_id=actor_id, idempotency_key="capital-cash-reversal:test",
    ))
    reviewed = await facts.review(ADMIN, source_ref=key)
    assert reviewed.observation == fact.observation and reviewed.review_reason is not None
    with pytest.raises(DomainStateError, match="отменён"):
        await facts.register_recorded(MANAGER, ref)
    with pytest.raises(DomainStateError):
        await facts.register_recorded(MANAGER, RecordedFactRef(RecordedFactKind.CASH_DESK_MOVE, reversal.id))
    assert await service.confirm(MANAGER, operation_id=preview.id) == posted
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT SUM(amount) FROM capital_moves WHERE owner_id=$1", owner_id) == 100
        assert await con.fetchval("SELECT review_actor_tg_user_id FROM capital_direct_facts WHERE source_ref=$1", key) == 116
        transfer_id = await con.fetchval(
            "INSERT INTO cash_desk_moves (from_desk_id, to_desk_id, amount, operation_kind) "
            "SELECT id, id, 100, 'transfer' FROM cash_desks WHERE city='мск' AND name='BS' RETURNING id"
        )
    with pytest.raises(DomainStateError):
        await facts.register_recorded(MANAGER, RecordedFactRef(RecordedFactKind.CASH_DESK_MOVE, transfer_id))


async def test_real_vault_transfers_cannot_be_used_as_external_cash_facts(pool: asyncpg.Pool, client_id: int) -> None:
    cash_id = await _cash(pool, chat_id=CASH_CHAT, city="екб", code="RUB")
    await TransactionsRepo(pool).deposit(client_id=cash_id, currency_code="RUB", amount=Decimal(100))
    vault = CashVaultService(CashVaultRepo(pool), cash_chat_id=CASH_CHAT)
    facts = CapitalDirectFacts(partial(AsyncpgUnitOfWork, pool))
    for msg, direction, request_kind in (
        (11, CashVaultDirection.TO_VAULT, "wd"), (12, CashVaultDirection.TO_CASH, "dep"),
    ):
        await vault.transfer(CashVaultCommand(
            chat_id=CASH_CHAT, message_id=msg, actor_tg_user_id=115, direction=direction,
            amount=Decimal(50), photo_file_id=None,
        ))
        request_id = f"vault-alias-{msg}"
        deal_id = await _deal(pool, client_id=client_id, request_id=request_id, kind=request_kind,
                              amount=Decimal(50), currency="RUB")
        async with pool.acquire() as con:
            await con.execute("UPDATE deals SET status='done' WHERE id=$1", deal_id)
            # Even a cash-settlement alias cannot make the vault posting an external fact.
            alias = await con.fetchval(
                """
                INSERT INTO cash_settlements (
                    deal_id, request_id, request_kind, city, currency_code, expected_qty, actual_qty,
                    command_chat_id, command_message_id, cash_transaction_id
                )
                SELECT $1, $2, $3, 'екб', 'RUB', 50, 50, chat_id, message_id, cash_transaction_id
                FROM cash_vault_transfers WHERE message_id=$4 RETURNING id
                """,
                deal_id, request_id, request_kind, msg,
            )
        with pytest.raises(DomainStateError, match="уже учтён"):
            await facts.register_recorded(MANAGER, RecordedFactRef(RecordedFactKind.CASH_SETTLEMENT, alias))


async def test_usdt_event_linked_to_client_deal_is_ineligible(pool: asyncpg.Pool, client_id: int) -> None:
    deal_id = await _deal(pool, client_id=client_id, request_id="linked-usdt", kind="dep",
                          amount=Decimal(100), currency="USDT")
    watch_repo = PaymentWatchRepo(pool)
    watch = await watch_repo.create_payment_watch(
        chat_id=-6803, chat_name="Client test", reply_message_id=1, address="client", our_address="firm",
        created_by_user_id=115, mode="SINGLE", phase="MAIN", status="COMPLETED",
        timeout_at=datetime.now(UTC) + timedelta(minutes=5), deal_id=deal_id,
    )
    event = await watch_repo.add_payment_watch_event(
        watch_id=watch, tx_hash="cc" * 32, event_type="MAIN", direction="OUT", amount=Decimal(100),
        token_symbol="USDT", confirmations=2, block_ts=datetime.now(UTC),
    )
    facts = CapitalDirectFacts(partial(AsyncpgUnitOfWork, pool))
    with pytest.raises(DomainStateError, match="уже учтён"):
        await facts.register_recorded(MANAGER, RecordedFactRef(RecordedFactKind.PAYMENT_EVENT, event))


async def test_usdt_recorded_fact_and_manual_hash_share_the_same_identity(pool: asyncpg.Pool, owner_id: int) -> None:
    factory = partial(AsyncpgUnitOfWork, pool)
    facts, service = CapitalDirectFacts(factory), CapitalDirectTransfers(factory)
    command = _transfer(owner_id, "100", code="USDT")
    manual = await facts.register_manual(MANAGER, _manual("aa" * 32, command))
    watch_repo = PaymentWatchRepo(pool)
    watch = await watch_repo.create_payment_watch(
        chat_id=-6803, chat_name="External test", reply_message_id=1, address="client", our_address="firm",
        created_by_user_id=115, mode="SINGLE", phase="MAIN", status="COMPLETED",
        timeout_at=datetime.now(UTC) + timedelta(minutes=5),
    )
    event = await watch_repo.add_payment_watch_event(
        watch_id=watch, tx_hash="aa" * 32, event_type="MAIN", direction="OUT", amount=Decimal(100),
        token_symbol="USDT", confirmations=2, block_ts=datetime(2026, 8, 25, 21, tzinfo=UTC),
    )
    with pytest.raises(DomainStateError, match="уже есть в журнале"):
        await facts.register_manual(MANAGER, _manual("AA" * 32, command))
    ref = RecordedFactRef(RecordedFactKind.PAYMENT_EVENT, event)
    recorded = await facts.register_recorded(MANAGER, ref)
    assert recorded.observation.terms.occurred_on == DAY
    assert recorded.observation.recorded == ref
    assert recorded.observation.source_ref == manual.observation.source_ref == "usdt_tx:" + "aa" * 32
    assert recorded.observation.manual_evidence == manual.observation.manual_evidence
    intent = await service.preview(MANAGER, command, fact_ref=recorded.observation.source_ref)
    assert (await service.confirm(MANAGER, operation_id=intent.id)).state is DirectCapitalState.POSTED
    await _deposit(pool, command, "bb" * 32)
    with pytest.raises(DomainStateError, match="уже связан с прямой операцией"):
        await watch_repo.add_payment_watch_event(
            watch_id=watch, tx_hash="BB" * 32, event_type="MAIN", direction="OUT", amount=Decimal(100),
            token_symbol="USDT", confirmations=2, block_ts=datetime.now(UTC),
        )
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 0
        assert await con.fetchval("SELECT COUNT(*) FROM capital_moves") == 2


async def test_issue_rollback_keeps_reserve_and_releases_the_uncommitted_fact_claim(
    pool: asyncpg.Pool, owner_id: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _deposit(pool, _transfer(owner_id, "100"), "receipt-start")
    factory = partial(AsyncpgUnitOfWork, pool)
    service = CapitalDirectTransfers(factory)
    command = _transfer(owner_id, "100", kind=WITHDRAWAL)
    preview = await service.preview(MANAGER, command)
    await service.confirm(MANAGER, operation_id=preview.id)
    fact = await CapitalDirectFacts(factory).register_manual(ADMIN, _manual("receipt-end", command))
    source_ref = fact.observation.source_ref
    transition = CapitalDirectOperationsRepo.record_transition

    async def broken_transition(repo: CapitalDirectOperationsRepo, operation: DirectCapitalOperation, *, actor_id: int) -> None:
        await transition(repo, replace(operation, movement_id=-1), actor_id=actor_id)

    with monkeypatch.context() as patch:
        patch.setattr(CapitalDirectOperationsRepo, "record_transition", broken_transition)
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await service.confirm_issue(ADMIN, operation_id=preview.id, fact_ref=source_ref)
    async with AsyncpgUnitOfWork(pool) as unit:
        funds = await unit.capital_transfers.get_funds(owner_id, "RUB")
        assert (funds.balance, funds.reserved) == (100, 100)
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM capital_direct_fact_claims WHERE fact_ref=$1", source_ref) == 0
    result = await service.confirm_issue(ADMIN, operation_id=preview.id, fact_ref=source_ref)
    assert result.state is DirectCapitalState.POSTED
