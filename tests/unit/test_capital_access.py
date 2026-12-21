from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest

from domain import DomainStateError, DomainValidationError
from domain.user_role import UserRole
from services.capital.access import require_operator, require_preview_actor
from services.capital.bindings import CapitalStatementBindings, CapitalWalletBindings
from services.capital.models import CapitalActor, CreateCapitalOwner, PayoutKind, WalletBinding
from services.capital.owners import CapitalOwners
from services.capital.ports import CapitalStatementRepositoryPort
from services.capital.statements import CapitalStatements

MANAGER = CapitalActor(telegram_user_id=115, role=UserRole.manager)
VIEWER = CapitalActor(telegram_user_id=116, role=None)


@pytest.mark.parametrize("role", [UserRole.manager, UserRole.admin])
def test_capital_operator_requires_verified_manager_or_admin(role: UserRole) -> None:
    assert require_operator(CapitalActor(telegram_user_id=115, role=role)) == 115


@pytest.mark.parametrize(
    "actor",
    [
        VIEWER,
        CapitalActor(telegram_user_id=None, role=UserRole.admin),
        CapitalActor(telegram_user_id=0, role=UserRole.manager),
        CapitalActor(telegram_user_id=116, role=UserRole.accountant),
    ],
)
def test_anonymous_or_other_roles_cannot_act_for_capital(actor: CapitalActor) -> None:
    with pytest.raises(DomainStateError, match="менеджера или админа"):
        require_operator(actor)


def test_preview_is_bound_to_the_actor_and_wallet_version() -> None:
    with pytest.raises(DomainStateError, match="другим сотрудником"):
        require_preview_actor(MANAGER, 116)
    with pytest.raises(DomainStateError, match="Нужен новый предпросмотр"):
        WalletBinding(5, 6, 1).require_current(WalletBinding(5, 6, 3))


async def test_personal_viewer_has_no_work_permissions() -> None:
    uow_factory = Mock()
    reader = Mock(spec=CapitalStatementRepositoryPort)
    command = CreateCapitalOwner(name="Test owner", payout_kind=PayoutKind.FIXED_INTEREST)

    with pytest.raises(DomainStateError):
        await CapitalOwners(uow_factory).create(VIEWER, command)
    with pytest.raises(DomainStateError):
        await CapitalOwners(uow_factory).search(VIEWER, "Test")
    with pytest.raises(DomainStateError):
        await CapitalWalletBindings(uow_factory).preview(VIEWER, owner_id=5, client_id=6)
    with pytest.raises(DomainStateError):
        await CapitalStatementBindings(uow_factory).preview(VIEWER, owner_id=5, telegram_user_id=116)
    with pytest.raises(DomainStateError):
        await CapitalStatements(reader).work(VIEWER, owner_id=5)
    with pytest.raises(DomainStateError):
        await CapitalStatements(reader).turnover(VIEWER)
    with pytest.raises(DomainStateError):
        await CapitalStatements(reader).owner_balances(VIEWER)

    uow_factory.assert_not_called()
    reader.get_work_statement.assert_not_awaited()
    reader.get_turnover.assert_not_awaited()
    reader.get_owner_balances.assert_not_awaited()


@pytest.mark.parametrize("telegram_user_id", [0, None])
async def test_missing_personal_identity_fails_before_read(telegram_user_id: int | None) -> None:
    reader = Mock(spec=CapitalStatementRepositoryPort)
    reader.get_personal_statement = AsyncMock()
    with pytest.raises(DomainStateError, match="Личная выписка недоступна"):
        await CapitalStatements(reader).personal(telegram_user_id, owner_id=5)
    reader.get_personal_statement.assert_not_awaited()


async def test_blank_names_and_invalid_telegram_id_fail_before_writing() -> None:
    uow_factory = Mock()
    command = CreateCapitalOwner(name="  ", payout_kind=PayoutKind.PROFIT_SHARE)
    with pytest.raises(DomainValidationError, match="имя вкладчика"):
        await CapitalOwners(uow_factory).create(MANAGER, command)
    with pytest.raises(DomainValidationError, match="имя для поиска"):
        await CapitalOwners(uow_factory).search(MANAGER, " ")
    with pytest.raises(DomainValidationError, match="Telegram user_id"):
        await CapitalStatementBindings(uow_factory).preview(MANAGER, owner_id=5, telegram_user_id=-1)
    uow_factory.assert_not_called()
