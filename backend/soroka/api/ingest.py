import json
import re
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy.orm import Session as DB

from .. import models as m
from .. import appsettings, reactions
from ..db import get_db, now
from ..deps import Principal, audit, client_ip, connector, ingest_principal
from ..formats import MAX_FILE_SIZE
from ..jobs import redis
from ..ingest import InFile, IngestMeta, IngestRejected, ingest
from ..search import index_documents
from . import uploads

router = APIRouter(prefix="/api", tags=["ingest"])

META_FIELDS = set(IngestMeta.__dataclass_fields__)
META_DEFAULTS = {k: getattr(IngestMeta(), k) for k in META_FIELDS}


@router.post("/ingest")
async def ingest_files(request: Request, files: list[UploadFile] | None = File(None), meta: str = Form("{}"),
                       upload_ids: str = Form("[]"),
                       p: Principal = Depends(ingest_principal), db: DB = Depends(get_db)):
    """Upload one or more files with metadata. Used by the UI, the browser extension and the bots.
    `meta` is a JSON object; see IngestMeta for fields. `upload_ids` (JSON list) names finished resumable upload
    sessions (/api/uploads) to ingest instead of, or in addition to, attached files."""
    md = _parse_meta(meta)
    if not p.connector:
        # users may not impersonate bot sources; extension uses platform=email
        if md.platform not in ("upload", "email", "import"):
            md.platform = "upload"
        # §4.3: only bot mentions and private forwards force-save; uploads are classified like any
        # other item (a photo of a wall goes to Rejected, from where any user can rescue it)
        md.forced = False
        if md.priority not in ("high", "low"):
            md.priority = "high"
    try:
        ids = json.loads(upload_ids or "[]")
    except json.JSONDecodeError:
        raise HTTPException(400, "bad_upload_ids") from None
    if not isinstance(ids, list):
        raise HTTPException(400, "bad_upload_ids")
    ids = [str(x) for x in ids]
    # read from where the web server spooled them (to disk, beyond a small size) while they are stored, a piece at
    # a time: never whole in memory. A file over the limit is refused by its size.
    in_files = [InFile(f.filename or "file", too_large=(f.size or 0) > MAX_FILE_SIZE, fileobj=f.file)
                for f in (files or [])]
    # reading the uploaded files, hashing and storing them and the database work block: in a thread, so the API
    # keeps answering everyone else meanwhile (in the event loop a 100 MB upload froze every page for seconds,
    # far longer when the workers keep the disk busy)
    return await run_in_threadpool(_ingest_sync, request, p, db, md, ids, in_files)


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # all but tab and line breaks


def _clean(v):
    """Control characters out of every text, nested ones too: a NUL failed the database insert (a 500) after the
    files were written."""
    if isinstance(v, str):
        return _CONTROL.sub("", v)
    if isinstance(v, dict):
        return {_clean(k): _clean(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_clean(x) for x in v]
    return v


def _parse_meta(meta: str) -> IngestMeta:
    """`meta` JSON -> IngestMeta, every field checked against its type (a wrong one used to fail deep inside the
    ingest with a database error). Unknown fields are ignored."""
    try:
        raw = json.loads(meta or "{}")
    except json.JSONDecodeError:
        raise HTTPException(400, "bad_meta") from None
    if not isinstance(raw, dict):
        raise HTTPException(400, "bad_meta")
    raw = _clean(raw)
    out = {}
    for k, v in raw.items():
        if k not in META_FIELDS or v is None:
            continue
        default = META_DEFAULTS[k]
        try:
            if k == "sent_at":
                v = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            elif k == "folder_id":
                v = int(v)
            elif k == "tag_ids":
                if not isinstance(v, list):  # a string "12" was read as the tags [1, 2]
                    raise TypeError(k)
                v = [int(x) for x in v]
            elif k == "context":
                if not isinstance(v, list):
                    raise TypeError(k)
                v = [x for x in v if isinstance(x, dict)]
            elif k in ("location", "forward_info", "reply_to", "extra"):
                if not isinstance(v, dict):
                    raise TypeError(k)
            elif isinstance(default, bool):
                v = bool(v)
            elif isinstance(default, str):
                if isinstance(v, (dict, list)):
                    raise TypeError(k)
                v = str(v)
        except (TypeError, ValueError):
            raise HTTPException(400, f"bad_meta:{k}") from None
        out[k] = v
    return IngestMeta(**out)


def _ingest_sync(request: Request, p: Principal, db: DB, md: IngestMeta, ids: list[str],
                 in_files: list[InFile]) -> dict:
    in_files += [InFile(name, path=str(path)) for name, path in (uploads.take(u, p) for u in ids)]
    if not in_files:
        raise HTTPException(400, "no_files")
    try:
        res = ingest(db, md, in_files, uploaded_by=p.user_id)
    except IngestRejected as e:
        if str(e) in ("unsupported_type", "file_too_large"):  # these uploads can never succeed: free the space
            for u in ids:
                uploads.discard(u)
        raise HTTPException(409, str(e)) from None
    for u in ids:
        uploads.discard(u)
    if p.user:
        audit(db, p, "upload", ",".join(str(d) for d in res["document_ids"]), client_ip(request),
              files=len(in_files))
        db.commit()
    return res


class ContextIn(BaseModel):
    messages: list[dict]


@router.post("/ingest/{event_id}/context")
def append_context(event_id: int, body: ContextIn, p: Principal = Depends(connector), db: DB = Depends(get_db)):
    """Bots append the 'after' part of the context window as messages arrive."""
    # locked: messages arriving together append at the same time, and each wrote back the list it had read (all but
    # one were lost)
    ev = db.get(m.IngestEvent, event_id, with_for_update=True)
    if ev is None:
        raise HTTPException(404)
    seen = {c.get("id") for c in ev.context or []}
    ev.context = list(ev.context or []) + [c for c in body.messages if c.get("id") not in seen]
    index_documents(db, db.query(m.Document).filter_by(ingest_event_id=ev.id, status="ready").all())
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- connector control plane
class StatusIn(BaseModel):
    platform: str
    status: str
    detail: str = ""
    self_id: str = ""
    self_name: str = ""
    qr: str | None = None


def forget_chats(db: DB, platform: str, reason: str, p: Principal | None = None) -> None:
    """The linked account is gone: drop its group list and its chat registrations. Caller commits."""
    db.query(m.SeenChat).filter_by(platform=platform).delete()
    names = [r.chat_name or r.chat_id for r in db.query(m.RegisteredChat).filter_by(platform=platform)]
    if names:
        db.query(m.RegisteredChat).filter_by(platform=platform).delete()
        audit(db, p, "chats_unregistered", platform, reason=reason, chats=names[:100])


@router.post("/connector/status")
def connector_status(body: StatusIn, p: Principal = Depends(connector), db: DB = Depends(get_db)):
    acc = db.query(m.ConnectorAccount).filter_by(platform=body.platform).one_or_none()
    if acc is None:
        acc = m.ConnectorAccount(platform=body.platform)
        db.add(acc)
    prev = acc.status
    acc.status, acc.status_detail, acc.qr = body.status, body.detail[:2000], body.qr
    # Unlinked (waiting for a QR scan) or another account linked: the previous account's chats no longer apply,
    # registered ones included (documents stay).
    # An empty self_id alone means nothing: the connector also sends it while it is starting or reconnecting.
    unlinked = not body.self_id and body.status in ("qr", "unlinked", "logged_out")
    if unlinked or (body.self_id and acc.self_id and body.self_id != acc.self_id):
        forget_chats(db, body.platform, "account unlinked" if unlinked else "another account linked")
    if body.self_id or unlinked:
        acc.self_id, acc.self_name = body.self_id, body.self_name
    acc.last_seen_at = now()
    # waiting for a scan and idle while nobody looks (unlinked) alternate whenever the admin page opens or closes:
    # not worth an audit entry each time
    if prev != body.status and {prev, body.status} != {"qr", "unlinked"}:
        audit(db, None, "connector_status", body.platform, **{"from": prev, "to": body.status,
                                                              "detail": body.detail[:500]})
        if body.status == "connected":
            acc.alerted_at = None
    cmd = acc.pending_command
    acc.pending_command = None
    db.commit()
    return {"command": cmd}


@router.get("/connector/config")
def connector_config(platform: str, p: Principal = Depends(connector), db: DB = Depends(get_db)):
    chats = db.query(m.RegisteredChat).filter_by(platform=platform, active=True).all()
    leave = db.query(m.SeenChat).filter(m.SeenChat.platform == platform, m.SeenChat.leave_pending()).all()
    cmd = None
    acc = db.query(m.ConnectorAccount).filter_by(platform=platform).one_or_none()
    if acc is not None and acc.pending_command:  # handed over once (the status report can deliver it too)
        cmd, acc.pending_command = acc.pending_command, None
        db.commit()
    return {"command": cmd, "chats": [{"chat_id": c.chat_id, "mode": c.mode, "ctx_before": c.ctx_before, "ctx_after": c.ctx_after,
                       "ctx_minutes": c.ctx_minutes} for c in chats],
            # secret word that activates a person's private chat ("" = private chats cannot be activated)
            "private_code": appsettings.private_code(db, platform),
            "leave_chats": [s.chat_id for s in leave],
            # not linked: ask WhatsApp for QR codes only while an admin is looking at them (see admin.connectors)
            "want_qr": bool(redis().exists(m.QR_WANTED_KEY.format(platform))),
            "reactions": reactions.pending(db, platform)}


class ReactionsSentIn(BaseModel):
    platform: str
    event_ids: list[int]


@router.post("/connector/reactions-sent")
def reactions_sent(body: ReactionsSentIn, p: Principal = Depends(connector), db: DB = Depends(get_db)):
    """The connector tried these reactions (one attempt each, delivered or not): take them off the queue."""
    reactions.mark_sent(db, body.platform, body.event_ids)
    db.commit()
    return {"ok": True}


class LeftIn(BaseModel):
    platform: str
    chat_id: str
    error: str = ""


@router.post("/connector/left-chat")
def left_chat(body: LeftIn, p: Principal = Depends(connector), db: DB = Depends(get_db)):
    """Result of an admin's leave request. Only chats with a request are touched, so the connector cannot
    unregister chats on its own. On failure the request is dropped (no retries: repeated group queries risk a ban)."""
    s = db.query(m.SeenChat).filter_by(platform=body.platform, chat_id=body.chat_id).one_or_none()
    if s is None or s.leave_requested_at is None:
        raise HTTPException(404)
    details = {"platform": body.platform, "name": s.chat_name}
    if body.error:
        s.leave_requested_at = None
        audit(db, None, "chat_leave_failed", body.chat_id, **details, error=body.error[:500])
    else:
        db.query(m.RegisteredChat).filter_by(platform=body.platform, chat_id=body.chat_id).delete()
        db.delete(s)
        audit(db, None, "chat_left", body.chat_id, **details)
    db.commit()
    return {"ok": True}


class SeenIn(BaseModel):
    platform: str
    chats: list[dict]  # {chat_id, chat_name, is_group}


@router.post("/connector/seen-chats")
def seen_chats(body: SeenIn, p: Principal = Depends(connector), db: DB = Depends(get_db)):
    for c in body.chats:
        row = db.query(m.SeenChat).filter_by(platform=body.platform, chat_id=c["chat_id"]).one_or_none()
        if row is None:
            row = m.SeenChat(platform=body.platform, chat_id=c["chat_id"])
            db.add(row)
        row.chat_name = (c.get("chat_name") or row.chat_name or "")[:300]
        row.is_group = bool(c.get("is_group", True))
        row.last_seen_at = now()
        db.query(m.RegisteredChat).filter_by(platform=body.platform, chat_id=c["chat_id"]).update(
            {"chat_name": row.chat_name})
    db.commit()
    return {"ok": True}


class PrivateActivateIn(BaseModel):
    platform: str
    code: str
    chat_id: str
    chat_name: str = ""


@router.post("/connector/private-activate")
def private_activate(body: PrivateActivateIn, p: Principal = Depends(connector), db: DB = Depends(get_db)):
    """A person sent the secret word in their private chat with the bot: from now on files they send are saved.
    The word is checked here again; the chat shows in the admin UI with the registered ones (removable there)."""
    secret = appsettings.normalize_code(appsettings.private_code(db, body.platform))
    if not secret or appsettings.normalize_code(body.code) != secret or body.chat_id.endswith("@g.us"):
        raise HTTPException(403, "wrong_code")
    reg = db.query(m.RegisteredChat).filter_by(platform=body.platform, chat_id=body.chat_id).one_or_none()
    if reg is None:
        reg = m.RegisteredChat(platform=body.platform, chat_id=body.chat_id, ctx_before=0, ctx_after=0)
        db.add(reg)
    reg.chat_name, reg.active = body.chat_name[:300], True
    audit(db, None, "private_chat_activated", body.chat_id, platform=body.platform, chat_name=body.chat_name)
    db.commit()
    return {"ok": True}

