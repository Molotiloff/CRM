from decimal import Decimal

from api.schemas.turnover import (
    TurnoverBalanceDto,
    TurnoverMovementDto,
    TurnoverOwnerDto,
    TurnoverPayoutDto,
    TurnoverResponse,
)
from services.capital.models import (
    CapitalBalance,
    CapitalPayoutStatus,
    CapitalStatement,
    CapitalTurnover,
    PayoutKind,
)
from services.capital.statements import TURNOVER_ACTIVITY_LIMIT


def present_turnover(snapshot: CapitalTurnover) -> TurnoverResponse:
    movements = sorted(
        ((owner.owner_id, row) for owner in snapshot.statements for row in owner.movements),
        key=lambda item: (item[1].move_at, item[1].movement_id), reverse=True,
    )
    payouts = sorted(
        (row for owner in snapshot.statements for row in _payouts(owner)),
        key=lambda row: (row.date, row.id), reverse=True,
    )
    return TurnoverResponse(
        balances=[_balance(row) for row in snapshot.balances],
        owners=[
            TurnoverOwnerDto(id=str(owner.owner_id), name=owner.name, balances=[_balance(row) for row in owner.balances])
            for owner in snapshot.statements
        ],
        recentMovements=[
            TurnoverMovementDto(
                id=str(row.movement_id), ownerId=str(owner_id), date=row.move_at,
                direction=row.direction, currency=row.currency.value, amount=_amount(row.amount),
            )
            for owner_id, row in movements
        ],
        recentPayouts=payouts[:TURNOVER_ACTIVITY_LIMIT],
    )


def _balance(row: CapitalBalance) -> TurnoverBalanceDto:
    return TurnoverBalanceDto(currency=row.currency.value, amount=_amount(row.amount))


def _amount(amount: Decimal) -> str | None:
    return format(amount, "f") if amount.is_finite() else None


def _payouts(owner: CapitalStatement) -> list[TurnoverPayoutDto]:
    owner_id = str(owner.owner_id)
    items = [
        TurnoverPayoutDto(
            id=f"payout:{row.payout_id}", ownerId=owner_id, date=row.period,
            kind="fixed_interest" if row.kind == PayoutKind.FIXED_INTEREST else "legacy", status=row.status,
            currency=row.payout_currency.value,
            amount=_amount(row.paid if row.kind == PayoutKind.FIXED_INTEREST else row.accrued),
            paidAmount=_amount(row.paid),
        )
        for row in owner.payouts
    ]
    items.extend(
        TurnoverPayoutDto(
            id=f"share:{row.period}:{row.slot}", ownerId=owner_id, date=row.period, kind="profit_share", status=row.status,
            currency=row.currency.value, amount=_amount(row.amount), paidAmount=_amount(row.amount) if row.posted else None,
        )
        for row in owner.profit_shares
    )
    items.extend(
        TurnoverPayoutDto(
            id=f"correction:{row.wallet_transaction_id}", ownerId=owner_id, date=row.posted_on, kind="correction",
            status=CapitalPayoutStatus.POSTED, currency=row.currency.value, amount=_amount(row.amount), paidAmount=_amount(row.amount),
        )
        for row in owner.adjustments
    )
    return items
