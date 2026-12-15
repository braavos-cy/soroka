"""Login, 2FA, throttling, re-auth and request checks, run against small in-memory stand-ins for Redis and the
database (the real endpoint functions are called directly)."""
import time
from datetime import timedelta

import pyotp
import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from soroka import deps
from soroka import models as m
from soroka.api import auth
from soroka.db import now
from soroka.security import hash_password
from soroka.throttle import ACCOUNT_CAP, LoginThrottle

PASSWORD = "Tr0ub4dor&3-Horse"


class FakeRedis:
    """The Redis commands the auth code uses, with expiry."""

    def __init__(self):
        self.data: dict[str, tuple[object, float | None]] = {}

    def _live(self, k):
        v = self.data.get(k)
        if v is not None and v[1] is not None and v[1] <= time.time():
            del self.data[k]
            return None
        return v

    def get(self, k):
        v = self._live(k)
        return None if v is None else v[0]

    def set(self, k, val, nx=False, ex=None):
        if nx and self._live(k) is not None:
            return None
        self.data[k] = (val, time.time() + ex if ex else None)
        return True

    def incr(self, k):
        v = self._live(k)
        n = int(v[0]) + 1 if v else 1
        self.data[k] = (n, v[1] if v else None)
        return n

    def expire(self, k, sec):
        if self._live(k) is not None:
            self.data[k] = (self.data[k][0], time.time() + sec)

    def ttl(self, k):
        v = self._live(k)
        if v is None:
            return -2
        return -1 if v[1] is None else int(v[1] - time.time()) + 1

    def delete(self, *ks):
        for k in ks:
            self.data.pop(k, None)

    def exists(self, k):
        return int(self._live(k) is not None)


class FakeQuery:
    def __init__(self, rows):
        self.rows, self.email = rows, None

    def filter(self, expr):  # login looks a user up by e-mail: m.User.email == "<e-mail>"
        self.email = expr.right.value
        return self

    def one_or_none(self):
        return next((u for u in self.rows if u.email == self.email), None)


class FakeDB:
    def __init__(self, users=()):
        self.users, self.added = list(users), []

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        pass

    def get(self, model, key):
        if model is m.Session:
            return next((o for o in self.added if isinstance(o, m.Session) and o.id == key), None)
        return None  # settings: the defaults (2FA required, lockout after 5 attempts for 15 minutes)

    def query(self, model):
        assert model is m.User
        return FakeQuery(self.users)

    def audits(self, action):
        return [o for o in self.added if isinstance(o, m.AuditLog) and o.action == action]


def _request(ip="1.2.3.4", method="POST", headers=None):
    hs = [(b"user-agent", b"pytest")] + [(k.encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": method, "path": "/api/x", "headers": hs, "client": (ip, 1),
                    "query_string": b""})


def _user(email="anna@example.com", totp=False):
    u = m.User(id=1, email=email, password_hash=hash_password(PASSWORD), role="user", is_active=True,
               totp_enabled=False, totp_secret=None, recovery_codes=[], failed_logins=0, locked_until=None,
               must_change_password=False)
    if totp:
        u.totp_secret, u.totp_enabled = pyotp.random_base32(), True
    return u


@pytest.fixture
def r(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(auth, "redis", lambda: fake)
    return fake


def _login(db, email, password, ip="1.2.3.4"):
    return auth.login(auth.LoginIn(email=email, password=password), _request(ip), Response(), db)


def _status(fn, *a):
    with pytest.raises(HTTPException) as e:
        fn(*a)
    return e.value.status_code, e.value.detail


# ---------------------------------------------------------------- login
def test_login_with_right_password_goes_to_2fa(r):
    db = FakeDB([_user()])
    assert _login(db, "Anna@Example.com ", PASSWORD) == {"next": "totp_setup"}  # 2FA is required by default
    assert _login(FakeDB([_user(totp=True)]), "anna@example.com", PASSWORD) == {"next": "totp"}


def test_wrong_passwords_pause_only_that_address(r):
    db = FakeDB([_user()])
    for _ in range(5):
        assert _status(_login, db, "anna@example.com", "wrong") == (401, "invalid_credentials")
    # that address is paused, even with the right password ...
    assert _status(_login, db, "anna@example.com", PASSWORD) == (429, "too_many_attempts")
    # ... but the owner elsewhere is not locked out, and the account itself is not locked
    assert _login(db, "anna@example.com", PASSWORD, ip="5.6.7.8") == {"next": "totp_setup"}
    assert db.users[0].locked_until is None
    assert len(db.audits("login_throttled")) == 1


def test_unknown_email_is_paused_the_same_way(r):
    """The answers do not tell which e-mails have an account."""
    db = FakeDB([_user()])
    for _ in range(5):
        assert _status(_login, db, "nobody@example.com", "wrong") == (401, "invalid_credentials")
    assert _status(_login, db, "nobody@example.com", "wrong") == (429, "too_many_attempts")


def test_right_password_clears_the_address_count(r):
    db = FakeDB([_user()])
    for _ in range(4):
        _status(_login, db, "anna@example.com", "wrong")
    _login(db, "anna@example.com", PASSWORD)
    for _ in range(4):  # counting starts again
        assert _status(_login, db, "anna@example.com", "wrong")[0] == 401


def test_guessing_from_many_addresses_hits_the_account_cap(r):
    db = FakeDB([_user()])
    for i in range(ACCOUNT_CAP):
        _status(_login, db, "anna@example.com", "wrong", f"10.0.{i // 250}.{i % 250}")
    assert _status(_login, db, "anna@example.com", PASSWORD, "9.9.9.9") == (429, "too_many_attempts")


def test_account_locked_by_2fa_is_told_only_with_the_right_password(r):
    u = _user(totp=True)
    u.locked_until = now() + timedelta(minutes=10)
    db = FakeDB([u])
    assert _status(_login, db, "anna@example.com", "wrong") == (401, "invalid_credentials")
    assert _status(_login, db, "anna@example.com", PASSWORD) == (423, "account_locked")


def test_inactive_user_cannot_log_in(r):
    u = _user()
    u.is_active = False
    assert _status(_login, FakeDB([u]), "anna@example.com", PASSWORD) == (401, "invalid_credentials")


def test_throttle_pause_runs_out():
    t = LoginThrottle(FakeRedis(), attempts=2, minutes=1)
    t.failed("a@x", "ip")
    assert t.wait("a@x", "ip") == 0
    t.failed("a@x", "ip")
    assert 0 < t.wait("a@x", "ip") <= 60
    assert t.wait("a@x", "other-ip") == 0 and t.wait("b@x", "ip") == 0


# ---------------------------------------------------------------- 2FA
def _session(u, mfa_ok=False, reauth_at=None):
    return m.Session(id="s" * 64, user=u, user_id=u.id, mfa_ok=mfa_ok, reauth_at=reauth_at)


def _verify(db, s, code):
    return auth.totp_verify(auth.CodeIn(code=code), _request(headers={"x-requested-with": "soroka"}), s, db)


def test_totp_code_works_once(r):
    u = _user(totp=True)
    db, s = FakeDB([u]), _session(u)
    code = pyotp.TOTP(u.totp_secret).now()
    assert _verify(db, s, code) == {"ok": True} and s.mfa_ok
    assert _status(_verify, db, _session(u), code) == (401, "invalid_code")  # replayed


def test_wrong_totp_codes_lock_the_account(r):
    u = _user(totp=True)
    db, s = FakeDB([u]), _session(u)
    for _ in range(5):
        assert _status(_verify, db, s, "000000") == (401, "invalid_code")
    assert u.locked_until is not None
    assert _status(_verify, db, s, pyotp.TOTP(u.totp_secret).now()) == (423, "account_locked")


def test_totp_verify_needs_the_csrf_header(r):
    u = _user(totp=True)
    with pytest.raises(HTTPException) as e:
        auth.totp_verify(auth.CodeIn(code="1"), _request(), _session(u), FakeDB([u]))
    assert e.value.detail == "csrf"


# ---------------------------------------------------------------- request checks (deps)
def test_csrf_header_required_for_changes_only():
    deps._check_csrf(_request(method="GET"))
    deps._check_csrf(_request(headers={"x-requested-with": "soroka"}))
    with pytest.raises(HTTPException):
        deps._check_csrf(_request())


def test_mfa_required_by_default():
    u = _user()
    assert not deps.mfa_satisfied(FakeDB(), _session(u))
    assert deps.mfa_satisfied(FakeDB(), _session(u, mfa_ok=True))


def test_reauth_window():
    u = _user()
    fresh = deps.Principal(user=u, session=_session(u, True, now() - timedelta(minutes=5)))
    assert deps.require_reauth(fresh) is fresh
    for p in (deps.Principal(user=u, session=_session(u, True, now() - timedelta(minutes=11))),
              deps.Principal(user=u, session=_session(u, True, None)),
              deps.Principal(user=u, token=m.ApiToken(scopes=["full"]))):  # a token is never re-authenticated
        assert _status(deps.require_reauth, p) == (403, "reauth_required")


def test_token_scopes():
    u = _user()
    assert _status(deps.ui_user, deps.Principal(user=u, token=m.ApiToken(scopes=["ingest"]))) == (403, "scope")
    full = deps.Principal(user=u, token=m.ApiToken(scopes=["full"]))
    assert deps.ui_user(full) is full
    assert _status(deps.admin, full) == (403, "admin_only")


def test_logout_needs_the_csrf_header():
    assert _status(auth.logout, _request(), Response(), FakeDB()) == (403, "csrf")
