from db_asyncpg.ports.clients import ActiveClientWallet, ActiveClientWalletRepositoryPort
from domain import DomainStateError
from domain.user_role import ROLE_LEVELS, UserRole

from .models import CapitalActor, CapitalOwner
from .ports import CapitalOwnerRepositoryPort


def require_operator(actor: CapitalActor) -> int:
    actor_id = actor.telegram_user_id
    if actor_id is None or actor_id <= 0 or actor.role not in (UserRole.manager, UserRole.admin):
        raise DomainStateError("Доступ к рабочим действиям оборотки только для менеджера или админа.")
    return actor_id


def require_preview_actor(actor: CapitalActor, preview_actor_id: int) -> int:
    actor_id = require_operator(actor)
    if actor_id != preview_actor_id:
        raise DomainStateError("Предпросмотр создан другим сотрудником.")
    return actor_id


def require_capital_reader(actor: CapitalActor) -> None:
    if (actor.telegram_user_id is None or actor.telegram_user_id <= 0 or actor.role is None
            or ROLE_LEVELS[actor.role] < ROLE_LEVELS[UserRole.manager]):
        raise DomainStateError("Просмотр оборотки доступен с роли менеджера.")


async def require_owner(
    repository: CapitalOwnerRepositoryPort, owner_id: int, *, lock: bool, active_only: bool = True,
) -> CapitalOwner:
    owner = await repository.get_owner(owner_id, lock=lock)
    if owner is None or (active_only and not owner.is_active):
        raise DomainStateError("Вкладчик отсутствует или неактивен.")
    return owner


async def require_active_wallet(
    repository: ActiveClientWalletRepositoryPort, client_id: int, *, lock: bool,
) -> ActiveClientWallet:
    wallet = await repository.get_active_wallet(client_id, lock=lock)
    if wallet is None:
        raise DomainStateError("Действующий клиентский кошелёк не найден.")
    return wallet
