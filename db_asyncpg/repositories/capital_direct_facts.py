from __future__ import annotations

from dataclasses import replace
from uuid import UUID

import asyncpg

from domain import CurrencyCode, DomainStateError
from services.capital.direct_models import (
    CapitalDirectFact,
    CapitalFactObservation,
    CapitalFactTerms,
    RecordedFactKind,
    RecordedFactRef,
    usdt_source_ref,
)
from services.capital.transfer_models import CapitalTransferKind

from .base import ConnectionBoundRepo
from .payment_event_lock import lock_usdt_source

_SOURCE_COLUMNS = {
    RecordedFactKind.CASH_SETTLEMENT: "cash_settlement_id",
    RecordedFactKind.CASH_DESK_MOVE: "cash_desk_move_id",
    RecordedFactKind.PAYMENT_EVENT: "payment_event_id",
}


def _fact(row: asyncpg.Record) -> CapitalDirectFact:
    source = next((RecordedFactRef(kind, row[column]) for kind, column in _SOURCE_COLUMNS.items()
                   if row[column] is not None), None)
    observation = CapitalFactObservation(
        row["source_ref"], CapitalFactTerms(
            CapitalTransferKind(row["kind"]), CurrencyCode(row["currency_code"]), row["amount"], row["occurred_on"],
        ), source, row["manual_evidence"],
    )
    return CapitalDirectFact(observation, row["confirmed_by_tg_user_id"], row["review_reason"])


class CapitalDirectFactsRepo(ConnectionBoundRepo):
    async def read_recorded(self, reference: RecordedFactRef) -> CapitalFactObservation:
        async with self._connection() as con:
            if reference.kind is RecordedFactKind.CASH_SETTLEMENT:
                row = await self._cash_settlement(con, reference.id)
            elif reference.kind is RecordedFactKind.CASH_DESK_MOVE:
                row = await self._cash_desk_move(con, reference.id)
            else:
                row = await self._payment_event(con, reference.id)
        if row is None:
            raise DomainStateError("Факт отсутствует, отменён или уже учтён в другом контуре. Нужна ручная сверка.")
        terms = CapitalFactTerms(
            CapitalTransferKind(row["kind"]), CurrencyCode(row["currency_code"]), row["amount"], row["occurred_on"],
        )
        source_ref = usdt_source_ref(row["tx_hash"]) if reference.kind is RecordedFactKind.PAYMENT_EVENT else (
            f"{reference.kind.value}:{reference.id}"
        )
        return CapitalFactObservation(source_ref, terms, recorded=reference)

    @staticmethod
    async def _cash_settlement(con: asyncpg.Connection, settlement_id: int) -> asyncpg.Record | None:
        return await con.fetchrow(
            """
            SELECT CASE s.request_kind WHEN 'dep' THEN 'deposit' ELSE 'withdrawal' END AS kind,
                   s.currency_code, s.actual_qty AS amount,
                   (s.settled_at AT TIME ZONE 'Asia/Yekaterinburg')::date AS occurred_on
            FROM cash_settlements s JOIN deals d ON d.id=s.deal_id
            JOIN transactions t ON t.id=s.cash_transaction_id
            JOIN client_accounts a ON a.id=t.account_id
            WHERE s.id=$1 AND d.status='done' AND s.client_transaction_id IS NULL
              AND s.currency_code IN ('RUB', 'USDT') AND a.currency_code=s.currency_code
              AND t.source='cash_settlement'
              AND t.amount=CASE s.request_kind WHEN 'dep' THEN s.actual_qty ELSE -s.actual_qty END
              AND NOT EXISTS (SELECT 1 FROM cash_vault_transfers v WHERE v.cash_transaction_id=t.id)
            FOR SHARE OF d, s
            """,
            settlement_id,
        )

    @staticmethod
    async def _cash_desk_move(con: asyncpg.Connection, move_id: int) -> asyncpg.Record | None:
        # A reversal takes the same row lock. Read the reversal after waiting for that lock.
        await con.fetchval("SELECT id FROM cash_desk_moves WHERE id=$1 FOR SHARE", move_id)
        return await con.fetchrow(
            """
            SELECT CASE m.operation_kind WHEN 'inflow' THEN 'deposit' ELSE 'withdrawal' END AS kind,
                   d.currency_code, m.amount, m.effective_at AS occurred_on
            FROM cash_desk_moves m JOIN cash_desks d ON d.id=COALESCE(m.from_desk_id, m.to_desk_id)
            WHERE m.id=$1 AND m.deal_id IS NULL AND m.reversal_of_id IS NULL
              AND d.currency_code IN ('RUB', 'USDT') AND m.amount > 0 AND m.amount <> 'NaN'::numeric
              AND ((m.operation_kind='inflow' AND m.from_desk_id IS NULL AND m.to_desk_id IS NOT NULL)
                OR (m.operation_kind='outflow' AND m.from_desk_id IS NOT NULL AND m.to_desk_id IS NULL))
              AND NOT EXISTS (SELECT 1 FROM cash_desk_moves r WHERE r.reversal_of_id=m.id)
            """,
            move_id,
        )

    @staticmethod
    async def _payment_event(con: asyncpg.Connection, event_id: int) -> asyncpg.Record | None:
        tx_hash = await con.fetchval("SELECT tx_hash FROM payment_watch_events WHERE id=$1", event_id)
        if tx_hash is None:
            return None
        await lock_usdt_source(con, usdt_source_ref(tx_hash))
        return await con.fetchrow(
            """
            SELECT CASE e.direction WHEN 'OUT' THEN 'deposit' ELSE 'withdrawal' END AS kind,
                   e.token_symbol AS currency_code, e.amount, e.tx_hash,
                   (e.block_ts AT TIME ZONE 'Asia/Yekaterinburg')::date AS occurred_on
            FROM payment_watch_events e JOIN payment_watches w ON w.id=e.watch_id
            WHERE e.id=$1 AND e.token_symbol='USDT' AND e.event_type='MAIN' AND e.confirmations > 0
              AND e.amount > 0 AND e.amount <> 'NaN'::numeric AND w.deal_id IS NULL AND w.status='COMPLETED'
              AND NOT EXISTS (SELECT 1 FROM deal_settlements s WHERE s.payment_event_id=e.id)
              AND NOT EXISTS (SELECT 1 FROM usdt_fulfillment_queue q WHERE q.payment_event_id=e.id OR q.payment_watch_id=w.id)
              AND NOT EXISTS (SELECT 1 FROM profit_usdt_accruals p WHERE p.payment_event_id=e.id)
              AND NOT EXISTS (SELECT 1 FROM payment_watch_events alias
                              WHERE LOWER(alias.tx_hash)=LOWER(e.tx_hash) AND alias.id<>e.id)
            """,
            event_id,
        )

    async def find_recorded_fact(self, source_ref: str) -> RecordedFactRef | None:
        async with self._connection() as con:
            if source_ref.startswith("usdt_tx:"):
                await lock_usdt_source(con, source_ref)
                rows = await con.fetch(
                    "SELECT id, 'payment_event' AS kind FROM payment_watch_events WHERE LOWER(tx_hash)=$1 LIMIT 2",
                    source_ref.removeprefix("usdt_tx:"),
                )
            else:
                rows = await con.fetch(
                    """
                    SELECT id, 'cash_settlement' AS kind FROM cash_settlements WHERE LOWER(request_id)=$1
                    UNION ALL
                    SELECT id, 'cash_desk_move' AS kind FROM cash_desk_moves WHERE LOWER(idempotency_key)=$1
                    LIMIT 2
                    """,
                    source_ref.removeprefix("manual_cash:"),
                )
        if len(rows) > 1:
            raise DomainStateError("Найдено несколько записей с этим идентификатором. Нужна ручная сверка.")
        return RecordedFactRef(RecordedFactKind(rows[0]["kind"]), rows[0]["id"]) if rows else None

    async def save(self, observation: CapitalFactObservation, *, actor_id: int) -> CapitalDirectFact:
        source = observation.recorded
        refs = {kind: source.id if source is not None and source.kind is kind else None for kind in _SOURCE_COLUMNS}
        terms = observation.terms
        async with self._connection() as con:
            row = await con.fetchrow(
                """
                INSERT INTO capital_direct_facts (
                    source_ref, kind, currency_code, amount, occurred_on, confirmed_by_tg_user_id,
                    cash_settlement_id, cash_desk_move_id, payment_event_id, manual_evidence
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                ON CONFLICT (source_ref) DO NOTHING RETURNING *
                """,
                observation.source_ref, terms.kind.value, terms.currency.value, terms.amount, terms.occurred_on,
                actor_id, refs[RecordedFactKind.CASH_SETTLEMENT], refs[RecordedFactKind.CASH_DESK_MOVE],
                refs[RecordedFactKind.PAYMENT_EVENT], observation.manual_evidence,
            )
            if row is None:
                row = await con.fetchrow("SELECT * FROM capital_direct_facts WHERE source_ref=$1", observation.source_ref)
            if row is None:
                raise DomainStateError("Не удалось прочитать подтверждение факта.")
            existing = _fact(row)
            if existing.observation.terms != terms or (
                source is None and existing.observation.manual_evidence != observation.manual_evidence
            ):
                raise DomainStateError("С этим идентификатором уже сохранён факт с другими данными.")
            if source is not None and source.kind is RecordedFactKind.PAYMENT_EVENT and existing.observation.recorded is None:
                row = await con.fetchrow(
                    "UPDATE capital_direct_facts SET payment_event_id=$2 WHERE source_ref=$1 RETURNING *",
                    observation.source_ref, source.id,
                )
                return _fact(row)
            return existing

    async def lock_fact(self, source_ref: str) -> CapitalDirectFact | None:
        async with self._connection() as con:
            if source_ref.startswith("usdt_tx:"):
                await lock_usdt_source(con, source_ref)
            row = await con.fetchrow("SELECT * FROM capital_direct_facts WHERE source_ref=$1 FOR UPDATE", source_ref)
        return _fact(row) if row is not None else None

    async def mark_review(self, fact: CapitalDirectFact, *, actor_id: int, reason: str) -> CapitalDirectFact:
        async with self._connection() as con:
            await con.execute(
                "UPDATE capital_direct_facts SET review_reason=$2, review_actor_tg_user_id=$3, review_at=NOW() "
                "WHERE source_ref=$1 AND review_reason IS NULL",
                fact.observation.source_ref, reason, actor_id,
            )
        return replace(fact, review_reason=fact.review_reason or reason)

    async def claim(self, source_ref: str, operation_id: UUID) -> bool:
        async with self._connection() as con:
            owner = await con.fetchval(
                """
                INSERT INTO capital_direct_fact_claims (fact_ref, operation_id)
                SELECT $1, $2 WHERE NOT EXISTS (SELECT 1 FROM capital_moves WHERE source_ref=$1)
                ON CONFLICT (fact_ref) DO NOTHING RETURNING operation_id
                """,
                source_ref, operation_id,
            )
            if owner is None:
                owner = await con.fetchval("SELECT operation_id FROM capital_direct_fact_claims WHERE fact_ref=$1", source_ref)
        return owner == operation_id
