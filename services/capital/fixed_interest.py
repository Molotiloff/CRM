from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

from domain import CurrencyCode, DomainStateError
from services.unit_of_work import UnitOfWorkFactory, UnitOfWorkPort

from .access import require_operator, require_owner
from .models import CapitalActor, PayoutKind
from .payout_calculations import (
    build_interest_basis,
    calculate_interest_payout,
    validate_payout_amount,
)
from .payout_models import (
    FixedInterestCommand,
    FixedInterestPreview,
    InterestBasis,
    InterestPolicy,
    PayoutDestination,
    PayoutPreview,
    PayoutPreviewKind,
)
from .payout_previews import (
    approve_preview,
    destination_snapshot,
    encode_snapshot,
    read_destination,
    require_preview,
)
from .transfer_models import CAPITAL_PREVIEW_LIFETIME


@dataclass(frozen=True, slots=True)
class _Calculation:
    basis: InterestBasis
    policy: InterestPolicy
    destination: PayoutDestination
    principal_currency: CurrencyCode
    manual_rub_rate: Decimal | None
    calculated_amount: Decimal
    approved_amount: Decimal

    def snapshot(self) -> dict[str, object]:
        data = asdict(self)
        data["destination"] = destination_snapshot(self.destination)
        return data


class CapitalFixedInterest:
    def __init__(self, unit_of_work_factory: UnitOfWorkFactory, *, clock: Callable[[], datetime] | None = None) -> None:
        self._unit_of_work = unit_of_work_factory
        self._now = clock or (lambda: datetime.now(UTC))

    async def preview(self, actor: CapitalActor, command: FixedInterestCommand) -> FixedInterestPreview:
        actor_id = require_operator(actor)
        async with self._unit_of_work() as unit:
            calculation = await self._calculate(unit, command)
            preview = PayoutPreview(
                id=uuid4(), kind=PayoutPreviewKind.FIXED_INTEREST, month=command.month,
                payout_currency=calculation.basis.payout_currency, calculated_amount=calculation.calculated_amount,
                approved_amount=calculation.approved_amount, snapshot=encode_snapshot(calculation.snapshot()),
                actor_id=actor_id, expires_at=self._now() + CAPITAL_PREVIEW_LIFETIME,
                owner_id=command.owner_id, principal_currency=command.principal_currency,
                manual_rub_rate=command.manual_rub_rate,
            )
            await unit.capital_payout_previews.replace_preview(preview)
            await unit.commit()
            return FixedInterestPreview(preview, calculation.basis, calculation.policy, calculation.destination)

    async def approve(self, actor: CapitalActor, *, preview_id: UUID) -> PayoutPreview:
        require_operator(actor)
        async with self._unit_of_work() as unit:
            repository = unit.capital_payout_previews
            preview = await require_preview(repository, actor, preview_id, PayoutPreviewKind.FIXED_INTEREST)
            calculation = await self.recalculate(unit, preview)
            preview = await require_preview(repository, actor, preview_id, PayoutPreviewKind.FIXED_INTEREST, lock=True)
            return await approve_preview(unit, preview, basis=calculation.snapshot(), at=self._now())

    async def recalculate(self, unit: UnitOfWorkPort, preview: PayoutPreview) -> _Calculation:
        if preview.owner_id is None or preview.principal_currency is None:
            raise DomainStateError("Для выплаты не зафиксированы вкладчик и валюта вклада.")
        return await self._calculate(unit, FixedInterestCommand(
            preview.owner_id, preview.month, preview.principal_currency, preview.manual_rub_rate, preview.approved_amount,
        ))

    async def _calculate(self, unit: UnitOfWorkPort, command: FixedInterestCommand) -> _Calculation:
        owner = await require_owner(unit.capital_owners, command.owner_id, lock=True)
        if owner.payout_kind is not PayoutKind.FIXED_INTEREST:
            raise DomainStateError("В карточке вкладчика не утверждены фиксированные проценты.")
        repository = unit.capital_payout_previews
        policy = await repository.get_interest_policy()
        if policy is None:
            raise DomainStateError("Нужно утвердить правила расчётного дня и округления.")
        if self._now() < policy.closes_at(command.month):
            raise DomainStateError("Расчётный месяц ещё не закрыт.")

        currency = command.principal_currency.value
        terms = await repository.get_interest_terms(command.owner_id, currency, before=command.month.end)
        movements = await repository.get_interest_movements(command.owner_id, currency, before=command.month.end)
        basis = build_interest_basis(command.month, policy, movements, terms)
        destination = await read_destination(unit, owner, basis.payout_currency)
        if destination.precision is None:
            raise DomainStateError("Основной кошелёк недоступен для этой валюты выплаты.")
        calculated = calculate_interest_payout(
            basis, principal_currency=command.principal_currency, manual_rub_rate=command.manual_rub_rate,
            precision=destination.precision, rounding=policy.rounding,
        )
        approved = command.approved_amount if command.approved_amount is not None else calculated
        validate_payout_amount(approved, precision=destination.precision)
        return _Calculation(basis, policy, destination, command.principal_currency, command.manual_rub_rate,
                            calculated, approved)
