"""Admin: users, settings, audit log, connectors, chat registration, system status, export."""
import json
import shutil

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import Text, cast, func, or_
from sqlalchemy.orm import Session as DB

from .. import appsettings, devices
from .. import models as m
from ..db import contains_pattern, get_db, now
from ..deps import Principal, admin, admin_reauth, audit, client_ip, require_reauth
from ..jobs import queue_lengths, redis
from ..pipeline import handwriting
from ..security import check_password_policy, hash_password
from ..storage import storage
from .auth import revoke_tokens, user_out
from .documents import zip_response

router = APIRouter(prefix="/api/admin", tags=["admin"])


# ---------------------------------------------------------------- users
@router.get("/users")
def users(p: Principal = Depends(admin), db: DB = Depends(get_db)):
    return [user_out(u) for u in db.query(m.User).order_by(m.User.email).all()]


class UserIn(BaseModel):
    email: str
    name: str = ""
    role: str = "user"
    password: str


@router.post("/users")
def create_user(body: UserIn, request: Request, p: Principal = Depends(admin), db: DB = Depends(get_db)):
    """Invite: admin sets a temporary password; the user must change it and enrol 2FA at first login."""
    email = body.email.strip().lower()
    if "@" not in email:
        raise HTTPException(400, "bad_email")
    if db.query(m.User).filter_by(email=email).first():
        raise HTTPException(409, "user_exists")
    if err := check_password_policy(body.password, email):
        raise HTTPException(400, err)
    if body.role == "admin":
        require_reauth(p)  # a new admin is as strong as making someone admin (role change asks for it too)
    u = m.User(email=email, name=body.name[:200], role="admin" if body.role == "admin" else "user",
               password_hash=hash_password(body.password), must_change_password=True)
    db.add(u)
    db.flush()
    audit(db, p, "user_created", email, client_ip(request), role=u.role)
    db.commit()
    return {"id": u.id}


class UserPatch(BaseModel):
    name: str | None = None
    role: str | None = None
    is_active: bool | None = None
    reset_2fa: bool = False
    password: str | None = None
    unlock: bool = False


@router.patch("/users/{uid}")
def update_user(uid: int, body: UserPatch, request: Request, p: Principal = Depends(admin), db: DB = Depends(get_db)):
    u = db.get(m.User, uid)
    if u is None:
        raise HTTPException(404)
    if u.id == p.user.id and (body.role == "user" or body.is_active is False):
        raise HTTPException(400, "cannot_demote_self")
    if (body.role in ("user", "admin") and body.role != u.role) or body.is_active is False or body.reset_2fa \
            or body.password:
        # a new password or no 2FA for someone else, a role change, a deactivation: as strong as deleting the
        # account, so they need a fresh re-authentication too (the UI asks for it and retries)
        require_reauth(p)
    changes = {}
    if body.name is not None:
        u.name = body.name[:200]
    if body.role in ("user", "admin"):
        u.role = changes["role"] = body.role
    if body.is_active is not None:
        u.is_active = changes["is_active"] = body.is_active
        if not body.is_active:
            db.query(m.Session).filter_by(user_id=u.id).delete()
            devices.forget(db, u)
    if body.reset_2fa:
        u.totp_enabled, u.totp_secret, u.totp_pending_secret, u.recovery_codes = False, None, None, []
        db.query(m.Session).filter_by(user_id=u.id).delete()
        devices.forget(db, u)  # browsers trusted with the lost phone's codes
        # a 2FA reset is mostly a lost or stolen phone: an API token made from that account (a full one skips 2FA)
        # must not outlive it
        revoke_tokens(db, u.id)
        changes["reset_2fa"] = True
    if body.password:
        if err := check_password_policy(body.password, u.email):
            raise HTTPException(400, err)
        u.password_hash, u.must_change_password = hash_password(body.password), True
        db.query(m.Session).filter_by(user_id=u.id).delete()
        devices.forget(db, u)
        revoke_tokens(db, u.id)
        changes["password_reset"] = True
    if body.unlock:
        u.locked_until, u.failed_logins = None, 0
        changes["unlocked"] = True
    audit(db, p, "user_updated", u.email, client_ip(request), **changes)
    db.commit()
    return {"ok": True}


@router.delete("/users/{uid}")
def delete_user(uid: int, request: Request, p: Principal = Depends(admin_reauth), db: DB = Depends(get_db)):
    u = db.get(m.User, uid)
    if u is None:
        raise HTTPException(404)
    if u.id == p.user.id:
        raise HTTPException(400, "cannot_delete_self")
    audit(db, p, "user_deleted", u.email, client_ip(request))
    db.delete(u)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- settings
@router.get("/settings")
def get_settings(p: Principal = Depends(admin), db: DB = Depends(get_db)):
    return appsettings.all_settings(db)


def _weakens_sign_in(before: dict, after: dict) -> bool:
    """A change that makes sign-ins easier to get past: 2FA no longer required, more wrong codes before the lock,
    a shorter lock, browsers remembered (the code skipped) or remembered for longer."""
    def got(k, op):
        return k in after and op(after[k], before.get(k, after[k]))
    return (got("require_2fa", lambda a, b: b and not a) or got("lockout_attempts", lambda a, b: a > b)
            or got("lockout_minutes", lambda a, b: a < b) or got("remember_devices", lambda a, b: a and not b)
            or got("trusted_device_days", lambda a, b: a > b))


@router.put("/settings")
def put_settings(body: dict, request: Request, p: Principal = Depends(admin), db: DB = Depends(get_db)):
    before = appsettings.all_settings(db)
    try:
        appsettings.set_many(db, body)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    after = appsettings.all_settings(db)
    if _weakens_sign_in(before, after):
        require_reauth(p)  # weakening security requires a fresh re-auth (nothing is committed before this)
    audit(db, p, "settings_changed", "", client_ip(request),
          changes={k: [before.get(k), v] for k, v in after.items() if before.get(k) != v})
    db.commit()
    return after


# ---------------------------------------------------------------- audit log
@router.get("/audit")
def audit_log(offset: int = 0, limit: int = 50, q: str = "", p: Principal = Depends(admin),
              db: DB = Depends(get_db)):
    """One page of the log, newest first. `q` matches any field: user, action, target, details, IP, date."""
    query = db.query(m.AuditLog, m.User.email).outerjoin(m.User, m.User.id == m.AuditLog.user_id)
    for word in q.split()[:8]:  # every word must appear somewhere in the row
        like = contains_pattern(word)
        query = query.filter(or_(*[c.ilike(like, escape="\\") for c in (
            m.AuditLog.action, m.AuditLog.target, m.AuditLog.ip, m.User.email,
            cast(m.AuditLog.details, Text), cast(m.AuditLog.at, Text))]))
    total = query.count()
    rows = query.order_by(m.AuditLog.id.desc()).offset(max(0, offset)).limit(max(1, min(limit, 200))).all()
    return {"total": total, "items": [
        {"id": a.id, "at": a.at, "user": email, "action": a.action, "target": a.target, "details": a.details,
         "ip": a.ip} for a, email in rows]}


# ---------------------------------------------------------------- connectors
@router.get("/connectors")
def connectors(p: Principal = Depends(admin), db: DB = Depends(get_db)):
    """Polled by the admin's Connectors page while it is open: that is also what lets an unlinked connector ask
    WhatsApp for QR codes (see connector_config's want_qr), so it does not keep asking when nobody can scan them."""
    for platform in m.BOT_PLATFORMS:
        redis().set(m.QR_WANTED_KEY.format(platform), 1, ex=m.QR_WANTED_SECONDS)
    out = []
    for platform in m.BOT_PLATFORMS:
        acc = db.query(m.ConnectorAccount).filter_by(platform=platform).one_or_none()
        stale = acc is None or acc.offline()
        out.append({"platform": platform, "status": "offline" if stale else acc.status,
                    "reported_status": acc.status if acc else None, "detail": acc.status_detail if acc else "",
                    "self_id": acc.self_id if acc else "", "self_name": acc.self_name if acc else "",
                    "qr": acc.qr if acc and not stale else None,
                    "unlinking": bool(acc and acc.pending_command == "logout" and not stale), "last_seen_at": acc.last_seen_at if acc else None,
                    "private_code": appsettings.private_code(db, platform)})
    return out


PRIVATE_CODE_MIN_LEN = 12


class PrivateCodeIn(BaseModel):
    code: str = ""


@router.put("/connectors/{platform}/private-code")
def set_private_code(platform: str, body: PrivateCodeIn, request: Request, p: Principal = Depends(admin),
                     db: DB = Depends(get_db)):
    """The secret word a person sends to the bot to activate their private chat ("" = no new activations).
    Chats activated before stay active: deactivate them in the chat list. The word itself is not logged."""
    if platform not in m.BOT_PLATFORMS:
        raise HTTPException(404)
    code = " ".join(body.code.split())[:100]
    if code and len(code) < PRIVATE_CODE_MIN_LEN:
        # anyone who can message the bot can try words: a short one is guessed
        raise HTTPException(400, "private_code_too_short")
    key = appsettings.private_code_key(platform)
    row = db.get(m.Setting, key)
    if row is None:
        db.add(m.Setting(key=key, value=code))
    else:
        row.value = code
    audit(db, p, "private_code_changed", platform, client_ip(request), enabled=bool(code))
    db.commit()
    return {"private_code": code}


@router.post("/connectors/{platform}/logout")
def connector_logout(platform: str, request: Request, p: Principal = Depends(admin), db: DB = Depends(get_db)):
    """Unlink the current account; the connector shows a new QR code for (re-)linking."""
    acc = db.query(m.ConnectorAccount).filter_by(platform=platform).one_or_none()
    if acc is None:
        raise HTTPException(404)
    acc.pending_command = "logout"
    from .ingest import forget_chats
    forget_chats(db, platform, "unlinked by admin", p)  # the account's chats go with it
    audit(db, p, "connector_logout", platform, client_ip(request))
    db.commit()
    return {"ok": True}


@router.get("/chats")
def chats(p: Principal = Depends(admin), db: DB = Depends(get_db)):
    reg = db.query(m.RegisteredChat).order_by(m.RegisteredChat.platform, m.RegisteredChat.chat_name).all()
    regkeys = {(r.platform, r.chat_id) for r in reg}
    seen = db.query(m.SeenChat).order_by(m.SeenChat.last_seen_at.desc()).all()
    counts = {(p_, c): n for p_, c, n in db.query(m.IngestEvent.platform, m.IngestEvent.chat_id, func.count())
              .group_by(m.IngestEvent.platform, m.IngestEvent.chat_id).all()}
    cutoff = now() - m.LEAVE_TTL
    leaving = {(s.platform, s.chat_id) for s in seen if s.leave_requested_at and s.leave_requested_at > cutoff}
    return {
        "registered": [{"id": r.id, "platform": r.platform, "chat_id": r.chat_id, "chat_name": r.chat_name,
                        "folder_id": r.folder_id, "tag_ids": r.tag_ids, "ctx_before": r.ctx_before,
                        "ctx_after": r.ctx_after, "ctx_minutes": r.ctx_minutes, "mode": r.mode, "active": r.active,
                        "reactions": r.reactions, "events": counts.get((r.platform, r.chat_id), 0), "leaving": (r.platform, r.chat_id) in leaving}
                       for r in reg],
        "unregistered": [{"platform": s.platform, "chat_id": s.chat_id, "chat_name": s.chat_name,
                          "is_group": s.is_group, "last_seen_at": s.last_seen_at,
                          "leaving": (s.platform, s.chat_id) in leaving}
                         for s in seen if (s.platform, s.chat_id) not in regkeys],
    }


class LeaveIn(BaseModel):
    platform: str
    chat_id: str


@router.post("/chats/leave")
def leave_chat(body: LeaveIn, request: Request, p: Principal = Depends(admin), db: DB = Depends(get_db)):
    """Make the bot leave a group chat. The connector picks the request up with its next config poll, leaves,
    and reports back (/api/connector/left-chat); the chat is then unregistered. Documents are kept."""
    s = db.query(m.SeenChat).filter_by(platform=body.platform, chat_id=body.chat_id).one_or_none()
    r = db.query(m.RegisteredChat).filter_by(platform=body.platform, chat_id=body.chat_id).one_or_none()
    if s is None:
        if r is None:
            raise HTTPException(404)
        s = m.SeenChat(platform=r.platform, chat_id=r.chat_id, chat_name=r.chat_name)  # registered by code
        db.add(s)
    acc = db.query(m.ConnectorAccount).filter_by(platform=body.platform).one_or_none()
    if acc is None or acc.status != "connected" or acc.offline():
        raise HTTPException(409, "connector_offline")
    s.leave_requested_at = now()
    audit(db, p, "chat_leave_requested", s.chat_id, client_ip(request), platform=s.platform, name=s.chat_name)
    db.commit()
    return {"ok": True}


class ChatIn(BaseModel):
    platform: str
    chat_id: str
    chat_name: str = ""
    folder_id: int | None = None
    tag_ids: list[int] = []
    ctx_before: int = 5
    ctx_after: int = 5
    ctx_minutes: int = 10
    mode: str = "auto"
    active: bool = True
    reactions: bool = True


@router.post("/chats")
def register_chat(body: ChatIn, request: Request, p: Principal = Depends(admin), db: DB = Depends(get_db)):
    r = db.query(m.RegisteredChat).filter_by(platform=body.platform, chat_id=body.chat_id).one_or_none()
    if r is None:
        r = m.RegisteredChat(platform=body.platform, chat_id=body.chat_id)
        db.add(r)
    _apply_chat(db, r, body)
    audit(db, p, "chat_registered", body.chat_id, client_ip(request), platform=body.platform, name=body.chat_name)
    db.commit()
    return {"id": r.id}


def _apply_chat(db: DB, r: m.RegisteredChat, body: ChatIn) -> None:
    if body.folder_id is not None and db.get(m.Folder, body.folder_id) is None:
        raise HTTPException(404, "folder_not_found")
    known = {t for (t,) in db.query(m.Tag.id).filter(m.Tag.id.in_(body.tag_ids or [-1])).all()}
    r.chat_name = body.chat_name[:300] or r.chat_name
    r.folder_id, r.tag_ids = body.folder_id, [t for t in dict.fromkeys(body.tag_ids) if t in known]
    r.ctx_before, r.ctx_after = max(0, min(50, body.ctx_before)), max(0, min(50, body.ctx_after))
    r.ctx_minutes = max(0, min(120, body.ctx_minutes))
    r.mode = body.mode if body.mode in ("auto", "override") else "auto"
    r.active, r.reactions = body.active, body.reactions


@router.put("/chats/{cid}")
def update_chat(cid: int, body: ChatIn, request: Request, p: Principal = Depends(admin), db: DB = Depends(get_db)):
    r = db.get(m.RegisteredChat, cid)
    if r is None:
        raise HTTPException(404)
    _apply_chat(db, r, body)
    audit(db, p, "chat_updated", r.chat_id, client_ip(request))
    db.commit()
    return {"ok": True}


@router.delete("/chats/{cid}")
def unregister_chat(cid: int, request: Request, p: Principal = Depends(admin), db: DB = Depends(get_db)):
    r = db.get(m.RegisteredChat, cid)
    if r is None:
        raise HTTPException(404)
    audit(db, p, "chat_unregistered", r.chat_id, client_ip(request), name=r.chat_name)
    db.delete(r)
    db.commit()
    return {"ok": True}



# ---------------------------------------------------------------- system
@router.get("/system")
def system(p: Principal = Depends(admin), db: DB = Depends(get_db)):
    du = shutil.disk_usage(storage().root)
    rej = db.query(func.coalesce(func.sum(m.RejectedItem.size), 0)).scalar()
    failed = db.query(m.Page).filter(m.Page.status == "error").count()
    return {"queues": queue_lengths(), "disk": {"total": du.total, "used": du.used, "free": du.free},
            "rejected_bytes": int(rej), "failed_pages": failed,
            "documents": db.query(m.Document).count(), "pages": db.query(m.Page).count(),
            "handwriting": handwriting.progress(db)}


@router.get("/export")
def export(request: Request, p: Principal = Depends(admin_reauth), db: DB = Depends(get_db)):
    """Admin data export: metadata JSON for all documents (files are in the backups / per-document download)."""
    docs = []
    for d in db.query(m.Document).order_by(m.Document.id).all():
        ev = d.ingest_event
        docs.append({"id": d.id, "title": d.title, "folder_id": d.folder_id, "status": d.status,
                     "received_at": d.received_at.isoformat(), "tags": [t.name for t in d.tags],
                     "content": d.content, "source": d.source_platform, "trashed_at": str(d.trashed_at or ""),
                     "event": None if ev is None else {"platform": ev.platform, "chat_name": ev.chat_name,
                                                       "sender_name": ev.sender_name, "caption": ev.caption,
                                                       "context": ev.context, "extra": ev.extra}})
    folders = [{"id": f.id, "parent_id": f.parent_id, "name": f.name} for f in db.query(m.Folder).all()]
    audit(db, p, "data_exported", "", client_ip(request), documents=len(docs))
    db.commit()
    return zip_response([("documents.json", json.dumps(docs, ensure_ascii=False, indent=1).encode()),
                         ("folders.json", json.dumps(folders, ensure_ascii=False, indent=1).encode())],
                        "soroka-export.zip")
