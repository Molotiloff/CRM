"""Persist wallet-transfer previews and link confirmed capital postings."""

from db_asyncpg.migrations.loader import execute_sql_file

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file("0047_capital_wallet_transfers.sql")


def downgrade() -> None:
    raise NotImplementedError("Confirmed capital transfers must remain auditable")
