"""search: a row per page of every document's text (search_page, see soroka.search.index_pages), so a search reads
its hit lines from the pages that hold the words instead of the whole text, and knows their page. Filled here from
the documents' text: only this new table is written (no document row is locked); production's 235 documents and
2,400 pages take seconds.

Revision ID: 0026
"""
import logging

import sqlalchemy as sa
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")


def upgrade():
    op.execute("""
        CREATE TABLE IF NOT EXISTS search_page (
            document_id integer NOT NULL REFERENCES document(id) ON DELETE CASCADE,
            page_no integer NOT NULL,
            text text NOT NULL,
            vector tsvector NOT NULL,
            PRIMARY KEY (document_id, page_no))""")
    from soroka.search import GREEK, PAGE_UPSERT, page_rows

    bind = op.get_bind()
    ids = [i for (i,) in bind.execute(sa.text("SELECT id FROM document ORDER BY id"))]
    pages = 0
    for k in range(0, len(ids), 50):
        rows = []
        for d, content in bind.execute(sa.text("SELECT id, content FROM document WHERE id = ANY(:ids)"),
                                       {"ids": ids[k:k + 50]}):
            rows += [{"d": d, "n": n, "t": t, "g": t if GREEK.search(t) else ""}
                     for n, t in page_rows(content or "").items()]
        if rows:
            bind.execute(PAGE_UPSERT, rows)
            pages += len(rows)
    log.info("search_page: %d pages of %d documents", pages, len(ids))


def downgrade():
    op.execute("DROP TABLE IF EXISTS search_page")
