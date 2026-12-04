"""Indexes for the data fingerprint every open tab polls (/api/stats: newest change of documents and pages) and for
the page status lookups (stuck pages, failed pages). Without them each poll read both tables in full.

Revision ID: 0017
"""
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE INDEX IF NOT EXISTS ix_document_updated_at ON document (updated_at)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_page_updated_at ON page (updated_at)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_page_status ON page (status)")


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_document_updated_at")
    op.execute("DROP INDEX IF EXISTS ix_page_updated_at")
    op.execute("DROP INDEX IF EXISTS ix_page_status")
