from __future__ import annotations

from domain import DomainStateError, DomainValidationError
from services.unit_of_work import UnitOfWorkFactory

from .access import require_active_wallet, require_operator, require_owner, require_preview_actor
from .models import (
    CapitalActor,
    StatementAccess,
    StatementAccessPreview,
    WalletBinding,
    WalletBindingPreview,
)


class CapitalWalletBindings:
    def __init__(self, unit_of_work_factory: UnitOfWorkFactory) -> None:
        self._unit_of_work = unit_of_work_factory

    async def preview(
        self, actor: CapitalActor, *, owner_id: int, client_id: int,
    ) -> WalletBindingPreview:
        actor_id = require_operator(actor)
        async with self._unit_of_work() as unit_of_work:
            owner = await require_owner(unit_of_work.capital_owners, owner_id, lock=False)
            target = await require_active_wallet(unit_of_work.clients, client_id, lock=False)
            return WalletBindingPreview(actor_id=actor_id, current=owner.wallet_binding, target=target)

    async def confirm(self, actor: CapitalActor, preview: WalletBindingPreview) -> WalletBinding:
        actor_id = require_preview_actor(actor, preview.actor_id)
        async with self._unit_of_work() as unit_of_work:
            repository = unit_of_work.capital_owners
            owner = await require_owner(repository, preview.current.owner_id, lock=True)
            preview.current.require_current(owner.wallet_binding)
            target = await require_active_wallet(unit_of_work.clients, preview.target.client_id, lock=True)
            if preview.target != target:
                raise DomainStateError("Реквизиты кошелька изменились. Нужен новый предпросмотр.")
            if owner.wallet_binding.client_id == target.client_id:
                return owner.wallet_binding
            result = await repository.change_wallet(
                owner.wallet_binding, client_id=target.client_id, actor_id=actor_id,
            )
            await unit_of_work.commit()
            return result


class CapitalStatementBindings:
    def __init__(self, unit_of_work_factory: UnitOfWorkFactory) -> None:
        self._unit_of_work = unit_of_work_factory

    async def preview(
        self, actor: CapitalActor, *, owner_id: int, telegram_user_id: int | None,
    ) -> StatementAccessPreview:
        actor_id = require_operator(actor)
        if telegram_user_id is not None and telegram_user_id <= 0:
            raise DomainValidationError("Укажите действительный Telegram user_id вкладчика.")
        async with self._unit_of_work() as unit_of_work:
            repository = unit_of_work.capital_owners
            await require_owner(repository, owner_id, lock=False, active_only=telegram_user_id is not None)
            current = await repository.get_statement_access(owner_id)
            return StatementAccessPreview(actor_id=actor_id, current=current, telegram_user_id=telegram_user_id)

    async def confirm(self, actor: CapitalActor, preview: StatementAccessPreview) -> StatementAccess:
        actor_id = require_preview_actor(actor, preview.actor_id)
        async with self._unit_of_work() as unit_of_work:
            repository = unit_of_work.capital_owners
            owner_id = preview.current.owner_id
            await require_owner(repository, owner_id, lock=True, active_only=preview.telegram_user_id is not None)
            current = await repository.get_statement_access(owner_id)
            if current != preview.current:
                raise DomainStateError("Доступ к выписке изменился. Нужен новый предпросмотр.")
            if current.telegram_user_id == preview.telegram_user_id:
                return current
            result = await repository.change_statement_access(
                current, telegram_user_id=preview.telegram_user_id, actor_id=actor_id,
            )
            await unit_of_work.commit()
            return result
