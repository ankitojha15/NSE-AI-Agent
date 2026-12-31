"""Keep the scheduler activation cutoff across restarts."""
from alembic import op
import sqlalchemy as sa

revision = "e5f6a7b8c9d0"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "result_monitor",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("activated_ist", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("result_monitor")
