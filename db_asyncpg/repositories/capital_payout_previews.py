from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

import asyncpg

from domain import CurrencyCode, DomainStateError
from services.capital.payout_models import (
    ApprovedBy,
    EffectiveDay,
    InterestMovement,
    InterestPolicy,
    InterestRounding,
    InterestTerms,
    MonthlyRateUnit,
    PayoutMonth,
    PayoutPreview,
    PayoutPreviewKind,
    ProfitSplitSettings,
    SetInterestTerms,
)

from .base import ConnectionBoundRepo

_INTEREST_TERMS_COLUMNS = "id, effective_from, monthly_rate, rate_unit, payout_currency_code, approved_by_tg_user_id, approved_at"


def _interest_terms(row: asyncpg.Record) -> InterestTerms:
    return InterestTerms(
        row["id"], row["effective_from"], row["monthly_rate"], MonthlyRateUnit(row["rate_unit"]),
        CurrencyCode(row["payout_currency_code"]), ApprovedBy(row["approved_by_tg_user_id"], row["approved_at"]),
    )


class CapitalPayoutPreviewsRepo(ConnectionBoundRepo):
    async def get_interest_policy(self) -> InterestPolicy | None:
        async with self._connection() as con:
            row = await con.fetchrow("SELECT * FROM capital_interest_policy WHERE id=1 FOR SHARE")
        if row is None:
            return None
        return InterestPolicy(
            row["timezone"], row["day_start"], EffectiveDay(row["deposits_effective"]),
            EffectiveDay(row["withdrawals_effective"]), InterestRounding(row["rounding"]),
            ApprovedBy(row["approved_by_tg_user_id"], row["approved_at"]),
        )

    async def get_interest_terms(
        self, owner_id: int, currency_code: str, *, before: date | None = None,
    ) -> tuple[InterestTerms, ...]:
        async with self._connection() as con:
            rows = await con.fetch(
                f"""
                SELECT {_INTEREST_TERMS_COLUMNS} FROM capital_interest_terms
                WHERE owner_id=$1 AND principal_currency_code=$2 AND ($3::date IS NULL OR effective_from<$3)
                ORDER BY effective_from, id
                """,
                owner_id, currency_code, before,
            )
        return tuple(_interest_terms(row) for row in rows)

    async def add_interest_terms(self, command: SetInterestTerms, *, actor_id: int) -> InterestTerms:
        async with self._connection() as con:
            row = await con.fetchrow(
                f"""
                INSERT INTO capital_interest_terms (
                    owner_id, principal_currency_code, effective_from, monthly_rate, rate_unit,
                    payout_currency_code, approved_by_tg_user_id
                ) VALUES ($1, $2, $3, $4, 'monthly_percent', $5, $6)
                RETURNING {_INTEREST_TERMS_COLUMNS}
                """,
                command.owner_id, command.principal_currency.value, command.effective_from,
                command.monthly_percent, command.payout_currency.value, actor_id,
            )
        assert row is not None
        return _interest_terms(row)

    async def get_interest_movements(
        self, owner_id: int, currency_code: str, *, before: date,
    ) -> tuple[InterestMovement, ...]:
        async with self._connection() as con:
            rows = await con.fetch(
                "SELECT move_at, amount FROM capital_moves WHERE owner_id=$1 AND currency_code=$2 AND move_at<$3",
                owner_id, currency_code, before,
            )
        return tuple(InterestMovement(row["move_at"], row["amount"]) for row in rows)

    async def get_split_settings(self) -> ProfitSplitSettings | None:
        async with self._connection() as con:
            row = await con.fetchrow("SELECT * FROM capital_split_settings WHERE id=1 FOR SHARE")
        if row is None:
            return None
        return ProfitSplitSettings(
            row["odd_share_owner_id"], row["other_owner_id"], CurrencyCode(row["currency_code"]), row["precision"],
            ApprovedBy(row["approved_by_tg_user_id"], row["approved_at"]),
        )

    async def lock_split_period(self, period: date) -> None:
        async with self._connection() as con:
            await con.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"capital_profit_split:{period}")

    async def replace_preview(self, preview: PayoutPreview) -> None:
        principal_currency = preview.principal_currency.value if preview.principal_currency is not None else None
        async with self._connection() as con:
            await con.execute(
                """
                UPDATE capital_payout_previews SET superseded_at=clock_timestamp()
                WHERE kind=$1 AND period=$2 AND owner_id IS NOT DISTINCT FROM $3
                  AND principal_currency_code IS NOT DISTINCT FROM $4 AND superseded_at IS NULL
                """,
                preview.kind.value, preview.month.start, preview.owner_id, principal_currency,
            )
            await con.execute(
                """
                INSERT INTO capital_payout_previews (
                    id, kind, owner_id, period, principal_currency_code, payout_currency_code,
                    calculated_amount, approved_amount, manual_rub_rate, snapshot, actor_tg_user_id, expires_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11, $12)
                """,
                preview.id, preview.kind.value, preview.owner_id, preview.month.start, principal_currency,
                preview.payout_currency.value, preview.calculated_amount, preview.approved_amount,
                preview.manual_rub_rate, preview.snapshot, preview.actor_id, preview.expires_at,
            )

    async def get_preview(self, preview_id: UUID, *, lock: bool = False) -> PayoutPreview | None:
        async with self._connection() as con:
            row = await con.fetchrow(
                "SELECT * FROM capital_payout_previews WHERE id=$1" + (" FOR UPDATE" if lock else ""), preview_id,
            )
        if row is None:
            return None
        principal_currency = row["principal_currency_code"]
        return PayoutPreview(
            id=row["id"], kind=PayoutPreviewKind(row["kind"]), month=PayoutMonth(row["period"]),
            payout_currency=CurrencyCode(row["payout_currency_code"]), calculated_amount=row["calculated_amount"],
            approved_amount=row["approved_amount"], snapshot=row["snapshot"], actor_id=row["actor_tg_user_id"],
            expires_at=row["expires_at"], owner_id=row["owner_id"],
            principal_currency=CurrencyCode(principal_currency) if principal_currency is not None else None,
            manual_rub_rate=row["manual_rub_rate"], superseded_at=row["superseded_at"], approved_at=row["approved_at"],
        )

    async def approve(self, preview_id: UUID, *, at: datetime) -> datetime:
        async with self._connection() as con:
            value = await con.fetchval(
                "UPDATE capital_payout_previews SET approved_at=COALESCE(approved_at, $2) "
                "WHERE id=$1 AND superseded_at IS NULL RETURNING approved_at",
                preview_id, at,
            )
        if not isinstance(value, datetime):
            raise DomainStateError("Предпросмотр уже заменён. Нужен новый предпросмотр.")
        return value
