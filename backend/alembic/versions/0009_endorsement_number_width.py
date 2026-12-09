"""Widen endorsements.endorsement_number from VARCHAR(20) to VARCHAR(40).

Revision ID: 0009_endorsement_number_width
Revises: 0008_claim_indexes
Create Date: 2026-12-09

Endorsement numbers are ``END-{policy_number}-NNN``. policy_number is
VARCHAR(30), so a number can be up to 38 characters; real ones such as
``END-AUTO-2026-004201-001`` are 24, which VARCHAR(20) rejects on INSERT.
Widening a VARCHAR in Postgres is a catalog-only change: no data is
rewritten and no existing value changes.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0009_endorsement_number_width"
down_revision: str | None = "0008_claim_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column(
        "endorsements",
        "endorsement_number",
        existing_type=sa.String(length=20),
        type_=sa.String(length=40),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Fails if any stored number is longer than 20 characters; that is the
    # intended behaviour (never truncate data).
    op.alter_column(
        "endorsements",
        "endorsement_number",
        existing_type=sa.String(length=40),
        type_=sa.String(length=20),
        existing_nullable=True,
    )
