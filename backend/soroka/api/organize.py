"""Folders (§6.1) and tags (§6.2)."""
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DB

from .. import appsettings
from .. import models as m
from ..db import get_db, now
from ..deps import Principal, audit, client_ip, ui_user
from ..pipeline.control import stop_processing_many
from ..jobs import enqueue_reindex
from ..search import reindex_now_or_later

router = APIRouter(prefix="/api", tags=["organize"])


def subtree_ids(db: DB, folder_id: int) -> list[int]:
    rows = db.execute(text("""
        WITH RECURSIVE t(id) AS (SELECT CAST(:id AS int) UNION ALL
            SELECT f.id FROM folder f JOIN t ON f.parent_id = t.id)
        SELECT id FROM t"""), {"id": folder_id}).all()
    return [r[0] for r in rows]


@router.get("/folders")
def list_folders(p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    counts = dict(db.query(m.Document.folder_id, func.count()).filter(
        m.Document.listed).group_by(m.Document.folder_id).all())
    tags: dict[int, list[int]] = {}
    for fid, tid in db.query(m.FolderTag.folder_id, m.FolderTag.tag_id).order_by(m.FolderTag.tag_id).all():
        tags.setdefault(fid, []).append(tid)
    return [{"id": f.id, "parent_id": f.parent_id, "name": f.name,
             "count": counts.get(f.id, 0), "tags": tags.get(f.id, [])}
            for f in db.query(m.Folder).order_by(m.Folder.name).all()]


def tag_folders(db: DB, fids: list[int], tag_ids: list[int], add: bool) -> None:
    """Adds the tags to / removes them from the folders themselves (not the documents in them). Caller commits."""
    if add:
        valid_f = {i for (i,) in db.query(m.Folder.id).filter(m.Folder.id.in_(fids or [-1]))}
        valid_t = {i for (i,) in db.query(m.Tag.id).filter(m.Tag.id.in_(tag_ids or [-1]))}
        have = set(db.query(m.FolderTag.folder_id, m.FolderTag.tag_id).filter(
            m.FolderTag.folder_id.in_(fids or [-1]), m.FolderTag.tag_id.in_(tag_ids or [-1])).all())
        db.add_all([m.FolderTag(folder_id=f, tag_id=t) for f in valid_f for t in valid_t if (f, t) not in have])
    else:
        db.query(m.FolderTag).filter(m.FolderTag.folder_id.in_(fids or [-1]),
                                     m.FolderTag.tag_id.in_(tag_ids or [-1])).delete(synchronize_session=False)


class FolderIn(BaseModel):
    name: str
    parent_id: int | None = None


@router.post("/folders")
def create_folder(body: FolderIn, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    name = body.name.strip()[:300]
    if not name:
        raise HTTPException(400, "name_required")
    if body.parent_id is not None and db.get(m.Folder, body.parent_id) is None:
        raise HTTPException(404, "parent_not_found")
    if _name_taken(db, body.parent_id, name):
        raise HTTPException(409, "folder_exists")
    f = m.Folder(name=name, parent_id=body.parent_id)
    db.add(f)
    try:
        db.flush()
    except IntegrityError:  # created at the same moment by another request (two uploads into one new folder)
        db.rollback()
        raise HTTPException(409, "folder_exists") from None
    audit(db, p, "folder_created", f.id, client_ip(request), name=name)
    db.commit()
    return {"id": f.id}


class FolderPatch(BaseModel):
    name: str | None = None
    parent_id: int | None = None
    move: bool = False  # parent_id given explicitly (None = root)


@router.patch("/folders/{fid}")
def update_folder(fid: int, body: FolderPatch, request: Request, p: Principal = Depends(ui_user),
                  db: DB = Depends(get_db)):
    f = db.get(m.Folder, fid)
    if f is None:
        raise HTTPException(404)
    if body.name is not None:
        f.name = body.name.strip()[:300] or f.name
    if body.move:
        if body.parent_id is not None and body.parent_id in subtree_ids(db, fid):
            raise HTTPException(400, "cycle")
        # a folder deleted meanwhile (another tab): the commit failed on the foreign key, answered "folder exists"
        if body.parent_id is not None and db.get(m.Folder, body.parent_id) is None:
            raise HTTPException(404, "parent_not_found")
        f.parent_id = body.parent_id
    if _name_taken(db, f.parent_id, f.name, f.id):
        raise HTTPException(409, "folder_exists")
    audit(db, p, "folder_updated", fid, client_ip(request), name=f.name, parent_id=f.parent_id)
    try:
        db.commit()
    except IntegrityError:  # the same name taken at the same moment by another request
        db.rollback()
        raise HTTPException(409, "folder_exists") from None
    return {"ok": True}


def _name_taken(db: DB, parent_id: int | None, name: str, folder_id: int | None = None) -> bool:
    """Another folder of this name in the same place. At the top level parent_id is NULL, which `= NULL` never
    matches: a top-level folder renamed to a taken name got past the check and failed with a server error."""
    q = db.query(m.Folder.id).filter(m.Folder.parent_id.is_(None) if parent_id is None else m.Folder.parent_id == parent_id,
                                     m.Folder.name == name)
    if folder_id is not None:
        q = q.filter(m.Folder.id != folder_id)
    with db.no_autoflush:  # the folder's own new name or place is not written before it is checked
        return q.first() is not None


@router.delete("/folders/{fid}")
def delete_folder(fid: int, request: Request, confirm: bool = False, p: Principal = Depends(ui_user),
                  db: DB = Depends(get_db)):
    """Non-empty folders need confirm=true; documents inside go to Trash (restored without a folder)."""
    f = db.get(m.Folder, fid)
    if f is None:
        raise HTTPException(404)
    ids = subtree_ids(db, fid)
    if not confirm:
        # what the folder list counts: rejected documents are not in it (and are not trashed with the folder)
        active = db.query(func.count(m.Document.id)).filter(m.Document.folder_id.in_(ids),
                                                            m.Document.listed).scalar()
        if active or len(ids) > 1:
            raise HTTPException(409, f"not_empty:{active}")
    return {"trashed": delete_folders(db, p, client_ip(request), [fid])}


def delete_folders(db: DB, p: Principal, ip: str | None, fids: list[int]) -> int:
    """Deletes the folders with everything under them; their documents go to Trash (restored without a folder).
    Rejected ones stay in Rejected, without the folder: Rejected is left by rescue or deletion, never into the Trash
    (trashed as well, they were rejected and trashed at once). Commits. Returns how many documents were trashed."""
    folders = db.query(m.Folder).filter(m.Folder.id.in_(fids or [-1])).all()
    trees = {f.id: set(subtree_ids(db, f.id)) for f in folders}
    ids = set().union(*trees.values()) if trees else set()
    docs = db.query(m.Document).filter(m.Document.folder_id.in_(ids or [-1])).all()
    active = [d for d in docs if d.listed]
    trashed_in = {g: sum(1 for d in active if d.folder_id in t) for g, t in trees.items()}  # for the audit log
    for d in docs:
        d.folder_id = None
    for d in active:
        d.trashed_at, d.trashed_by = now(), p.user_id
    db.query(m.RegisteredChat).filter(m.RegisteredChat.folder_id.in_(ids or [-1])).update(
        {"folder_id": None}, synchronize_session=False)
    # a folder inside another one deleted here goes with it (the database removes subfolders)
    for f in folders:
        if not any(f.id in t for g, t in trees.items() if g != f.id):
            db.delete(f)
            audit(db, p, "folder_deleted", f.id, ip, name=f.name, trashed=trashed_in[f.id])
    db.commit()
    if active:  # like any trashing: processing stops (restore resumes it)
        stop_processing_many(db, active)
    return len(active)


def move_folders(db: DB, p: Principal, ip: str | None, fids: list[int], parent_id: int | None) -> None:
    """Moves the folders under `parent_id` (None = top level). Caller commits."""
    for f in db.query(m.Folder).filter(m.Folder.id.in_(fids or [-1])).all():
        if parent_id is not None and parent_id in subtree_ids(db, f.id):
            raise HTTPException(400, "cycle")
        if _name_taken(db, parent_id, f.name, f.id):
            raise HTTPException(409, "folder_exists")
        f.parent_id = parent_id
        db.flush()
        audit(db, p, "folder_updated", f.id, ip, name=f.name, parent_id=parent_id)


def folder_doc_ids(db: DB, fids: list[int]) -> list[int]:
    """Every listed document (not trashed, not rejected) in the folders and their subfolders."""
    ids = {i for fid in fids for i in subtree_ids(db, fid)}
    return [d for (d,) in db.query(m.Document.id).filter(m.Document.folder_id.in_(ids or [-1]),
                                                             m.Document.listed).all()]


# ---------------------------------------------------------------- tags
@router.get("/tags")
def list_tags(p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    counts = dict(db.query(m.DocumentTag.tag_id, func.count()).join(m.Document).filter(
        m.Document.listed).group_by(m.DocumentTag.tag_id).all())
    return [{"id": t.id, "name": t.name, "color": t.color, "count": counts.get(t.id, 0)}
            for t in db.query(m.Tag).order_by(m.Tag.name).all()]


class TagIn(BaseModel):
    name: str
    color: str = "#7b8794"


def _clean_tag(name: str) -> str:
    return "/".join(p.strip() for p in name.split("/") if p.strip())[:300]


def _lock_tag_names(db: DB) -> None:
    """Tag names are unique ignoring case, which the database does not enforce: two requests creating "Tax" and
    "tax" (or the same name twice, which failed with a server error) at once are taken one after the other."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('tag-names', 0))"))


def _check_tag_len(db: DB, name: str) -> None:
    if len(name) > appsettings.get(db, "tag_max_length"):
        raise HTTPException(400, "tag_too_long")


@router.post("/tags")
def create_tag(body: TagIn, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    name = _clean_tag(body.name)
    if not name:
        raise HTTPException(400, "name_required")
    _check_tag_len(db, name)
    _lock_tag_names(db)
    if db.query(m.Tag).filter(func.lower(m.Tag.name) == name.lower()).first():
        raise HTTPException(409, "tag_exists")
    t = m.Tag(name=name, color=body.color[:20])
    db.add(t)
    db.flush()
    audit(db, p, "tag_created", t.id, client_ip(request), name=name)
    db.commit()
    return {"id": t.id}


class TagPatch(BaseModel):
    name: str | None = None
    color: str | None = None


def _tagged_doc_ids(db: DB, tag_ids: list[int]) -> list[int]:
    return [d for (d,) in db.query(m.DocumentTag.document_id).filter(m.DocumentTag.tag_id.in_(tag_ids or [-1]))
            .distinct().all()]


def _reindex(db: DB, doc_ids: list[int]) -> list[int]:
    """Tag names are part of the search index: documents whose tags changed are indexed again, now when they are
    few. Caller commits, then queues the rest: enqueue_reindex(returned ids)."""
    return reindex_now_or_later(db, doc_ids)


def _chats_retag(db: DB, mapping: dict[int, int | None]) -> None:
    """Chat registrations name tags by id: merged tags point at the target, deleted ones are dropped."""
    for r in db.query(m.RegisteredChat).all():
        if any(t in mapping for t in r.tag_ids or []):
            r.tag_ids = list(dict.fromkeys(mapping.get(t, t) for t in r.tag_ids if mapping.get(t, t) is not None))


@router.patch("/tags/{tid}")
def update_tag(tid: int, body: TagPatch, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    t = db.get(m.Tag, tid)
    if t is None:
        raise HTTPException(404)
    later: list[int] = []
    if body.name is not None:
        new = _clean_tag(body.name)
        if not new:
            raise HTTPException(400, "name_required")
        old = t.name
        _lock_tag_names(db)
        # children of a hierarchical tag are renamed with it: finance/* -> money/*
        children = db.query(m.Tag).filter(m.Tag.name.startswith(old + "/", autoescape=True)).all()
        renamed = {t.id: new, **{ch.id: new + ch.name[len(old):] for ch in children}}
        for name in renamed.values():
            _check_tag_len(db, name)
        taken = db.query(m.Tag).filter(func.lower(m.Tag.name).in_([n.lower() for n in renamed.values()]),
                                       m.Tag.id.not_in(list(renamed))).first()
        if taken:
            raise HTTPException(409, "tag_exists")
        if new != old:
            t.name = new
            for ch in children:
                ch.name = renamed[ch.id]
            later = _reindex(db, _tagged_doc_ids(db, list(renamed)))
    if body.color is not None:
        t.color = body.color[:20]
    audit(db, p, "tag_updated", tid, client_ip(request), name=t.name)
    db.commit()
    enqueue_reindex(later)
    return {"ok": True}


class MergeIn(BaseModel):
    source_ids: list[int]
    target_id: int


@router.post("/tags/merge")
def merge_tags(body: MergeIn, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    if db.get(m.Tag, body.target_id) is None:
        raise HTTPException(404)
    src = [s for s in body.source_ids if s != body.target_id]
    docs = _tagged_doc_ids(db, src)
    db.execute(text("""INSERT INTO document_tag(document_id, tag_id)
                       SELECT document_id, :t FROM document_tag WHERE tag_id = ANY(:s)
                       ON CONFLICT DO NOTHING"""), {"t": body.target_id, "s": src})
    db.execute(text("""INSERT INTO folder_tag(folder_id, tag_id)
                       SELECT folder_id, :t FROM folder_tag WHERE tag_id = ANY(:s)
                       ON CONFLICT DO NOTHING"""), {"t": body.target_id, "s": src})
    db.query(m.Tag).filter(m.Tag.id.in_(src)).delete(synchronize_session=False)
    _chats_retag(db, {s: body.target_id for s in src})
    later = _reindex(db, docs)
    audit(db, p, "tags_merged", body.target_id, client_ip(request), sources=src)
    db.commit()
    enqueue_reindex(later)
    return {"ok": True}


@router.delete("/tags/{tid}")
def delete_tag(tid: int, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    t = db.get(m.Tag, tid)
    if t is None:
        raise HTTPException(404)
    docs = _tagged_doc_ids(db, [tid])
    db.delete(t)
    _chats_retag(db, {tid: None})
    later = _reindex(db, docs)
    audit(db, p, "tag_deleted", tid, client_ip(request), name=t.name)
    db.commit()
    enqueue_reindex(later)
    return {"ok": True}
