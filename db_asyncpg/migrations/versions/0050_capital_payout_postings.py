"""Post capital payouts and keep split shares and corrections auditable."""

from db_asyncpg.migrations.loader import execute_sql_file

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file("0050_capital_payout_postings.sql")


def downgrade() -> None:
    raise NotImplementedError("Posted capital payouts and corrections must remain auditable")
