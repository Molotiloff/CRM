from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

from domain import CurrencyCode, DomainStateError
from services.unit_of_work import UnitOfWorkFactory, UnitOfWorkPort

from .access import require_operator, require_owner
from .models import CapitalActor
from .payout_calculations import profit_warning, split_profit
from .payout_models import (
    PayoutDestination,
    PayoutPreview,
    PayoutPreviewKind,
    ProfitShares,
    ProfitSplitCommand,
    ProfitSplitPreview,
    ProfitSplitSettings,
)
from .payout_posting_models import ProfitDistribution, ProfitSharePosting
from .payout_previews import (
    approve_preview,
    destination_snapshot,
    encode_snapshot,
    read_destination,
    require_preview,
    snapshot_basis,
    snapshot_destination,
)
from .transfer_models import CAPITAL_PREVIEW_LIFETIME


@dataclass(frozen=True, slots=True)
class ProfitSplitPlan:
    settings: ProfitSplitSettings
    currency: CurrencyCode
    shares: ProfitShares
    odd: PayoutDestination
    other: PayoutDestination

    def snapshot(self) -> dict[str, object]:
        return {
            "settings": asdict(self.settings), "odd": destination_snapshot(self.odd), "other": destination_snapshot(self.other),
            "odd_amount": self.shares.odd_share, "other_amount": self.shares.other_share,
        }


class CapitalProfitSplit:
    def __init__(self, unit_of_work_factory: UnitOfWorkFactory, *, clock: Callable[[], datetime] | None = None) -> None:
        self._unit_of_work = unit_of_work_factory
        self._now = clock or (lambda: datetime.now(UTC))

    async def preview(self, actor: CapitalActor, command: ProfitSplitCommand) -> ProfitSplitPreview:
        actor_id = require_operator(actor)
        async with self._unit_of_work() as unit:
            repository = unit.capital_payout_previews
            await repository.lock_split_period(command.month.start)
            distribution = await unit.capital_payout_postings.get_distribution(command.month.start)
            plan = await self.read_plan(unit, command, distribution=distribution)
            preview = PayoutPreview(
                id=uuid4(), kind=PayoutPreviewKind.PROFIT_SHARE, month=command.month, payout_currency=plan.currency,
                calculated_amount=command.amount, approved_amount=command.amount,
                snapshot=encode_snapshot(
                    plan.snapshot(), warning=plan.shares.warning,
                    report=asdict(command.report) if command.report is not None else None,
                ),
                actor_id=actor_id, expires_at=self._now() + CAPITAL_PREVIEW_LIFETIME,
            )
            await repository.replace_preview(preview)
            await unit.commit()
            return ProfitSplitPreview(
                preview, plan.shares, plan.odd, plan.other,
                odd_posted=distribution is not None and distribution.odd.posted_at is not None,
                other_posted=distribution is not None and distribution.other.posted_at is not None,
            )

    async def approve(self, actor: CapitalActor, *, preview_id: UUID) -> PayoutPreview:
        require_operator(actor)
        async with self._unit_of_work() as unit:
            repository = unit.capital_payout_previews
            preview = await require_preview(repository, actor, preview_id, PayoutPreviewKind.PROFIT_SHARE)
            await repository.lock_split_period(preview.month.start)
            distribution = await unit.capital_payout_postings.get_distribution(preview.month.start)
            plan = await self.read_plan(
                unit, ProfitSplitCommand(preview.month, preview.approved_amount), distribution=distribution,
            )
            preview = await require_preview(repository, actor, preview_id, PayoutPreviewKind.PROFIT_SHARE, lock=True)
            return await approve_preview(unit, preview, basis=plan.snapshot(), at=self._now())

    @staticmethod
    async def read_plan(
        unit: UnitOfWorkPort, command: ProfitSplitCommand, *, distribution: ProfitDistribution | None,
    ) -> ProfitSplitPlan:
        settings = await unit.capital_payout_previews.get_split_settings()
        if settings is None:
            raise DomainStateError("Нужно утвердить получателей и валюту распределения 50/50.")
        posted_odd = posted_other = None
        if distribution is None:
            currency = settings.currency
            shares = split_profit(command.amount, currency=currency, precision=settings.precision, report=command.report)
        else:
            if command.amount != distribution.total:
                raise DomainStateError("Сумма и валюта распределения за этот период уже зафиксированы.")
            currency = distribution.currency
            shares = ProfitShares(
                distribution.odd.amount, distribution.other.amount,
                profit_warning(distribution.total, currency=currency, report=command.report),
            )
            posted_odd = await _posted_destination(unit, distribution.odd)
            posted_other = await _posted_destination(unit, distribution.other)

        pending_owners = set()
        if posted_odd is None:
            pending_owners.add(settings.odd_share_owner_id)
        if posted_other is None:
            pending_owners.add(settings.other_owner_id)
        owners = {
            owner_id: await require_owner(unit.capital_owners, owner_id, lock=True, active_only=False)
            for owner_id in sorted(pending_owners)
        }
        odd = posted_odd or await read_destination(
            unit, owners[settings.odd_share_owner_id], currency, share=shares.odd_share,
        )
        other = posted_other or await read_destination(
            unit, owners[settings.other_owner_id], currency, share=shares.other_share,
        )
        return ProfitSplitPlan(settings, currency, shares, odd, other)


async def _posted_destination(unit: UnitOfWorkPort, share: ProfitSharePosting) -> PayoutDestination | None:
    if share.posted_at is None:
        return None
    preview = await unit.capital_payout_previews.get_preview(share.preview_id)
    if preview is None:
        raise DomainStateError("Предпросмотр проведённой доли отсутствует.")
    return snapshot_destination(snapshot_basis(preview).get(share.slot.value))
