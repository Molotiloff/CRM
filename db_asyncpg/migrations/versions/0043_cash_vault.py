"""Audit RUB-only transfers between a city cash chat and its vault."""

from db_asyncpg.migrations.loader import execute_sql_file

revision = "0043"
down_revision = "0042"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file("0043_cash_vault.sql")


def downgrade() -> None:
    raise NotImplementedError("Cash vault operations must remain auditable")
