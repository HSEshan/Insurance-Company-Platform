"""Persist notification email requests and retry deadlines."""

import sqlalchemy as sa

from alembic import op

revision = "0010_notification_outbox"
down_revision = "0009_endorsement_number_width"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = {col["name"] for col in inspector.get_columns("notifications")}
    for column in (
        sa.Column("email_requested_at", sa.DateTime(timezone=True)),
        sa.Column("email_next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("email_attempts", sa.Integer(), nullable=False, server_default="0"),
    ):
        if column.name not in existing:
            op.add_column("notifications", column)
    op.create_index(
        "ix_notifications_pending_email",
        "notifications",
        ["email_next_attempt_at"],
        postgresql_where=sa.text("email_requested_at IS NOT NULL AND sent_via_email IS FALSE"),
        if_not_exists=True,
    )


def downgrade() -> None:
    # Keep pending email requests across application rollbacks.
    pass
