from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

from db_asyncpg.ports.ledger import WalletAccountSnapshot
from domain import DomainStateError
from services.unit_of_work import UnitOfWorkFactory, UnitOfWorkPort

from .access import require_active_wallet, require_operator, require_preview_actor
from .models import CapitalActor
from .payout_posting_models import (
    OriginalPayoutWallet,
    PayoutCorrectionCommand,
    PayoutCorrectionPreview,
    wallet_balance_after,
)
from .transfer_models import CAPITAL_PREVIEW_LIFETIME


class CapitalPayoutCorrections:
    def __init__(self, unit_of_work_factory: UnitOfWorkFactory, *, clock: Callable[[], datetime] | None = None) -> None:
        self._unit_of_work = unit_of_work_factory
        self._now = clock or (lambda: datetime.now(UTC))

    async def preview(self, actor: CapitalActor, command: PayoutCorrectionCommand) -> PayoutCorrectionPreview:
        actor_id = require_operator(actor)
        async with self._unit_of_work() as unit:
            repository = unit.capital_payout_corrections
            wallet = await repository.get_original_wallet(command.original_transaction_id)
            if wallet is None:
                raise DomainStateError("Исходное зачисление выплаты не найдено.")
            chat_id, account = await _read_account(unit, wallet)
            wallet_balance_after(account.balance, command.amount_delta, account.precision)
            preview = PayoutCorrectionPreview(
                id=uuid4(), command=replace(command, reason=command.reason.strip()), wallet=wallet,
                chat_id=chat_id, precision=account.precision, balance_before=account.balance,
                actor_id=actor_id, expires_at=self._now() + CAPITAL_PREVIEW_LIFETIME,
            )
            await repository.save_preview(preview)
            await unit.commit()
            return preview

    async def confirm(self, actor: CapitalActor, *, preview_id: UUID) -> PayoutCorrectionPreview:
        require_operator(actor)
        async with self._unit_of_work() as unit:
            repository = unit.capital_payout_corrections
            preview = await repository.lock_preview(preview_id)
            if preview is None:
                raise DomainStateError("Предпросмотр корректировки не найден.")
            require_preview_actor(actor, preview.actor_id)
            if preview.posted_at is not None:
                return preview
            if self._now() >= preview.expires_at:
                raise DomainStateError("Срок предпросмотра истёк. Создайте новый.")

            chat_id, account = await _read_account(unit, preview.wallet)
            if (chat_id, account.precision, account.balance) != (preview.chat_id, preview.precision, preview.balance_before):
                raise DomainStateError("Реквизиты или остаток кошелька изменились. Нужен новый предпросмотр.")
            delta = preview.command.amount_delta
            wallet_balance_after(account.balance, delta, account.precision)
            apply = unit.transactions.deposit if delta > 0 else unit.transactions.withdraw
            transaction_id = await apply(
                client_id=preview.wallet.client_id, currency_code=preview.wallet.currency.value,
                amount=delta.copy_abs(), source="capital_payout_correction",
                comment=f"Корректировка зачисления №{preview.wallet.transaction_id}. {preview.command.reason}",
                idempotency_key=f"capital_payout_correction:{preview.id}",
            )
            posted_at = await repository.record(preview_id, transaction_id=transaction_id)
            await unit.commit()
            return replace(preview, wallet_transaction_id=transaction_id, posted_at=posted_at)


async def _read_account(unit: UnitOfWorkPort, wallet: OriginalPayoutWallet) -> tuple[int, WalletAccountSnapshot]:
    client = await require_active_wallet(unit.clients, wallet.client_id, lock=True)
    currency = wallet.currency.value
    if await unit.capital_transfers.is_cash_account(wallet.client_id, currency):
        raise DomainStateError("Этот счёт учитывается как касса, а не как клиентский баланс.")
    account = await unit.transactions.get_active_account(wallet.client_id, currency, lock=True)
    if account is None or account.account_id != wallet.account_id:
        raise DomainStateError("Исходный счёт выплаты недоступен.")
    return client.chat_id, account
