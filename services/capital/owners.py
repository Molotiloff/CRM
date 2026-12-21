from __future__ import annotations

from dataclasses import replace

from domain import DomainStateError, DomainValidationError
from services.unit_of_work import UnitOfWorkFactory

from .access import require_operator, require_owner
from .models import CapitalActor, CapitalOwner, CreateCapitalOwner


class CapitalOwners:
    def __init__(self, unit_of_work_factory: UnitOfWorkFactory) -> None:
        self._unit_of_work = unit_of_work_factory

    async def list_owners(self, actor: CapitalActor) -> tuple[CapitalOwner, ...]:
        require_operator(actor)
        async with self._unit_of_work() as unit_of_work:
            return await unit_of_work.capital_owners.list_owners()

    async def search(self, actor: CapitalActor, name: str) -> tuple[CapitalOwner, ...]:
        require_operator(actor)
        name = name.strip()
        if not name:
            raise DomainValidationError("Укажите имя для поиска вкладчика.")
        async with self._unit_of_work() as unit_of_work:
            return await unit_of_work.capital_owners.search_owners(name)

    async def get(self, actor: CapitalActor, *, owner_id: int) -> CapitalOwner:
        require_operator(actor)
        async with self._unit_of_work() as unit:
            return await require_owner(unit.capital_owners, owner_id, lock=False)

    async def create(self, actor: CapitalActor, command: CreateCapitalOwner) -> CapitalOwner:
        require_operator(actor)
        name = command.name.strip()
        if not name:
            raise DomainValidationError("Укажите имя вкладчика.")
        async with self._unit_of_work() as unit_of_work:
            owner = await unit_of_work.capital_owners.create_owner(replace(command, name=name))
            if owner is None:
                raise DomainStateError("Вкладчик с таким именем уже существует. Выберите карточку по ID.")
            await unit_of_work.commit()
            return owner
