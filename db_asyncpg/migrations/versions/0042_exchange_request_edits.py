"""Remember applied exchange edits, including edits without ledger movements."""

from db_asyncpg.migrations.loader import execute_sql_file

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file("0042_exchange_request_edits.sql")


def downgrade() -> None:
    raise NotImplementedError("Dropping edit history would allow older operations to be replayed")
