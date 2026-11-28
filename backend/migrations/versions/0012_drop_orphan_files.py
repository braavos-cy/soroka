"""file_original: drop the rows duplicate uploads left behind (no document and no page uses them). They also kept
the stored file of the document they duplicated from being deleted with it; such files are removed now.

Revision ID: 0012
"""
import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    from soroka.storage import storage

    bind = op.get_bind()
    orphans = bind.execute(sa.text("""
        SELECT f.id, f.blob_key, f.sha256, f.rendition_key FROM file_original f
        WHERE NOT EXISTS (SELECT 1 FROM document d WHERE d.source_file_ids @> jsonb_build_array(f.id))
          AND NOT EXISTS (SELECT 1 FROM page p WHERE p.file_original_id = f.id)""")).all()
    for fid, blob, sha, rendition in orphans:
        bind.execute(sa.text("DELETE FROM file_original WHERE id = :i"), {"i": fid})
        if not bind.execute(sa.text("SELECT 1 FROM file_original WHERE sha256 = :s LIMIT 1"), {"s": sha}).first():
            storage().delete(blob)
        storage().delete(rendition)


def downgrade():
    pass
