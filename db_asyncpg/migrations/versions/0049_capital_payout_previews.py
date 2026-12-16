"""Persist approved calculation inputs and immutable capital payout previews."""

from db_asyncpg.migrations.loader import execute_sql_file

revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file("0049_capital_payout_previews.sql")


def downgrade() -> None:
    raise NotImplementedError("Capital payout approval history must remain auditable")
