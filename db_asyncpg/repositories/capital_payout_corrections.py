from __future__ import annotations

from datetime import datetime
from uuid import UUID

from domain import CurrencyCode, DomainStateError
from services.capital.payout_posting_models import (
    OriginalPayoutWallet,
    PayoutCorrectionCommand,
    PayoutCorrectionPreview,
)

from .base import ConnectionBoundRepo


class CapitalPayoutCorrectionsRepo(ConnectionBoundRepo):
    async def get_original_wallet(self, transaction_id: int) -> OriginalPayoutWallet | None:
        async with self._connection() as con:
            row = await con.fetchrow(
                """
                SELECT t.id, t.client_id, t.account_id, a.currency_code
                FROM transactions t JOIN client_accounts a ON a.id=t.account_id
                WHERE t.id=$1 AND t.amount>0 AND (
                    EXISTS (SELECT 1 FROM capital_payouts p WHERE p.wallet_transaction_id=t.id)
                    OR EXISTS (SELECT 1 FROM capital_profit_shares s WHERE s.wallet_transaction_id=t.id)
                )
                """,
                transaction_id,
            )
        if row is None:
            return None
        return OriginalPayoutWallet(row["id"], row["client_id"], row["account_id"], CurrencyCode(row["currency_code"]))

    async def save_preview(self, preview: PayoutCorrectionPreview) -> None:
        async with self._connection() as con:
            await con.execute(
                """
                INSERT INTO capital_payout_corrections (
                    id, original_transaction_id, actor_tg_user_id, client_id, account_id, chat_id, currency_code,
                    precision, amount_delta, balance_before, reason, expires_at
                ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
                """,
                preview.id, preview.wallet.transaction_id, preview.actor_id, preview.wallet.client_id, preview.wallet.account_id,
                preview.chat_id, preview.wallet.currency.value, preview.precision, preview.command.amount_delta,
                preview.balance_before, preview.command.reason, preview.expires_at,
            )

    async def lock_preview(self, preview_id: UUID) -> PayoutCorrectionPreview | None:
        async with self._connection() as con:
            row = await con.fetchrow("SELECT * FROM capital_payout_corrections WHERE id=$1 FOR UPDATE", preview_id)
        if row is None:
            return None
        return PayoutCorrectionPreview(
            id=row["id"], actor_id=row["actor_tg_user_id"], chat_id=row["chat_id"], precision=row["precision"],
            command=PayoutCorrectionCommand(original_transaction_id=row["original_transaction_id"],
                                            amount_delta=row["amount_delta"], reason=row["reason"]),
            wallet=OriginalPayoutWallet(row["original_transaction_id"], row["client_id"], row["account_id"],
                                        CurrencyCode(row["currency_code"])),
            balance_before=row["balance_before"], expires_at=row["expires_at"],
            wallet_transaction_id=row["wallet_transaction_id"], posted_at=row["posted_at"],
        )

    async def record(self, preview_id: UUID, *, transaction_id: int) -> datetime:
        async with self._connection() as con:
            posted_at = await con.fetchval(
                "UPDATE capital_payout_corrections SET wallet_transaction_id=$2, posted_at=NOW() "
                "WHERE id=$1 AND posted_at IS NULL RETURNING posted_at",
                preview_id, transaction_id,
            )
        if not isinstance(posted_at, datetime):
            raise DomainStateError("Корректировка уже проведена или отсутствует.")
        return posted_at
