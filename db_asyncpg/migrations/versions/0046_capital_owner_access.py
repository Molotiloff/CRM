"""Version main-wallet bindings and grant personal statement access separately."""

from db_asyncpg.migrations.loader import execute_sql_file

revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file("0046_capital_owner_access.sql")


def downgrade() -> None:
    raise NotImplementedError("Capital wallet binding history must remain auditable")
