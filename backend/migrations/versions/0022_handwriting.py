"""Handwriting reading (soroka/pipeline/handwriting.py): the lines of each page's reading that Tesseract read badly,
with the line classifier's score, and what the night reader made of them.

Revision ID: 0022
"""
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE IF NOT EXISTS hw_page (
            page_id integer PRIMARY KEY REFERENCES page (id) ON DELETE CASCADE,
            words_key varchar(300),
            lines integer NOT NULL DEFAULT 0,
            done integer NOT NULL DEFAULT 0,
            scanned_at timestamptz NOT NULL DEFAULT now(),
            applied_at timestamptz
        )""")
    op.execute("""
        CREATE TABLE IF NOT EXISTS hw_line (
            id bigserial PRIMARY KEY,
            page_id integer NOT NULL REFERENCES page (id) ON DELETE CASCADE,
            line jsonb NOT NULL,
            box jsonb NOT NULL,
            crop jsonb NOT NULL,
            crop_hash varchar(40) NOT NULL,
            score double precision NOT NULL DEFAULT 0,
            old_text text NOT NULL DEFAULT '',
            text text,
            status varchar(12) NOT NULL DEFAULT 'pending',
            model varchar(60) NOT NULL DEFAULT '',
            seconds double precision,
            read_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now()
        )""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_hw_line_page_id ON hw_line (page_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_hw_line_crop_hash ON hw_line (crop_hash)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_hw_line_pending ON hw_line (score DESC) WHERE status = 'pending'")


def downgrade():
    op.execute("DROP TABLE IF EXISTS hw_line")
    op.execute("DROP TABLE IF EXISTS hw_page")
