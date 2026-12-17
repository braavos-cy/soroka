"""Two lookups that read a whole table every time:
* "is this query word in the vocabulary" (search_word LIKE 'word%', once per query word of 4+ letters): the
  database's collation (en_US.utf8) keeps the primary key from answering a LIKE, 12 ms per word at 129k words;
* "which documents hold this page" (document.current_version_id, on every page job and page edit).
Built CONCURRENTLY: ingests and searches go on while they are made (a second at most on production's size).

Revision ID: 0025
"""
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

INDEXES = {
    "ix_search_word_prefix": "search_word (word varchar_pattern_ops)",
    "ix_document_current_version_id": "document (current_version_id)",
}


def upgrade():
    with op.get_context().autocommit_block():
        for name, on in INDEXES.items():
            if _invalid(name):  # left by an interrupted build: IF NOT EXISTS would keep it
                op.execute(f"DROP INDEX CONCURRENTLY {name}")
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {on}")


def _invalid(name: str) -> bool:
    import sqlalchemy as sa
    return bool(op.get_bind().execute(sa.text(
        "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = :n AND NOT i.indisvalid"),
        {"n": name}).first())


def downgrade():
    with op.get_context().autocommit_block():
        for name in INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
