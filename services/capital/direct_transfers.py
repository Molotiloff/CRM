from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID, uuid4

from domain import DomainStateError, DomainValidationError
from services.unit_of_work import UnitOfWorkFactory, UnitOfWorkPort

from .access import require_operator, require_owner, require_preview_actor
from .direct_facts import fact_issue, require_fact
from .direct_models import (
    CancelDirectWithdrawal,
    CapitalDirectFact,
    DirectCapitalOperation,
    DirectCapitalState,
)
from .models import CapitalActor
from .transfer_models import (
    CAPITAL_PREVIEW_LIFETIME,
    CapitalTransferCommand,
    CapitalTransferKind,
)

_ACTIVE_RESERVATIONS = (DirectCapitalState.RESERVED, DirectCapitalState.REVIEW)


class CapitalDirectTransfers:
    def __init__(self, unit_of_work_factory: UnitOfWorkFactory, *, clock: Callable[[], datetime] | None = None) -> None:
        self._unit_of_work = unit_of_work_factory
        self._now = clock or (lambda: datetime.now(UTC))

    async def get(self, actor: CapitalActor, *, operation_id: UUID) -> DirectCapitalOperation:
        require_operator(actor)
        async with self._unit_of_work() as unit:
            operation = await self._operation(unit, operation_id)
            funds = await unit.capital_transfers.get_funds(operation.command.owner_id, operation.command.currency.value)
            return replace(operation, funds=funds)

    async def preview(
        self, actor: CapitalActor, command: CapitalTransferCommand, *, fact_ref: str | None = None,
    ) -> DirectCapitalOperation:
        actor_id = require_operator(actor)
        deposit = command.kind is CapitalTransferKind.DEPOSIT
        if deposit != (fact_ref is not None):
            raise DomainValidationError("Для взноса выберите факт прихода. Выдача подтверждается после резервирования.")
        async with self._unit_of_work() as unit:
            await require_owner(unit.capital_owners, command.owner_id, lock=True)
            funds = await unit.capital_transfers.get_funds(command.owner_id, command.currency.value)
            if fact_ref is not None:
                fact = await require_fact(unit.capital_direct_facts, fact_ref)
                if not fact.observation.terms.matches(command):
                    raise DomainStateError("Прямой взнос должен совпадать с валютой и полной суммой прихода.")
                if issue := await fact_issue(unit.capital_direct_facts, fact):
                    raise DomainStateError(issue)
            else:
                funds.require_withdrawal(command.amount)
            operation = DirectCapitalOperation(
                id=uuid4(), actor_id=actor_id, command=command, funds=funds,
                expires_at=self._now() + CAPITAL_PREVIEW_LIFETIME, fact_ref=fact_ref,
            )
            await unit.capital_direct_operations.save_preview(operation)
            await unit.commit()
            return operation

    async def confirm(self, actor: CapitalActor, *, operation_id: UUID) -> DirectCapitalOperation:
        require_operator(actor)
        async with self._unit_of_work() as unit:
            operation = await self._operation(unit, operation_id)
            actor_id = require_preview_actor(actor, operation.actor_id)
            if operation.state is not DirectCapitalState.PREVIEW:
                return operation
            command = operation.command
            await require_owner(unit.capital_owners, command.owner_id, lock=True)
            funds = await unit.capital_transfers.get_funds(command.owner_id, command.currency.value)
            if self._now() >= operation.expires_at or funds != operation.funds:
                raise DomainStateError("Срок предпросмотра истёк или остатки изменились. Нужен новый предпросмотр.")
            if operation.fact_ref is None:
                funds.require_withdrawal(command.amount)
                return await self._transition(unit, replace(operation, state=DirectCapitalState.RESERVED), actor_id)
            fact = await require_fact(unit.capital_direct_facts, operation.fact_ref)
            return await self._apply_fact(unit, operation, fact, actor_id)

    async def confirm_issue(
        self, actor: CapitalActor, *, operation_id: UUID, fact_ref: str, review_note: str | None = None,
    ) -> DirectCapitalOperation:
        actor_id = require_operator(actor)
        async with self._unit_of_work() as unit:
            operation = await self._operation(unit, operation_id)
            if operation.command.kind is not CapitalTransferKind.WITHDRAWAL:
                raise DomainStateError("Операция не является прямым выводом.")
            if operation.state is DirectCapitalState.POSTED and operation.fact_ref == fact_ref:
                return operation
            if operation.state not in _ACTIVE_RESERVATIONS:
                raise DomainStateError("Для этой операции нет действующего резерва.")
            command = operation.command
            await require_owner(unit.capital_owners, command.owner_id, lock=True)
            fact = await require_fact(unit.capital_direct_facts, fact_ref)
            if operation.state is DirectCapitalState.REVIEW and not (review_note or "").strip():
                if operation.fact_ref == fact_ref:
                    return operation
                raise DomainValidationError("Укажите результат ручной сверки выдачи.")
            return await self._apply_fact(unit, operation, fact, actor_id, review_note=review_note)

    async def cancel(self, actor: CapitalActor, command: CancelDirectWithdrawal) -> DirectCapitalOperation:
        actor_id = require_operator(actor)
        reason = command.reason.strip()
        if not reason:
            raise DomainValidationError("Укажите причину отмены или ручной сверки.")
        async with self._unit_of_work() as unit:
            operation = await self._operation(unit, command.operation_id)
            if operation.command.kind is not CapitalTransferKind.WITHDRAWAL:
                raise DomainStateError("Операция не является прямым выводом.")
            if operation.state is DirectCapitalState.CANCELLED:
                return operation
            if operation.state not in _ACTIVE_RESERVATIONS:
                raise DomainStateError("Для этой операции нет действующего резерва.")
            await require_owner(unit.capital_owners, operation.command.owner_id, lock=True, active_only=False)
            state = (DirectCapitalState.CANCELLED if command.no_issuance_confirmed
                     and command.no_payment_in_progress_confirmed else DirectCapitalState.REVIEW)
            if (state, reason) == (operation.state, operation.reason):
                return operation
            return await self._transition(unit, replace(operation, state=state, reason=reason), actor_id)

    async def _apply_fact(
        self, unit: UnitOfWorkPort, operation: DirectCapitalOperation, fact: CapitalDirectFact, actor_id: int,
        *, review_note: str | None = None,
    ) -> DirectCapitalOperation:
        command = operation.command
        repository = unit.capital_direct_facts
        source_ref = fact.observation.source_ref
        issue = await fact_issue(repository, fact)
        if issue is not None:
            await repository.mark_review(fact, actor_id=actor_id, reason=issue)
        elif fact.observation.terms.kind is not command.kind:
            issue = "Направление факта отличается от операции. Нужна ручная сверка."
        elif not await repository.claim(source_ref, operation.id):
            issue = "Факт уже связан с другой операцией. Нужна ручная сверка."
        elif not fact.observation.terms.matches(command):
            issue = "Валюта или сумма факта не совпадает с заявкой. Нужна ручная сверка."
        elif command.kind is CapitalTransferKind.WITHDRAWAL:
            funds = await unit.capital_transfers.get_funds(command.owner_id, command.currency.value)
            if not funds.balance.is_finite() or funds.balance < funds.reserved:
                issue = "Остаток капитала меньше суммы резервов. Нужна ручная сверка."
        if issue is not None:
            return await self._transition(unit, replace(
                operation, state=DirectCapitalState.REVIEW, fact_ref=source_ref, reason=issue,
            ), actor_id)

        movement_id = await unit.capital_transfers.append_movement(
            command, source_ref=source_ref, idempotency_key=f"capital_direct:{operation.id}", actor_id=actor_id,
        )
        return await self._transition(unit, replace(
            operation, state=DirectCapitalState.POSTED, fact_ref=source_ref, movement_id=movement_id,
            reason=(review_note or "").strip() or None,
        ), actor_id)

    @staticmethod
    async def _operation(unit: UnitOfWorkPort, operation_id: UUID) -> DirectCapitalOperation:
        # Any change to a reservation locks the operation and then its owner before reading funds.
        operation = await unit.capital_direct_operations.lock_operation(operation_id)
        if operation is None:
            raise DomainStateError("Прямая операция не найдена.")
        return operation

    @staticmethod
    async def _transition(unit: UnitOfWorkPort, operation: DirectCapitalOperation, actor_id: int) -> DirectCapitalOperation:
        await unit.capital_direct_operations.record_transition(operation, actor_id=actor_id)
        await unit.commit()
        return operation
