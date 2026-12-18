"""A document's life outside the image work: finishing it once its pages are done (finalize_document), rejecting
it, stopping, resuming and cancelling its jobs, and finding work that was lost (a worker killed mid-job, a queue
that was down). Kept out of runner.py, which loads OpenCV and the models: the API and the scheduler use these
without either (they imported them lazily from runner, and some of its private helpers)."""
import logging
import time
from datetime import timedelta

from sqlalchemy import text as sa_text

from .. import appsettings
from .. import models as m
from .. import reactions
from ..db import SessionLocal, now
from ..jobs import enqueue_document, enqueue_page, forget_waiting_page_jobs
from ..search import NO_TEXT, current_page_ids, documents_with_page, index_document
from .recipe import normalize

log = logging.getLogger("soroka.pipeline")


TIER_RANK = {"high": 0, "medium": 1, "low": 2}


def worst(tiers) -> str:
    ts = [t for t in tiers if t in TIER_RANK]
    return max(ts, key=TIER_RANK.get) if ts else "high"


def document_tier(pages) -> str:
    """A document's badge: its worst page, leaving out pages a person accepted or corrected (they are checked);
    a failed page always counts."""
    return worst(p.tier for p in pages if p.status == "error" or not p.reviewed)


# ---------------------------------------------------------------- document level
def finalize_document(document_id: int) -> None:
    db = SessionLocal()
    try:
        # row lock: page jobs finishing at the same time finalize one after the other, not interleaved
        db.execute(sa_text("SELECT id FROM document WHERE id = :i FOR UPDATE"), {"i": document_id})
        # without its text: all but the last page job return before it is rebuilt (a few MB for a long document)
        doc = db.get(m.Document, document_id, options=NO_TEXT)
        if doc is None or doc.current_version_id is None or doc.trashed_at is not None or doc.status == "stopped":
            return
        v = db.get(m.DocumentVersion, doc.current_version_id)
        # one cheap question first: every page job of a document calls this, and all but the last find pages still
        # to do. Loading every page one query each before asking made a long document cost pages² queries (90 000
        # for 300 pages), all under this lock.
        if db.query(m.Page.id).filter(m.Page.id.in_(v.page_ids or [-1]),
                                      m.Page.status.in_(("queued", "processing"))).first() is not None:
            return  # another job will finalize
        by_id = {p.id: p for p in db.query(m.Page).filter(m.Page.id.in_(v.page_ids or [-1])).populate_existing()}
        pages = [by_id[pid] for pid in v.page_ids if pid in by_id]
        doc.page_count = len(pages)
        doc.content = "\n\f\n".join(p.text or "" for p in pages)
        doc.tier = document_tier(pages)
        langs = [p.language for p in pages if p.language]
        doc.language = max(set(langs), key=langs.count) if langs else ""
        doc.needs_review = any(p.tier == "low" and not p.reviewed for p in pages)
        errors = [p for p in pages if p.status == "error"]

        forced = force_saved(doc)
        manual = _manual_acceptances(db, pages)
        accept = [("non_document" if manual[p.id] == "non_document" else
                   ((p.stages or {}).get("acceptance", {}).get("info", {}) or {}).get("value")) for p in pages
                  if p.kind == "image"]
        manual_doc = "document" in manual.values()
        all_image = pages and all(p.kind == "image" for p in pages)
        # every page marked "not a document" by hand: rejected even when force-saved or accepted before (as a
        # single page marked so is, at once: edit_page)
        all_marked = all_image and all(manual[p.id] == "non_document" for p in pages)
        if all_marked or (all_image and not forced and not manual_doc and accept
                          and all(a == "non_document" for a in accept)):
            reject(db, doc, "marked_non_document" if all_marked else "classified_non_document")
            reactions.on_finalized(db, doc)
            db.commit()
            return
        if doc.status != "rejected":
            doc.status = "error" if errors and len(errors) == len(pages) else "ready"
            doc.status_detail = f"{len(errors)} page(s) failed" if errors else ""
            if doc.status == "ready" and doc.accepted_at is None:
                doc.accepted_at = now()  # from now on never rejected by the classifier (see force_saved)
            # no longer rejected (however it got here): its rejection record goes, or retention deleted the
            # document for good when the record expired
            db.query(m.RejectedItem).filter_by(document_id=doc.id).delete()
        index_document(db, doc)
        reactions.on_finalized(db, doc)
        db.commit()
    finally:
        db.close()


def reject(db, doc: m.Document, reason: str) -> None:
    doc.status = "rejected"
    from sqlalchemy import func
    size = db.query(func.coalesce(func.sum(m.FileOriginal.size), 0)).filter(
        m.FileOriginal.id.in_(doc.source_file_ids or [-1])).scalar()
    days = appsettings.get(db, "rejected_days")
    ri = db.query(m.RejectedItem).filter_by(document_id=doc.id).one_or_none()
    if ri is None:
        ri = m.RejectedItem(document_id=doc.id)
        db.add(ri)
    ri.reason, ri.size, ri.rejected_at, ri.expires_at = reason, size, now(), now() + timedelta(days=days)
    ri.scores = {}
    index_document(db, doc)


# ---------------------------------------------------------------- stop / resume
def halted(doc: m.Document | None) -> bool:
    """Trashed, rejected or deleted documents are not processed; restore / rescue resumes them."""
    return doc is None or doc.trashed_at is not None or doc.status == "rejected"


def _cancel_jobs(page_ids: set[int], doc_ids: set[int] = frozenset()) -> None:
    """Remove waiting jobs for these pages (and the documents' split jobs) from the queues and kill running ones.
    Killing ends the worker's DB transaction, which releases its lock on the page row.
    Reads every waiting job once: with thousands queued that is the slow part, so stop many documents in one call."""
    from rq.command import send_stop_job_command
    from rq.job import Job
    from rq.registry import StartedJobRegistry

    from ..jobs import queue, redis

    def ours(job) -> bool:
        fn = job.func_name or ""
        return bool(job.args) and ((fn.endswith("process_page_job") and job.args[0] in page_ids)
                                   or (fn.endswith("process_document") and job.args[0] in doc_ids))

    for name in ("high", "default", "low"):
        # waiting jobs are removed: left in the queue they would run after a restore, ahead of (and twice with)
        # the pages the restore queues, starting the document somewhere in the middle
        q = queue(name)
        ids = q.get_job_ids()
        for i in range(0, len(ids), 500):
            for job in Job.fetch_many(ids[i:i + 500], connection=redis()):
                if job is not None and ours(job):
                    q.remove(job.id)
                    job.delete()
        reg = StartedJobRegistry(queue=q)
        for job_id in reg.get_job_ids():
            try:
                job = q.fetch_job(job_id.split(":")[0])  # registry entries are 'job_id:execution_id' in RQ 2
                if job is not None and ours(job):
                    send_stop_job_command(redis(), job.id)
            except Exception:  # noqa: BLE001 - the job may have finished meanwhile
                log.warning("could not stop job %s", job_id, exc_info=True)
    forget_waiting_page_jobs(page_ids)  # their marks: the next request (a restore, a resume) queues them again


# a running job's entry in the started registry lives 90 s past its last heartbeat (every 30 s, RQ 2): a page
# processing for longer than this with no entry has no live job. It was 5 minutes: with the scheduler's round, a page
# whose worker died showed "processing" for ~6 minutes with nothing running before it was queued again.
ORPHAN_AFTER = timedelta(minutes=2)


def fail_orphaned_pages(db) -> int:
    """Pages left 'processing' with no job running them are queued again once, then become 'error' (and their
    documents are finalized). A job whose process dies instead of raising (pdfium aborting on a broken image, the job
    timeout, a worker restarted mid-job) never reaches the page's error handling: the page showed as processing
    forever. Returns how many were marked failed."""
    from rq.job import Job
    from rq.registry import StartedJobRegistry

    from ..jobs import queue, redis

    pages = db.query(m.Page).filter(m.Page.status == "processing", m.Page.updated_at < now() - ORPHAN_AFTER).all()
    if not pages:
        return 0
    running = set()
    for name in ("high", "default", "low"):
        ids = [i.split(":")[0] for i in StartedJobRegistry(queue=queue(name)).get_job_ids()]
        for job in Job.fetch_many(ids, connection=redis()):
            if job is not None and (job.func_name or "").endswith("process_page_job") and job.args:
                running.add(job.args[0])
    orphans = [p for p in pages if p.id not in running]
    # the first time a page's job dies it is queued again: that is mostly a worker restarted by a deploy, not the
    # page's fault. Twice within a day (a page that crashes its worker every time) it is marked failed.
    retry = [p for p in orphans if redis().set(f"orphan-retry:{p.id}", 1, nx=True, ex=24 * 3600)]
    for p in retry:
        log.warning("page %s: processing stopped without a result (the job's process died), queued again", p.id)
        p.status = "queued"
    db.commit()
    for p in retry:
        enqueue_page(p.id, "quality", "default", force=True)  # no job runs it (any mark left is stale)
    failed = [p for p in orphans if p not in retry]
    doc_ids = set()
    for p in failed:
        log.error("page %s: processing stopped without a result (the job's process died)", p.id)
        p.status, p.tier = "error", "low"
        p.error = "Processing stopped unexpectedly (the worker process crashed or was stopped). Run it again."
        doc_ids |= {d.id for d in documents_with_page(db, p.id)}
    db.commit()
    for d in doc_ids:
        finalize_document(d)
    return len(failed)


LOST_AFTER = timedelta(minutes=5)


def _jobs_known() -> tuple[set[int], set[int]]:
    """(page ids, document ids) that have a job waiting in a queue or running now."""
    from rq.job import Job
    from rq.registry import StartedJobRegistry

    from ..jobs import queue, redis

    pages, docs = set(), set()
    for name in ("high", "default", "low"):
        q = queue(name)
        # the queue before the registry: a job taken by a worker in between is then seen in the registry
        ids = q.get_job_ids() + [i.split(":")[0] for i in StartedJobRegistry(queue=q).get_job_ids()]
        for i in range(0, len(ids), 500):
            for job in Job.fetch_many(ids[i:i + 500], connection=redis()):
                if job is None or not job.args:
                    continue
                fn = job.func_name or ""
                if fn.endswith("process_page_job"):
                    pages.add(job.args[0])
                elif fn.endswith(("process_document", "finalize_document")):
                    docs.add(job.args[0])
    return pages, docs


def requeue_lost_jobs(db) -> int:
    """Work that is waiting for a job that does not exist is queued again. A page or document is marked queued and
    committed before its job is queued: when queuing failed (Redis down or restarting) or the job was lost (Redis
    keeps the last second of writes only in memory), it waited forever: fail_orphaned_pages only looks at pages a
    job had started. Covers queued pages and documents, documents whose split into pages died with its worker (no
    pages, never finished) and documents whose pages are all done but which were never finalized. Returns how many
    were queued again or finished."""
    cutoff = now() - LOST_AFTER
    pages = db.query(m.Page.id).filter(m.Page.status == "queued", m.Page.updated_at < cutoff).all()
    docs = db.query(m.Document).filter(m.Document.trashed_at.is_(None), m.Document.updated_at < cutoff,
                                       m.Document.status.in_(("queued", "processing"))).all()
    if not pages and not docs:
        return 0
    known_pages, known_docs = _jobs_known()
    lost_pages = {p for (p,) in pages} - known_pages
    lost_docs = [d for d in docs if d.id not in known_docs]
    split_lost, unfinished = [], []
    for d in lost_docs:
        if d.status == "queued":
            split_lost.append(d)
            continue
        busy = db.query(m.Page.id).filter(m.Page.id.in_(current_page_ids(db, d) or [-1]),
                                          m.Page.status.in_(("queued", "processing"))).first()
        if d.current_version_id is None:
            split_lost.append(d)  # 'processing' without pages: the split died
        elif busy is None:
            unfinished.append(d.id)  # every page done, the document never finalized
    if not (lost_pages or split_lost or unfinished):
        return 0
    # once more, now that the candidates are known: a job taken between the two reads above is not queued twice
    again_pages, again_docs = _jobs_known()
    lost_pages -= again_pages
    split_lost = [d for d in split_lost if d.id not in again_docs]
    unfinished = [i for i in unfinished if i not in again_docs]
    from ..jobs import redis
    n = 0
    for pid in sorted(lost_pages):
        log.warning("page %s: queued without a job, queued again", pid)
        enqueue_page(pid, "quality", "default", force=True)
        n += 1
    for d in split_lost:
        # a split that kills its worker every time (a file that crashes the decoder) is tried twice a day at most
        if d.status == "processing" and not redis().set(f"lost-split:{d.id}", 1, nx=True, ex=24 * 3600):
            log.error("document %s: splitting into pages stopped without a result twice, marked failed", d.id)
            d.status = "error"
            d.status_detail = "Processing stopped unexpectedly (the worker process crashed or was stopped). Run it again."
            db.commit()
        else:
            log.warning("document %s: %s without a job, queued again", d.id, d.status)
            enqueue_document(d.id, d.queue or "high")
        n += 1
    for i in unfinished:
        log.warning("document %s: all pages done but never finalized, finalizing", i)
        finalize_document(i)
        n += 1
    return n


def _pages_in_active_docs(db, page_ids: set[int], exclude_docs: list[int]) -> set[int]:
    """Those of `page_ids` that a live document other than `exclude_docs` holds (looked up through the page_ids
    index: every live document's pages used to be listed on each trashing)."""
    if not page_ids:
        return set()
    rows = db.execute(sa_text(
        "SELECT DISTINCT CAST(e AS int) FROM document d JOIN document_version v ON v.id = d.current_version_id "
        "CROSS JOIN LATERAL jsonb_array_elements_text(v.page_ids) e "
        "WHERE v.page_ids @> ANY(CAST(:probes AS jsonb[])) AND d.id <> ALL(:d) AND d.trashed_at IS NULL "
        "AND d.status <> 'rejected' AND CAST(e AS int) = ANY(:ids)"),
        {"probes": [f"[{p}]" for p in page_ids], "d": exclude_docs, "ids": list(page_ids)}).all()
    return {r[0] for r in rows}


def stop_processing_many(db, docs: list[m.Document]) -> int:
    """Stop documents' processing: unfinished pages become 'stopped' (no partial result is kept: a page that was
    being processed starts from its first stage when the document is resumed), waiting page jobs are removed and
    running ones killed. All documents in one pass (trashing a hundred while hundreds are processing). Commits."""
    docs = [d for d in docs if d is not None]
    if not docs:
        return 0
    doc_ids = sorted({d.id for d in docs})
    t0 = time.monotonic()
    page_ids = set()
    for v in db.query(m.DocumentVersion).filter(m.DocumentVersion.document_id.in_(doc_ids)).all():
        page_ids.update(v.page_ids or [])
    page_ids -= _pages_in_active_docs(db, page_ids, doc_ids)  # a page shared with a live document keeps going
    for d in docs:
        if d.status in ("queued", "processing"):
            d.status = "stopped"
    db.commit()  # the documents are halted from here on: page jobs starting now skip them
    # kill before touching page rows: a running page job holds its page row locked until it finishes (~15 s)
    t1 = time.monotonic()
    _cancel_jobs(page_ids, set(doc_ids))
    t2 = time.monotonic()
    if not page_ids:
        return 0
    # serializes with process_document's fan-out (and a concurrent restore) on the document rows; in id order so
    # two requests stopping overlapping sets cannot deadlock
    db.execute(sa_text("SELECT id FROM document WHERE id = ANY(:i) ORDER BY id FOR UPDATE"), {"i": doc_ids})
    n = db.execute(sa_text("UPDATE page SET status = 'stopped' WHERE id = ANY(:ids) AND status NOT IN "
                           "('ready', 'excluded')"), {"ids": list(page_ids)}).rowcount
    db.commit()
    t3 = time.monotonic()
    if t3 - t0 > 1:  # where a slow trash spent its time (the locks wait for documents being finalized right now)
        log.warning("stopping %d documents (%d pages) took %.1fs: lookups %.1fs, jobs %.1fs, locks + pages %.1fs",
                    len(doc_ids), len(page_ids), t3 - t0, t1 - t0, t2 - t1, t3 - t2)
    return n


def stop_page(db, page: m.Page) -> None:
    """A page marked 'not a document' is not processed (further); the result of a finished page is kept."""
    _cancel_jobs({page.id})
    db.refresh(page)
    if page.status != "ready":
        page.status = "excluded"
    db.commit()


def _manual_acceptances(db, pages: list[m.Page]) -> dict[int, str | None]:
    """page id -> _manual_acceptance, the recipes read in one query."""
    recs = {r.id: r.data for r in db.query(m.Recipe).filter(
        m.Recipe.id.in_([p.current_recipe_id for p in pages if p.current_recipe_id] or [-1]))}
    out = {}
    for p in pages:
        acc = normalize(recs.get(p.current_recipe_id) or {})["acceptance"]
        out[p.id] = acc.get("value") if acc.get("manual") else None
    return out


def _manual_acceptance(db, page: m.Page) -> str | None:
    """What the user set the page to (document / non_document / …), or None when it is automatic."""
    rec = db.get(m.Recipe, page.current_recipe_id) if page.current_recipe_id else None
    acc = normalize(rec.data if rec else {})["acceptance"]
    return acc.get("value") if acc.get("manual") else None


def marked_non_document(db, page: m.Page) -> bool:
    return _manual_acceptance(db, page) == "non_document"


def resume_processing(db, doc: m.Document) -> bool:
    """Continue a document taken out of the trash: finished pages are kept, the others are processed from the start.
    Also one still marked queued / processing: no job runs for a trashed document (a folder deleted before
    deleting stopped processing left its documents like that)."""
    if doc.status in ("rejected", "infected"):  # restored to where it was: Rejected stays rejected
        return False
    if doc.status not in ("stopped", "queued", "processing") and not db.query(m.Page.id).filter(
            m.Page.id.in_(current_page_ids(db, doc) or [-1]), m.Page.status == "stopped").first():
        # finished, and no page left stopped (pages edited in the trash by older versions were left like that)
        return False
    doc.status = "processing"
    db.commit()
    enqueue_document(doc.id, doc.queue or "high")
    return True


def force_saved(doc: m.Document) -> bool:
    """Saved whatever it looks like: a bot mention, a private chat, an import; or a document that already finished
    as one (accepted_at): reprocessing it, perhaps with a stricter threshold or a new model, must not send it to
    Rejected, from where it is deleted for good. (A rescue from Rejected sets its pages to "document" by hand.)"""
    return bool(doc.accepted_at is not None or (doc.ingest_event and doc.ingest_event.forced))
