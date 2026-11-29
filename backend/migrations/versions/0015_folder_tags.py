"""folder_tag: tags on folders themselves (shown on the folder's card in the document list).

Revision ID: 0015
"""
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""CREATE TABLE IF NOT EXISTS folder_tag (
        folder_id INTEGER NOT NULL REFERENCES folder(id) ON DELETE CASCADE,
        tag_id INTEGER NOT NULL REFERENCES tag(id) ON DELETE CASCADE,
        PRIMARY KEY (folder_id, tag_id))""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_folder_tag_tag_id ON folder_tag (tag_id)")


def downgrade():
    op.execute("DROP TABLE IF EXISTS folder_tag")
