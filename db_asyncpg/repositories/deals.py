from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from db_asyncpg.repositories.base import ConnectionBoundRepo
from db_asyncpg.repositories.transactions import TransactionsRepo
from domain import Deal, DealBody, DealEventPayload, DomainStateError, DomainValidationError
from services.crm.deal_service import (
    DealCreateCommand,
    DealListFilter,
    DealNotFoundError,
    DealStatusCommand,
    DealStatusConflictError,
    DealUpdateCommand,
)
from services.crm.referrer_reward import calculate_referrer_reward


class DealRepository(ConnectionBoundRepo):
    async def pay_referrer_spread(
        self, deal_id: int, *, actor_user_id: int, actor_tg_user_id: int | None,
        expected_amount: Decimal | None = None, expected_referrer_id: int | None = None,
    ) -> tuple[Deal, bool]:
        created = False
        async with self._connection() as con:
            async with con.transaction():
                row = await con.fetchrow("SELECT * FROM deals WHERE id=$1 FOR UPDATE", deal_id)
                if row is None:
                    raise DealNotFoundError(f"Deal {deal_id} was not found")
                body = json.loads(row["body"]) if isinstance(row["body"], str) else dict(row["body"])
                if row["status"] == "canceled":
                    raise DomainStateError("Нельзя выплатить спред по отменённой сделке")
                if row["source_kind"] != "exchange" or row["deal_type"] not in {"sale", "purchase"}:
                    raise DomainValidationError("Спред КТ доступен только для покупки и продажи")
                payment = body.get("referrer_spread_payment") or {}
                if payment.get("status") == "paid":
                    return await DealRepository(self._pool, connection=con)._require_deal(deal_id), False
                if payment.get("status") == "reversed":
                    raise DomainStateError("Спред этой сделки уже возвращён; создайте новую сделку")
                amount = calculate_referrer_reward(str(row["deal_type"]), body)
                if amount is None or amount <= 0:
                    raise DomainValidationError("Укажите КТ и положительный спред с суммой от 0,01 RUB")
                referrer_id = int(body["referrer_client_id"])
                if referrer_id == row["client_id"]:
                    raise DomainValidationError("Клиент и КТ должны быть разными чатами")
                if (expected_amount is not None and expected_amount != amount) or (
                    expected_referrer_id is not None and expected_referrer_id != referrer_id
                ):
                    raise DomainStateError("Сумма спреда или КТ изменились; обновите страницу и подтвердите заново")
                active = await con.fetchval("SELECT is_active FROM clients WHERE id=$1 FOR UPDATE", referrer_id)
                if not active:
                    raise DomainStateError("Клиент-КТ не найден или неактивен")
                account = await con.fetchrow(
                    "SELECT precision FROM client_accounts WHERE client_id=$1 AND currency_code='RUB' AND is_active FOR UPDATE",
                    referrer_id,
                )
                if account is None or int(account["precision"]) < 2:
                    raise DomainStateError("У КТ должен быть активный счёт RUB с точностью не менее 2")
                transaction_id = await TransactionsRepo(self._pool, connection=con).deposit(
                    client_id=referrer_id, currency_code="RUB", amount=amount,
                    source="crm",
                    comment=f"Спред КТ по сделке {row['deal_no']}",
                    idempotency_key=f"deal:{deal_id}:referrer_spread",
                )
                body["referrer_spread_payment"] = {
                    "status": "paid", "client_id": referrer_id, "amount_rub": str(amount),
                    "transaction_id": transaction_id, "actor_user_id": actor_user_id,
                    "actor_tg_user_id": actor_tg_user_id,
                    "paid_at": datetime.now(UTC).isoformat(),
                }
                await con.execute("UPDATE deals SET body=$2::jsonb WHERE id=$1", deal_id, json.dumps(body))
                created = True
        return await self._require_deal(deal_id), created

    async def get_by_exchange_request_id(self, request_id: str) -> Deal | None:
        async with self._connection() as con:
            deal_id = await con.fetchval(
                """SELECT id FROM deals WHERE source_kind='exchange'
                   AND exchange_client_req_id=$1 ORDER BY id DESC LIMIT 1 FOR UPDATE""",
                str(request_id),
            )
        return await self.get_deal(int(deal_id)) if deal_id is not None else None

    async def get_by_source_ref(self, source_ref: str) -> Deal | None:
        async with self._connection() as con:
            deal_id = await con.fetchval(
                "SELECT id FROM deals WHERE source='crm' AND source_kind='exchange' AND source_ref=$1",
                source_ref,
            )
        return await self.get_deal(int(deal_id)) if deal_id is not None else None

    async def get_by_table_req_id(self, table_req_id: str) -> Deal | None:
        async with self._connection() as con:
            deal_id = await con.fetchval(
                """SELECT d.id FROM deals d JOIN exchange_request_links erl
                   ON erl.client_req_id=d.exchange_client_req_id
                   WHERE erl.table_req_id=$1 AND d.source_kind='exchange'
                   ORDER BY d.id DESC LIMIT 1""",
                table_req_id,
            )
        return await self.get_deal(int(deal_id)) if deal_id is not None else None

    async def complete_exchange_after_table(
        self, table_req_id: str, *, actor_user_id: int | None
    ) -> Deal | None:
        async with self._connection() as con:
            async with con.transaction():
                row = await con.fetchrow(
                    """SELECT d.id, d.status, d.deal_type, d.source, erl.is_table_done
                       FROM deals d JOIN exchange_request_links erl
                         ON erl.client_req_id=d.exchange_client_req_id
                       WHERE erl.table_req_id=$1 AND d.source_kind='exchange'
                       ORDER BY d.id DESC LIMIT 1 FOR UPDATE OF d""",
                    table_req_id,
                )
                if row is None:
                    return None
                if not row["is_table_done"]:
                    raise DomainStateError("Заявка ещё не занесена в таблицу")
                if row["deal_type"] not in {"sale", "purchase", "conversion"}:
                    return None
                if row["status"] not in {"new", "done"}:
                    raise DomainStateError("Сделка уже перешла в другой статус")
                if row["status"] == "new":
                    await con.execute(
                        "UPDATE deals SET status='done', updated_at=NOW() WHERE id=$1",
                        row["id"],
                    )
                    status_event_id = await con.fetchval(
                        """INSERT INTO deal_status_events
                           (deal_id, old_status, new_status, actor_user_id, payload)
                           VALUES ($1, 'new', 'done', $2,
                                   '{"reason":"written_to_sheets"}'::jsonb)
                           RETURNING id""",
                        row["id"], actor_user_id,
                    )
                    if row["source"] in {"tg_bot", "crm"}:
                        await con.execute(
                            """INSERT INTO tg_outbox (kind, payload, dedup_key)
                               VALUES ('deal_status_changed', $1::jsonb, $2)
                               ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO NOTHING""",
                            json.dumps({
                                "dealId": int(row["id"]),
                                "statusEventId": int(status_event_id),
                                "oldStatus": "new",
                                "newStatus": "done",
                                "eventPayload": {"reason": "written_to_sheets"},
                            }),
                            f"deal:{row['id']}:status_event:{status_event_id}",
                        )
        return await self.get_deal(int(row["id"]))

    async def list_deals(self, filters: DealListFilter) -> list[Deal]:
        async with self._connection() as con:
            rows = await con.fetch(
                f"""
                {_DEAL_SELECT}
                WHERE ($1::text[] IS NULL OR d.status = ANY($1::text[]))
                  AND ($2::text IS NULL OR LOWER(d.city) = LOWER($2))
                  AND ($3::text IS NULL OR d.deal_type = $3)
                  AND ($4::bigint IS NULL OR d.client_id = $4)
                  AND ($5::date IS NULL OR d.deal_at >= $5)
                  AND ($6::date IS NULL OR d.deal_at <= $6)
                ORDER BY d.updated_at DESC, d.id DESC
                LIMIT $7 OFFSET $8
                """,
                [str(item) for item in filters.statuses] or None,
                _clean(str(filters.city)) if filters.city is not None else None,
                str(filters.deal_type) if filters.deal_type is not None else None,
                filters.client_id,
                filters.date_from,
                filters.date_to,
                filters.limit,
                filters.offset,
            )
        return [Deal.from_record(_normalize_deal_row(dict(row))) for row in rows]

    async def get_deal(self, deal_id: int) -> Deal | None:
        async with self._connection() as con:
            if self._bound_connection is not None:
                await con.fetchval("SELECT id FROM deals WHERE id=$1 FOR UPDATE", deal_id)
            row = await con.fetchrow(f"{_DEAL_SELECT} WHERE d.id = $1", deal_id)
            if row is None:
                return None
            deal = _normalize_deal_row(dict(row))
            deal["legs"] = [
                dict(item)
                for item in await con.fetch(
                    """
                    SELECT id, direction, currency_code, amount, rate, status
                    FROM deal_legs WHERE deal_id = $1 ORDER BY id
                    """,
                    deal_id,
                )
            ]
            deal["status_events"] = [
                _normalize_status_event(dict(item))
                for item in await con.fetch(
                    """
                    SELECT e.id, e.old_status, e.new_status, e.payload, e.created_at,
                           COALESCE(u.display_name, 'System') AS actor_name
                    FROM deal_status_events e
                    LEFT JOIN users u ON u.id = e.actor_user_id
                    WHERE e.deal_id = $1 ORDER BY e.id
                    """,
                    deal_id,
                )
            ]
        return Deal.from_record(deal)

    async def create_deal(self, command: DealCreateCommand) -> Deal:
        deal_id, _ = await self._insert_deal(command, idempotent=False)
        return await self._require_deal(deal_id)

    async def create_deal_idempotent(
        self, command: DealCreateCommand
    ) -> tuple[Deal, bool]:
        if not command.source_kind or not command.source_ref:
            raise DomainValidationError("source_kind and source_ref are required")
        deal_id, created = await self._insert_deal(command, idempotent=True)
        return await self._require_deal(deal_id), created

    async def _insert_deal(
        self, command: DealCreateCommand, *, idempotent: bool
    ) -> tuple[int, bool]:
        async with self._connection() as con:
            async with con.transaction():
                conflict_clause = (
                    "ON CONFLICT (source, source_kind, source_ref) "
                    "WHERE source_ref IS NOT NULL DO NOTHING"
                    if idempotent
                    else ""
                )
                deal_id = await con.fetchval(
                    f"""
                    INSERT INTO deals (
                        deal_type, city, client_id, counterparty_id, created_by, source,
                        comment, tronscan_url, body, profit, deal_at, exchange_client_req_id,
                        source_kind, source_ref
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10,
                            COALESCE($11, CURRENT_DATE), $12, $13, $14)
                    {conflict_clause}
                    RETURNING id
                    """,
                    command.deal_type,
                    str(command.city),
                    command.client_id,
                    command.counterparty_id,
                    command.actor_user_id,
                    command.source,
                    command.comment,
                    command.tronscan_url,
                    json.dumps(command.body.to_dict() if isinstance(command.body, DealBody) else dict(command.body)),
                    command.profit,
                    command.deal_at,
                    command.exchange_client_req_id,
                    command.source_kind,
                    command.source_ref,
                )
                created = deal_id is not None
                if deal_id is None:
                    deal_id = await con.fetchval(
                        """
                        SELECT id FROM deals
                        WHERE source = $1 AND source_kind = $2 AND source_ref = $3
                        """,
                        command.source,
                        command.source_kind,
                        command.source_ref,
                    )
                    if deal_id is None:
                        raise DomainStateError(
                            "Idempotent deal could not be read after conflict"
                        )
                    return int(deal_id), False
                await con.execute(
                    """
                    INSERT INTO deal_status_events (deal_id, old_status, new_status, actor_user_id)
                    VALUES ($1, NULL, 'new', $2)
                    """,
                    deal_id,
                    command.actor_user_id,
                )
        return int(deal_id), created

    async def _require_deal(self, deal_id: int) -> Deal:
        deal = await self.get_deal(deal_id)
        if deal is None:
            raise DomainStateError("Created deal could not be read back")
        return deal

    async def update_deal(
        self, deal_id: int, command: DealUpdateCommand
    ) -> Deal | None:
        changes = command.to_changes()
        if not changes:
            return await self.get_deal(deal_id)
        columns = {
            "city": "city",
            "client_id": "client_id",
            "counterparty_id": "counterparty_id",
            "comment": "comment",
            "tronscan_url": "tronscan_url",
            "body": "body",
            "profit": "profit",
            "deal_at": "deal_at",
        }
        assignments: list[str] = []
        values: list[Any] = []
        for field, value in changes.items():
            column = columns[field]
            values.append(json.dumps(value) if field == "body" else value)
            cast = "::jsonb" if field == "body" else ""
            assignments.append(f"{column} = ${len(values)}{cast}")
        values.append(deal_id)
        async with self._connection() as con:
            async with con.transaction():
                current_body = await con.fetchval("SELECT body FROM deals WHERE id=$1 FOR UPDATE", deal_id)
                if current_body is not None:
                    body = json.loads(current_body) if isinstance(current_body, str) else dict(current_body)
                    if (body.get("referrer_spread_payment") or {}).get("status") == "paid" and (
                        {"body", "client_id", "counterparty_id"} & changes.keys()
                    ):
                        raise DomainStateError("Нельзя менять параметры сделки после выплаты спреда КТ; отмените сделку")
                updated = await con.fetchrow(
                    f"UPDATE deals SET {', '.join(assignments)} "
                    f"WHERE id = ${len(values)} RETURNING id, source, source_kind, status",
                    *values,
                )
                if updated is not None and (
                    updated["source"] == "tg_bot" or (
                        updated["source"] == "crm" and updated["source_kind"] in {"cash", "exchange"}
                    )
                ):
                    await con.execute(
                        """
                        INSERT INTO tg_outbox (kind, payload)
                        VALUES (
                            'deal_source_updated',
                            jsonb_build_object(
                                'dealId', $1::bigint,
                                'status', $2::text
                            )
                        )
                        """,
                        int(updated["id"]),
                        str(updated["status"]),
                    )
        return await self.get_deal(deal_id) if updated is not None else None

    async def change_status(
        self,
        deal_id: int,
        command: DealStatusCommand,
    ) -> tuple[Deal, bool] | None:
        new_status = str(command.status)
        expected_old_status = (
            str(command.expected_old_status)
            if command.expected_old_status is not None
            else None
        )
        payload = command.payload.to_dict() if isinstance(command.payload, DealEventPayload) else dict(command.payload)
        body_patch = command.body_patch.to_dict() if isinstance(command.body_patch, DealBody) else dict(command.body_patch)
        async with self._connection() as con:
            async with con.transaction():
                row = await con.fetchrow(
                    "SELECT status, source, source_kind, body, deal_no FROM deals WHERE id = $1 FOR UPDATE", deal_id
                )
                if row is None:
                    return None
                old_status = str(row["status"])
                if expected_old_status is not None and old_status != expected_old_status:
                    raise DealStatusConflictError(
                        f"Deal status changed concurrently: expected {expected_old_status}, got {old_status}"
                    )
                changed = old_status != new_status
                if changed:
                    if new_status == "canceled":
                        body = json.loads(row["body"]) if isinstance(row["body"], str) else dict(row["body"])
                        payment = body.get("referrer_spread_payment") or {}
                        if payment.get("status") == "paid":
                            reversal_id = await TransactionsRepo(self._pool, connection=con).withdraw(
                                client_id=int(payment["client_id"]), currency_code="RUB",
                                amount=Decimal(payment["amount_rub"]), source="crm",
                                comment=f"Возврат спреда КТ при отмене сделки {row['deal_no']}",
                                idempotency_key=f"deal:{deal_id}:referrer_spread:reversal",
                            )
                            body_patch["referrer_spread_payment"] = {
                                **payment, "status": "reversed", "reversal_transaction_id": reversal_id,
                                "reversed_at": datetime.now(UTC).isoformat(),
                            }
                    if command.payment_watch_id is not None:
                        bound = await con.execute(
                            """
                            UPDATE payment_watches
                            SET deal_id = $1
                            WHERE id = $2 AND (deal_id IS NULL OR deal_id = $1)
                            """,
                            deal_id,
                            command.payment_watch_id,
                        )
                        if bound.endswith(" 0"):
                            raise DealStatusConflictError(
                                "Payment watch "
                                f"{command.payment_watch_id} is already linked to another deal"
                            )
                    await con.execute(
                        """
                        UPDATE deals
                        SET status = $2,
                            body = body || $3::jsonb,
                            tronscan_url = COALESCE($4, tronscan_url)
                        WHERE id = $1
                        """,
                        deal_id,
                        new_status,
                        json.dumps(body_patch),
                        command.tronscan_url,
                    )
                    status_event_id = await con.fetchval(
                        """
                        INSERT INTO deal_status_events (
                            deal_id, old_status, new_status, actor_user_id, payload
                        ) VALUES ($1, $2, $3, $4, $5::jsonb)
                        RETURNING id
                        """,
                        deal_id,
                        old_status,
                        new_status,
                        command.actor_user_id,
                        json.dumps(payload),
                    )
                    if row["source"] == "tg_bot" or (
                        row["source"] == "crm" and row["source_kind"] in {"exchange", "cash"}
                    ):
                        outbox_payload = {
                            "dealId": deal_id,
                            "statusEventId": int(status_event_id),
                            "oldStatus": old_status,
                            "newStatus": new_status,
                            "eventPayload": payload,
                        }
                        await con.execute(
                            """
                            INSERT INTO tg_outbox (kind, payload, dedup_key)
                            VALUES ('deal_status_changed', $1::jsonb, $2)
                            ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO NOTHING
                            """,
                            json.dumps(outbox_payload),
                            f"deal:{deal_id}:status_event:{status_event_id}",
                        )
        deal = await self.get_deal(deal_id)
        return (deal, changed) if deal is not None else None


_DEAL_SELECT = """
SELECT d.*, c.name AS client_name, c.chat_id AS client_chat_id,
       cp.name AS counterparty_name,
       cp.default_fee_percent AS counterparty_percent,
       COALESCE(u.display_name, 'System') AS created_by_name,
       pw.id AS payment_watch_id, pw.status AS payment_watch_status,
       corrected_from.original_deal_id AS corrected_from_deal_id,
       corrected_to.replacement_deal_id AS corrected_to_deal_id,
       COALESCE(corrected_from.reason, corrected_to.reason) AS correction_reason,
       correction_actor.display_name AS correction_actor_name
FROM deals d
LEFT JOIN clients c ON c.id = d.client_id
LEFT JOIN counterparties cp ON cp.id = d.counterparty_id
LEFT JOIN users u ON u.id = d.created_by
LEFT JOIN best_change_deal_corrections corrected_from
  ON corrected_from.replacement_deal_id = d.id
LEFT JOIN best_change_deal_corrections corrected_to
  ON corrected_to.original_deal_id = d.id
LEFT JOIN users correction_actor
  ON correction_actor.id = COALESCE(
      corrected_from.actor_user_id,
      corrected_to.actor_user_id
  )
LEFT JOIN LATERAL (
    SELECT id, status
    FROM payment_watches
    WHERE deal_id = d.id
    ORDER BY created_at DESC, id DESC
    LIMIT 1
) pw ON TRUE
"""


def _clean(value: str | None) -> str | None:
    cleaned = (value or "").strip()
    return cleaned or None


def _normalize_deal_row(row: dict[str, Any]) -> dict[str, Any]:
    if isinstance(row.get("body"), str):
        row["body"] = json.loads(row["body"])
    return row


def _normalize_status_event(row: dict[str, Any]) -> dict[str, Any]:
    if isinstance(row.get("payload"), str):
        row["payload"] = json.loads(row["payload"])
    return row
