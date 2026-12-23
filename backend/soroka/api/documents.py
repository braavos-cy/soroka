"""Documents, pages, recipes/editor, review queue, trash, rejected, downloads."""
import io
import json
import os
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask
from sqlalchemy import (Boolean, Integer, and_, case, cast, exists, func, literal, literal_column, not_, or_, select, text,
                        true)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session as DB, defer

from .. import appsettings
from .. import models as m
from ..db import SessionLocal, contains_pattern, get_db, now
from ..formats import download_name, title_stem
from ..deps import Principal, admin_reauth, audit, client_ip, ui_user
from ..jobs import enqueue_document, enqueue_finalize, enqueue_page, enqueue_reindex
from ..pdfout import has_pdf, write_pdf
from ..pipeline.control import document_tier, reject, resume_processing, stop_page, stop_processing_many, worst
from ..pipeline.recipe import add_version, apply_edit, default_recipe, lock_page, normalize, without_edits
from ..search import (HIT_PARTS, MAX_HITS, NO_TEXT, build_tsquery, current_page_ids, documents_with_page, exact_filters,
                      exact_hit_filter, headlines_by_part, index_document, locate_hits, merge_hits, page_hits, phrase_match,
                      rank, reindex_now_or_later, split_hits)
from ..purge import purge
from ..security import new_token
from ..storage import storage
from .organize import delete_folders, folder_doc_ids, move_folders, subtree_ids, tag_folders

router = APIRouter(prefix="/api", tags=["documents"])

# a document's original files (source_file_ids is a jsonb array of file_original ids). Matched by primary key: the
# former test "source_file_ids contains this file's id" can use no index, so every document was compared with every
# file (sorting 20 000 documents by size took minutes). As "id = ANY(the list as an array)": joined to the expanded
# list, the planner guessed 100 ids per document and read the whole file table for each (1.4 s for 3,000 documents)
_doc_file_ids = func.array(select(cast(func.jsonb_array_elements_text(m.Document.source_file_ids), Integer))
                           .correlate(m.Document).scalar_subquery())


def _doc_files(*cols):
    """SELECT cols FROM the document's original files, each fetched by its key."""
    return select(*cols).where(m.FileOriginal.id == func.any(_doc_file_ids)).correlate(m.Document)


# size of a document: its original files as received
_doc_size = _doc_files(func.coalesce(func.sum(m.FileOriginal.size), 0)).scalar_subquery()
# sort = "<field>_<asc|desc>"
_SORT_FIELDS = {"received": m.Document.received_at, "date": m.Document.updated_at, "title": m.Document.title,
                "size": _doc_size, "pages": m.Document.page_count}
SORTS = {f"{k}_{d}": getattr(col, d)() for k, col in _SORT_FIELDS.items() for d in ("asc", "desc")}
SORTS["title"] = SORTS["title_asc"]  # older links

_file_ext = m.FileOriginal.ext  # jpeg = jpg, tif = tiff, "" without an extension


def _page_exists(status: str) -> str:
    """SQL: one of the document's current pages has this status (pages looked up by id, not by scanning them all)."""
    return ("EXISTS (SELECT 1 FROM document_version v CROSS JOIN LATERAL jsonb_array_elements_text(v.page_ids) e(pid) "
            "JOIN page pg ON pg.id = CAST(e.pid AS int) "
            f"WHERE v.id = document.current_version_id AND pg.status = '{status}')")


def _sql_bool(sql: str):
    """A raw SQL condition that can be combined and negated like any other column expression."""
    return literal_column(f"({sql})", Boolean)


# Status filter conditions
# failed: the whole document (e.g. a password-protected PDF that cannot be opened) or any of its current pages
_has_error = or_(m.Document.status == "error", _sql_bool(_page_exists("error")))
# 'processing' documents whose pages all still wait for a worker are shown as queued (see waiting_docs)
_waiting = _sql_bool(f"{_page_exists('queued')} AND NOT {_page_exists('processing')}")
_is_queued = or_(m.Document.status == "queued", and_(m.Document.status == "processing", _waiting))
_is_processing = and_(m.Document.status == "processing", not_(_waiting))


# A document's text columns, not loaded where they are not used: read for 200 documents of the list they took 130 ms
# of the database's time, the rest of the rows 1 ms (and 10-15 ms for one long document, which its open viewer asks
# for every 2.5 s while it is processed)
_NO_TEXT = NO_TEXT


def _ids(s: str | None) -> list[int]:
    return [int(x) for x in (s or "").split(",") if x.strip().isdigit()]


def _date(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s) if s else None
    except ValueError:
        raise HTTPException(400, "bad_date") from None


def render_id(key: str | None) -> str | None:
    """The render id in a rendered file's key (pages/1/thumb-<id>.jpg): a cache key that changes on every render."""
    return key.rsplit("-", 1)[-1] if key else None


def thumb_version(pg: m.Page | None) -> str | None:
    """Cache key of a page's current thumbnail; None = no thumbnail yet."""
    return render_id(pg.thumb_key) if pg is not None else None


def doc_summary(d: m.Document, first_page: int | None = None, thumb_v: str | None = None, pdf: bool = False,
                snippet: str | None = None) -> dict:
    ev = d.ingest_event
    return {"id": d.id, "title": d.title, "file_name": title_stem(d.title), "folder_id": d.folder_id, "status": d.status, "tier": d.tier,
            "needs_review": d.needs_review, "page_count": d.page_count, "received_at": d.received_at,
            "updated_at": d.updated_at, "source": d.source_platform, "file_type": d.file_type,
            "language": d.language, "tags": [t.id for t in d.tags], "trashed_at": d.trashed_at,
            "first_page_id": first_page, "thumb_v": thumb_v, "snippet": snippet,
            "has_pdf": pdf and d.status != "infected",
            "sender": (ev.sender_name or ev.sender_phone or ev.sender_email) if ev else "",
            "chat": ev.chat_name if ev else ""}


def waiting_docs(db: DB, doc_ids: list[int]) -> set[int]:
    """Documents marked 'processing' whose pages are all still waiting in the queue: shown as 'queued' (the
    document becomes 'processing' when its pages are queued, long before a worker starts one of them). Not while
    it is being split into pages (no pages yet) or finalized (no page waiting any more)."""
    if not doc_ids:
        return set()
    rows = db.execute(text(
        "SELECT d.id FROM document d JOIN document_version v ON v.id = d.current_version_id "
        "CROSS JOIN LATERAL jsonb_array_elements(v.page_ids) e(pid) JOIN page pg ON pg.id = CAST(e.pid AS int) "
        "WHERE d.id = ANY(:ids) AND d.status = 'processing' GROUP BY d.id "
        "HAVING bool_or(pg.status = 'queued') AND NOT bool_or(pg.status = 'processing')"), {"ids": doc_ids}).all()
    return {r[0] for r in rows}


def first_pages(db: DB, docs: list[m.Document]) -> dict[int, tuple[int, str | None, bool]]:
    """document id -> (first page id, its thumbnail version, whether the document has a PDF). The PDF is judged by
    the first page (a PDF holds the pages that have one): for dragging a document out as a file."""
    vids = [d.current_version_id for d in docs if d.current_version_id]
    if not vids:
        return {}
    first = {v.document_id: v.page_ids[0] for v in db.query(m.DocumentVersion).filter(m.DocumentVersion.id.in_(vids)).all()
             if v.page_ids}
    rows = {r.id: r for r in db.query(m.Page.id, m.Page.thumb_key, m.Page.kind, m.Page.render_key)
            .filter(m.Page.id.in_(list(first.values())))} if first else {}
    return {d: (pid, render_id(rows[pid].thumb_key) if pid in rows else None, pid in rows and has_pdf(rows[pid]))
            for d, pid in first.items()}


@dataclass
class DocFilters:
    """The list's filters (query parameters of GET /documents)."""
    folder_id: int | None = None
    unfiled: bool = False
    tags_all: str = ""
    tags_any: str = ""
    tags_not: str = ""
    source: str = ""
    file_type: str = ""
    language: str = ""
    status: str = ""
    review: str = ""  # the Status filter (named "review" in links from before it had the error state)
    sender: str = ""
    chat: str = ""
    received_from: str | None = None
    received_to: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    view: str = "active"  # active | trash | rejected

    def apply(self, db: DB, qry):
        if self.view == "trash":
            qry = qry.filter(m.Document.trashed_at.is_not(None))
        elif self.view == "rejected":
            qry = qry.filter(m.Document.trashed_at.is_(None), m.Document.status == "rejected")
        else:
            qry = qry.filter(m.Document.listed)
        if self.folder_id is not None:
            qry = qry.filter(m.Document.folder_id == self.folder_id)
        elif self.unfiled:  # "Not in folders": documents no folder holds
            qry = qry.filter(m.Document.folder_id.is_(None))
        qry = self._tags(qry)
        if self.source:
            qry = qry.filter(m.Document.source_platform.in_(self.source.split(",")))
        if self.file_type:  # extensions of the original files (any of them, for documents made of several files)
            exts = [{"jpeg": "jpg", "tif": "tiff"}.get(x, x) for x in self.file_type.lower().replace(".", "").split(",")]
            qry = qry.filter(_doc_files(literal_column("1")).where(_file_ext.in_(exts)).exists())
        if self.language:
            qry = qry.filter(m.Document.language.in_(self.language.split(",")))
        if self.status:
            qry = qry.filter(m.Document.status.in_(self.status.split(",")))
        if self.review in _REVIEW:
            qry = qry.filter(*_REVIEW[self.review])
        if self.sender or self.chat:
            qry = qry.join(m.IngestEvent, m.IngestEvent.id == m.Document.ingest_event_id)
            if self.sender:
                qry = qry.filter(_sender_match(self.sender))
            if self.chat:
                qry = qry.filter(m.IngestEvent.chat_name.ilike(contains_pattern(self.chat), escape="\\"))
        for col, start, end in ((m.Document.received_at, self.received_from, self.received_to),
                                (m.Document.updated_at, self.date_from, self.date_to)):
            if start:
                qry = qry.filter(col >= _date(start))
            if end:
                qry = qry.filter(col < _date(end) + timedelta(days=1))
        return qry

    def _tags(self, qry):
        def tagged(cond):
            return exists().where(and_(m.DocumentTag.document_id == m.Document.id, cond))
        for t in _ids(self.tags_all):
            qry = qry.filter(tagged(m.DocumentTag.tag_id == t))
        if any_ := _ids(self.tags_any):
            qry = qry.filter(tagged(m.DocumentTag.tag_id.in_(any_)))
        if not_ids := _ids(self.tags_not):
            qry = qry.filter(~tagged(m.DocumentTag.tag_id.in_(not_ids)))
        return qry


# Status filter: needs review / check / OK follow the list's badge (needs_review ? "needs review" : tier), finished
# documents only (one being reprocessed keeps its last run's tier until it is done)
_flagged = or_(m.Document.needs_review.is_(True), m.Document.tier == "low")
_REVIEW = {
    "needs_review": (m.Document.status == "ready", _flagged),
    "check": (m.Document.status == "ready", ~_flagged, m.Document.tier == "medium"),
    "ok": (m.Document.status == "ready", ~_flagged, m.Document.tier == "high", ~_has_error),
    "error": (_has_error,),
    "queued": (_is_queued,),
    "processing": (_is_processing,),
}


@router.get("/documents")
def list_documents(f: DocFilters = Depends(), q: str = "", sort: str = "received_desc",
                   offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=1000),
                   p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    qry = f.apply(db, db.query(m.Document))
    tsq, terms, anyq = build_tsquery(db, q) if q.strip() else (None, [], None)
    if tsq is not None:
        total, docs = _search(qry.options(*_NO_TEXT), tsq, anyq, q, offset, limit)
    else:
        qry = qry.options(*_NO_TEXT)
        total = qry.count()
        docs = [(d, []) for d in qry.order_by(SORTS.get(sort, SORTS["received_desc"]), m.Document.id.desc())
                .offset(offset).limit(limit).all()]
    fp = first_pages(db, [d for d, _ in docs])
    items = []
    for d, hits in docs:
        # the title usually is the file name: one "title" line is enough
        first_title = next((i for i, h in enumerate(hits) if h["where"] == "title"), None)
        hits = [h for i, h in enumerate(hits) if h["where"] != "title" or i == first_title]
        items.append({**doc_summary(d, *fp.get(d.id, (None, None, False)),
                                    snippet=" … ".join(h["text"] for h in hits[:2]) or None), "hits": hits})
    waiting = waiting_docs(db, [it["id"] for it in items if it["status"] == "processing"])
    for it in items:
        if it["id"] in waiting:
            it["status"] = "queued"
    return {"total": total, "terms": terms, "items": items}


RANK_MAX = 300


def _search(qry, tsq, anyq, q: str, offset: int, limit: int) -> tuple[int, list[tuple[m.Document, list[dict]]]]:
    """One page of search results: (total, [(document, its hits)]). Documents holding the words as a phrase come
    first, then those that only hold all the words. Every occurrence comes with the part it was found in (file
    title, context: chat, sender, caption, tags, or text); in each part the whole phrase first, then the places
    with only some of the words."""
    # The documents holding the words come from the index. Planned as one query the planner read every document's
    # vector instead (28 kB each on average, decompressed: 250 ms for 3000 documents, against 5 ms through the
    # index): it does not count the cost of reading a vector, and a seq scan looks cheaper when most rows match.
    db = qry.session
    db.execute(text("SET LOCAL enable_seqscan = off"))
    matching = select(m.Document.id).where(m.Document.search_vector.op("@@")(tsq)).scalar_subquery()
    # every match once, newest first: how many there are and which are the newest. "Quoted phrases" are checked in
    # the text itself (exact wording), which reads all of it: once here, not again for the count, ranking and page.
    ids = [i for i, in qry.filter(m.Document.id == func.any(func.array(matching)), *exact_filters(q))
           .with_entities(m.Document.id).order_by(m.Document.received_at.desc(), m.Document.id.desc())]
    total = len(ids)
    qry = qry.filter(m.Document.id == func.any(literal(ids, ARRAY(Integer))))
    keep = exact_hit_filter(q) or (lambda hit: True)
    phrase, score = phrase_match(q), rank(tsq)
    if total > RANK_MAX:
        # ranking reads each document's vector (0.1 ms each): with very many matches only the newest RANK_MAX are
        # ranked, the older ones follow by date
        ranked = m.Document.id == func.any(literal(ids[:RANK_MAX], ARRAY(Integer)))
        phrase = None if phrase is None else and_(ranked, phrase)
        score = case((ranked, score), else_=-1)
    order = ([case((phrase, 0), else_=1)] if phrase is not None else []) + [score.desc(), m.Document.received_at.desc(),
                                                                              m.Document.id.desc()]
    heads = headlines_by_part(tsq, q)  # title and context: 2 columns, or 4 when the query also reads as a phrase
    rows = qry.add_columns(*heads).order_by(*order).offset(offset).limit(limit).all()
    db.execute(text("RESET enable_seqscan"))  # the rest of the request is planned as usual
    pages = page_hits(db, [r[0].id for r in rows], anyq, q)
    np = len(HIT_PARTS)
    docs = []
    for r in rows:
        hits, locators = [], {}
        for n, part in enumerate(HIT_PARTS):
            loose = [x for x in split_hits(r[1 + n]) if keep(x)]
            whole = split_hits(r[1 + np + n]) if len(heads) == 2 * np else []
            # each list is in text order, which is what locate_hits needs to tell repeated lines apart
            hits += (locate_hits(r[0], part, whole, locators)
                     + locate_hits(r[0], part, merge_hits(whole, loose)[len(whole):], locators))
        # the text: page by page, the whole phrase's places first
        whole_t, loose_t = [], []
        for page, words, whole in pages.get(r[0].id, []):
            whole_t += [(page, h) for h in whole]
            loose_t += [(page, h) for h in merge_hits(whole, [x for x in words if keep(x)])[len(whole):]]
        hits += [{"where": "text", "text": h, "page": page} for page, h in whole_t[:MAX_HITS] + loose_t[:MAX_HITS]]
        docs.append((r[0], hits))
    return total, docs


def _sender_match(s: str):
    like = contains_pattern(s)
    return or_(*[c.ilike(like, escape="\\") for c in (m.IngestEvent.sender_name, m.IngestEvent.sender_phone,
                                                      m.IngestEvent.sender_email, m.IngestEvent.sender_username)])


@router.get("/documents/suggest")
def suggest(field: str, q: str = "", limit: int = Query(20, ge=1, le=100), p: Principal = Depends(ui_user),
            db: DB = Depends(get_db)):
    """Values offered by the Sender and Chat filters while typing: those present on (non-trashed, non-rejected)
    documents that contain the typed text, most used first, with how many documents each has."""
    alive = and_(m.Document.ingest_event_id == m.IngestEvent.id, m.Document.listed)
    n = func.count(m.Document.id.distinct())
    if field == "chat":
        qry = db.query(m.IngestEvent.chat_name, n).join(m.Document, alive).filter(m.IngestEvent.chat_name != "")
        if q.strip():
            qry = qry.filter(m.IngestEvent.chat_name.ilike(contains_pattern(q), escape="\\"))
        rows = qry.group_by(m.IngestEvent.chat_name).order_by(n.desc(), m.IngestEvent.chat_name).limit(limit).all()
        return [{"value": name, "label": name, "count": c} for name, c in rows]
    if field == "sender":
        qry = db.query(m.IngestEvent.sender_name, m.IngestEvent.sender_phone, m.IngestEvent.sender_email, n) \
            .join(m.Document, alive)
        if q.strip():
            qry = qry.filter(_sender_match(q))
        rows = qry.group_by(m.IngestEvent.sender_name, m.IngestEvent.sender_phone, m.IngestEvent.sender_email).all()
        # one entry per name (or phone / e-mail when there is no name); the filter matches any of them
        merged: dict[str, dict] = {}
        for name, phone, email, c in rows:
            value = name or phone or email
            if not value:
                continue
            e = merged.setdefault(value, {"value": value, "label": value, "count": 0, "extra": set()})
            e["count"] += c
            for x in (phone, email):
                if x and x != value:
                    e["extra"].add(x)
        out = sorted(merged.values(), key=lambda e: (-e["count"], e["value"].casefold()))[:limit]
        for e in out:
            extra = sorted(e.pop("extra"))
            if extra:
                e["label"] = f"{e['value']} · {', '.join(extra[:2])}"
        return out
    if field == "file_type":  # every file type there is, most used first (not filtered by the typed text)
        fids = func.jsonb_array_elements_text(m.Document.source_file_ids).table_valued("value").lateral()
        rows = (db.query(_file_ext, n).select_from(m.Document).join(fids, true())
                .join(m.FileOriginal, m.FileOriginal.id == cast(fids.c.value, Integer))
                .filter(m.Document.listed, _file_ext != "")
                .group_by(_file_ext).order_by(n.desc(), _file_ext).limit(limit).all())
        return [{"value": e, "label": e.upper(), "count": c} for e, c in rows]
    raise HTTPException(400, "bad_field")


def page_summary(p: m.Page) -> dict:
    return {"id": p.id, "kind": p.kind, "status": p.status, "tier": p.tier, "reviewed": p.reviewed,
            "width": p.width, "height": p.height, "language": p.language, "error": p.error[:500] if p.error else "",
            "rendered": p.rendered_recipe_id == p.current_recipe_id and p.render_key is not None,
            "stages": {k: {"status": v.get("status"), "tier": v.get("tier")} for k, v in (p.stages or {}).items()},
            "filename": p.file.filename if p.file else "", "updated_at": p.updated_at, "thumb_v": thumb_version(p)}


def _get_doc(db: DB, doc_id: int, lock: bool = False) -> m.Document:
    """lock: the row is locked until the commit (two edits of the same document wait for each other)."""
    if lock:
        # the row alone: the document is loaded with outer joins, and Postgres does not lock their nullable side
        db.execute(select(m.Document.id).where(m.Document.id == doc_id).with_for_update())
    d = db.get(m.Document, doc_id, populate_existing=lock)
    if d is None:
        raise HTTPException(404)
    return d


def read_only(d: m.Document) -> bool:
    """Trashed and rejected documents are only looked at (and restored / rescued, downloaded, deleted for good): no
    title, folder, tag or page edits. An edit there was never applied: its page job found the document halted and
    left the page stopped, and a restore did not pick it up."""
    return d.trashed_at is not None or d.status == "rejected"


def _check_editable(d: m.Document) -> None:
    if read_only(d):
        raise HTTPException(409, "document_read_only")


def _check_page_editable(db: DB, pg: m.Page) -> None:
    """A page is edited through its documents: refused when every document holding it is trashed or rejected."""
    docs = documents_with_page(db, pg.id)
    if docs and all(read_only(d) for d in docs):
        raise HTTPException(409, "document_read_only")


def _reprocessable(d: m.Document) -> bool:
    """Reprocess is for live documents. A rejected one kept its rejection record while it was processed again: once
    accepted it was deleted for good when that record expired (rescue is the way out of Rejected). An infected one
    lost its mark when the scan could not run (scanner down or switched off) and its file became downloadable."""
    return not read_only(d) and d.status != "infected"


@router.get("/documents/download-zip")
def download_zip_get(ids: str, kind: str = "pdf", p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    """The same zip from a plain link (ids=1,2,3): documents dragged out of the list onto the desktop or into another
    app, where the browser fetches the file itself and can only be given a link. Declared before GET
    /documents/{doc_id}, which would otherwise take this path."""
    try:
        doc_ids = [int(i) for i in ids.split(",") if i.strip()][:1000]
    except ValueError:
        raise HTTPException(400, "bad_ids") from None
    if kind not in ("pdf", "original", "text"):
        raise HTTPException(400, "bad_kind")
    return zip_response(_zip_download_entries(db, ZipIn(ids=doc_ids, kind=kind)), "documents.zip")


@router.get("/documents/{doc_id}")
def get_document(doc_id: int, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    d = db.get(m.Document, doc_id, options=_NO_TEXT)
    if d is None:
        raise HTTPException(404)
    ids = current_page_ids(db, d)
    # without the pages' text, which is not shown here (half the time of a 200-page document)
    pages = {pg.id: pg for pg in db.query(m.Page).options(defer(m.Page.text)).filter(m.Page.id.in_(ids or [-1])).all()}
    ev = d.ingest_event
    files = db.query(m.FileOriginal).filter(m.FileOriginal.id.in_(d.source_file_ids or [-1])).all()
    versions = db.query(m.DocumentVersion).filter_by(document_id=d.id).order_by(m.DocumentVersion.number).all()
    rej = db.query(m.RejectedItem).filter_by(document_id=d.id).one_or_none()
    out = doc_summary(d, ids[0] if ids else None, thumb_version(pages.get(ids[0])) if ids else None,
                      bool(ids) and ids[0] in pages and has_pdf(pages[ids[0]]))
    if d.status == "processing" and waiting_docs(db, [d.id]):
        out["status"] = "queued"
    out.update({
        "status_detail": d.status_detail, "has_pdf": any(has_pdf(pages[i]) for i in ids if i in pages),
        # last change of the document or of any of its pages (page edits do not always touch the document row)
        "updated_at": max([d.updated_at, *(pg.updated_at for pg in pages.values())]),
        "pages": [page_summary(pages[i]) for i in ids if i in pages],
        "files": [{"id": f.id, "filename": f.filename, "mime": f.mime, "size": f.size,
                   "has_rendition": bool(f.rendition_key)} for f in files],
        "versions": [{"id": v.id, "number": v.number, "note": v.note, "created_at": v.created_at,
                      "pages": len(v.page_ids), "current": v.id == d.current_version_id} for v in versions],
        "rejected": {"reason": rej.reason, "expires_at": rej.expires_at} if rej else None,
        "event": None if ev is None else {
            "platform": ev.platform, "chat_id": ev.chat_id, "chat_name": ev.chat_name, "message_id": ev.message_id,
            "message_link": ev.message_link, "sender_id": ev.sender_id, "sender_name": ev.sender_name,
            "sender_phone": ev.sender_phone, "sender_username": ev.sender_username,
            "sender_email": ev.sender_email, "sent_at": ev.sent_at, "ingested_at": ev.ingested_at,
            "location": ev.location, "forwarded": ev.forwarded, "forward_info": ev.forward_info,
            "caption": ev.caption, "reply_to": ev.reply_to, "context": ev.context, "extra": ev.extra,
            "forced": ev.forced, "force_reason": ev.force_reason},
    })
    return out


class DocPatch(BaseModel):
    title: str | None = None
    folder_id: int | None = None
    clear_folder: bool = False
    tag_ids: list[int] | None = None


@router.patch("/documents/{doc_id}")
def update_document(doc_id: int, body: DocPatch, request: Request, p: Principal = Depends(ui_user),
                    db: DB = Depends(get_db)):
    # locked: the tag list is replaced as a whole (deleted, then written); two edits sent close together ran side by
    # side and the later one could be lost ([81, 82] -> [82] and then [] left [82])
    d = _get_doc(db, doc_id, lock=True)
    _check_editable(d)
    if body.title is not None:
        d.title = body.title.strip()[:500]
    if body.folder_id is not None:
        if db.get(m.Folder, body.folder_id) is None:
            raise HTTPException(404, "folder_not_found")
        d.folder_id = body.folder_id
    elif body.clear_folder:
        d.folder_id = None
    if body.tag_ids is not None:
        db.query(m.DocumentTag).filter_by(document_id=d.id).delete()
        for t in dict.fromkeys(body.tag_ids):
            if db.get(m.Tag, t):
                db.add(m.DocumentTag(document_id=d.id, tag_id=t))
    db.flush()
    db.refresh(d)
    index_document(db, d)
    db.commit()
    return {"ok": True}


class BulkIn(BaseModel):
    ids: list[int]
    action: str  # move | tag_add | tag_remove | trash | restore | reprocess | rescue
    folder_id: int | None = None
    unfile: bool = False  # move: out of every folder ("Not in folders") instead of into folder_id
    tag_ids: list[int] = []
    # selected folders: moved (move), tagged themselves (tag_add, tag_remove), deleted with their documents going to
    # Trash (trash), or standing for every document in them and their subfolders (reprocess)
    folder_ids: list[int] = []


def stop_processing(db: DB, *docs: m.Document) -> None:
    stop_processing_many(db, list(docs))


@router.post("/documents/bulk")
def bulk(body: BulkIn, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    folder_ids = list(dict.fromkeys(body.folder_ids))
    ids = set(body.ids)
    if folder_ids and body.action == "reprocess":
        ids |= set(folder_doc_ids(db, folder_ids))
    if folder_ids and body.action in ("tag_add", "tag_remove"):  # the folders themselves, not their documents
        tag_folders(db, folder_ids, list(dict.fromkeys(body.tag_ids)), body.action == "tag_add")
    docs = db.query(m.Document).filter(m.Document.id.in_(ids or [-1])).all()
    if body.action in ("tag_add", "tag_remove"):  # trashed and rejected documents are not edited
        docs = [d for d in docs if not read_only(d)]
    if body.action == "trash":  # Rejected is left by rescue (or deleted for good), never into the trash
        docs = [d for d in docs if d.status != "rejected" or d.trashed_at is not None]
    if body.action == "move":
        if not body.unfile and (body.folder_id is None or db.get(m.Folder, body.folder_id) is None):
            raise HTTPException(400, "folder_required")
        if folder_ids:  # "Not in folders" for a folder: the top level
            move_folders(db, p, client_ip(request), folder_ids, None if body.unfile else body.folder_id)
        # dragged out of Trash or Rejected into a folder: a trashed document is restored there, a rejected one
        # rescued there
        restored = [d for d in docs if d.trashed_at is not None]
        rescued = [d for d in docs if d.trashed_at is None and d.status == "rejected"]
        for d in docs:
            d.folder_id = None if body.unfile else body.folder_id
        if restored or rescued:
            for d in restored:
                d.trashed_at = None
            redo = {d.id: _rescue(db, d, p) for d in rescued}
            if restored:
                audit(db, p, "documents_restored", ",".join(str(d.id) for d in restored), client_ip(request))
            if rescued:
                audit(db, p, "documents_rescued", ",".join(str(d.id) for d in rescued), client_ip(request))
            db.commit()
            for d in restored:  # continue where it stopped: finished pages are kept
                resume_processing(db, d)
            for i, pages in redo.items():
                _enqueue_rescue(i, pages)
            return {"ok": True, "count": len(docs)}
    elif body.action in ("tag_add", "tag_remove"):
        # looked up once for the whole selection (it was two queries per document and tag)
        tag_ids = list(dict.fromkeys(body.tag_ids))
        doc_ids = [d.id for d in docs]
        if body.action == "tag_add":
            valid = {t for (t,) in db.query(m.Tag.id).filter(m.Tag.id.in_(tag_ids or [-1]))}
            have = set(db.query(m.DocumentTag.document_id, m.DocumentTag.tag_id).filter(
                m.DocumentTag.document_id.in_(doc_ids or [-1]), m.DocumentTag.tag_id.in_(tag_ids or [-1])).all())
            db.add_all([m.DocumentTag(document_id=d, tag_id=t) for d in doc_ids for t in tag_ids
                        if t in valid and (d, t) not in have])
        else:
            db.query(m.DocumentTag).filter(m.DocumentTag.document_id.in_(doc_ids or [-1]),
                                           m.DocumentTag.tag_id.in_(tag_ids or [-1])).delete(synchronize_session=False)
    elif body.action == "trash":
        for d in docs:
            if d.trashed_at is None:
                d.trashed_at, d.trashed_by = now(), p.user_id
        audit(db, p, "documents_trashed", ",".join(str(d.id) for d in docs), client_ip(request))
        stop_processing(db, *docs)  # processing stops in the trash (resumed on restore); all in one pass
        if folder_ids:  # commits the documents' trashing with it
            return {"ok": True, "count": len(docs) + delete_folders(db, p, client_ip(request), folder_ids)}
    elif body.action == "restore":
        restored = [d for d in docs if d.trashed_at is not None]
        for d in restored:
            d.trashed_at = None
        audit(db, p, "documents_restored", ",".join(str(d.id) for d in docs), client_ip(request))
        db.commit()
        for d in restored:  # continue where it stopped: finished pages are kept
            resume_processing(db, d)
    elif body.action == "reprocess":  # re-run the automatic stages of every selected live document
        docs = [d for d in docs if _reprocessable(d)]
        jobs = [j for d in docs for j in _mark_reprocess(db, d, p.user_id)]
        db.commit()
        # a few documents right away; a large selection goes to the backlog, so live uploads and edits come first
        _enqueue_reprocess(jobs, "default" if len(jobs) <= 20 else "low")
        return {"ok": True, "count": len(docs)}
    elif body.action == "rescue":  # Rejected: the selection saved as documents, in one request
        docs = [d for d in docs if d.status == "rejected" and d.trashed_at is None]
        redo = {d.id: _rescue(db, d, p) for d in docs}
        audit(db, p, "documents_rescued", ",".join(str(d.id) for d in docs), client_ip(request))
        db.commit()
        for i, pages in redo.items():
            _enqueue_rescue(i, pages)
        return {"ok": True, "count": len(docs)}
    else:
        raise HTTPException(400, "bad_action")
    db.flush()
    later = reindex_now_or_later(db, [d.id for d in docs]) if body.action in ("tag_add", "tag_remove") else []
    db.commit()
    enqueue_reindex(later)
    return {"ok": True, "count": len(docs)}


@router.post("/documents/{doc_id}/rescue")
def rescue(doc_id: int, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    """Rejected -> force-save as a document (§4.2, §4.3)."""
    d = _get_doc(db, doc_id)
    if d.status != "rejected" or d.trashed_at is not None:
        # only out of Rejected: on a live document it set every page to "document" by hand and restarted it; on a
        # trashed one it left the document "processing" in the Trash
        raise HTTPException(409, "not_rejected")
    jobs = _rescue(db, d, p)
    audit(db, p, "document_rescued", d.id, client_ip(request))
    db.commit()
    _enqueue_rescue(d.id, jobs)
    return {"ok": True}


def _rescue(db: DB, d: m.Document, p: Principal) -> list[int]:
    """Marks every page of a rejected document as a document (by hand) and returns the pages that still have to
    be processed; the caller commits, then _enqueue_rescue. A page that was processed to the end (an uncertain
    one, judged with its OCR) keeps its result: nothing after acceptance depends on it, so only the decision
    changes (re-running such pages took seconds each, minutes for a selection). Pages the classifier stopped at
    the gate (sure it is not a document: nothing else was done), stopped or failed mid-way are processed from the
    start."""
    db.query(m.RejectedItem).filter_by(document_id=d.id).delete()
    # the pages are set to "document" by hand below, which keeps them past the classifier and rejection. The ingest
    # event is not marked forced: it is shared by every file of the upload or message, and marking it force-saved
    # every sibling as well (none of them could be rejected any more)
    redo = []
    for pid in current_page_ids(db, d):
        lock_page(db, pid)  # before the correction is written (see add_version)
        pg = db.get(m.Page, pid)
        rec = db.get(m.Recipe, pg.current_recipe_id) if pg.current_recipe_id else None
        acc = (pg.stages or {}).get("acceptance", {})
        db.add(m.CorrectionLog(page_id=pid, document_id=d.id, stage="acceptance", auto_choice=acc.get("auto"),
                               user_choice="document", scores=acc.get("info", {}), user_id=p.user_id))
        add_version(db, pg, apply_edit(rec.data if rec else default_recipe(), "acceptance", {"value": "document"}), p.user_id, "rescue")
        if pg.status == "ready" and pg.render_key:  # processed to the end (one stopped at the gate has no render)
            pg.rendered_recipe_id = pg.current_recipe_id  # the outputs are those of this recipe
            pg.stages = {**(pg.stages or {}), "acceptance": {
                **acc, "status": "done", "tier": "high", "method": "manual",
                "info": {**(acc.get("info") or {}), "value": "document"}}}
            pg.tier = worst(s.get("tier") for s in pg.stages.values() if s.get("status") != "skipped")
        else:
            pg.status = "queued"  # finalize waits for it
            redo.append(pid)
    d.status = "processing"
    return redo


def _enqueue_rescue(doc_id: int, redo: list[int]) -> None:
    for pid in redo:
        enqueue_page(pid, "quality", "high")  # the last page job finalizes the document
    if not redo:
        enqueue_finalize(doc_id, "high")  # PDF, search index, status: well under a second


@router.post("/documents/{doc_id}/reprocess")
def reprocess(doc_id: int, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    """Run every page through the automatic stages again, as if new; see _mark_reprocess for manual corrections."""
    d = _get_doc(db, doc_id)
    if not _reprocessable(d):
        raise HTTPException(409, "document_infected" if d.status == "infected" else "document_read_only")
    jobs = _mark_reprocess(db, d, p.user_id)
    db.commit()
    _enqueue_reprocess(jobs, "default")
    return {"ok": True}


def _mark_reprocess(db: DB, d: m.Document, user_id: int | None) -> list[tuple[str, int]]:
    """Marks a document for re-running its automatic stages and returns the jobs to queue once that is committed: one
    per page, or the whole document when the file was never split into pages (it could not be read). Manual
    corrections go back to automatic, except whether a page is a document (a new recipe version: the page's history
    has the old one), and pages are no longer marked as reviewed: what was checked was the earlier result."""
    pids = current_page_ids(db, d)
    if not pids:
        d.status = "queued"
        return [("document", d.id)]
    # the pages locked first, always in the same order (see add_version)
    db.query(m.Page.id).filter(m.Page.id.in_(pids)).order_by(m.Page.id).with_for_update().all()
    for pg, data in db.query(m.Page, m.Recipe.data).options(defer(m.Page.text)) \
            .join(m.Recipe, m.Recipe.id == m.Page.current_recipe_id).filter(m.Page.id.in_(pids)).populate_existing():
        clean = without_edits(data)
        if clean is not None:
            add_version(db, pg, clean, user_id, "reset_all")
    # one statement for all pages (one query each made reprocessing a large folder take minutes); updated_at is
    # what the scheduler goes by when it looks for work without a job
    db.query(m.Page).filter(m.Page.id.in_(pids)).update(
        {"status": "queued", "reviewed": False, "updated_at": now()}, synchronize_session=False)
    d.status = "processing"
    return [("page", pid) for pid in pids]


def _enqueue_reprocess(jobs: list[tuple[str, int]], priority: str) -> None:
    for kind, i in jobs:
        enqueue_document(i, priority) if kind == "document" else enqueue_page(i, "quality", priority)


@router.delete("/documents/{doc_id}")
def purge_document(doc_id: int, request: Request, p: Principal = Depends(admin_reauth), db: DB = Depends(get_db)):
    """Permanent deletion incl. derived data, renditions, index entries and context (GDPR, §12)."""
    d = _get_doc(db, doc_id)
    purge(db, d)
    audit(db, p, "document_purged", doc_id, client_ip(request))
    db.commit()
    return {"ok": True}


class PurgeIn(BaseModel):
    ids: list[int]


@router.post("/documents/purge")
def purge_documents(body: PurgeIn, request: Request, p: Principal = Depends(admin_reauth), db: DB = Depends(get_db)):
    """Permanent deletion of several documents in one request (the selection in Trash / Rejected)."""
    docs = db.query(m.Document).filter(m.Document.id.in_(body.ids or [-1])).all()
    purge(db, *docs)  # all at once, not per document
    for d in docs:
        audit(db, p, "document_purged", d.id, client_ip(request))
    db.commit()
    return {"ok": True, "count": len(docs)}


@router.post("/trash/empty")
def empty_trash(request: Request, p: Principal = Depends(admin_reauth), db: DB = Depends(get_db)):
    docs = db.query(m.Document).filter(m.Document.trashed_at.is_not(None)).all()
    purge(db, *docs)
    audit(db, p, "trash_emptied", "", client_ip(request), count=len(docs))
    db.commit()
    return {"purged": len(docs)}


# ---------------------------------------------------------------- downloads
def _file_response(key: str, filename: str, mime: str, inline: bool = False):
    path = storage().path(key)
    if not path.exists():
        raise HTTPException(404, "blob_missing")
    return FileResponse(path, media_type=mime, filename=filename,
                        content_disposition_type="inline" if inline else "attachment")


def _pdf_response(pages: list[m.Page], filename: str, inline: bool = False):
    """The searchable PDF of these pages, put together now (pdfout) and deleted once sent."""
    path = write_pdf(pages)
    if path is None:
        raise HTTPException(404, "not_ready")
    return FileResponse(path, media_type="application/pdf", filename=filename,
                        content_disposition_type="inline" if inline else "attachment",
                        background=BackgroundTask(os.unlink, path))


def _current_pages(db: DB, d: m.Document) -> list[m.Page]:
    ids = current_page_ids(db, d)
    pages = {pg.id: pg for pg in db.query(m.Page).filter(m.Page.id.in_(ids or [-1])).all()}
    return [pages[i] for i in ids if i in pages]


@router.get("/files/{file_id}")
def download_original(file_id: int, rendition: bool = False, inline: bool = False,
                      p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    fo = db.get(m.FileOriginal, file_id)
    if fo is None:
        raise HTTPException(404)
    _refuse_infected(db, file_ids=[fo.id])
    if rendition and fo.rendition_key:
        return _file_response(fo.rendition_key, os.path.splitext(_original_name(fo))[0] + ".pdf", "application/pdf",
                              inline)
    return _file_response(fo.blob_key, _original_name(fo), fo.mime, inline)


def _refuse_infected(db: DB, docs: list[m.Document] = (), file_ids: list[int] = ()) -> None:
    """Files a malware scan flagged are kept (for the record, and purged with their document) but never downloaded."""
    if any(d.status == "infected" for d in docs):
        raise HTTPException(403, "document_infected")
    for fid in file_ids:
        hit = db.query(m.Document.id).filter(m.Document.status == "infected",
                                             m.Document.source_file_ids.op("@>")(func.jsonb_build_array(fid))).first()
        if hit is not None:
            raise HTTPException(403, "document_infected")


def _safe_name(s: str, limit: int = 150) -> str:
    """A name usable as a file or folder name on any system, in a zip too: no separators or control characters,
    and no "." or ".." (a folder above: "../../x" in a zip lands outside the folder it is unpacked into)."""
    s = "".join(c for c in s if c not in '\\/:*?"<>|' and c >= " " and c != "\x7f")
    if len(s) > limit:  # cut before the extension, which stays
        stem, ext = os.path.splitext(s)
        s = stem[:limit - len(ext)] + ext if len(ext) <= 10 else s[:limit]
    if s and not s.strip(". "):
        return "_"
    return s or "document"


def _original_name(fo: m.FileOriginal) -> str:
    """The name an original is handed out under (formats.download_name), safe in a zip too."""
    return _safe_name(download_name(fo.filename, fo.mime), 200)


@router.get("/documents/{doc_id}/download")
def download(doc_id: int, kind: str = "pdf", inline: bool = False, p: Principal = Depends(ui_user),
             db: DB = Depends(get_db)):
    d = _get_doc(db, doc_id)
    name = _safe_name(title_stem(d.title))
    if kind == "pdf":
        return _pdf_response(_current_pages(db, d), name + ".pdf", inline)
    if kind == "text":
        return Response(d.content or "", media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}.txt"})
    if kind == "original":
        _refuse_infected(db, docs=[d])
        files = db.query(m.FileOriginal).filter(m.FileOriginal.id.in_(d.source_file_ids or [-1])).all()
        if len(files) == 1:
            return _file_response(files[0].blob_key, _original_name(files[0]), files[0].mime)
        return zip_response([(_original_name(f), f.blob_key) for f in files], name + ".zip")
    raise HTTPException(400, "bad_kind")


class ZipIn(BaseModel):
    ids: list[int]
    kind: str = "pdf"  # pdf | original | text
    folder_ids: list[int] = []  # whole folders: their documents, in the zip under the folder's name and subfolders


def _zip_download_entries(db: DB, body: ZipIn) -> list[tuple[str, "ZipSource"]]:
    entries: list[tuple[str, ZipSource]] = []
    originals: set[tuple[str, int]] = set()  # (folder in the zip, file) already in it

    def add(d: m.Document, prefix: str = "") -> None:
        name = prefix + _safe_name(title_stem(d.title))
        if body.kind == "pdf":  # put together while the zip is sent, one at a time
            entries.append((name + ".pdf", lambda sdb, i=d.id: write_pdf(_current_pages(sdb, sdb.get(m.Document, i)))))
        elif body.kind == "text":
            entries.append((name + ".txt", (d.content or "").encode()))
        elif body.kind == "original":
            if d.status == "infected":  # left out: malware is never handed out
                return
            files = db.query(m.FileOriginal).filter(m.FileOriginal.id.in_(d.source_file_ids or [-1])).all()
            for f in files:  # as selected: no folder per document; repeated names get " (2)" (_unique_name)
                if (prefix, f.id) not in originals:  # one file split into several documents: once
                    originals.add((prefix, f.id))
                    entries.append((prefix + _original_name(f), f.blob_key))

    _zip_entries(db, body, add)
    return entries


@router.post("/documents/download-zip")
def download_zip(body: ZipIn, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    return zip_response(_zip_download_entries(db, body), "documents.zip")


ZIP_TICKET_SECONDS = 600


@router.post("/documents/download-zip/ticket")
def download_zip_ticket(body: ZipIn, p: Principal = Depends(ui_user)):
    """A one-time link for a zip of these documents: the browser opens it and saves the zip as it arrives (a zip
    fetched by the page was held whole in the tab's memory first, which a large folder did not survive)."""
    from ..jobs import redis
    tok = new_token(24)
    redis().set(f"zipdl:{tok}", json.dumps({"user": p.user_id, "body": body.model_dump()}), ex=ZIP_TICKET_SECONDS)
    return {"url": f"/api/documents/download-zip/{tok}"}


@router.get("/documents/download-zip/{ticket}")
def download_zip_by_ticket(ticket: str, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    from ..jobs import redis
    raw = redis().getdel(f"zipdl:{ticket}")
    req = json.loads(raw) if raw else None
    if req is None or req.get("user") != p.user_id:
        raise HTTPException(404, "download_expired")
    return zip_response(_zip_download_entries(db, ZipIn(**req["body"])), "documents.zip")


def _zip_entries(db: DB, body: ZipIn, add) -> None:
    for d in db.query(m.Document).filter(m.Document.id.in_(body.ids or [-1])).all():
        add(d)
    if body.folder_ids:
        folders = {f.id: f for f in db.query(m.Folder).all()}
        for fid in dict.fromkeys(body.folder_ids):
            if fid not in folders:
                continue
            subs = subtree_ids(db, fid)
            in_sub: dict[int, list[m.Document]] = {}  # the whole tree's documents in one query
            for d in db.query(m.Document).filter(m.Document.folder_id.in_(subs), m.Document.listed).order_by(m.Document.id):
                in_sub.setdefault(d.folder_id, []).append(d)
            for sub in subs:  # each subfolder as a folder in the zip: "Selected/Sub/…"
                parts, f = [], folders[sub]
                while f.id != fid:
                    parts.append(f.name)
                    f = folders[f.parent_id]
                prefix = "/".join(_safe_name(n) for n in [folders[fid].name, *reversed(parts)]) + "/"
                for d in in_sub.get(sub, []):
                    add(d, prefix)


# already compressed: stored in a zip as they are (deflating them again only costs time)
_PACKED = {".pdf", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".avif", ".zip", ".gz", ".docx",
           ".xlsx", ".pptx", ".odt", ".ods", ".odp"}


# what goes into a zip: a storage key, the bytes themselves, or a function that makes a temporary file from a
# database session of its own (a document's PDF; None: nothing to add), deleted once added
ZipSource = str | bytes | Callable[[DB], Path | None]
_ZIP_FLUSH = 1 << 20


class _ZipSink(io.RawIOBase):
    """Where the zip is written while it is sent: bytes are taken out as they come. Not seekable, so zipfile writes
    each entry's sizes after its data and never goes back."""

    def __init__(self):
        super().__init__()
        self.buf, self.pos = bytearray(), 0

    def writable(self) -> bool:
        return True

    def write(self, b) -> int:
        self.buf += b
        self.pos += len(b)
        return len(b)

    def tell(self) -> int:
        return self.pos

    def take(self) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        return out


def _zip_stream(entries: list[tuple[str, ZipSource]]) -> Iterator[bytes]:
    sink, used = _ZipSink(), set()
    db = SessionLocal()  # the request's own session is closed before the response is sent
    try:
        with zipfile.ZipFile(sink, "w", zipfile.ZIP_DEFLATED) as z:
            for arcname, src in entries:
                data, path, made = None, None, False
                if callable(src):
                    path, made = src(db), True
                    db.rollback()  # end the read transaction: a long download holds none open
                    if path is None:
                        continue
                elif isinstance(src, bytes):
                    data = src
                elif storage().exists(src):
                    path = storage().path(src)
                else:
                    continue
                try:
                    name = _unique_name(arcname, used)
                    zi = zipfile.ZipInfo(name, date_time=time.localtime()[:6])
                    zi.compress_type = (zipfile.ZIP_STORED if made or os.path.splitext(name)[1].lower() in _PACKED
                                        else zipfile.ZIP_DEFLATED)
                    zi.file_size = len(data) if data is not None else path.stat().st_size
                    with z.open(zi, "w") as w:
                        if data is not None:
                            w.write(data)
                        else:
                            with open(path, "rb") as f:
                                while chunk := f.read(_ZIP_FLUSH):
                                    w.write(chunk)
                                    if len(sink.buf) >= _ZIP_FLUSH:
                                        yield sink.take()
                finally:
                    if made:
                        path.unlink(missing_ok=True)
                yield sink.take()
        yield sink.take()  # the zip's directory
    finally:
        db.close()


def zip_response(entries: list[tuple[str, ZipSource]], filename: str) -> StreamingResponse:
    """A zip download of (name in the zip, ZipSource), sent while it is being made: nothing is written to disk
    first (the whole zip used to be built in a temporary file: a large folder took its size again on disk before
    a byte was sent). Names that repeat get " (2)", " (3)" ..."""
    return StreamingResponse(_zip_stream(entries), media_type="application/zip",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


def _unique_name(name: str, used: set[str]) -> str:
    stem, ext = os.path.splitext(name)
    out, n = name, 2
    while out.lower() in used:
        out, n = f"{stem} ({n}){ext}", n + 1
    used.add(out.lower())
    return out


# ---------------------------------------------------------------- pages
# Pictures the API draws itself (a scanned PDF page at full size, the page before flattening, an original's
# thumbnail): up to a few hundred MB of memory and a second of CPU each. At most this many at once: a viewer
# paging quickly through a long scan had every request thread drawing at once, beyond the container's memory.
_DRAW = threading.BoundedSemaphore(2)
_OUTLINE = threading.Lock()  # MobileSAM run from the page view: one at a time


def _get_page(db: DB, page_id: int, lock: bool = False) -> m.Page:
    """lock: for a change, the page row is locked before anything else is written (see recipe.add_version)."""
    if lock:
        lock_page(db, page_id)
    pg = db.get(m.Page, page_id)
    if pg is None:
        raise HTTPException(404)
    return pg


def _original_thumb(pg: m.Page) -> str:
    """A small picture of the page as it came in (uncropped, unprocessed), for rejected documents: what was judged
    is the photo as a whole. Made on first request and kept beside the page's files (removed with them)."""
    import cv2  # lazy: OpenCV is not loaded at API startup
    from ..pipeline.runner import load_original
    key = f"pages/{pg.id}/original-thumb.jpg"
    if not storage().exists(key):
        with _DRAW:
            img = _load_original(pg, load_original)
            if img is None:
                raise HTTPException(404, "not_ready")
            h, w = img.shape[:2]
            s = 400 / max(h, w)
            if s < 1:
                img = cv2.resize(img, (max(1, round(w * s)), max(1, round(h * s))), interpolation=cv2.INTER_AREA)
        storage().put(key, cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])[1].tobytes())
    return key


def _load_original(pg: m.Page, load_original):
    """The page as it came in; a picture too large to decode in memory (see sources.MAX_DECODE_PIXELS) is refused,
    not decoded at full size in the API's memory."""
    from ..pipeline.sources import ImageTooLarge
    try:
        return load_original(pg)
    except ImageTooLarge:
        raise HTTPException(422, "image_too_large") from None


def _drawn_original(pg: m.Page) -> Response:
    """A scanned PDF page as it came in, drawn from the PDF (no original is stored for it)."""
    import cv2

    from ..pipeline.runner import load_original
    with _DRAW:
        img = _load_original(pg, load_original)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 92])
    return Response(buf.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/pages/{page_id}/image")
def page_image(page_id: int, variant: str = "render", name: str = "", p: Principal = Depends(ui_user),
               db: DB = Depends(get_db)):
    """A page's image. `name`: the file name it is given (without extension), which is also the name a browser
    gives the file when the page is dragged out of the viewer (Alt+drag into a chat, a mail, the desktop); else
    its stored name ("render-88cd690b.jpg")."""
    pg = _get_page(db, page_id)
    if variant == "original" and pg.kind == "image" and not pg.original_key:
        return _drawn_original(pg)
    if variant == "original_thumb" and pg.kind == "image":
        key = _original_thumb(pg)
    else:
        key = {"render": pg.render_key, "thumb": pg.thumb_key, "original": pg.original_key or pg.render_key,
               "original_thumb": pg.thumb_key}.get(variant)
    if not key:
        raise HTTPException(404, "not_ready")
    mime = "image/png" if key.endswith(".png") else "image/jpeg"
    filename = _safe_name(name) + os.path.splitext(key)[1] if name.strip() else os.path.basename(key)
    resp = _file_response(key, filename, mime, inline=True)
    resp.headers["Cache-Control"] = "private, max-age=86400"
    return resp


@router.get("/pages/{page_id}/download")
def page_download(page_id: int, kind: str = "image", name: str = "", p: Principal = Depends(ui_user),
                  db: DB = Depends(get_db)):
    """One page on its own: the processed page image, or its one-page searchable PDF. `name` is the file name
    without extension (the document title and page number, as the viewer shows them)."""
    pg = _get_page(db, page_id)
    base = _safe_name(name or f"page-{pg.id}")
    if kind == "pdf":
        return _pdf_response([pg], base + ".pdf")
    if kind == "image":
        if not pg.render_key:
            raise HTTPException(404, "not_ready")
        ext = os.path.splitext(pg.render_key)[1] or ".jpg"
        return _file_response(pg.render_key, base + ext, "image/png" if ext == ".png" else "image/jpeg")
    raise HTTPException(400, "bad_kind")


@router.get("/pages/{page_id}/flatten-source")
def flatten_source(page_id: int, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    """The cropped page before flattening (what the flattening mesh is drawn on in the editor), max 2000 px."""
    import cv2

    from ..pipeline.runner import page_base_image
    pg = _get_page(db, page_id)
    rec = db.get(m.Recipe, pg.current_recipe_id) if pg.current_recipe_id else None
    if pg.kind != "image":
        raise HTTPException(404, "not_ready")
    with _DRAW:
        img = page_base_image(pg, rec.data if rec else {})
        scale = min(1.0, 2000 / max(img.shape[:2]))
        if scale < 1:
            img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return Response(buf.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@router.get("/pages/{page_id}")
def get_page(page_id: int, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    pg = _get_page(db, page_id)
    rec = db.get(m.Recipe, pg.current_recipe_id) if pg.current_recipe_id else None
    versions = db.query(m.Recipe.id, m.Recipe.version, m.Recipe.created_by, m.Recipe.note, m.Recipe.created_at) \
        .filter_by(page_id=pg.id).order_by(m.Recipe.version).all()
    out = page_summary(pg)
    out.update({
        "recipe": normalize(rec.data if rec else None), "recipe_version": rec.version if rec else None,
        "history": [{"id": v.id, "version": v.version, "manual": v.created_by is not None, "note": v.note,
                     "created_at": v.created_at, "current": rec is not None and v.id == rec.id} for v in versions],
        "stages_detail": pg.stages or {}, "text": pg.text,
        "has_image": bool(pg.render_key), "has_page_pdf": has_pdf(pg),
        "render_url": f"/api/pages/{pg.id}/image?variant=render&v={render_id(pg.render_key) or ''}",
        "original_url": f"/api/pages/{pg.id}/image?variant=original" if pg.kind == "image" else None,
        "flatten_source_url": (f"/api/pages/{pg.id}/flatten-source?v={rec.version if rec else 0}"
                               if pg.kind == "image" else None),
    })
    return out


@router.get("/pages/{page_id}/structure")
def page_structure(page_id: int, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    pg = _get_page(db, page_id)
    if not pg.words_key:
        raise HTTPException(404, "not_ready")
    return Response(storage().get(pg.words_key), media_type="application/json")


class EditIn(BaseModel):
    stage: str
    value: dict | None = None
    reset: bool = False  # back to automatic for this stage


@router.post("/pages/{page_id}/edit")
def edit_page(page_id: int, body: EditIn, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    """Change one stage in the recipe; downstream automatic stages re-run, manual ones are kept."""
    pg = _get_page(db, page_id, lock=True)
    _check_page_editable(db, pg)
    if pg.kind != "image" and body.stage not in ("ocr",):
        raise HTTPException(400, "not_editable_for_text_page")
    rec = db.get(m.Recipe, pg.current_recipe_id) if pg.current_recipe_id else None
    try:
        new = apply_edit(rec.data if rec else default_recipe(), body.stage, body.value, body.reset,
                         size=(pg.width, pg.height))
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    st = (pg.stages or {}).get(body.stage, {})
    db.add(m.CorrectionLog(page_id=pg.id, stage=body.stage, auto_choice=st.get("auto"),
                           user_choice=None if body.reset else body.value,
                           scores={"tier": st.get("tier"), "method": st.get("method"),
                                   "info": {k: v for k, v in (st.get("info") or {}).items() if k != "candidates"}},
                           user_id=p.user_id))
    add_version(db, pg, new, p.user_id, f"{'reset' if body.reset else 'edit'}:{body.stage}")
    unfinished = pg.status != "ready"  # stopped / excluded / never processed: run from the first stage
    pg.reviewed = True
    warnings = []
    if body.stage in ("crop", "orientation") and normalize(new)["deskew"]["manual"]:
        warnings.append("manual_deskew_kept")
    acc = normalize(new)["acceptance"]
    if acc["manual"] and acc["value"] == "non_document":
        # not a document: the page stays in the document, marked, and is not processed (further);
        # a single-page document goes to Rejected
        db.commit()
        _apply_acceptance(db, pg, "non_document", p)
        stop_page(db, pg)
        for d in documents_with_page(db, pg.id):
            enqueue_finalize(d.id, "default")  # this may have been the last page the document waited for
        return {"ok": True, "warnings": warnings}
    pg.status = "queued"
    db.commit()
    if body.stage == "acceptance" and not body.reset:
        _apply_acceptance(db, pg, new["acceptance"]["value"], p)
    enqueue_page(pg.id, "quality" if unfinished else body.stage, "default")
    return {"ok": True, "warnings": warnings}


@router.post("/pages/{page_id}/outline")
def find_outline(page_id: int, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    """The page outline MobileSAM finds, for any page: also one processing was not sure of.
    Only returned (a few seconds): the page changes when it is applied, as a crop edit. Temporary, to try it out."""
    from ..pipeline import pagemodel as PM  # lazy: OpenCV is not loaded at API startup
    from ..pipeline.runner import load_original
    pg = _get_page(db, page_id)
    _check_page_editable(db, pg)
    if pg.kind != "image":
        raise HTTPException(400, "not_editable_for_text_page")
    db.close()  # no database connection held meanwhile (what is read of the page is loaded)
    with _OUTLINE:
        img = _load_original(pg, load_original)
        if img is None:
            raise HTTPException(404, "not_ready")
        polygon, info = PM.page_outline(img, force=True)
    if not polygon or len(polygon) < 4:
        raise HTTPException(422, "outline_unavailable" if info["reason"] == "models_missing" else "no_outline")
    return {"polygon": polygon, "info": info}


def _apply_acceptance(db: DB, pg: m.Page, value: str, p: Principal) -> None:
    for d in documents_with_page(db, pg.id):
        if value == "document" and d.status == "rejected":
            db.query(m.RejectedItem).filter_by(document_id=d.id).delete()
            d.status = "processing"
        elif value == "non_document" and len(current_page_ids(db, d)) == 1:
            reject(db, d, "marked_non_document")
            stop_processing(db, d)
        # several pages: the page stays (marked, not processed); removing pages comes later
    db.commit()


class GotoIn(BaseModel):
    version: int


@router.post("/pages/{page_id}/recipe/goto")
def goto_recipe(page_id: int, body: GotoIn, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    """Undo/redo: move the current pointer to another recipe version and re-render."""
    pg = _get_page(db, page_id, lock=True)
    _check_page_editable(db, pg)
    r = db.query(m.Recipe).filter_by(page_id=pg.id, version=body.version).one_or_none()
    if r is None:
        raise HTTPException(404)
    # re-render the chosen version exactly (no re-estimation -> no new auto version, redo stays valid). Not when it
    # holds no estimates to render: the page never finished (stopped, failed, marked "not a document" before it was
    # processed) or the version is the initial one. Rendered from OCR on, such a page came out as the whole photo,
    # uncropped and unturned, and marked done: it is processed from the first stage instead.
    crop = normalize(r.data)["crop"]
    unprocessed = pg.status != "ready" or (pg.kind == "image" and crop["quad"] is None and crop["mode"] is None)
    pg.current_recipe_id = r.id
    pg.status = "queued"
    db.commit()
    enqueue_page(pg.id, "quality" if unprocessed else "ocr", "default")
    return {"ok": True}


@router.post("/pages/{page_id}/reset")
def reset_page(page_id: int, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    """Reset to automatic: new recipe version with every stage automatic."""
    pg = _get_page(db, page_id, lock=True)
    _check_page_editable(db, pg)
    add_version(db, pg, default_recipe(), p.user_id, "reset_all")
    pg.status = "queued"
    db.commit()
    enqueue_page(pg.id, "quality", "default")
    return {"ok": True}


class ReviewIn(BaseModel):
    action: str  # accept | unaccept


@router.post("/pages/{page_id}/review")
def review_page(page_id: int, body: ReviewIn, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    pg = _get_page(db, page_id, lock=True)
    _check_page_editable(db, pg)
    pg.reviewed = body.action == "accept"
    for stage, st in (pg.stages or {}).items():
        if st.get("tier") in ("low", "medium") and pg.reviewed:
            db.add(m.CorrectionLog(page_id=pg.id, stage=stage, auto_choice=st.get("auto"),
                                   user_choice=st.get("auto"), scores={"tier": st.get("tier"), "accepted": True},
                                   user_id=p.user_id))
    db.flush()
    for d in documents_with_page(db, pg.id):
        ids = current_page_ids(db, d)
        pages = db.query(m.Page).filter(m.Page.id.in_(ids)).all()
        d.needs_review = any(x.tier == "low" and not x.reviewed for x in pages)
        if d.status == "ready":  # one still processing gets its tier when it finishes
            d.tier = document_tier(pages)
    db.commit()
    return {"ok": True}


@router.get("/review")
def review_queue(include_medium: bool = False, limit: int = Query(100, ge=1, le=1000), p: Principal = Depends(ui_user),
                 db: DB = Depends(get_db)):
    tiers = ["low", "medium"] if include_medium else ["low"]
    rows = db.execute(text("""
        SELECT pg.id AS page_id, d.id AS document_id, d.title, pg.tier, pg.stages, d.received_at, e.ord AS page_no,
               pg.thumb_key
        FROM document d
        JOIN document_version v ON v.id = d.current_version_id
        CROSS JOIN LATERAL jsonb_array_elements_text(v.page_ids) WITH ORDINALITY e(pid, ord)
        JOIN page pg ON pg.id = CAST(e.pid AS int)
        WHERE d.trashed_at IS NULL AND d.status IN ('ready', 'processing')
          AND pg.reviewed = false AND pg.status = 'ready' AND pg.tier = ANY(:tiers)
        ORDER BY d.received_at DESC LIMIT :lim"""), {"tiers": tiers, "lim": limit}).mappings().all()
    out = []
    for r in rows:
        flagged = [{"stage": k, "tier": v.get("tier"), "method": v.get("method")}
                   for k, v in (r["stages"] or {}).items() if v.get("tier") in tiers]
        out.append({"page_id": r["page_id"], "document_id": r["document_id"], "title": r["title"],
                    "tier": r["tier"], "page_no": r["page_no"], "received_at": r["received_at"], "flagged": flagged,
                    "thumb_v": render_id(r["thumb_key"])})
    return out


@router.get("/stats")
def stats(p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    from ..jobs import queue_lengths
    # every count in one pass over the documents (polled every few seconds by every open tab)
    trashed = m.Document.trashed_at.is_not(None)
    rows = db.query(m.Document.status, trashed, func.count(),
                    func.count().filter(m.Document.needs_review.is_(True)),
                    func.count().filter(m.Document.folder_id.is_(None))).group_by(m.Document.status, trashed).all()
    live = [r for r in rows if not r[1]]
    listed = [r for r in live if r[0] != "rejected"]
    return {"documents": {r[0]: r[2] for r in live}, "review": sum(r[3] for r in listed if r[0] == "ready"),
            "trash": sum(r[2] for r in rows if r[1]), "unfiled": sum(r[4] for r in listed),
            "rejected_new": _rejected_new(db, p.user),
            "tag_max_length": appsettings.get(db, "tag_max_length"),
            "version": _data_version(db),
            "queues": queue_lengths()}


def _rejected_new(db: DB, u: m.User) -> int:
    q = db.query(m.RejectedItem).join(m.Document, m.Document.id == m.RejectedItem.document_id).filter(
        m.Document.status == "rejected", m.Document.trashed_at.is_(None))
    if u.rejected_seen_at is not None:
        q = q.filter(m.RejectedItem.rejected_at > u.rejected_seen_at)
    return q.count()


def _data_version(db: DB) -> str:
    """Cheap fingerprint of everything the UI lists; changes whenever documents, folders or tags change."""
    row = db.execute(text("""
        SELECT (SELECT count(*) FROM document), (SELECT max(updated_at) FROM document),
               (SELECT count(*) FROM document_tag),
               (SELECT md5(coalesce(string_agg(id || ':' || coalesce(parent_id, 0) || ':' || name, ',' ORDER BY id), '')) FROM folder),
               (SELECT md5(coalesce(string_agg(id || ':' || name || ':' || color, ',' ORDER BY id), '')) FROM tag),
               (SELECT md5(coalesce(string_agg(folder_id || ':' || tag_id, ',' ORDER BY folder_id, tag_id), ''))
                FROM folder_tag),
               (SELECT count(*) FROM page), (SELECT max(updated_at) FROM page)""")).one()
    return "|".join(str(x) for x in row)


@router.post("/rejected/seen")
def rejected_seen(p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    p.user.rejected_seen_at = now()
    db.commit()
    return {"ok": True}
