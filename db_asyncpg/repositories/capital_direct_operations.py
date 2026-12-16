from __future__ import annotations

from uuid import UUID

from domain import CurrencyCode
from services.capital.direct_models import DirectCapitalOperation, DirectCapitalState
from services.capital.transfer_models import (
    CapitalFunds,
    CapitalTransferCommand,
    CapitalTransferKind,
)

from .base import ConnectionBoundRepo


class CapitalDirectOperationsRepo(ConnectionBoundRepo):
    async def save_preview(self, operation: DirectCapitalOperation) -> None:
        command = operation.command
        async with self._connection() as con:
            await con.execute(
                """
                INSERT INTO capital_direct_operations (
                    id, owner_id, actor_tg_user_id, kind, currency_code, amount, manual_rub_rate,
                    move_at, comment, capital_before, reserved_before, expires_at, fact_ref
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
                """,
                operation.id, command.owner_id, operation.actor_id, command.kind.value, command.currency.value,
                command.amount, command.manual_rub_rate, command.move_at, command.comment,
                operation.funds.balance, operation.funds.reserved, operation.expires_at, operation.fact_ref,
            )

    async def lock_operation(self, operation_id: UUID) -> DirectCapitalOperation | None:
        async with self._connection() as con:
            row = await con.fetchrow("SELECT * FROM capital_direct_operations WHERE id=$1 FOR UPDATE", operation_id)
            if row is None:
                return None
            reason = await con.fetchval(
                "SELECT reason FROM capital_direct_operation_events WHERE operation_id=$1 ORDER BY id DESC LIMIT 1",
                operation_id,
            )
        return DirectCapitalOperation(
            id=row["id"], actor_id=row["actor_tg_user_id"],
            command=CapitalTransferCommand(
                owner_id=row["owner_id"], kind=CapitalTransferKind(row["kind"]),
                currency=CurrencyCode(row["currency_code"]), amount=row["amount"],
                move_at=row["move_at"], manual_rub_rate=row["manual_rub_rate"], comment=row["comment"],
            ),
            funds=CapitalFunds(row["capital_before"], row["reserved_before"]), expires_at=row["expires_at"],
            state=DirectCapitalState(row["state"]), fact_ref=row["fact_ref"], movement_id=row["movement_id"], reason=reason,
        )

    async def record_transition(self, operation: DirectCapitalOperation, *, actor_id: int) -> None:
        async with self._connection() as con:
            await con.execute(
                """
                WITH changed AS (
                    UPDATE capital_direct_operations SET state=$2, fact_ref=$3, movement_id=$4
                    WHERE id=$1 RETURNING id
                )
                INSERT INTO capital_direct_operation_events (operation_id, state, fact_ref, actor_tg_user_id, reason)
                SELECT id, $2, $3, $5, $6 FROM changed
                """,
                operation.id, operation.state.value, operation.fact_ref, operation.movement_id, actor_id, operation.reason,
            )
