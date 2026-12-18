from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session as DB

from .. import appsettings, devices
from .. import models as m
from ..config import settings
from ..db import get_db, now
from ..deps import (COOKIE, Principal, _check_csrf, audit, client_ip, current, mfa_satisfied, session_partial,
                    ui_user)
from ..jobs import redis
from ..throttle import LoginThrottle, ip_limit
from ..security import (check_password_policy, create_session, hash_password, new_recovery_codes,
                        new_token, new_totp_secret, sha256, totp_uri, use_recovery_code, verify_password,
                        verify_totp)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def user_out(u: m.User) -> dict:
    return {"id": u.id, "email": u.email, "name": u.name, "role": u.role, "is_active": u.is_active,
            "totp_enabled": u.totp_enabled, "ui_lang": u.ui_lang, "include_subfolders": u.include_subfolders, "must_change_password": u.must_change_password,
            "created_at": u.created_at, "last_login_at": u.last_login_at}


def _check_locked(db: DB, u: m.User, ip: str, status: int = 423, detail: str = "account_locked") -> None:
    if u.locked_until and u.locked_until > now():
        audit(db, None, "login_locked", u.email, ip)
        db.commit()
        raise HTTPException(status, detail)


def _lock_user(db: DB, u: m.User) -> None:
    """Read the user's row again and lock it until the commit. The counters below (wrong codes, the recovery codes
    left) are read, changed and written back: requests sent at the same time each started from the same old value,
    so 29 wrong codes sent at once were all checked without locking the account, and one recovery code opened 6
    sessions. Call before _check_locked."""
    db.refresh(u, with_for_update=True)


def _failed_attempt(db: DB, u: m.User) -> None:
    """A wrong 2FA code (or a wrong password inside a session: re-auth, password change) counts towards the account
    lockout (2FA codes were limited only per IP, so with the password known they could be guessed from many
    addresses). Wrong passwords at the login are throttled per e-mail + address instead (_throttle). The row is
    locked (_lock_user); caller commits."""
    u.failed_logins += 1
    if u.failed_logins >= appsettings.get(db, "lockout_attempts"):
        u.locked_until = now() + timedelta(minutes=appsettings.get(db, "lockout_minutes"))
        u.failed_logins = 0


def _totp_ok(u: m.User, code: str, secret: str | None = None) -> bool:
    """A valid 2FA code that has not been used yet: a code seen once (it stays valid for up to 90 s) is refused.
    secret: another one than the user's own (a new one being set up)."""
    code = (code or "").replace(" ", "")
    if not verify_totp(secret or u.totp_secret, code):
        return False
    return bool(redis().set(f"totp:used:{u.id}:{code}", 1, nx=True, ex=120))


def _throttle(db: DB) -> LoginThrottle:
    return LoginThrottle(redis(), appsettings.get(db, "lockout_attempts"), appsettings.get(db, "lockout_minutes"))


# verified against when there is no such user, so an unknown e-mail takes as long as a wrong password (without it
# the answer came back at once, telling which e-mails have an account)
_DUMMY_HASH = hash_password("soroka-no-such-user")


class LoginIn(BaseModel):
    email: str
    password: str


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, db: DB = Depends(get_db)):
    ip = client_ip(request)
    ip_limit(redis(), ip)
    email = body.email.strip().lower()
    throttle = _throttle(db)
    if throttle.attempt(email, ip):
        # the same for every e-mail, with or without an account: it tells nothing about which ones exist
        audit(db, None, "login_throttled", body.email[:200], ip)
        db.commit()
        raise HTTPException(429, "too_many_attempts")
    u = db.query(m.User).filter(m.User.email == email).one_or_none()
    pw_ok = verify_password(u.password_hash if u is not None else _DUMMY_HASH, body.password)
    if u is None or not u.is_active or not pw_ok:
        throttle.failed(email, ip)
        audit(db, None, "login_failed", body.email[:200], ip)
        db.commit()
        raise HTTPException(401, "invalid_credentials")
    throttle.succeeded(email, ip)
    # locked by wrong 2FA codes (or wrong passwords inside a session): said only to someone who knows the password
    _check_locked(db, u, ip)
    # the failure count is reset only once the whole login (2FA too) succeeds: else logging in again between two
    # wrong 2FA codes would reset it
    token = create_session(db, u, ip, request.headers.get("user-agent", ""), settings().session_hours)
    db.commit()
    response.set_cookie(COOKIE, token, httponly=True, secure=settings().cookie_secure, samesite="strict",
                        max_age=settings().session_hours * 3600, path="/")
    s = db.get(m.Session, sha256(token))
    # a sign-in that needs no code resets the count of wrong codes (_finish_login): not while one is being counted,
    # and the risk check below sees the count as it is now
    _lock_user(db, u)
    step = "done"
    if u.totp_enabled:
        # the code is asked only when something about this sign-in looks unusual (soroka/devices.py)
        ua, device = request.headers.get("user-agent", ""), request.cookies.get(devices.DEVICE_COOKIE)
        reasons = devices.login_risks(db, u, device, ip, ua, throttle.recent_failures(email))
        if reasons:
            step = "totp"
            audit(db, Principal(user=u), "login_code_asked", u.email, ip, reasons=reasons)
            db.commit()
        else:
            s.mfa_ok = True  # not reauth_at: sensitive actions still ask the code
            devices.trusted_login(db, u, device, ip, ua)
    elif appsettings.get(db, "require_2fa"):
        step = "totp_setup"
    if step == "done":
        _finish_login(db, s, ip, trusted_device=u.totp_enabled)
    return {"next": step}


def _finish_login(db: DB, s: m.Session, ip: str, **details) -> None:
    s.user.last_login_at = now()
    s.user.failed_logins = 0
    audit(db, Principal(user=s.user), "login", s.user.email, ip, **{k: v for k, v in details.items() if v})
    db.commit()


def _remember_device(db: DB, u: m.User, request: Request, response: Response) -> str:
    """The code was entered in this browser: skip it at the next sign-ins here (soroka/devices.py). Caller commits."""
    tok = devices.remember(db, u, request.cookies.get(devices.DEVICE_COOKIE), client_ip(request),
                           request.headers.get("user-agent", ""))
    response.set_cookie(devices.DEVICE_COOKIE, tok, httponly=True, secure=settings().cookie_secure,
                        samesite="strict", max_age=devices.DEVICE_COOKIE_DAYS * 86400, path=devices.DEVICE_COOKIE_PATH)
    return tok


class CodeIn(BaseModel):
    code: str = ""
    recovery_code: str = ""
    remember: bool = True  # trust this browser: the code is asked here again only when a sign-in looks unusual


@router.post("/totp/verify")
def totp_verify(body: CodeIn, request: Request, response: Response, s: m.Session = Depends(session_partial),
                db: DB = Depends(get_db)):
    _check_csrf(request)
    ip_limit(redis(), client_ip(request))
    if s.mfa_ok:
        # the code was entered (or not needed) already: entering it again here worked as a re-authentication
        # without the password (sensitive actions need /reauth: password and code)
        raise HTTPException(409, "already_verified")
    u = s.user
    _lock_user(db, u)
    _check_locked(db, u, client_ip(request))
    ok = (body.code and _totp_ok(u, body.code)) or \
         (body.recovery_code and use_recovery_code(u, body.recovery_code))
    if not ok or not u.totp_enabled:
        _failed_attempt(db, u)
        audit(db, Principal(user=u), "totp_failed", u.email, client_ip(request))
        db.commit()
        raise HTTPException(401, "invalid_code")
    s.mfa_ok = True
    s.reauth_at = now()
    if body.recovery_code:
        # a recovery code is mostly a lost phone: not a reason to trust this browser
        audit(db, Principal(user=u), "recovery_code_used", u.email, client_ip(request))
    elif body.remember:
        _remember_device(db, u, request, response)
    _finish_login(db, s, client_ip(request))
    return {"ok": True}


@router.post("/totp/setup")
def totp_setup(request: Request, s: m.Session = Depends(session_partial), db: DB = Depends(get_db)):
    """Start TOTP enrolment. Allowed for first-time setup, or when re-authenticated. The new secret is kept apart
    until a code from it is entered (/totp/enable): it replaced the one in use at once, so setting 2FA up again and
    closing the dialog left the phone's codes refused (found out at a later sign-in, maybe weeks later)."""
    _check_csrf(request)
    u = s.user
    if u.totp_enabled and not _recent_reauth(s):
        raise HTTPException(403, "reauth_required")
    u.totp_pending_secret = new_totp_secret()
    db.commit()
    return {"secret": u.totp_pending_secret, "uri": totp_uri(u.totp_pending_secret, u.email)}


@router.post("/totp/enable")
def totp_enable(body: CodeIn, request: Request, response: Response, s: m.Session = Depends(session_partial),
                db: DB = Depends(get_db)):
    _check_csrf(request)
    u = s.user
    if u.totp_enabled and not _recent_reauth(s):
        raise HTTPException(403, "reauth_required")
    if not u.totp_pending_secret or not _totp_ok(u, body.code, u.totp_pending_secret):
        raise HTTPException(400, "invalid_code")
    codes, hashes = new_recovery_codes()
    if u.totp_enabled:  # set up again (a new phone): browsers trusted with the old one are not trusted any more
        devices.forget(db, u, request.cookies.get(devices.DEVICE_COOKIE), client_ip(request))
    u.totp_secret, u.totp_pending_secret, u.totp_enabled = u.totp_pending_secret, None, True
    u.recovery_codes = hashes
    first_login = not s.mfa_ok
    if first_login and body.remember:
        _remember_device(db, u, request, response)
    s.mfa_ok = True
    s.reauth_at = now()
    audit(db, Principal(user=u), "totp_enabled", u.email, client_ip(request))
    if first_login:
        _finish_login(db, s, client_ip(request))
    db.commit()
    return {"recovery_codes": codes}


@router.post("/totp/disable")
def totp_disable(request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    if appsettings.get(db, "require_2fa"):
        raise HTTPException(400, "2fa_required_by_policy")
    if not _recent_reauth(p.session):
        raise HTTPException(403, "reauth_required")
    p.user.totp_enabled = False
    p.user.totp_secret = p.user.totp_pending_secret = None
    p.user.recovery_codes = []
    devices.forget(db, p.user)  # set up again later, it starts from no trusted browsers
    audit(db, p, "totp_disabled", p.user.email, client_ip(request))
    db.commit()
    return {"ok": True}


@router.post("/recovery-codes")
def regen_recovery(request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    if not _recent_reauth(p.session):
        raise HTTPException(403, "reauth_required")
    codes, hashes = new_recovery_codes()
    p.user.recovery_codes = hashes
    audit(db, p, "recovery_codes_regenerated", p.user.email, client_ip(request))
    db.commit()
    return {"recovery_codes": codes}


def _recent_reauth(s: m.Session | None) -> bool:
    return bool(s and s.reauth_at and now() - s.reauth_at < timedelta(minutes=settings().reauth_minutes))


class ReauthIn(BaseModel):
    password: str
    code: str = ""


@router.post("/reauth")
def reauth(body: ReauthIn, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    if p.session is None:
        raise HTTPException(403, "session_required")
    ip_limit(redis(), client_ip(request))
    u = p.user
    _lock_user(db, u)
    _check_locked(db, u, client_ip(request))
    if not verify_password(u.password_hash, body.password):
        _failed_attempt(db, u)
        db.commit()
        raise HTTPException(401, "invalid_credentials")
    if u.totp_enabled and not _totp_ok(u, body.code):
        _failed_attempt(db, u)
        db.commit()
        raise HTTPException(401, "invalid_code")
    u.failed_logins = 0
    p.session.reauth_at = now()
    db.commit()
    return {"ok": True}


@router.post("/logout")
def logout(request: Request, response: Response, db: DB = Depends(get_db)):
    _check_csrf(request)  # like every other state change made with the cookie
    tok = request.cookies.get(COOKIE)
    if tok:
        s = db.get(m.Session, sha256(tok))
        if s:
            db.delete(s)
            db.commit()
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(request: Request, db: DB = Depends(get_db)):
    from ..deps import _DEV_SESSION_ID, _session_from_cookie
    s = _session_from_cookie(request, db)
    if s is None:
        raise HTTPException(401, "not_authenticated")
    if not mfa_satisfied(db, s):
        return {"user": None, "next": "totp" if s.user.totp_enabled else "totp_setup", "email": s.user.email}
    out = user_out(s.user)
    if s.id == _DEV_SESSION_ID:
        out["must_change_password"] = False  # dev server without password: no forced change either
    return {"user": out, "next": "done"}


class PasswordIn(BaseModel):
    current_password: str
    new_password: str


@router.post("/password")
def change_password(body: PasswordIn, request: Request, p: Principal = Depends(current), db: DB = Depends(get_db)):
    if p.session is None:  # API tokens cannot change the password (and there is no session to keep)
        raise HTTPException(403, "session_required")
    # the current password is guessed no faster here than at the login (a session left open somewhere)
    ip_limit(redis(), client_ip(request))
    _lock_user(db, p.user)
    _check_locked(db, p.user, client_ip(request))
    if not verify_password(p.user.password_hash, body.current_password):
        _failed_attempt(db, p.user)
        db.commit()
        raise HTTPException(401, "invalid_credentials")
    if err := check_password_policy(body.new_password, p.user.email, body.current_password):
        raise HTTPException(400, err)
    p.user.password_hash = hash_password(body.new_password)
    p.user.must_change_password = False
    # revoke all other sessions, and the API tokens: a session taken over before the change could have made one
    db.query(m.Session).filter(m.Session.user_id == p.user.id, m.Session.id != p.session.id).delete()
    revoke_tokens(db, p.user.id)
    # ... and the trusted browsers but this one: with the old password known, they skipped the code
    devices.forget(db, p.user, request.cookies.get(devices.DEVICE_COOKIE), client_ip(request))
    audit(db, p, "password_changed", p.user.email, client_ip(request))
    db.commit()
    return {"ok": True}


class LangIn(BaseModel):
    ui_lang: str


@router.post("/lang")
def set_lang(body: LangIn, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    if body.ui_lang in ("ru", "en"):
        p.user.ui_lang = body.ui_lang
        db.commit()
    return {"ok": True}


class PrefsIn(BaseModel):
    include_subfolders: bool | None = None


@router.post("/prefs")
def set_prefs(body: PrefsIn, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    if body.include_subfolders is not None:
        p.user.include_subfolders = body.include_subfolders
    db.commit()
    return user_out(p.user)


# ---------------------------------------------------------------- sessions
@router.get("/sessions")
def sessions(p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    rows = db.query(m.Session).filter(m.Session.user_id == p.user.id).order_by(m.Session.last_seen_at.desc()).all()
    return [{"id": s.id[:16], "created_at": s.created_at, "last_seen_at": s.last_seen_at, "ip": s.ip,
             "user_agent": s.user_agent, "family": devices.family(s.user_agent),
             "current": p.session is not None and s.id == p.session.id} for s in rows]


@router.delete("/sessions/{sid}")
def revoke_session(sid: str, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    if len(sid) < 16:  # the listed id is the first 16 characters: a shorter one matched (and revoked) many sessions
        raise HTTPException(404)
    n = db.query(m.Session).filter(m.Session.user_id == p.user.id, m.Session.id.startswith(sid, autoescape=True)).delete(
        synchronize_session=False)
    audit(db, p, "session_revoked", sid, client_ip(request))
    db.commit()
    return {"revoked": n}


# ---------------------------------------------------------------- trusted devices
@router.get("/devices")
def trusted_devices(request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    """Browsers that skip the 2FA code at sign-in (soroka/devices.py)."""
    tok = request.cookies.get(devices.DEVICE_COOKIE)
    mine = sha256(tok) if tok else None
    rows = db.query(m.TrustedDevice).filter(m.TrustedDevice.user_id == p.user.id) \
        .order_by(m.TrustedDevice.last_login_at.desc()).all()
    days = appsettings.get(db, "trusted_device_days")
    return [{"id": d.id, "family": d.family, "user_agent": d.user_agent, "ip": d.ip, "created_at": d.created_at,
             "last_login_at": d.last_login_at, "trusted_until": d.verified_at + timedelta(days=days),
             "current": d.device_hash == mine} for d in rows]


@router.delete("/devices/{did}")
def forget_device(did: int, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    d = db.get(m.TrustedDevice, did)
    if d is None or d.user_id != p.user.id:
        raise HTTPException(404)
    db.delete(d)
    audit(db, p, "trusted_device_forgotten", d.family, client_ip(request))
    db.commit()
    return {"ok": True}


@router.delete("/devices")
def forget_devices(request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    n = devices.forget(db, p.user)
    audit(db, p, "trusted_devices_forgotten", str(n), client_ip(request))
    db.commit()
    return {"forgotten": n}


# ---------------------------------------------------------------- API tokens
class TokenIn(BaseModel):
    name: str
    scopes: list[str] = ["ingest"]


@router.get("/tokens")
def tokens(p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    rows = db.query(m.ApiToken).filter_by(user_id=p.user.id).order_by(m.ApiToken.created_at.desc()).all()
    return [{"id": t.id, "name": t.name, "prefix": t.prefix, "scopes": t.scopes, "created_at": t.created_at,
             "last_used_at": t.last_used_at, "revoked_at": t.revoked_at} for t in rows]


def revoke_tokens(db: DB, user_id: int) -> int:
    """Revoke every live API token of a user (password changed or reset). Caller commits."""
    return db.query(m.ApiToken).filter(m.ApiToken.user_id == user_id, m.ApiToken.revoked_at.is_(None)).update(
        {"revoked_at": now()}, synchronize_session=False)


@router.post("/tokens")
def create_token(body: TokenIn, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    scopes = [s for s in body.scopes if s in ("ingest", "full")] or ["ingest"]
    if p.session is None:  # a token never makes more tokens (a leaked one would otherwise outlive its revocation)
        raise HTTPException(403, "session_required")
    if "full" in scopes and not _recent_reauth(p.session):
        # a full token is a login that skips 2FA and survives logout: as strong as the password itself
        raise HTTPException(403, "reauth_required")
    raw = "sor_" + new_token(30)
    t = m.ApiToken(user_id=p.user.id, name=body.name[:200], token_hash=sha256(raw), prefix=raw[:10], scopes=scopes)
    db.add(t)
    audit(db, p, "api_token_created", body.name, client_ip(request), scopes=scopes)
    db.commit()
    return {"id": t.id, "token": raw}


@router.delete("/tokens/{tid}")
def revoke_token(tid: int, request: Request, p: Principal = Depends(ui_user), db: DB = Depends(get_db)):
    t = db.get(m.ApiToken, tid)
    if t is None or t.user_id != p.user.id:
        raise HTTPException(404)
    t.revoked_at = now()
    audit(db, p, "api_token_revoked", t.name, client_ip(request))
    db.commit()
    return {"ok": True}
