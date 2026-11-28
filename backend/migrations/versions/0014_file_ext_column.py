"""file_original.ext: the file type (extension in lower case, jpeg = jpg, tif = tiff, "" without one) stored with
the row. Worked out by a regular expression on every list filter and every file-type count, it cost seconds on a
large archive.

Revision ID: 0014
"""
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade():
    from soroka.models import FILE_EXT_SQL
    op.execute(f"ALTER TABLE file_original ADD COLUMN IF NOT EXISTS ext VARCHAR(10) GENERATED ALWAYS AS ({FILE_EXT_SQL}) STORED")


def downgrade():
    op.execute("ALTER TABLE file_original DROP COLUMN IF EXISTS ext")
