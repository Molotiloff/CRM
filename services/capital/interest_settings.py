from __future__ import annotations

from domain import DomainStateError, DomainValidationError
from services.unit_of_work import UnitOfWorkFactory

from .access import require_operator, require_owner, require_preview_actor
from .models import CapitalActor, CapitalOwner, PayoutKind
from .payout_models import InterestTerms, InterestTermsPreview, SetInterestTerms


class CapitalInterestSettings:
    def __init__(self, unit_of_work_factory: UnitOfWorkFactory) -> None:
        self._unit_of_work_factory = unit_of_work_factory

    async def preview(self, actor: CapitalActor, command: SetInterestTerms) -> InterestTermsPreview:
        actor_id = require_operator(actor)
        async with self._unit_of_work_factory() as unit:
            owner = await require_owner(unit.capital_owners, command.owner_id, lock=False)
            _require_fixed_interest_owner(owner)
            versions = await unit.capital_payout_previews.get_interest_terms(
                command.owner_id, command.principal_currency.value,
            )
            _validate_version_change(command, versions)
            return InterestTermsPreview(actor_id=actor_id, owner=owner, command=command, versions=versions)

    async def confirm(self, actor: CapitalActor, preview: InterestTermsPreview) -> InterestTerms:
        actor_id = require_preview_actor(actor, preview.actor_id)
        command = preview.command
        async with self._unit_of_work_factory() as unit:
            owner = await require_owner(unit.capital_owners, command.owner_id, lock=True)
            _require_fixed_interest_owner(owner)
            repository = unit.capital_payout_previews
            versions = await repository.get_interest_terms(command.owner_id, command.principal_currency.value)
            if owner.name != preview.owner.name or versions != preview.versions:
                raise DomainStateError("Карточка или условия выплаты изменились. Нужен новый предпросмотр.")
            existing = _validate_version_change(command, versions)
            if owner.payout_kind is None:
                await unit.capital_owners.enable_fixed_interest(owner.owner_id)
            result = existing if existing is not None else await repository.add_interest_terms(command, actor_id=actor_id)
            await unit.commit()
            return result


def _require_fixed_interest_owner(owner: CapitalOwner) -> None:
    if owner.payout_kind is PayoutKind.PROFIT_SHARE:
        raise DomainStateError("У вкладчика утверждена доля прибыли 50/50.")


def _validate_version_change(command: SetInterestTerms, versions: tuple[InterestTerms, ...]) -> InterestTerms | None:
    by_day = {version.effective_from: version for version in versions}
    start = command.effective_from
    existing = by_day.get(start)
    if (existing is not None and existing.payout_currency == command.payout_currency
            and existing.monthly_fraction.scaleb(2) == command.monthly_percent):
        return existing
    previous_day = max((day for day in by_day if day < start), default=None)
    next_day = min((day for day in by_day if day > start), default=None)
    if (
        (start.day != 1 and previous_day is not None and by_day[previous_day].payout_currency != command.payout_currency)
        or (next_day is not None and next_day.day != 1 and by_day[next_day].payout_currency != command.payout_currency)
    ):
        raise DomainValidationError("Смена валюты выплаты должна начинаться с первого числа месяца.")
    return None
