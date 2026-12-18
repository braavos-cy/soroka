"""search: documents longer than 400,000 characters are indexed again, so the words past that point are found too
(see soroka.search.MAX_BODY; 2 documents on production, a second or two). After 0026: indexing writes search_page.

Revision ID: 0027
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.orm import Session

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade():
    from soroka.search import MAX_BODY

    ids = [i for (i,) in op.get_bind().execute(
        sa.text("SELECT id FROM document WHERE length(content) > :n ORDER BY id"), {"n": MAX_BODY})]
    if not ids:  # a new install: the models below may already describe a later schema
        return
    from soroka import models as m
    from soroka.search import index_documents

    db = Session(bind=op.get_bind())
    for i in ids:
        doc = db.get(m.Document, i)
        if doc is not None:
            index_documents(db, [doc])
            db.flush()
            db.expunge_all()


def downgrade():
    pass  # the extra words in the index do no harm to the previous code
