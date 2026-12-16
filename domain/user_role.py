from enum import StrEnum


class UserRole(StrEnum):
    cashier = "cashier"
    manager = "manager"
    accountant = "accountant"
    owner = "owner"
    admin = "admin"


ROLE_LEVELS: dict[UserRole, int] = {
    UserRole.cashier: 10,
    UserRole.manager: 20,
    UserRole.accountant: 30,
    UserRole.owner: 40,
    UserRole.admin: 50,
}
