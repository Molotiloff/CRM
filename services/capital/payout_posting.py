from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from uuid import UUID

from db_asyncpg.ports.ledger import WalletAccountSnapshot
from domain import CurrencyCode, DomainStateError
from services.tg_outbox.events import CAPITAL_INTEREST_CREDITED
from services.unit_of_work import UnitOfWorkFactory, UnitOfWorkPort

from .access import require_operator, require_owner, require_preview_actor
from .fixed_interest import CapitalFixedInterest
from .models import CapitalActor
from .payout_models import PayoutDestination, PayoutPreview, PayoutPreviewKind, ProfitSplitCommand
from .payout_posting_models import (
    FixedPayoutPosting,
    ProfitDistribution,
    ProfitSharePosting,
    ProfitShareSlot,
    wallet_balance_after,
)
from .payout_previews import (
    require_current_basis,
    require_preview,
    snapshot_amount,
    snapshot_basis,
    snapshot_destination,
)
from .profit_split import CapitalProfitSplit


class CapitalPayoutPosting:
    def __init__(
        self, unit_of_work_factory: UnitOfWorkFactory, fixed_interest: CapitalFixedInterest, *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._unit_of_work = unit_of_work_factory
        self._fixed_interest = fixed_interest
        self._now = clock or (lambda: datetime.now(UTC))

    async def confirm(self, actor: CapitalActor, *, preview_id: UUID) -> FixedPayoutPosting | ProfitDistribution:
        require_operator(actor)
        async with self._unit_of_work() as unit:
            preview = await unit.capital_payout_previews.get_preview(preview_id)
            if preview is None:
                raise DomainStateError("Предпросмотр выплаты не найден.")
            actor_id = require_preview_actor(actor, preview.actor_id)
            if preview.approved_at is None:
                raise DomainStateError("Согласуйте предпросмотр выплаты перед проведением.")
            if preview.kind is PayoutPreviewKind.FIXED_INTEREST:
                result: FixedPayoutPosting | ProfitDistribution = await self._fixed(unit, actor, actor_id, preview)
            else:
                result = await self._split(unit, actor_id, preview)
            await unit.commit()
            return result

    async def _fixed(
        self, unit: UnitOfWorkPort, actor: CapitalActor, actor_id: int, preview: PayoutPreview,
    ) -> FixedPayoutPosting:
        if preview.owner_id is None or preview.principal_currency is None:
            raise DomainStateError("Для выплаты не зафиксированы вкладчик и валюта вклада.")
        await require_owner(unit.capital_owners, preview.owner_id, lock=True, active_only=False)
        repository = unit.capital_payout_postings
        previous = await repository.get_fixed(preview.owner_id, preview.month.start, preview.principal_currency.value)
        if previous is not None:
            return previous

        preview = await require_preview(unit.capital_payout_previews, actor, preview.id, preview.kind, lock=True)
        calculation = await self._fixed_interest.recalculate(unit, preview)
        require_current_basis(preview, basis=calculation.snapshot(), at=self._now())
        destination = calculation.destination
        amount = preview.approved_amount
        currency = preview.payout_currency
        wallet = destination.wallet
        account = await _lock_account(unit, currency, destination)
        if wallet is None or account is None:
            raise DomainStateError("Основной кошелёк недоступен. Нужен новый предпросмотр.")
        wallet_balance_after(account.balance, amount, account.precision)

        transaction_id = None
        if amount:
            transaction_id = await unit.transactions.deposit(
                client_id=wallet.client_id, currency_code=currency.value, amount=amount,
                source="capital_fixed_interest", comment=f"Зачисление процентов за {preview.month.start:%Y-%m}",
                idempotency_key=f"capital_fixed_interest:{preview.id}",
            )
        posting = await repository.record_fixed(preview, actor_id=actor_id, transaction_id=transaction_id)
        if transaction_id is not None:
            await unit.tg_outbox.enqueue(
                kind=CAPITAL_INTEREST_CREDITED, dedup_key=f"{CAPITAL_INTEREST_CREDITED}:{posting.payout_id}",
                payload={"chatId": wallet.chat_id, "amount": str(amount), "precision": account.precision,
                         "currency": currency.value, "period": preview.month.start.isoformat()[:7]},
            )
        return posting

    async def _split(
        self, unit: UnitOfWorkPort, actor_id: int, preview: PayoutPreview,
    ) -> ProfitDistribution:
        previews = unit.capital_payout_previews
        repository = unit.capital_payout_postings
        period = preview.month.start
        await previews.lock_split_period(period)
        distribution = await repository.get_distribution(period)
        locked = await previews.get_preview(preview.id, lock=True)
        if locked is None:
            raise DomainStateError("Предпросмотр выплаты не найден.")
        preview = locked
        if distribution is not None and (
            preview.superseded_at is not None or
            (distribution.odd.posted_at is not None and distribution.other.posted_at is not None)
        ):
            return distribution
        if preview.superseded_at is not None:
            raise DomainStateError("Предпросмотр уже заменён. Нужен новый предпросмотр.")
        continuing = distribution is not None and preview.id in (distribution.odd.preview_id, distribution.other.preview_id)
        if not continuing and self._now() >= preview.expires_at:
            raise DomainStateError("Срок предпросмотра истёк. Создайте новый.")

        plan = await CapitalProfitSplit.read_plan(
            unit, ProfitSplitCommand(preview.month, preview.approved_amount), distribution=distribution,
        )
        basis = snapshot_basis(preview)
        if preview.payout_currency != plan.currency or (
            basis.get("odd_amount") != snapshot_amount(plan.shares.odd_share)
            or basis.get("other_amount") != snapshot_amount(plan.shares.other_share)
        ):
            raise DomainStateError("Суммы или валюта долей изменились. Нужен новый предпросмотр.")

        if distribution is None:
            odd_owner = snapshot_destination(basis.get("odd")).binding.owner_id
            other_owner = snapshot_destination(basis.get("other")).binding.owner_id
            distribution = ProfitDistribution(
                month=preview.month, currency=preview.payout_currency, total=preview.approved_amount,
                odd=ProfitSharePosting(ProfitShareSlot.ODD, odd_owner, plan.shares.odd_share, preview.id),
                other=ProfitSharePosting(ProfitShareSlot.OTHER, other_owner, plan.shares.other_share, preview.id),
            )
            await repository.create_distribution(distribution, preview_id=preview.id)

        shares = {distribution.odd.slot: distribution.odd, distribution.other.slot: distribution.other}
        recipients = ((distribution.odd, plan.odd), (distribution.other, plan.other))
        # Account locks follow the same order as ordinary client transfers.
        for share, destination in sorted(recipients, key=lambda pair: pair[1].account_id or 0):
            agreed = snapshot_destination(basis.get(share.slot.value))
            if share.posted_at is not None or not _same_recipient(agreed, destination):
                continue
            transaction_id = None
            if share.amount:
                wallet = destination.wallet
                account = await _lock_account(unit, distribution.currency, destination)
                if wallet is None or account is None:
                    continue
                try:
                    wallet_balance_after(account.balance, share.amount, account.precision)
                except DomainStateError:
                    continue
                transaction_id = await unit.transactions.deposit(
                    client_id=wallet.client_id, currency_code=distribution.currency.value, amount=share.amount,
                    source="capital_profit_share", comment=f"Доля прибыли за {period:%Y-%m}",
                    idempotency_key=f"capital_profit_share:{period:%Y-%m}:{share.slot.value}",
                )
            shares[share.slot] = await repository.record_share(
                period, replace(share, owner_id=destination.binding.owner_id, preview_id=preview.id),
                actor_id=actor_id, transaction_id=transaction_id,
            )
        return replace(distribution, odd=shares[ProfitShareSlot.ODD], other=shares[ProfitShareSlot.OTHER])


def _same_recipient(agreed: PayoutDestination, current: PayoutDestination) -> bool:
    # An approved wallet may gain its first active account in the payout currency.
    return agreed == current or (
        agreed.account_id is None and agreed.wallet is not None
        and agreed.binding == current.binding and agreed.wallet == current.wallet
    )


async def _lock_account(
    unit: UnitOfWorkPort, currency: CurrencyCode, destination: PayoutDestination,
) -> WalletAccountSnapshot | None:
    if destination.wallet is None or destination.account_id is None:
        return None
    account = await unit.transactions.get_active_account(destination.wallet.client_id, currency.value, lock=True)
    if account is None or (account.account_id, account.precision) != (destination.account_id, destination.precision):
        return None
    return account
