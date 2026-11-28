"""GIN indexes for "this array holds that id": the documents of a file (duplicate check on every upload) and the
document versions holding a page (edits, processing, finalizing). Without them every lookup read every row.

Revision ID: 0013
"""
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE INDEX IF NOT EXISTS ix_document_source_files ON document USING gin (source_file_ids jsonb_path_ops)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_document_version_pages ON document_version "
               "USING gin (page_ids jsonb_path_ops)")


def downgrade():
    op.execute("DROP INDEX IF EXISTS ix_document_source_files")
    op.execute("DROP INDEX IF EXISTS ix_document_version_pages")
