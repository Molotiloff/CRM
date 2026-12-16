from __future__ import annotations

from datetime import datetime

from domain import CurrencyCode
from services.capital.interest_expense_models import InterestExpenseEntry
from services.capital.payout_models import PayoutMonth

from .base import ConnectionBoundRepo


class CapitalInterestExpensesRepo(ConnectionBoundRepo):
    async def get_entries(self, *, since: datetime, before: datetime) -> tuple[InterestExpenseEntry, ...]:
        async with self._connection() as con:
            rows = await con.fetch(
                """
                WITH fixed_postings AS NOT MATERIALIZED (
                    SELECT p.owner_id, p.period, p.payout_currency_code AS currency_code,
                           CASE WHEN p.payout_currency_code='USDT' AND v.approved_at IS NOT NULL
                                THEN v.manual_rub_rate END AS manual_rub_rate,
                           t.id, t.txn_at, t.amount
                    FROM capital_payouts p
                    JOIN transactions t ON t.id=p.wallet_transaction_id
                    JOIN capital_payout_previews v ON v.id=p.preview_id
                    WHERE p.kind='fixed_interest'
                )
                SELECT id, owner_id, period, currency_code, manual_rub_rate, txn_at, amount,
                       NULL::bigint AS original_id, NULL::timestamptz AS original_posted_at
                FROM fixed_postings
                WHERE txn_at >= $1 AND txn_at < $2
                UNION ALL
                SELECT t.id, p.owner_id, p.period, p.currency_code, p.manual_rub_rate, t.txn_at, t.amount,
                       p.id AS original_id, p.txn_at AS original_posted_at
                FROM transactions t
                JOIN capital_payout_corrections c ON c.wallet_transaction_id=t.id
                JOIN fixed_postings p ON p.id=c.original_transaction_id
                WHERE t.txn_at >= $1 AND t.txn_at < $2
                ORDER BY txn_at DESC, id DESC
                """,
                since, before,
            )
        return tuple(
            InterestExpenseEntry(
                transaction_id=row["id"], owner_id=row["owner_id"], payout_month=PayoutMonth(row["period"]),
                posted_at=row["txn_at"], currency=CurrencyCode(row["currency_code"]), amount=row["amount"],
                manual_rub_rate=row["manual_rub_rate"], original_transaction_id=row["original_id"],
                original_posted_at=row["original_posted_at"],
            )
            for row in rows
        )
