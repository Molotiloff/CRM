"""Separate capital balances by currency and preserve legacy RUB history."""

from db_asyncpg.migrations.loader import execute_sql_file

revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None


def upgrade() -> None:
    execute_sql_file("0045_capital_currency.sql")


def downgrade() -> None:
    raise NotImplementedError("Narrowing the capital schema can invalidate financial history")
