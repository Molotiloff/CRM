from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import TypeVar

import asyncpg

from domain import CurrencyCode, DomainStateError
from services.capital.models import (
    CapitalBalance,
    CapitalMovement,
    CapitalOwner,
    CapitalOwnerBalances,
    CapitalPayout,
    CapitalPayoutAdjustment,
    CapitalProfitShare,
    CapitalStatement,
    CapitalTurnover,
    CreateCapitalOwner,
    PayoutKind,
    StatementAccess,
    WalletBinding,
)

from .base import ConnectionBoundRepo

_OWNER_COLUMNS = "id, name, is_active, payout_kind, main_wallet_client_id, wallet_binding_version"
_T = TypeVar("_T")


def _owner(row: asyncpg.Record) -> CapitalOwner:
    payout_kind = row["payout_kind"]
    return CapitalOwner(
        owner_id=row["id"],
        name=row["name"],
        is_active=row["is_active"],
        payout_kind=PayoutKind(payout_kind) if payout_kind is not None else None,
        wallet_binding=WalletBinding(row["id"], row["main_wallet_client_id"], row["wallet_binding_version"]),
    )


class CapitalOwnersRepo(ConnectionBoundRepo):
    async def create_owner(self, command: CreateCapitalOwner) -> CapitalOwner | None:
        async with self._connection() as con:
            row = await con.fetchrow(
                f"""
                INSERT INTO capital_owners (name, payout_kind) VALUES ($1, $2)
                ON CONFLICT (name) DO NOTHING RETURNING {_OWNER_COLUMNS}
                """,
                command.name, command.payout_kind.value,
            )
        return _owner(row) if row is not None else None

    async def list_owners(self) -> tuple[CapitalOwner, ...]:
        async with self._connection() as con:
            rows = await con.fetch(
                f"""
                SELECT {_OWNER_COLUMNS} FROM capital_owners
                ORDER BY is_active DESC, LOWER(name), id
                """
            )
        return tuple(_owner(row) for row in rows)

    async def search_owners(self, name: str) -> tuple[CapitalOwner, ...]:
        async with self._connection() as con:
            rows = await con.fetch(
                f"""
                SELECT {_OWNER_COLUMNS} FROM capital_owners
                WHERE STRPOS(LOWER(name), LOWER($1)) > 0 OR STRPOS(LOWER($1), LOWER(name)) > 0
                ORDER BY (LOWER(name) = LOWER($1)) DESC, is_active DESC, LOWER(name), id
                """,
                name,
            )
        return tuple(_owner(row) for row in rows)

    async def get_owner(self, owner_id: int, *, lock: bool = False) -> CapitalOwner | None:
        async with self._connection() as con:
            row = await con.fetchrow(
                f"SELECT {_OWNER_COLUMNS} FROM capital_owners WHERE id=$1" + (" FOR UPDATE" if lock else ""),
                owner_id,
            )
        return _owner(row) if row is not None else None

    async def enable_fixed_interest(self, owner_id: int) -> None:
        async with self._connection() as con:
            updated_id = await con.fetchval(
                """
                UPDATE capital_owners SET payout_kind='fixed_interest'
                WHERE id=$1 AND is_active AND payout_kind IS NULL
                RETURNING id
                """,
                owner_id,
            )
        if updated_id is None:
            raise DomainStateError("Вид выплат изменился. Нужен новый предпросмотр.")

    async def change_wallet(self, expected: WalletBinding, *, client_id: int, actor_id: int) -> WalletBinding:
        async with self._connection() as con:
            version = await con.fetchval(
                """
                WITH updated AS (
                    UPDATE capital_owners
                    SET main_wallet_client_id=$4, wallet_binding_version=wallet_binding_version + 1
                    WHERE id=$1 AND wallet_binding_version=$2 AND main_wallet_client_id IS NOT DISTINCT FROM $3
                    RETURNING wallet_binding_version
                )
                INSERT INTO capital_wallet_binding_history (
                    owner_id, version, previous_client_id, client_id, changed_by_tg_user_id
                )
                SELECT $1, wallet_binding_version, $3, $4, $5 FROM updated
                RETURNING version
                """,
                expected.owner_id, expected.version, expected.client_id, client_id, actor_id,
            )
        if version is None:
            raise DomainStateError("Привязка основного кошелька изменилась. Нужен новый предпросмотр.")
        return WalletBinding(expected.owner_id, client_id, version)

    async def get_statement_access(self, owner_id: int) -> StatementAccess:
        async with self._connection() as con:
            row = await con.fetchrow(
                "SELECT telegram_user_id, version FROM capital_statement_access WHERE owner_id=$1",
                owner_id,
            )
        if row is None:
            return StatementAccess(owner_id, None, 0)
        return StatementAccess(owner_id, row["telegram_user_id"], row["version"])

    async def change_statement_access(
        self, current: StatementAccess, *, telegram_user_id: int | None, actor_id: int,
    ) -> StatementAccess:
        async with self._connection() as con:
            try:
                version = await con.fetchval(
                    """
                    INSERT INTO capital_statement_access (owner_id, telegram_user_id, version, confirmed_by_tg_user_id)
                    VALUES ($1, $2, $3 + 1::bigint, $4)
                    ON CONFLICT (owner_id) DO UPDATE
                    SET telegram_user_id=EXCLUDED.telegram_user_id, version=EXCLUDED.version,
                        confirmed_by_tg_user_id=EXCLUDED.confirmed_by_tg_user_id, confirmed_at=NOW()
                    WHERE capital_statement_access.version=$3
                    RETURNING version
                    """,
                    current.owner_id, telegram_user_id, current.version, actor_id,
                )
            except asyncpg.UniqueViolationError as exc:
                if exc.constraint_name != "uq_capital_statement_access_telegram_user_id":
                    raise
                raise DomainStateError("Этот Telegram user_id уже привязан к другой выписке.") from exc
        if version is None:
            raise DomainStateError("Доступ к выписке изменился. Нужен новый предпросмотр.")
        return StatementAccess(current.owner_id, telegram_user_id, version)


class CapitalStatementsRepo(ConnectionBoundRepo):
    async def get_owner_balances(self) -> tuple[CapitalOwnerBalances, ...]:
        async with self._connection() as con:
            rows = await con.fetch(
                """
                SELECT o.id AS owner_id, o.name, o.is_active, b.currency_code, b.balance
                FROM capital_owners o
                LEFT JOIN capital_owner_balances b ON b.owner_id=o.id
                ORDER BY o.is_active DESC, LOWER(o.name), o.id, b.currency_code
                """
            )
        owners = {row["owner_id"]: row for row in rows}
        balances = _by_owner(
            (row for row in rows if row["currency_code"] is not None),
            lambda row: CapitalBalance(CurrencyCode(row["currency_code"]), row["balance"]),
        )
        return tuple(
            CapitalOwnerBalances(
                owner_id=owner_id, name=row["name"], is_active=row["is_active"],
                balances=tuple(balances[owner_id]),
            )
            for owner_id, row in owners.items()
        )

    async def get_turnover(self, *, recent_limit: int) -> CapitalTurnover:
        return await self._read(
            "SELECT id, name FROM capital_owners WHERE is_active ORDER BY LOWER(name), id",
            recent_limit=recent_limit,
        )

    async def get_work_statement(self, owner_id: int) -> CapitalStatement | None:
        result = await self._read(
            "SELECT id, name FROM capital_owners WHERE id=$1 AND is_active", owner_id,
        )
        return next(iter(result.statements), None)

    async def get_personal_statement(self, telegram_user_id: int, *, owner_id: int | None) -> CapitalStatement | None:
        result = await self._read(
            """
            SELECT o.id, o.name
            FROM capital_statement_access s JOIN capital_owners o ON o.id=s.owner_id
            WHERE s.telegram_user_id=$1 AND o.is_active AND ($2::bigint IS NULL OR o.id=$2)
            """,
            telegram_user_id, owner_id,
        )
        return next(iter(result.statements), None)

    async def _read(
        self, owner_query: str, *owner_args: int | None, recent_limit: int | None = None,
    ) -> CapitalTurnover:
        async with self._connection() as con:
            async with con.transaction(isolation="repeatable_read", readonly=True):
                owners = await con.fetch(owner_query, *owner_args)
                if not owners:
                    return CapitalTurnover((), ())
                owner_ids = [row["id"] for row in owners]
                balances = await con.fetch(
                    """
                    SELECT owner_id, currency_code, SUM(balance) AS balance FROM capital_owner_balances
                    WHERE owner_id=ANY($1::bigint[])
                    GROUP BY GROUPING SETS ((owner_id, currency_code), (currency_code))
                    ORDER BY currency_code
                    """,
                    owner_ids,
                )
                movements = await con.fetch(
                    """
                    SELECT owner_id, id, currency_code, amount, move_at, kind, rub_rate, rub_valuation FROM capital_moves
                    WHERE owner_id=ANY($1::bigint[]) ORDER BY move_at DESC, id DESC LIMIT $2
                    """,
                    owner_ids, recent_limit,
                )
                payouts = await con.fetch(
                    """
                    SELECT owner_id, id, period, kind, principal_currency_code, payout_currency_code,
                           accrued, paid, wallet_transaction_id
                    FROM capital_payouts WHERE owner_id=ANY($1::bigint[]) ORDER BY period DESC, id DESC LIMIT $2
                    """,
                    owner_ids, recent_limit,
                )
                shares = await con.fetch(
                    """
                    SELECT s.owner_id, s.period, d.currency_code, s.amount, s.posted_at IS NOT NULL AS posted,
                           s.wallet_transaction_id, s.slot
                    FROM capital_profit_shares s JOIN capital_profit_distributions d ON d.period=s.period
                    WHERE s.owner_id=ANY($1::bigint[]) ORDER BY s.period DESC, s.slot LIMIT $2
                    """,
                    owner_ids, recent_limit,
                )
                adjustments = await con.fetch(
                    """
                    SELECT COALESCE(p.owner_id, s.owner_id) AS owner_id, c.posted_at::date AS posted_on,
                           c.currency_code, c.amount_delta,
                           c.original_transaction_id, c.wallet_transaction_id
                    FROM capital_payout_corrections c
                    LEFT JOIN capital_payouts p ON p.wallet_transaction_id=c.original_transaction_id
                    LEFT JOIN capital_profit_shares s ON s.wallet_transaction_id=c.original_transaction_id
                    WHERE c.posted_at IS NOT NULL AND COALESCE(p.owner_id, s.owner_id)=ANY($1::bigint[])
                    ORDER BY c.posted_at DESC, c.id LIMIT $2
                    """,
                    owner_ids, recent_limit,
                )

        owner_balances = _by_owner(balances, lambda row: CapitalBalance(CurrencyCode(row["currency_code"]), row["balance"]))
        owner_movements = _by_owner(movements, lambda row: CapitalMovement(
            row["id"], CurrencyCode(row["currency_code"]), row["amount"], row["move_at"],
            row["kind"], row["rub_rate"], row["rub_valuation"],
        ))
        owner_payouts = _by_owner(payouts, lambda row: CapitalPayout(
            row["id"], row["period"], row["kind"], CurrencyCode(row["principal_currency_code"]),
            CurrencyCode(row["payout_currency_code"]), row["accrued"], row["paid"], row["wallet_transaction_id"],
        ))
        owner_shares = _by_owner(shares, lambda row: CapitalProfitShare(
            row["period"], CurrencyCode(row["currency_code"]), row["amount"], row["posted"], row["wallet_transaction_id"], row["slot"],
        ))
        owner_adjustments = _by_owner(adjustments, lambda row: CapitalPayoutAdjustment(
            row["posted_on"], CurrencyCode(row["currency_code"]), row["amount_delta"],
            row["original_transaction_id"], row["wallet_transaction_id"],
        ))
        return CapitalTurnover(
            balances=tuple(owner_balances[None]),
            statements=tuple(
                CapitalStatement(
                    owner_id=owner["id"], name=owner["name"], balances=tuple(owner_balances[owner["id"]]),
                    movements=tuple(owner_movements[owner["id"]]), payouts=tuple(owner_payouts[owner["id"]]),
                    profit_shares=tuple(owner_shares[owner["id"]]), adjustments=tuple(owner_adjustments[owner["id"]]),
                )
                for owner in owners
            ),
        )


def _by_owner(
    rows: Iterable[asyncpg.Record], convert: Callable[[asyncpg.Record], _T],
) -> defaultdict[int | None, list[_T]]:
    grouped: defaultdict[int | None, list[_T]] = defaultdict(list)
    for row in rows:
        grouped[row["owner_id"]].append(convert(row))
    return grouped
