from __future__ import annotations

from decimal import Decimal

from db_asyncpg.utils import quantize_amount
from domain import DomainStateError
from services.accounting.cash_vault import (
    CashVaultCommand,
    CashVaultDirection,
    CashVaultTransfer,
)

from .base import ConnectionBoundRepo
from .transactions import TransactionsRepo

_ACTIVE_EKB_CASH = """
    FROM cash_chat_registry cash
    JOIN clients c ON c.id = cash.client_id AND c.chat_id = cash.chat_id
    WHERE cash.chat_id = $1 AND cash.is_active AND c.is_active
      AND LOWER(BTRIM(cash.city)) = 'екб'
      AND cash.cash_currency_codes IS NULL
"""

_LATEST_BALANCE = """
    SELECT vault_balance_after FROM cash_vault_transfers
    WHERE cash_registry_id = {registry_id} ORDER BY id DESC LIMIT 1
"""


class CashVaultRepo(ConnectionBoundRepo):
    async def balance(self, chat_id: int) -> Decimal | None:
        latest = _LATEST_BALANCE.format(registry_id="cash.id")
        async with self._connection() as con:
            return await con.fetchval(f"SELECT COALESCE(({latest}), 0) {_ACTIVE_EKB_CASH}", chat_id)

    async def transfer(self, command: CashVaultCommand) -> CashVaultTransfer:
        async with self._connection() as con, con.transaction():
            # Serialize vault moves for this location, including the first one.
            cash = await con.fetchrow(
                f"SELECT cash.id, cash.client_id {_ACTIVE_EKB_CASH} FOR NO KEY UPDATE OF cash",
                command.chat_id,
            )
            if cash is None:
                raise DomainStateError("Не найдена активная касса Екатеринбурга.")

            existing = await con.fetchrow(
                """
                SELECT m.direction, m.amount, m.actor_tg_user_id, m.photo_file_id,
                       m.vault_balance_after, t.balance_after AS cash_balance_after
                FROM cash_vault_transfers m JOIN transactions t ON t.id = m.cash_transaction_id
                WHERE m.chat_id = $1 AND m.message_id = $2
                """,
                command.chat_id,
                command.message_id,
            )
            if existing is not None:
                if (
                    existing["direction"] != command.direction
                    or existing["amount"] != command.amount
                    or existing["actor_tg_user_id"] != command.actor_tg_user_id
                    or existing["photo_file_id"] != command.photo_file_id
                ):
                    raise DomainStateError("По этому сообщению уже проводилось другое перемещение.")
                return CashVaultTransfer(
                    existing["cash_balance_after"], existing["vault_balance_after"], repeated=True
                )

            # This is the same account and row lock used by normal cash postings.
            account = await con.fetchrow(
                """
                SELECT balance, precision FROM client_accounts
                WHERE client_id = $1 AND currency_code = 'RUB' AND is_active
                FOR UPDATE
                """,
                cash["client_id"],
            )
            if account is None:
                raise DomainStateError("В кассе нет активного счёта RUB.")
            if quantize_amount(command.amount, account["precision"]) != command.amount:
                raise DomainStateError("Сумма превышает точность рублёвого счёта кассы.")

            balance = await con.fetchval(
                _LATEST_BALANCE.format(registry_id="$1"), cash["id"]
            )
            vault_balance = balance if balance is not None else Decimal(0)
            to_vault = command.direction is CashVaultDirection.TO_VAULT
            if to_vault and command.amount > account["balance"]:
                raise DomainStateError("Недостаточно рублей в кассе.")
            if not to_vault and command.amount > vault_balance:
                raise DomainStateError("Недостаточно рублей в хранилище.")
            vault_after = vault_balance + command.amount if to_vault else vault_balance - command.amount

            transactions = TransactionsRepo(self._pool, connection=con)
            post = transactions.withdraw if to_vault else transactions.deposit
            transaction_id = await post(
                client_id=cash["client_id"],
                currency_code="RUB",
                amount=command.amount,
                source="cash_vault",
                comment="Касса → Хранилище" if to_vault else "Хранилище → Касса",
                idempotency_key=f"cash_vault:{command.chat_id}:{command.message_id}",
            )
            await con.execute(
                """
                INSERT INTO cash_vault_transfers(
                    cash_registry_id, chat_id, message_id, actor_tg_user_id,
                    direction, amount, vault_balance_after, cash_transaction_id, photo_file_id
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                cash["id"], command.chat_id, command.message_id, command.actor_tg_user_id,
                command.direction, command.amount, vault_after, transaction_id, command.photo_file_id,
            )
            cash_after = await con.fetchval(
                "SELECT balance_after FROM transactions WHERE id = $1", transaction_id
            )
            return CashVaultTransfer(cash_after, vault_after)
