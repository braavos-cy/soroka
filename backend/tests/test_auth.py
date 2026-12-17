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

    def decr(self, k):
        v = self._live(k)
        n = int(v[0]) - 1 if v else -1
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
    """Filters of the form column == / != / IS value (m.User.email == "<e-mail>", m.TrustedDevice.user_id == 1)."""

    def __init__(self, db, rows):
        self.db, self.rows = db, rows

    def filter(self, *exprs):
        for e in exprs:
            key, val, op = e.left.key, getattr(e.right, "value", None), e.operator  # no value: IS NULL
            self.rows = [r for r in self.rows if op(getattr(r, key), val)]
        return self

    def update(self, values, synchronize_session=None):
        for r in self.rows:
            for k, v in values.items():
                setattr(r, k, v)
        return len(self.rows)

    def order_by(self, *_):
        return self

    def all(self):
        return list(self.rows)

    def one_or_none(self):
        assert len(self.rows) <= 1
        return self.rows[0] if self.rows else None

    def delete(self, synchronize_session=None):
        self.db.added = [o for o in self.db.added if o not in self.rows]
        return len(self.rows)


class FakeDB:
    def __init__(self, users=(), settings=None):
        self.users, self.added, self.settings = list(users), [], settings or {}
        self.locked = []  # rows read again with a lock (db.refresh(..., with_for_update=True))

    def refresh(self, obj, with_for_update=None):
        if with_for_update:
            self.locked.append(obj)

    def add(self, obj):
        if isinstance(obj, m.Session) and obj.user is None:  # the relationship SQLAlchemy would load
            obj.user = next(u for u in self.users if u.id == obj.user_id)
        self.added.append(obj)

    def commit(self):
        pass

    def get(self, model, key):
        if model is m.Setting:  # unset: the defaults (2FA required, lockout after 5 attempts for 15 minutes)
            return m.Setting(key=key, value=self.settings[key]) if key in self.settings else None
        return next((o for o in self.added if isinstance(o, model) and o.id == key), None)

    def query(self, model):
        return FakeQuery(self, self.users if model is m.User else [o for o in self.added if isinstance(o, model)])

    def audits(self, action):
        return [o for o in self.added if isinstance(o, m.AuditLog) and o.action == action]


FIREFOX = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0"


def _request(ip="1.2.3.4", method="POST", headers=None, ua=FIREFOX, device=None):
    headers = dict(headers or {})
    if device:
        headers["cookie"] = f"soroka_device={device}"
    hs = [(b"user-agent", ua.encode())] + [(k.encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "method": method, "path": "/api/x", "headers": hs, "client": (ip, 1),
                    "query_string": b""})


def _user(email="anna@example.com", totp=False):
    u = m.User(id=1, email=email, password_hash=hash_password(PASSWORD), role="user", is_active=True,
               totp_enabled=False, totp_secret=None, recovery_codes=[], failed_logins=0, locked_until=None,
               must_change_password=False, login_networks={})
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
    assert t.attempt("a@x", "ip") == 0
    t.failed("a@x", "ip")
    assert t.attempt("a@x", "ip") == 0
    t.failed("a@x", "ip")
    assert 0 < t.attempt("a@x", "ip") <= 60
    assert t.attempt("a@x", "other-ip") == 0 and t.attempt("b@x", "ip") == 0


def test_throttle_counts_a_try_before_the_password_is_checked():
    """Requests sent at the same time: each is counted on arrival, so only `attempts` of them get checked."""
    r = FakeRedis()
    t = LoginThrottle(r, attempts=5, minutes=15)
    assert [t.attempt("a@x", "ip") == 0 for _ in range(8)] == [True] * 5 + [False] * 3
    # tries this address was refused do not count towards the account's cap (it would keep the owner out)
    assert t.recent_failures("a@x") == 5
    t2 = LoginThrottle(r, attempts=5, minutes=15)
    assert t2.attempt("a@x", "other-ip") == 0
    t2.succeeded("a@x", "other-ip")  # the right password is not counted as a wrong one
    assert t.recent_failures("a@x") == 5


# ---------------------------------------------------------------- 2FA
def _session(u, mfa_ok=False, reauth_at=None):
    return m.Session(id="s" * 64, user=u, user_id=u.id, mfa_ok=mfa_ok, reauth_at=reauth_at)


def _verify(db, s, code):
    return auth.totp_verify(auth.CodeIn(code=code), _request(headers={"x-requested-with": "soroka"}), Response(), s,
                            db)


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


def test_wrong_codes_are_counted_on_a_locked_row(r):
    """The count of wrong codes and the recovery codes left are read again with the row locked: requests sent at
    the same time each counted from the same old value."""
    u = _user(totp=True)
    db, s = FakeDB([u]), _session(u)
    _status(_verify, db, s, "000000")
    codes, u.recovery_codes = auth.new_recovery_codes()
    auth.totp_verify(auth.CodeIn(recovery_code=codes[0]), _request(headers={"x-requested-with": "soroka"}),
                     Response(), _session(u), db)
    assert db.locked == [u, u]
    _status(auth.reauth, auth.ReauthIn(password="wrong"), _request(), deps.Principal(user=u, session=s), db)
    _status(auth.change_password, auth.PasswordIn(current_password="wrong", new_password="x"), _request(),
            deps.Principal(user=u, session=s), db)
    assert db.locked == [u] * 4


def test_code_on_a_signed_in_session_is_no_reauthentication(r):
    """Sensitive actions need the password and the code (/reauth): the code alone did it here."""
    u = _user(totp=True)
    s = _session(u, mfa_ok=True)
    assert _status(_verify, FakeDB([u]), s, pyotp.TOTP(u.totp_secret).now()) == (409, "already_verified")
    assert s.reauth_at is None


def _setup(db, s):
    return auth.totp_setup(_request(headers={"x-requested-with": "soroka"}), s, db)["secret"]


def _enable(db, s, secret):
    return auth.totp_enable(auth.CodeIn(code=pyotp.TOTP(secret).now()),
                            _request(headers={"x-requested-with": "soroka"}), Response(), s, db)


def test_first_2fa_setup(r):
    u = _user()
    db, s = FakeDB([u]), _session(u)
    secret = _setup(db, s)
    assert not u.totp_enabled and u.totp_secret is None
    assert len(_enable(db, s, secret)["recovery_codes"]) == 10
    assert u.totp_enabled and u.totp_secret == secret and u.totp_pending_secret is None and s.mfa_ok


def test_setting_2fa_up_again_keeps_the_old_codes_until_a_new_one_is_entered(r):
    u = _user(totp=True)
    old = u.totp_secret
    db, s = FakeDB([u]), _session(u, mfa_ok=True, reauth_at=now())
    new = _setup(db, s)  # ... and the dialog is closed
    assert u.totp_secret == old
    assert _verify(db, _session(u), pyotp.TOTP(old).now()) == {"ok": True}  # the phone's codes still work
    assert _status(auth.totp_enable, auth.CodeIn(code=pyotp.TOTP(old).now()),
                   _request(headers={"x-requested-with": "soroka"}), Response(), s, db) == (400, "invalid_code")
    _enable(db, s, new)
    assert u.totp_secret == new and u.totp_pending_secret is None


def test_settings_that_weaken_sign_in_need_reauth():
    from soroka.api.admin import _weakens_sign_in
    from soroka.appsettings import DEFAULTS
    for k, v in (("require_2fa", False), ("lockout_attempts", 10), ("lockout_minutes", 5),
                 ("trusted_device_days", 60)):
        assert _weakens_sign_in(DEFAULTS, {**DEFAULTS, k: v}), k
    assert _weakens_sign_in({**DEFAULTS, "remember_devices": False}, DEFAULTS)
    for k, v in (("lockout_attempts", 3), ("lockout_minutes", 60), ("trusted_device_days", 7),
                 ("remember_devices", False), ("trash_days", 1)):
        assert not _weakens_sign_in(DEFAULTS, {**DEFAULTS, k: v}), k
    assert not _weakens_sign_in(DEFAULTS, DEFAULTS)


def test_connector_token_with_other_characters_is_refused(monkeypatch):
    monkeypatch.setattr(deps, "connector_token", lambda: "x" * 30)
    assert _status(deps.connector, _request(headers={"x-connector-token": "\xe9\xe9"})) == (401, "bad_connector_token")
    assert deps.connector(_request(headers={"x-connector-token": "x" * 30})).connector


def test_totp_verify_needs_the_csrf_header(r):
    u = _user(totp=True)
    with pytest.raises(HTTPException) as e:
        auth.totp_verify(auth.CodeIn(code="1"), _request(), Response(), _session(u), FakeDB([u]))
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


# ---------------------------------------------------------------- trusted devices: the code only when unusual
CHROME_ANDROID = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 "
                  "Mobile Safari/537.36")


def _signin(db, ip="1.2.3.4", ua=FIREFOX, device=None, password=PASSWORD):
    out = auth.login(auth.LoginIn(email="anna@example.com", password=password), _request(ip, ua=ua, device=device),
                     Response(), db)
    return out["next"], [o for o in db.added if isinstance(o, m.Session)][-1]


def _enter_code(r, db, s, ip="1.2.3.4", ua=FIREFOX, device=None, remember=True, recovery=None):
    for k in [k for k in r.data if k.startswith("totp:used:")]:  # the same code again in a later sign-in
        del r.data[k]
    body = auth.CodeIn(recovery_code=recovery, remember=remember) if recovery else \
        auth.CodeIn(code=pyotp.TOTP(s.user.totp_secret).now(), remember=remember)
    resp = Response()
    auth.totp_verify(body, _request(ip, headers={"x-requested-with": "soroka"}, ua=ua, device=device), resp, s, db)
    cookie = next((c for c in resp.headers.getlist("set-cookie") if c.startswith("soroka_device=")), None)
    return cookie.split(";")[0].split("=", 1)[1] if cookie else device


def _trusted(r, db):
    """Anna signs in for the first time and enters the code: this Firefox at 1.2.3.4 is trusted."""
    step, s = _signin(db)
    assert step == "totp"
    assert db.audits("login_code_asked")[-1].details["reasons"] == ["never_signed_in", "new_device", "new_network"]
    return _enter_code(r, db, s)


def test_trusted_browser_skips_the_code(r):
    u = _user(totp=True)
    db = FakeDB([u])
    dev = _trusted(r, db)
    assert dev and len(db.query(m.TrustedDevice).all()) == 1
    step, s = _signin(db, ip="1.2.3.77", device=dev)  # same browser, same network
    assert step == "done" and s.mfa_ok
    assert s.reauth_at is None  # sensitive actions still ask the code
    assert db.audits("login")[-1].details == {"trusted_device": True}


def _reasons(db):
    return db.audits("login_code_asked")[-1].details["reasons"]


def test_unusual_sign_ins_ask_the_code(r):
    u = _user(totp=True)
    db = FakeDB([u])
    dev = _trusted(r, db)
    assert _signin(db)[0] == "totp" and _reasons(db) == ["new_device"]  # no cookie: another browser or device
    assert _signin(db, device="forged")[0] == "totp" and _reasons(db) == ["new_device"]
    assert _signin(db, ip="5.6.7.8", device=dev)[0] == "totp" and _reasons(db) == ["new_network"]
    assert _signin(db, ua=CHROME_ANDROID, device=dev)[0] == "totp" and _reasons(db) == ["browser_changed"]
    d = db.query(m.TrustedDevice).one_or_none()
    d.verified_at -= timedelta(days=31)
    assert _signin(db, device=dev)[0] == "totp" and _reasons(db) == ["trust_expired"]
    d.verified_at += timedelta(days=31)
    u.failed_logins = 1  # a wrong code since the last sign-in
    assert _signin(db, device=dev)[0] == "totp" and _reasons(db) == ["wrong_codes"]
    u.failed_logins = 0
    for _ in range(3):  # someone is guessing the password
        _status(_signin, db, "9.9.9.9", FIREFOX, None, "wrong")
    assert _signin(db, device=dev)[0] == "totp" and _reasons(db) == ["wrong_passwords"]


def test_new_network_is_learned_once_the_code_is_entered(r):
    db = FakeDB([_user(totp=True)])
    dev = _trusted(r, db)
    step, s = _signin(db, ip="2001:db8:1:2::5", device=dev)
    assert step == "totp"
    _enter_code(r, db, s, ip="2001:db8:1:2::5", device=dev)
    assert _signin(db, ip="2001:db8:1:ffff::9", device=dev)[0] == "done"  # IPv6: the same /48
    assert _signin(db, device=dev)[0] == "done"  # and the first network is still known


def test_not_remembered_on_request_or_with_a_recovery_code(r):
    u = _user(totp=True)
    db = FakeDB([u])
    _, s = _signin(db)
    assert _enter_code(r, db, s, remember=False) is None
    codes, hashes = auth.new_recovery_codes()
    u.recovery_codes = hashes
    _, s = _signin(db)
    assert _enter_code(r, db, s, recovery=codes[0]) is None
    assert db.query(m.TrustedDevice).all() == []


def test_setting_off_asks_the_code_every_time(r):
    db = FakeDB([_user(totp=True)])
    dev = _trusted(r, db)
    db.settings["remember_devices"] = False
    assert _signin(db, device=dev)[0] == "totp" and _reasons(db) == ["policy"]


def test_password_change_forgets_the_other_browsers(r):
    u = _user(totp=True)
    db = FakeDB([u])
    here = _trusted(r, db)
    _, s = _signin(db, ip="5.6.7.8", ua=CHROME_ANDROID)
    there = _enter_code(r, db, s, ip="5.6.7.8", ua=CHROME_ANDROID)
    assert _signin(db, ip="5.6.7.8", ua=CHROME_ANDROID, device=there)[0] == "done"
    _, s = _signin(db, device=here)
    auth.change_password(auth.PasswordIn(current_password=PASSWORD, new_password="N3w-Long&Strong-pass"),
                         _request(device=here), deps.Principal(user=u, session=s), db)
    assert [d.device_hash for d in db.query(m.TrustedDevice).all()] == [auth.sha256(here)]
    assert _signin(db, ip="5.6.7.8", ua=CHROME_ANDROID, device=there, password="N3w-Long&Strong-pass")[0] == "totp"
    assert _signin(db, device=here, password="N3w-Long&Strong-pass")[0] == "done"


def test_device_family_and_network():
    from soroka.devices import family, network
    assert family(FIREFOX) == "Firefox · Windows"
    assert family(CHROME_ANDROID) == "Chrome · Android"
    assert family("Mozilla/5.0 (Windows NT 10.0) AppleWebKit/537.36 Chrome/131.0 Safari/537.36 Edg/131.0") == \
        "Edge · Windows"
    assert family("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605 Version/18 Safari/604") == \
        "Safari · iOS"
    assert family("") == "other · other"
    assert network("1.2.3.4") == network("1.2.3.200") == "1.2.3.0/24"
    assert network("::ffff:1.2.3.4") == "1.2.3.0/24"
    assert network("2001:db8:1:2::5") == "2001:db8:1::/48"
