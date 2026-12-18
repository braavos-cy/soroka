"""users: the "Show documents from subfolders" preference is gone (a folder lists only its own documents).

Revision ID: 0029
"""
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade():
    op.execute('ALTER TABLE "user" DROP COLUMN IF EXISTS include_subfolders')


def downgrade():
    op.execute('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS include_subfolders BOOLEAN NOT NULL DEFAULT false')
