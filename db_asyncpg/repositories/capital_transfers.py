from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from db_asyncpg.ports.clients import ActiveClientWallet
from db_asyncpg.ports.ledger import WalletAccountSnapshot
from domain import CurrencyCode, DomainStateError
from services.capital.transfer_models import (
    CapitalFunds,
    CapitalTransferCommand,
    CapitalTransferKind,
    CapitalTransferPosting,
    CapitalTransferPreview,
)

from .base import ConnectionBoundRepo
from .cash_chat_registry import includes_cash_account


class CapitalTransfersRepo(ConnectionBoundRepo):
    async def get_funds(self, owner_id: int, currency_code: str) -> CapitalFunds:
        async with self._connection() as con:
            row = await con.fetchrow(
                """
                SELECT COALESCE((SELECT balance FROM capital_owner_balances
                                 WHERE owner_id=$1 AND currency_code=$2), 0) AS balance,
                       COALESCE((SELECT SUM(amount) FROM capital_direct_operations
                                 WHERE owner_id=$1 AND currency_code=$2 AND kind='withdrawal'
                                   AND state IN ('reserved', 'review')), 0) AS reserved
                """,
                owner_id, currency_code,
            )
        return CapitalFunds(Decimal(row["balance"]), Decimal(row["reserved"]))

    async def is_cash_account(self, client_id: int, currency_code: str) -> bool:
        async with self._connection() as con:
            return await includes_cash_account(con, client_ids=(client_id,), currency_code=currency_code)

    async def save_preview(self, preview: CapitalTransferPreview) -> None:
        command = preview.command
        async with self._connection() as con:
            await con.execute(
                """
                INSERT INTO capital_wallet_transfer_previews (
                    id, actor_tg_user_id, owner_id, wallet_binding_version, client_id, wallet_chat_id,
                    wallet_name, account_id, account_precision, currency_code, kind, amount,
                    manual_rub_rate, move_at, comment, wallet_before, capital_before, expires_at, capital_reserved_before
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19)
                """,
                preview.id, preview.actor_id, command.owner_id, preview.wallet_binding_version,
                preview.wallet.client_id, preview.wallet.chat_id, preview.wallet.name, preview.account.account_id,
                preview.account.precision, command.currency.value, command.kind.value, command.amount,
                command.manual_rub_rate, command.move_at, command.comment, preview.account.balance,
                preview.capital_before, preview.expires_at, preview.capital_reserved_before,
            )

    async def lock_preview(
        self, preview_id: UUID,
    ) -> tuple[CapitalTransferPreview, CapitalTransferPosting | None] | None:
        async with self._connection() as con:
            row = await con.fetchrow(
                "SELECT * FROM capital_wallet_transfer_previews WHERE id=$1 FOR UPDATE", preview_id,
            )
            if row is None:
                return None
            preview = CapitalTransferPreview(
                id=row["id"], actor_id=row["actor_tg_user_id"],
                command=CapitalTransferCommand(
                    owner_id=row["owner_id"], kind=CapitalTransferKind(row["kind"]),
                    currency=CurrencyCode(row["currency_code"]), amount=row["amount"],
                    move_at=row["move_at"], manual_rub_rate=row["manual_rub_rate"], comment=row["comment"],
                ),
                wallet_binding_version=row["wallet_binding_version"],
                wallet=ActiveClientWallet(row["client_id"], row["wallet_chat_id"], row["wallet_name"]),
                account=WalletAccountSnapshot(row["account_id"], row["account_precision"], row["wallet_before"]),
                capital_before=row["capital_before"], expires_at=row["expires_at"],
                capital_reserved_before=row["capital_reserved_before"],
            )
            movement_id = row["movement_id"]
            if movement_id is None:
                return preview, None
            # Use a fresh statement after the preview lock, which may have waited for a confirm.
            transaction_id = await con.fetchval(
                "SELECT wallet_transaction_id FROM capital_moves WHERE id=$1", movement_id,
            )
            if transaction_id is None:
                raise DomainStateError("Проведённое движение капитала не связано с кошельком.")
            return preview, CapitalTransferPosting(movement_id, transaction_id)

    async def complete(
        self, preview: CapitalTransferPreview, *, wallet_transaction_id: int, idempotency_key: str,
    ) -> CapitalTransferPosting:
        movement_id = await self.append_movement(
            preview.command, source_ref=f"wallet_transaction:{wallet_transaction_id}", idempotency_key=idempotency_key,
            wallet_transaction_id=wallet_transaction_id, actor_id=preview.actor_id,
        )
        async with self._connection() as con:
            changed = await con.fetchval(
                "UPDATE capital_wallet_transfer_previews SET movement_id=$2 "
                "WHERE id=$1 AND movement_id IS NULL RETURNING movement_id",
                preview.id, movement_id,
            )
        if changed is None:
            raise DomainStateError("Предпросмотр уже проведён или отсутствует.")
        return CapitalTransferPosting(movement_id, wallet_transaction_id)

    async def append_movement(
        self, command: CapitalTransferCommand, *, source_ref: str, idempotency_key: str,
        actor_id: int, wallet_transaction_id: int | None = None,
    ) -> int:
        async with self._connection() as con:
            movement_id = await con.fetchval(
                """
                INSERT INTO capital_moves (
                    owner_id, currency_code, kind, amount, move_at, comment, manual_rub_rate,
                    source_ref, idempotency_key, wallet_transaction_id, actor_tg_user_id, rub_valuation
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                ON CONFLICT (source_ref) DO NOTHING RETURNING id
                """,
                command.owner_id, command.currency.value, command.kind.value, command.capital_delta,
                command.move_at, command.comment, command.manual_rub_rate, source_ref,
                idempotency_key, wallet_transaction_id, actor_id, command.rub_valuation,
            )
        if movement_id is None:
            raise DomainStateError("Факт уже связан с движением капитала.")
        return int(movement_id)
