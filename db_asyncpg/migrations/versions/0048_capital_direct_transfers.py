"""Track direct capital facts, their claims and withdrawal reservations."""

from db_asyncpg.migrations.loader import execute_sql_file

revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file("0048_capital_direct_transfers.sql")


def downgrade() -> None:
    raise NotImplementedError("Direct capital facts and reservations must remain auditable")
