from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, localcontext
from typing import Any

from asyncpg import Connection
from asyncpg.exceptions import UniqueViolationError

from db_asyncpg.ports.ledger import WalletAccountSnapshot
from db_asyncpg.repositories.base import BaseRepo
from db_asyncpg.utils import SqlParams, quantize_amount, to_upper


class TransactionsRepo(BaseRepo):
    @staticmethod
    async def _read_active_account(
        con: Connection, client_id: int, currency_code: str, *, lock: bool,
    ) -> WalletAccountSnapshot | None:
        row = await con.fetchrow(
            """
            SELECT id, precision, balance FROM client_accounts
            WHERE client_id=$1 AND currency_code=$2 AND is_active=TRUE
            """ + (" FOR UPDATE" if lock else ""),
            client_id, to_upper(currency_code),
        )
        if row is None:
            return None
        precision = int(row["precision"]) if row["precision"] is not None else 2
        return WalletAccountSnapshot(row["id"], precision, Decimal(row["balance"]))

    async def get_active_account(
        self, client_id: int, currency_code: str, *, lock: bool = False,
    ) -> WalletAccountSnapshot | None:
        async with self._connection() as con:
            return await self._read_active_account(con, client_id, currency_code, lock=lock)

    async def _apply_delta(
        self,
        *,
        client_id: int,
        currency_code: str,
        amount: Decimal | str | int | float,
        group_id: int | None = None,
        actor_id: int | None = None,
        comment: str | None = None,
        source: str | None = None,
        txn_at: str | datetime | None = None,
        idempotency_key: str | None = None,
    ) -> int:
        code = to_upper(currency_code)
        async with self._connection() as con:
            try:
                async with con.transaction():
                    if idempotency_key:
                        exist = await con.fetchrow(
                            "SELECT id FROM transactions WHERE client_id=$1 AND idempotency_key=$2",
                            client_id, idempotency_key,
                        )
                        if exist:
                            return exist["id"]

                    acc = await self._read_active_account(con, client_id, code, lock=True)
                    if acc is None:
                        raise KeyError("account not found")

                    with localcontext(prec=40):
                        qamount = quantize_amount(amount, acc.precision)
                        new_balance = quantize_amount(acc.balance + qamount, acc.precision)

                    await con.execute(
                        "UPDATE client_accounts SET balance=$1 WHERE id=$2",
                        new_balance, acc.account_id,
                    )

                    txn_at_norm = self._normalize_dt(txn_at) if txn_at is not None else None

                    rec = await con.fetchrow(
                        """
                        INSERT INTO transactions
                          (client_id, account_id, txn_at, amount, balance_after,
                           group_id, actor_id, comment, source, idempotency_key)
                        VALUES ($1, $2, COALESCE($3::timestamptz, NOW()), $4, $5, $6, $7, $8, $9, $10)
                        RETURNING id
                        """,
                        client_id, acc.account_id, txn_at_norm, qamount, new_balance,
                        group_id, actor_id, comment, source, idempotency_key,
                    )
                    return rec["id"]
            except UniqueViolationError:
                # Nested transaction is a savepoint when this repository is UoW-bound,
                # so the outer operation remains usable after a concurrent duplicate.
                if not idempotency_key:
                    raise
                exist = await con.fetchrow(
                    "SELECT id FROM transactions WHERE client_id=$1 AND idempotency_key=$2",
                    client_id, idempotency_key,
                )
                if exist:
                    return exist["id"]
                raise

    async def deposit(self, **kwargs) -> int:
        return await self._apply_delta(**kwargs)

    async def withdraw(self, **kwargs) -> int:
        if "amount" in kwargs:
            kwargs = dict(kwargs)
            kwargs["amount"] = Decimal(str(kwargs["amount"])).copy_negate()
        return await self._apply_delta(**kwargs)

    async def get_transaction_by_idempotency_key(
        self,
        *,
        client_id: int,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        async with self._connection() as con:
            row = await con.fetchrow(
                """
                SELECT t.id, t.client_id, t.account_id, t.amount,
                       t.balance_after, t.txn_at, a.precision
                FROM transactions AS t
                JOIN client_accounts AS a ON a.id = t.account_id
                WHERE t.client_id = $1 AND t.idempotency_key = $2
                LIMIT 1
                """,
                client_id,
                idempotency_key,
            )
        return dict(row) if row else None

    async def history(
        self,
        account_id: int,
        *,
        limit: int = 50,
        since: str | datetime | None = None,
        until: str | datetime | None = None,
        cursor_txn_at: str | None = None,
        cursor_id: int | None = None,
    ) -> list[dict[str, Any]]:
        async with self._connection() as con:
            p = SqlParams()
            where = [f"account_id = {p.add(account_id)}"]

            if since is not None:
                where.append(f"txn_at >= {p.add(self._normalize_dt(since))}")
            if until is not None:
                where.append(f"txn_at <  {p.add(self._normalize_dt(until))}")
            if cursor_txn_at is not None and cursor_id is not None:
                where.append(
                    f"(txn_at, id) < ({p.add(cursor_txn_at)}::timestamptz, {p.add(cursor_id)})"
                )

            sql = f"""
                SELECT id, txn_at, amount, balance_after, group_id, actor_id, comment, source
                FROM transactions
                WHERE {' AND '.join(where)}
                ORDER BY txn_at DESC, id DESC
                LIMIT {p.add(limit)}
            """

            rows = await con.fetch(sql, *p.values)
            return [dict(r) for r in rows]

    async def export_transactions(
        self,
        *,
        client_id: int | None = None,
        since: datetime | date | str | None = None,
        until: datetime | date | str | None = None,
    ) -> list[dict[str, Any]]:
        since_dt = self._normalize_dt(since) if since is not None else None
        until_dt = self._normalize_dt(until) if until is not None else None

        async with self._connection() as con:
            p = SqlParams()
            where = ["TRUE"]
            if client_id is not None:
                where.append(f"t.client_id = {p.add(client_id)}")
            if since_dt is not None:
                where.append(f"t.txn_at >= {p.add(since_dt)}")
            if until_dt is not None:
                where.append(f"t.txn_at <  {p.add(until_dt)}")

            sql = f"""
                SELECT
                    t.id,
                    t.client_id,
                    c.name      AS client_name,
                    c.chat_id,
                    t.account_id,
                    a.currency_code,
                    t.txn_at,
                    t.amount,
                    t.balance_after,
                    t.group_id,
                    g.name      AS group_name,
                    t.actor_id,
                    ac.display_name AS actor_name,
                    t.comment,
                    t.source
                FROM transactions t
                JOIN clients         c  ON c.id = t.client_id
                JOIN client_accounts a  ON a.id = t.account_id
                LEFT JOIN txn_groups g  ON g.id = t.group_id
                LEFT JOIN actors     ac ON ac.id = t.actor_id
                WHERE {' AND '.join(where)}
                ORDER BY t.txn_at, t.id
            """
            rows = await con.fetch(sql, *p.values)
            return [dict(r) for r in rows]
