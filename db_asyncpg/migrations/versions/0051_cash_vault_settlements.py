"""Allow cash requests to settle against the RUB vault."""

from db_asyncpg.migrations.loader import execute_sql_file

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file("0051_cash_vault_settlements.sql")


def downgrade() -> None:
    raise NotImplementedError("Cash vault settlements must remain auditable")
