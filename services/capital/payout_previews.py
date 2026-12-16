from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import date, datetime, time
from decimal import Decimal, localcontext
from uuid import UUID

from db_asyncpg.ports.clients import ActiveClientWallet
from db_asyncpg.utils import quantize_amount
from domain import CurrencyCode, DomainStateError
from services.unit_of_work import UnitOfWorkPort

from .access import require_preview_actor
from .models import CapitalActor, CapitalOwner, WalletBinding
from .payout_models import PayoutDestination, PayoutPreview, PayoutPreviewKind
from .ports import CapitalPayoutPreviewRepositoryPort


def _encode_scalar(value: object) -> str:
    if isinstance(value, Decimal):
        return snapshot_amount(value)
    if isinstance(value, date | time):
        return value.isoformat()
    raise TypeError(f"Unsupported payout snapshot value: {type(value).__name__}")


def snapshot_amount(value: Decimal) -> str:
    rendered = format(value, "f") if value else "0"
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def encode_snapshot(basis: dict[str, object], **information: object) -> str:
    return json.dumps({"basis": basis, **information}, default=_encode_scalar, sort_keys=True)


def snapshot_basis(preview: PayoutPreview) -> dict[str, object]:
    return _object(_object(json.loads(preview.snapshot)).get("basis"))


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise DomainStateError("Сохранённый предпросмотр выплаты повреждён.")
    return value


def _integer(value: object) -> int:
    if type(value) is not int:
        raise DomainStateError("Сохранённый идентификатор выплаты повреждён.")
    return value


def _optional_integer(value: object) -> int | None:
    return _integer(value) if value is not None else None


def snapshot_destination(value: object) -> PayoutDestination:
    data = _object(value)
    binding = _object(data.get("binding"))
    wallet = None
    if data.get("wallet") is not None:
        wallet_data = _object(data["wallet"])
        name = wallet_data.get("name")
        if not isinstance(name, str):
            raise DomainStateError("Сохранённые реквизиты кошелька повреждены.")
        wallet = ActiveClientWallet(_integer(wallet_data.get("client_id")), _integer(wallet_data.get("chat_id")), name)
    return PayoutDestination(
        WalletBinding(_integer(binding.get("owner_id")), _optional_integer(binding.get("client_id")),
                      _integer(binding.get("version"))),
        wallet, _optional_integer(data.get("account_id")), _optional_integer(data.get("precision")),
    )


def destination_snapshot(destination: PayoutDestination) -> dict[str, object]:
    data = asdict(destination)
    del data["balance"]
    return data


async def require_preview(
    repository: CapitalPayoutPreviewRepositoryPort, actor: CapitalActor, preview_id: UUID,
    kind: PayoutPreviewKind, *, lock: bool = False,
) -> PayoutPreview:
    preview = await repository.get_preview(preview_id, lock=lock)
    if preview is None or preview.kind is not kind:
        raise DomainStateError("Предпросмотр выплаты не найден.")
    require_preview_actor(actor, preview.actor_id)
    if preview.superseded_at is not None:
        raise DomainStateError("Предпросмотр уже заменён. Нужен новый предпросмотр.")
    return preview


async def approve_preview(
    unit: UnitOfWorkPort, preview: PayoutPreview, *, basis: dict[str, object], at: datetime,
) -> PayoutPreview:
    require_current_basis(preview, basis=basis, at=at)
    approved_at = await unit.capital_payout_previews.approve(preview.id, at=at)
    await unit.commit()
    return replace(preview, approved_at=approved_at)


def require_current_basis(preview: PayoutPreview, *, basis: dict[str, object], at: datetime) -> None:
    if at >= preview.expires_at:
        raise DomainStateError("Срок предпросмотра истёк. Создайте новый.")
    if snapshot_basis(preview) != json.loads(encode_snapshot(basis))["basis"]:
        raise DomainStateError("Условия, расчёт или получатель изменились. Нужен новый предпросмотр.")


async def read_destination(
    unit: UnitOfWorkPort, owner: CapitalOwner, currency: CurrencyCode, *, share: Decimal | None = None,
) -> PayoutDestination:
    binding = owner.wallet_binding
    if not owner.is_active or binding.client_id is None:
        return PayoutDestination(binding)
    wallet = await unit.clients.get_active_wallet(binding.client_id, lock=True)
    if wallet is None or await unit.capital_transfers.is_cash_account(binding.client_id, currency.value):
        return PayoutDestination(binding, wallet)
    account = await unit.transactions.get_active_account(binding.client_id, currency.value)
    with localcontext(prec=40):
        if account is None or (share is not None and quantize_amount(share, account.precision) != share):
            return PayoutDestination(binding, wallet)
    return PayoutDestination(binding, wallet, account.account_id, account.precision, account.balance)
