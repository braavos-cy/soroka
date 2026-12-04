"""Searchable PDFs are put together on download (pdfout.py) instead of stored: the page image was kept three times
(render, page PDF, document PDF).

page.pdf_key -> page.text_pdf_key: an image page keeps only Tesseract's invisible text layer (its stored page PDF
with the image taken out: what `textonly_pdf=1` gives); a born-digital page keeps nothing (its page is copied from
the source). document.pdf_key goes, with every stored document PDF.

Revision ID: 0016
"""
import logging

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")


def upgrade():
    op.alter_column("page", "pdf_key", new_column_name="text_pdf_key")
    op.drop_column("document", "pdf_key")
    # the files after the schema change is committed: workers started with this version use the new column at
    # once, and converting the files takes a while. A page re-processed meanwhile is left as the worker wrote it.
    with op.get_context().autocommit_block():
        _convert_files(op.get_bind())


def _convert_files(bind) -> None:
    from soroka.storage import storage

    st = storage()
    rows = bind.execute(sa.text("SELECT id, kind, text_pdf_key FROM page WHERE text_pdf_key IS NOT NULL")).all()
    done = failed = 0
    for pid, kind, old in rows:
        new = None
        if kind == "image":
            try:
                new = old.replace("/page-", "/text-")
                st.put(new, _text_layer(st.get(old)))
            except FileNotFoundError:  # replaced by a worker meanwhile
                continue
            except Exception:  # noqa: BLE001 - a damaged file: the page's PDF page is then the image alone
                log.warning("page %s: text layer not kept", pid, exc_info=True)
                st.delete(new)
                new = None
                failed += 1
        n = bind.execute(sa.text("UPDATE page SET text_pdf_key = :new WHERE id = :i AND text_pdf_key = :old"),
                         {"new": new, "i": pid, "old": old}).rowcount
        if n:
            st.delete(old)
            done += 1
        elif new:
            st.delete(new)
    st.delete_prefix("documents")  # only the document PDFs were kept there
    log.info("page PDFs: %d converted, %d without a text layer", done, failed)


def _text_layer(data: bytes) -> bytes:
    """A Tesseract page PDF without its image: the invisible text alone."""
    import io

    import pikepdf

    with pikepdf.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[0]
        xobjects = page.Resources.get("/XObject")
        images = {str(k) for k, v in (xobjects or {}).items() if v.get("/Subtype") == "/Image"}
        ops = [(a, o) for a, o in pikepdf.parse_content_stream(page)
               if not (str(o) == "Do" and a and str(a[0]) in images)]
        page.Contents = pdf.make_stream(pikepdf.unparse_content_stream(ops))
        for k in images:
            del xobjects[k]
        if xobjects is not None and not len(xobjects):
            del page.Resources["/XObject"]
        buf = io.BytesIO()
        pdf.save(buf)  # objects nothing refers to any more (the image) are not written
        return buf.getvalue()


def downgrade():
    op.add_column("document", sa.Column("pdf_key", sa.String(300)))
    op.alter_column("page", "text_pdf_key", new_column_name="pdf_key")
