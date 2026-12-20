"""Polar Flow link and its nights (sleep and Nightly Recharge), kept apart from Garmin's days."""
from alembic import op
import sqlalchemy as sa

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "polar_account",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.String(40), nullable=False),
        sa.Column("access_token", sa.Text, nullable=False),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_sync_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.Text, nullable=False, server_default=""),
    )
    op.create_table(
        "polar_nights",
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("raw", sa.Text, nullable=False, server_default="{}"),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("polar_nights")
    op.drop_table("polar_account")
