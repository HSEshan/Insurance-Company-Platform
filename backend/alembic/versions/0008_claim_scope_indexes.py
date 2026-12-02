"""Add indexes backing adjuster scope checks and customer claim/policy lists.

Revision ID: 0008_claim_indexes
Revises: 0007_two_factor
Create Date: 2026-12-02

Additive only. Idempotent (``IF NOT EXISTS``): fresh DBs already get these
indexes from ``metadata.create_all`` in ``0001_initial`` via the models.
Tables are small, so a plain (non-concurrent) CREATE INDEX is fine.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0008_claim_indexes"
down_revision: str | None = "0007_two_factor"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# (index name, table, columns)
INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("ix_claims_adjuster_id_policy_id", "claims", ["adjuster_id", "policy_id"]),
    ("ix_claims_adjuster_id_customer_id", "claims", ["adjuster_id", "customer_id"]),
    ("ix_claims_customer_id", "claims", ["customer_id"]),
    ("ix_policies_customer_id", "policies", ["customer_id"]),
)


def upgrade() -> None:
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns, if_not_exists=True)


def downgrade() -> None:
    for name, table, _columns in reversed(INDEXES):
        op.drop_index(name, table_name=table, if_exists=True)
