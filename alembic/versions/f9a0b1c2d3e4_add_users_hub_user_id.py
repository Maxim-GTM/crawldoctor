"""add users.hub_user_id

The GTM Hub's id for a person, stored when they sign in through the hub. Personal API keys
(X-API-Key) are checked with the hub by this id, so a key stops when its owner loses access.
NULL until their first sign-in after this migration; a key whose owner has none is refused.

A nullable column without a default: no table rewrite, and the previous image ignores it.

Revision ID: f9a0b1c2d3e4
Revises: e8f9a0b1c2d3
Create Date: 2026-12-20

"""
from alembic import op


revision = 'f9a0b1c2d3e4'
down_revision = 'e8f9a0b1c2d3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS hub_user_id VARCHAR(255)")


def downgrade() -> None:
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS hub_user_id")
