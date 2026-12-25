"""Store repeated submissions with the business transaction."""

import sqlalchemy as sa

from alembic import op

revision = "0010_idempotency_keys"
down_revision = "0009_endorsement_number_width"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The initial migration creates current metadata on a fresh installation.
    if sa.inspect(op.get_bind()).has_table("idempotency_keys"):
        return
    op.create_table(
        "idempotency_keys",
        sa.Column("created_id", sa.UUID(), primary_key=True),
        sa.Column(
            "user_id", sa.UUID(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("operation", sa.String(), nullable=False),
        sa.Column("key", sa.String(128), nullable=False),
        sa.Column("body_digest", sa.String(64), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("user_id", "operation", "key"),
    )
    op.create_index("ix_idempotency_keys_created_at", "idempotency_keys", ["created_at"])


def downgrade() -> None:
    # Keep completed submissions across application rollbacks.
    pass
