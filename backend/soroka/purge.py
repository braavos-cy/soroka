"""Permanent deletion of documents (Trash, Rejected, retention; GDPR §12): the document with its pages, rendered
files, originals nothing else uses and its ingest event."""
from sqlalchemy import text
from sqlalchemy.orm import Session as DB

from . import models as m
from .db import lock_originals
from .storage import storage


def purge(db: DB, *docs: m.Document) -> None:
    """Delete documents for good with everything derived from them. Many at once in one pass (emptying a large
    trash): processing is stopped and shared pages are looked up once for all of them. Caller commits."""
    docs = tuple(d for d in docs if d is not None)
    if not docs:
        return
    from .pipeline.runner import stop_processing_many  # lazy: keeps OpenCV out of the API's startup
    stop_processing_many(db, list(docs))  # no job keeps working on pages that are about to disappear
    st = storage()
    doc_ids = [d.id for d in docs]
    page_ids = {pid for (pids,) in db.query(m.DocumentVersion.page_ids)
                .filter(m.DocumentVersion.document_id.in_(doc_ids)) for pid in pids or []}
    for pid in page_ids - _pages_used_elsewhere(db, page_ids, doc_ids):  # copied pages stay with their documents
        pg = db.get(m.Page, pid)
        if pg:
            st.delete_prefix(f"pages/{pid}")
            db.delete(pg)
    file_ids = {fid for d in docs for fid in d.source_file_ids or []}
    ev_ids = {d.ingest_event_id for d in docs if d.ingest_event_id}
    for d in docs:
        db.delete(d)
    db.flush()
    # an upload of the same file at this moment either finished first (its row is counted below) or waits until this
    # purge is committed (and then stores the file again)
    files = db.query(m.FileOriginal.sha256).filter(m.FileOriginal.id.in_(file_ids or [-1])).all()
    lock_originals(db, (sha for (sha,) in files))
    for fid in file_ids:
        fo = db.get(m.FileOriginal, fid)
        if fo is None or db.query(m.Page).filter_by(file_original_id=fid).count():
            continue
        others = db.query(m.FileOriginal).filter(m.FileOriginal.sha256 == fo.sha256, m.FileOriginal.id != fid).count()
        if not others:
            st.delete(fo.blob_key)
        st.delete(fo.rendition_key)
        db.delete(fo)
    for ev_id in ev_ids:
        if not db.query(m.Document).filter_by(ingest_event_id=ev_id).count():
            ev = db.get(m.IngestEvent, ev_id)
            if ev:
                db.delete(ev)


def _pages_used_elsewhere(db: DB, page_ids: set[int], doc_ids: list[int]) -> set[int]:
    """Those of `page_ids` that versions of other documents hold (found through the page_ids index)."""
    if not page_ids:
        return set()
    return {r[0] for r in db.execute(text(
        "SELECT DISTINCT CAST(e AS int) FROM document_version v CROSS JOIN LATERAL jsonb_array_elements_text(v.page_ids) e "
        "WHERE v.page_ids @> ANY(CAST(:probes AS jsonb[])) AND v.document_id <> ALL(:docs) AND CAST(e AS int) = ANY(:ids)"),
        {"probes": [f"[{p}]" for p in page_ids], "docs": doc_ids, "ids": list(page_ids)})}
