from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID, uuid4

from db_asyncpg.ports.clients import ActiveClientWallet
from db_asyncpg.ports.ledger import WalletAccountSnapshot
from domain import DomainStateError
from services.unit_of_work import UnitOfWorkFactory, UnitOfWorkPort

from .access import require_active_wallet, require_operator, require_owner, require_preview_actor
from .models import CapitalActor, WalletBinding
from .transfer_models import (
    CAPITAL_PREVIEW_LIFETIME,
    CapitalFunds,
    CapitalTransferCommand,
    CapitalTransferKind,
    CapitalTransferPreview,
    CapitalTransferResult,
)


class CapitalWalletTransfers:
    def __init__(
        self, unit_of_work_factory: UnitOfWorkFactory, *, clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._unit_of_work = unit_of_work_factory
        self._now = clock or (lambda: datetime.now(UTC))

    async def preview(self, actor: CapitalActor, command: CapitalTransferCommand) -> CapitalTransferPreview:
        actor_id = require_operator(actor)
        async with self._unit_of_work() as unit:
            binding, wallet, account, funds = await self._read_state(unit, command)
            preview = CapitalTransferPreview(
                id=uuid4(), actor_id=actor_id, command=command, wallet_binding_version=binding.version,
                wallet=wallet, account=account, capital_before=funds.balance,
                expires_at=self._now() + CAPITAL_PREVIEW_LIFETIME, capital_reserved_before=funds.reserved,
            )
            preview.validate_balances()
            await unit.capital_transfers.save_preview(preview)
            await unit.commit()
            return preview

    async def confirm(self, actor: CapitalActor, *, preview_id: UUID) -> CapitalTransferResult:
        require_operator(actor)
        async with self._unit_of_work() as unit:
            stored = await unit.capital_transfers.lock_preview(preview_id)
            if stored is None:
                raise DomainStateError("Предпросмотр движения капитала не найден.")
            preview, posting = stored
            require_preview_actor(actor, preview.actor_id)
            if posting is not None:
                return CapitalTransferResult(preview, posting)

            command = preview.command
            expected = WalletBinding(command.owner_id, preview.wallet.client_id, preview.wallet_binding_version)
            _, wallet, account, funds = await self._read_state(unit, command, expected=expected)
            if self._now() >= preview.expires_at:
                raise DomainStateError("Срок предпросмотра истёк. Создайте новый.")
            expected_funds = CapitalFunds(preview.capital_before, preview.capital_reserved_before)
            if (wallet, account, funds) != (preview.wallet, preview.account, expected_funds):
                raise DomainStateError("Остатки или реквизиты изменились. Нужен новый предпросмотр.")
            preview.validate_balances()

            key = f"capital_transfer:{preview.id}"
            post = unit.transactions.withdraw if command.kind is CapitalTransferKind.DEPOSIT else unit.transactions.deposit
            transaction_id = await post(
                client_id=wallet.client_id, currency_code=command.currency.value, amount=command.amount,
                comment=command.comment, source="capital_transfer", idempotency_key=key,
            )
            posting = await unit.capital_transfers.complete(preview, wallet_transaction_id=transaction_id, idempotency_key=key)
            await unit.commit()
            return CapitalTransferResult(preview, posting)

    @staticmethod
    async def _read_state(
        unit: UnitOfWorkPort, command: CapitalTransferCommand, *, expected: WalletBinding | None = None,
    ) -> tuple[WalletBinding, ActiveClientWallet, WalletAccountSnapshot, CapitalFunds]:
        # Both directions lock the preview, owner, client and account in that order.
        lock = expected is not None
        owner = await require_owner(unit.capital_owners, command.owner_id, lock=lock)
        binding = owner.wallet_binding
        if expected is not None:
            expected.require_current(binding)
        if binding.client_id is None:
            raise DomainStateError("У вкладчика не привязан основной кошелёк.")
        wallet = await require_active_wallet(unit.clients, binding.client_id, lock=lock)
        currency = command.currency.value
        if await unit.capital_transfers.is_cash_account(wallet.client_id, currency):
            raise DomainStateError("Этот счёт учитывается как касса, а не как клиентский баланс.")
        account = await unit.transactions.get_active_account(wallet.client_id, currency, lock=lock)
        if account is None:
            raise DomainStateError(f"В основном кошельке нет активного счёта {currency}.")
        funds = await unit.capital_transfers.get_funds(command.owner_id, currency)
        return binding, wallet, account, funds
