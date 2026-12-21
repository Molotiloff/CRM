from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from db_asyncpg.utils import quantize_amount
from domain import DealStatus, DomainStateError, DomainValidationError
from services.crm.deal_service import DealStatusCommand
from services.unit_of_work import UnitOfWorkFactory

from .cash_settlement_models import (
    CashSettlementCommand,
    CashSettlementContext,
    CashSettlementResult,
)
from .cash_vault import CASH_VAULT_CHAT_ERROR, validate_vault_amount


class CashSettlementError(DomainStateError):
    pass


class CashSettlementService:
    def __init__(
        self,
        unit_of_work_factory: UnitOfWorkFactory,
        *,
        vault_chat_id: int | None = None,
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._vault_chat_id = vault_chat_id

    async def mark_ready(
        self,
        *,
        request_id: str,
        actor_tg_user_id: int | None,
    ) -> int:
        async with self._unit_of_work_factory() as unit_of_work:
            context = await unit_of_work.cash_settlements.get_request_for_update(
                request_id=request_id
            )
            if context is None:
                raise CashSettlementError(f"Кассовая заявка {request_id} не найдена.")
            if context.deal_status is DealStatus.READY_FOR_CASH_SETTLEMENT:
                await unit_of_work.commit()
                return context.deal_id
            if context.deal_status is not DealStatus.NEW:
                raise CashSettlementError(
                    f"Заявка {request_id} имеет статус {context.deal_status}."
                )
            changed = await unit_of_work.deals.change_status(
                context.deal_id,
                DealStatusCommand(
                    status=DealStatus.READY_FOR_CASH_SETTLEMENT,
                    expected_old_status=DealStatus.NEW,
                    actor_user_id=None,
                    payload={
                        "requestId": request_id,
                        "actorTgUserId": actor_tg_user_id,
                    },
                ),
            )
            if changed is None:
                raise CashSettlementError(f"Сделка заявки {request_id} не найдена.")
            await unit_of_work.commit()
            return context.deal_id

    async def is_settled(self, *, request_id: str) -> bool:
        async with self._unit_of_work_factory() as unit_of_work:
            return (
                await unit_of_work.cash_settlements.get_by_request(
                    request_id=request_id
                )
                is not None
            )

    async def cancel_request(
        self,
        *,
        request_id: str,
        actor_tg_user_id: int | None,
    ) -> int:
        async with self._unit_of_work_factory() as unit_of_work:
            context = await unit_of_work.cash_settlements.get_request_for_update(
                request_id=request_id
            )
            if context is None:
                raise CashSettlementError(f"Кассовая заявка {request_id} не найдена.")
            if await unit_of_work.cash_settlements.get_by_request(
                request_id=request_id
            ) is not None:
                raise CashSettlementError("Проведенную кассовую заявку нельзя отменить.")
            if context.deal_status is DealStatus.CANCELED:
                await unit_of_work.commit()
                return context.deal_id
            if context.deal_status not in {
                DealStatus.NEW,
                DealStatus.READY_FOR_CASH_SETTLEMENT,
            }:
                raise CashSettlementError(
                    f"Заявка {request_id} имеет статус {context.deal_status}."
                )
            changed = await unit_of_work.deals.change_status(
                context.deal_id,
                DealStatusCommand(
                    status=DealStatus.CANCELED,
                    expected_old_status=context.deal_status,
                    actor_user_id=None,
                    payload={
                        "requestId": request_id,
                        "actorTgUserId": actor_tg_user_id,
                    },
                ),
            )
            if changed is None:
                raise CashSettlementError(f"Сделка заявки {request_id} не найдена.")
            await unit_of_work.request_schedule.deactivate_request_schedule_entry(
                request_id
            )
            await unit_of_work.commit()
            return context.deal_id

    async def settle(self, command: CashSettlementCommand) -> CashSettlementResult:
        request_id = command.request_id.strip()
        currency = command.currency.strip().upper()
        signed_qty = Decimal(command.signed_qty)
        if not request_id:
            raise DomainValidationError("Cash settlement request id is required")
        if not signed_qty.is_finite() or signed_qty == 0:
            raise DomainValidationError("Cash settlement quantity must be non-zero")
        vault_actor = None
        if command.use_vault:
            if command.city_chat_id != self._vault_chat_id:
                raise CashSettlementError(CASH_VAULT_CHAT_ERROR)
            if currency != "RUB":
                raise CashSettlementError("Из хранилища проводятся только заявки в рублях.")
            vault_actor = command.actor_tg_user_id
            if vault_actor is None or vault_actor <= 0:
                raise CashSettlementError("Укажите сотрудника, проводящего заявку через хранилище.")
            validate_vault_amount(abs(signed_qty))

        async with self._unit_of_work_factory() as unit_of_work:
            repository = unit_of_work.cash_settlements
            await repository.acquire_request_lock(request_id=request_id)
            repeated = await repository.get_by_request(request_id=request_id)
            if repeated is not None:
                self._validate_repeated(
                    repeated,
                    currency=currency,
                    signed_qty=signed_qty,
                    use_vault=command.use_vault,
                )
                await unit_of_work.commit()
                return replace(repeated, repeated=True)

            context = await repository.get_context_for_update(
                request_id=request_id,
                city_chat_id=command.city_chat_id,
            )
            if context is None:
                raise CashSettlementError(
                    f"Заявка {request_id} не найдена в активной кассе этого города."
                )
            self._validate_command(context, currency=currency, signed_qty=signed_qty)
            actual_qty = abs(signed_qty)
            operation = (
                unit_of_work.transactions.deposit
                if context.request_kind == "dep"
                else unit_of_work.transactions.withdraw
            )
            cash_transaction_id = vault_transfer_id = None
            if vault_actor is not None:
                if context.track_client_balance and context.client_id == context.cash_client_id:
                    raise CashSettlementError("Для заявки хранилища требуется отдельный счёт клиента.")
                vault_transfer_id = await unit_of_work.cash_vault.post_settlement(
                    chat_id=command.city_chat_id,
                    message_id=command.command_message_id,
                    actor_tg_user_id=vault_actor,
                    signed_qty=signed_qty,
                )
            else:
                if context.request_kind == "wd":
                    cash_balance = await repository.get_cash_balance_for_update(
                        client_id=context.cash_client_id, currency=currency,
                    )
                    if cash_balance is None:
                        raise CashSettlementError(f"В кассе нет активного счёта {currency}.")
                    if actual_qty > cash_balance:
                        raise CashSettlementError(
                            f"Недостаточно {currency} в кассе: остаток {cash_balance}, "
                            f"к выдаче {actual_qty}."
                        )
                cash_transaction_id = await operation(
                    client_id=context.cash_client_id,
                    currency_code=currency,
                    amount=actual_qty,
                    comment=f"cash settlement {request_id}",
                    source="cash_settlement",
                    idempotency_key=f"cash_settlement:{request_id}:cash",
                )
            client_transaction_id = None
            if context.track_client_balance:
                if vault_transfer_id is not None:
                    client_account = await unit_of_work.transactions.get_active_account(
                        context.client_id, currency, lock=True,
                    )
                    if client_account is None:
                        raise CashSettlementError("У клиента нет активного счёта RUB.")
                    if quantize_amount(actual_qty, client_account.precision) != actual_qty:
                        raise CashSettlementError("Сумма превышает точность рублёвого счёта клиента.")
                client_transaction_id = await operation(
                    client_id=context.client_id,
                    currency_code=currency,
                    amount=actual_qty,
                    comment=f"cash settlement {request_id}",
                    source="cash_settlement",
                    idempotency_key=f"cash_settlement:{request_id}:client",
                )

            result = await repository.insert(
                context=context,
                command=command,
                actual_qty=actual_qty,
                cash_transaction_id=cash_transaction_id,
                vault_transfer_id=vault_transfer_id,
                client_transaction_id=client_transaction_id,
                position_move_id=None,
            )
            await unit_of_work.request_schedule.deactivate_request_schedule_entry(
                request_id
            )
            changed = await unit_of_work.deals.change_status(
                context.deal_id,
                DealStatusCommand(
                    status=DealStatus.DONE,
                    expected_old_status=context.deal_status,
                    actor_user_id=None,
                    payload={
                        "requestId": request_id,
                        "cashSettlementId": result.settlement_id,
                        "actualQty": str(actual_qty),
                        "currency": currency,
                        "actorTgUserId": command.actor_tg_user_id,
                        "evidence": command.evidence,
                    },
                    body_patch={
                        "cash_settlement_id": result.settlement_id,
                        "settled_qty": str(actual_qty),
                    },
                ),
            )
            if changed is None:
                raise CashSettlementError(f"Сделка заявки {request_id} не найдена.")
            await unit_of_work.commit()
            return result

    @staticmethod
    def _validate_command(
        context: CashSettlementContext,
        *,
        currency: str,
        signed_qty: Decimal,
    ) -> None:
        if context.deal_status not in {DealStatus.NEW, DealStatus.READY_FOR_CASH_SETTLEMENT}:
            raise CashSettlementError(
                f"Заявка {context.request_id} имеет статус {context.deal_status}; проведение недоступно."
            )
        if currency != context.currency:
            raise CashSettlementError(
                f"В заявке {context.currency}, а команда использует {currency}."
            )
        expected_positive = context.request_kind == "dep"
        if (signed_qty > 0) != expected_positive:
            action = "положительной" if expected_positive else "отрицательной"
            raise CashSettlementError(f"Сумма для этой заявки должна быть {action}.")

    @staticmethod
    def _validate_repeated(
        result: CashSettlementResult,
        *,
        currency: str,
        signed_qty: Decimal,
        use_vault: bool,
    ) -> None:
        expected_positive = result.request_kind == "dep"
        if (
            result.currency != currency
            or result.actual_qty != abs(signed_qty)
            or (signed_qty > 0) != expected_positive
            or use_vault != (result.vault_transfer_id is not None)
        ):
            raise CashSettlementError(
                "Заявка уже проведена другой кассовой командой или суммой."
            )
