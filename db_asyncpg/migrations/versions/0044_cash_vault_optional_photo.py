"""Allow cash vault transfers without a Telegram photo."""

from alembic import op

revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("cash_vault_transfers_check", "cash_vault_transfers", type_="check")


def downgrade() -> None:
    raise NotImplementedError("Restoring the photo requirement can invalidate existing transfers")
