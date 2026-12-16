from __future__ import annotations

from datetime import date
from uuid import UUID

import asyncpg

from domain import CurrencyCode, DomainStateError
from services.capital.payout_models import PayoutMonth, PayoutPreview
from services.capital.payout_posting_models import (
    FixedPayoutPosting,
    ProfitDistribution,
    ProfitSharePosting,
    ProfitShareSlot,
)

from .base import ConnectionBoundRepo


def _fixed(row: asyncpg.Record) -> FixedPayoutPosting:
    if row["preview_id"] is None:
        raise DomainStateError("В журнале уже есть выплата за этот период. Нужна ручная сверка.")
    return FixedPayoutPosting(row["id"], row["preview_id"], CurrencyCode(row["payout_currency_code"]),
                              row["paid"], row["wallet_transaction_id"])


def _share(row: asyncpg.Record) -> ProfitSharePosting:
    return ProfitSharePosting(ProfitShareSlot(row["slot"]), row["owner_id"], row["amount"], row["preview_id"],
                             row["wallet_transaction_id"], row["posted_at"])


class CapitalPayoutPostingsRepo(ConnectionBoundRepo):
    async def get_fixed(self, owner_id: int, period: date, currency: str) -> FixedPayoutPosting | None:
        async with self._connection() as con:
            row = await con.fetchrow(
                """
                SELECT id, preview_id, payout_currency_code, paid, wallet_transaction_id FROM capital_payouts
                WHERE owner_id=$1 AND period=$2 AND principal_currency_code=$3 AND kind='fixed_interest'
                """,
                owner_id, period, currency,
            )
        return _fixed(row) if row is not None else None

    async def record_fixed(
        self, preview: PayoutPreview, *, actor_id: int, transaction_id: int | None,
    ) -> FixedPayoutPosting:
        async with self._connection() as con:
            row = await con.fetchrow(
                """
                INSERT INTO capital_payouts (
                    owner_id, period, accrued, paid, kind, principal_currency_code, payout_currency_code,
                    preview_id, wallet_transaction_id, posted_by_tg_user_id, posted_at
                )
                SELECT owner_id, period, calculated_amount, approved_amount, kind, principal_currency_code,
                       payout_currency_code, id, $2, $3, NOW()
                FROM capital_payout_previews WHERE id=$1 AND approved_at IS NOT NULL AND superseded_at IS NULL
                RETURNING id, preview_id, payout_currency_code, paid, wallet_transaction_id
                """,
                preview.id, transaction_id, actor_id,
            )
        if row is None:
            raise DomainStateError("Для проведения нужен актуальный согласованный предпросмотр выплаты.")
        return _fixed(row)

    async def get_distribution(self, period: date) -> ProfitDistribution | None:
        async with self._connection() as con:
            distribution = await con.fetchrow("SELECT currency_code, total FROM capital_profit_distributions WHERE period=$1", period)
            if distribution is None:
                return None
            rows = await con.fetch("SELECT * FROM capital_profit_shares WHERE period=$1", period)
        shares = {share.slot: share for share in map(_share, rows)}
        return ProfitDistribution(PayoutMonth(period), CurrencyCode(distribution["currency_code"]),
                                  distribution["total"], shares[ProfitShareSlot.ODD], shares[ProfitShareSlot.OTHER])

    async def create_distribution(self, distribution: ProfitDistribution, *, preview_id: UUID) -> None:
        async with self._connection() as con:
            await con.execute(
                "INSERT INTO capital_profit_distributions (period, currency_code, total, initial_preview_id) VALUES ($1, $2, $3, $4)",
                distribution.month.start, distribution.currency.value, distribution.total, preview_id,
            )
            await con.executemany(
                "INSERT INTO capital_profit_shares (period, slot, owner_id, amount, preview_id) VALUES ($1, $2, $3, $4, $5)",
                [(distribution.month.start, share.slot.value, share.owner_id, share.amount, share.preview_id)
                 for share in (distribution.odd, distribution.other)],
            )

    async def record_share(
        self, period: date, share: ProfitSharePosting, *, actor_id: int, transaction_id: int | None,
    ) -> ProfitSharePosting:
        async with self._connection() as con:
            row = await con.fetchrow(
                """
                UPDATE capital_profit_shares SET owner_id=$3, preview_id=$4,
                    wallet_transaction_id=$5, posted_by_tg_user_id=$6, posted_at=NOW()
                WHERE period=$1 AND slot=$2 AND posted_at IS NULL RETURNING *
                """,
                period, share.slot.value, share.owner_id, share.preview_id, transaction_id, actor_id,
            )
        if row is None:
            raise DomainStateError("Доля уже проведена.")
        return _share(row)
