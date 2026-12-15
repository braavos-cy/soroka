"""folder.is_system: the flag of the Inbox system folder, removed in 0002 and unused since (it was still checked
on every folder change).

Revision ID: 0021
"""
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE folder DROP COLUMN IF EXISTS is_system")


def downgrade():
    op.execute("ALTER TABLE folder ADD COLUMN IF NOT EXISTS is_system boolean NOT NULL DEFAULT false")
