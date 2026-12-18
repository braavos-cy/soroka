"""Permanent deletion of documents (Trash, Rejected, retention; GDPR §12): the document with its pages, rendered
files, originals nothing else uses and its ingest event.

Files are deleted only once the deletion of the rows is committed: deleted first, a commit that then failed left
documents whose files were gone. A stored original is shared by every file row with the same content, so it is
deleted only if no row has that content any more, checked under the lock ingest takes on it (lock_originals): an
upload of the same file at that moment either finished first (its row is seen, the file stays) or waits and then
stores the file again."""
import logging
import re
import time

from sqlalchemy import event, text
from sqlalchemy.orm import Session
from sqlalchemy.orm import Session as DB

from . import models as m
from .db import SessionLocal, lock_originals
from .pipeline.control import stop_processing_many
from .storage import storage

log = logging.getLogger("soroka.purge")
_PENDING = "purge_files"
ORPHAN_MIN_AGE = 24 * 3600  # a stored original no file row names is deleted once it is this old (seconds) ...
ORPHAN_MAX = 20  # ... unless there are more such files than this (and than 1 in 20 of the old ones)
_SHA = re.compile(r"[0-9a-f]{64}")


def purge(db: DB, *docs: m.Document) -> None:
    """Delete documents for good with everything derived from them. Many at once in one pass (emptying a large
    trash): processing is stopped and shared pages are looked up once for all of them. Caller commits; the files go
    once that commit succeeds."""
    docs = tuple(d for d in docs if d is not None)
    if not docs:
        return
    stop_processing_many(db, list(docs))  # no job keeps working on pages that are about to disappear
    files = db.info.setdefault(_PENDING, {"prefixes": [], "keys": [], "blobs": {}})
    doc_ids = [d.id for d in docs]
    page_ids = {pid for (pids,) in db.query(m.DocumentVersion.page_ids)
                .filter(m.DocumentVersion.document_id.in_(doc_ids)) for pid in pids or []}
    gone_pages = page_ids - _pages_used_elsewhere(db, page_ids, doc_ids)  # copied pages stay with their documents
    if gone_pages:
        db.query(m.Page).filter(m.Page.id.in_(gone_pages)).delete(synchronize_session=False)
        files["prefixes"] += [f"pages/{pid}" for pid in gone_pages]
    file_ids = {fid for d in docs for fid in d.source_file_ids or []}
    ev_ids = {d.ingest_event_id for d in docs if d.ingest_event_id}
    for d in docs:
        db.delete(d)
    db.flush()
    # file rows nothing uses any more (a page of another document may still be made from one)
    still_used = {f for (f,) in db.query(m.Page.file_original_id).filter(m.Page.file_original_id.in_(file_ids or [-1]))
                  .distinct()}
    for fo in db.query(m.FileOriginal).filter(m.FileOriginal.id.in_((file_ids - still_used) or [-1])).all():
        files["blobs"][fo.sha256] = fo.blob_key
        if fo.rendition_key:
            files["keys"].append(fo.rendition_key)
        db.delete(fo)
    db.flush()
    used_events = {e for (e,) in db.query(m.Document.ingest_event_id).filter(m.Document.ingest_event_id.in_(ev_ids or [-1]))
                   .distinct()}
    db.query(m.IngestEvent).filter(m.IngestEvent.id.in_((ev_ids - used_events) or [-1])).delete(
        synchronize_session=False)


@event.listens_for(Session, "after_commit")
def _delete_files(session: Session) -> None:
    files = session.info.pop(_PENDING, None)
    if not files:
        return
    st = storage()
    try:
        for prefix in files["prefixes"]:
            st.delete_prefix(prefix)
        for key in files["keys"]:
            st.delete(key)
        blobs = files["blobs"]
        if blobs:
            with SessionLocal() as db:
                lock_originals(db, blobs)
                used = {s for (s,) in db.query(m.FileOriginal.sha256).filter(m.FileOriginal.sha256.in_(list(blobs)))}
                for sha, key in blobs.items():
                    if sha not in used:
                        st.delete(key)
                db.commit()  # releases the locks
    except Exception:  # noqa: BLE001 - the rows are deleted: files left behind take space, nothing else
        log.exception("deleting the files of purged documents failed")


@event.listens_for(Session, "after_rollback")
def _forget_files(session: Session) -> None:
    session.info.pop(_PENDING, None)  # the rows are back: so are their files


def _pages_used_elsewhere(db: DB, page_ids: set[int], doc_ids: list[int]) -> set[int]:
    """Those of `page_ids` that versions of other documents hold (found through the page_ids index)."""
    if not page_ids:
        return set()
    return {r[0] for r in db.execute(text(
        "SELECT DISTINCT CAST(e AS int) FROM document_version v CROSS JOIN LATERAL jsonb_array_elements_text(v.page_ids) e "
        "WHERE v.page_ids @> ANY(CAST(:probes AS jsonb[])) AND v.document_id <> ALL(:docs) AND CAST(e AS int) = ANY(:ids)"),
        {"probes": [f"[{p}]" for p in page_ids], "docs": doc_ids, "ids": list(page_ids)})}


def sweep_orphan_originals(db: DB, min_age: float = ORPHAN_MIN_AGE) -> int:
    """Delete stored originals that no file row names, once older than `min_age`: an ingest that failed after the
    file was written (a database error, the API stopped) left it on disk for good. Only files named like the store
    names them (originals/<ab>/<sha256>); anything else is left alone. Checked again under the lock ingest and purge
    take on the same contents (lock_originals): an upload of the same file at that moment either committed its row
    first (the file stays) or waits and then stores the file again. Commits. Returns the number deleted."""
    root, cutoff = storage().path("originals"), time.time() - min_age
    old = {}
    for p in root.glob("*/*"):
        if _SHA.fullmatch(p.name) and p.parent.name == p.name[:2]:
            try:
                if p.stat().st_mtime < cutoff:
                    old[p.name] = f"originals/{p.parent.name}/{p.name}"
            except FileNotFoundError:
                pass
    used = _referenced(db, old)
    orphans = {sha: key for sha, key in old.items() if sha not in used}
    if not orphans:
        return 0
    if len(orphans) > max(ORPHAN_MAX, len(old) // 20):
        # failed ingests leave one now and then: this many means the files and the database do not belong together
        # (a restore half done, the wrong database): nothing is deleted until someone has looked
        log.error("%d of %d stored originals have no file row: none deleted (files and database do not match?)",
                  len(orphans), len(old))
        return 0
    lock_originals(db, orphans)
    used = _referenced(db, orphans)
    n = 0
    for sha, key in orphans.items():
        if sha not in used:
            storage().delete(key)
            n += 1
    db.commit()  # releases the locks
    return n


_RUN_FILE = re.compile(r"(render|thumb|text|words)-[0-9a-f]{8}\.(jpg|png|pdf|json)")  # as page runs name them


def sweep_orphan_page_files(db: DB, min_age: float = ORPHAN_MIN_AGE) -> int:
    """Delete a page's output files (render, thumbnail, text layer, words: as page runs name them) that the page no
    longer names, once older than `min_age`. A run killed before its commit (out of memory, the job timeout, a
    deploy) left its files for good: they went only with the page. A run lasts at most an hour (the job timeout) and
    writes new files only, so a day-old file the page does not name is not one about to be committed. Left alone:
    pages without a row, files named otherwise (originals, the original's thumbnail), and everything when more than
    a fifth of the old files would go (the files and the database do not belong together). Returns the number
    deleted."""
    root, cutoff = storage().path("pages"), time.time() - min_age
    old: dict[int, list[str]] = {}
    n_old = 0
    for d in (root.iterdir() if root.is_dir() else []):
        if not (d.name.isdigit() and d.is_dir()):
            continue
        for p in d.iterdir():
            try:
                if _RUN_FILE.fullmatch(p.name) and p.stat().st_mtime < cutoff:
                    old.setdefault(int(d.name), []).append(f"pages/{d.name}/{p.name}")
                    n_old += 1
            except FileNotFoundError:
                pass
    named = _page_files(db, list(old))
    orphans = [k for pid, keys in old.items() if pid in named for k in keys if k not in named[pid]]
    if not orphans:
        return 0
    if len(orphans) > max(ORPHAN_MAX, n_old // 5):
        log.error("%d of %d old page files are not named by their page: none deleted (files and database do not "
                  "match?)", len(orphans), n_old)
        return 0
    for k in orphans:
        storage().delete(k)
    return len(orphans)


EMPTY_EVENT_MIN_AGE = 24 * 3600  # seconds: a bot's reaction and the chat's context arrive within minutes


def purge_empty_events(db: DB, min_age: float = EMPTY_EVENT_MIN_AGE) -> int:
    """Delete ingest events that have neither a document nor a file once older than `min_age` and no reaction is
    waiting to be sent: a bot message whose file was already stored, or (before 5.13.4) such an upload. They kept
    the sender, caption and context with nothing that shows or purges them. Commits. Returns the number deleted."""
    n = db.execute(text(
        "DELETE FROM ingest_event e WHERE e.ingested_at < now() - make_interval(secs => :age) "
        "AND (e.reaction IS NULL OR e.reaction_sent_at IS NOT NULL) "
        "AND NOT EXISTS (SELECT 1 FROM document d WHERE d.ingest_event_id = e.id) "
        "AND NOT EXISTS (SELECT 1 FROM file_original f WHERE f.ingest_event_id = e.id)"), {"age": min_age}).rowcount
    db.commit()
    return n


def _page_files(db: DB, page_ids: list[int]) -> dict[int, set[str]]:
    """page id -> the files the page names, for those of these pages that have a row."""
    out = {}
    for i in range(0, len(page_ids), 1000):
        for pid, *keys in db.query(m.Page.id, m.Page.render_key, m.Page.thumb_key, m.Page.text_pdf_key,
                                   m.Page.words_key, m.Page.original_key).filter(m.Page.id.in_(page_ids[i:i + 1000])):
            out[pid] = set(keys) - {None}
    return out


def _referenced(db: DB, blobs: dict[str, str]) -> set[str]:
    """Those of these contents (sha256 -> stored key) a file row has, by content or by key."""
    out, shas = set(), list(blobs)
    for i in range(0, len(shas), 1000):
        part = shas[i:i + 1000]
        out |= {s for (s,) in db.query(m.FileOriginal.sha256).filter(m.FileOriginal.sha256.in_(part))}
        out |= {k.rsplit("/", 1)[-1] for (k,) in db.query(m.FileOriginal.blob_key)
                .filter(m.FileOriginal.blob_key.in_([blobs[s] for s in part]))}
    return out
