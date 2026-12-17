"""Trusted devices: the 2FA code is asked at sign-in only when something about it looks unusual.

A browser where the code was entered gets a random id in a cookie (DEVICE_COOKIE, only its hash is stored) and a
trusted_device row for that account. Signing in there again with the right password skips the code, unless any of
these holds (login_risks gives the reasons, which go to the audit log):

* the setting remember_devices is off (the code is asked every time, as before);
* the account has never signed in;
* the browser has no id, or the id is not trusted for this account (a new browser, device or private window, cleared
  cookies, another family member's browser);
* the code was last entered in this browser more than trusted_device_days ago;
* the browser or system differs from the one the code was entered in (the cookie copied elsewhere);
* the address is in a network (IPv4 /24, IPv6 /48) the code was never entered from, or not for NETWORK_DAYS;
* wrong 2FA codes since the last sign-in, or several wrong passwords for this e-mail within the hour.

Re-authentication for sensitive actions (api/auth.py reauth) still asks the code every time: a trusted sign-in does
not count as a fresh one. A password change, a 2FA reset or a new 2FA set-up forgets the account's trusted devices."""
import ipaddress
import re
from datetime import datetime, timedelta

from sqlalchemy.orm import Session as DB

from . import appsettings
from . import models as m
from .db import now
from .security import new_token, sha256

DEVICE_COOKIE = "soroka_device"
DEVICE_COOKIE_PATH = "/api/auth"  # sent only to the sign-in endpoints
DEVICE_COOKIE_DAYS = 400  # the longest browsers keep a cookie; trust itself runs out sooner (trusted_device_days)
NETWORK_DAYS = 180  # a network the code was not entered from (or signed in from) for this long is new again
MAX_NETWORKS = 50
RECENT_WRONG_PASSWORDS = 3  # this many wrong passwords for the e-mail within the hour (from anywhere): ask the code

_BROWSERS = (("YaBrowser/", "Yandex"), ("Edg", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser/", "Samsung"),
             ("Firefox/", "Firefox"), ("FxiOS/", "Firefox"), ("CriOS/", "Chrome"), ("Chrome/", "Chrome"),
             ("Chromium/", "Chrome"), ("Safari/", "Safari"))
_SYSTEMS = (("Android", "Android"), (re.compile(r"iPhone|iPad|iPod"), "iOS"), ("CrOS", "ChromeOS"),
            ("Mac OS X", "macOS"), ("Macintosh", "macOS"), ("Windows", "Windows"), ("Linux", "Linux"))


def family(ua: str) -> str:
    """Browser and system of a user agent, without versions (they change with every update): "Chrome · Android"."""
    ua = ua or ""
    browser = next((name for key, name in _BROWSERS if key in ua), "other")
    system = next((name for key, name in _SYSTEMS if (key.search(ua) if isinstance(key, re.Pattern) else key in ua)),
                  "other")
    return f"{browser} · {system}"


def network(ip: str) -> str:
    """The network an address belongs to: home and office addresses change within it (IPv6 privacy addresses,
    an ISP's dynamic IPv4)."""
    try:
        a = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return ip or ""
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    prefix = 24 if a.version == 4 else 48
    return str(ipaddress.ip_network(f"{a}/{prefix}", strict=False))


def _device(db: DB, user_id: int, token: str | None) -> m.TrustedDevice | None:
    if not token:
        return None
    return db.query(m.TrustedDevice).filter(m.TrustedDevice.user_id == user_id,
                                            m.TrustedDevice.device_hash == sha256(token)).one_or_none()


def _known_networks(u: m.User) -> dict[str, str]:
    cutoff = now() - timedelta(days=NETWORK_DAYS)
    return {n: at for n, at in (u.login_networks or {}).items() if datetime.fromisoformat(at) > cutoff}


def _see_network(u: m.User, ip: str) -> None:
    nets = _known_networks(u)
    nets[network(ip)] = now().isoformat()
    # a new dict: the column does not notice changes made inside the old one
    u.login_networks = dict(sorted(nets.items(), key=lambda kv: kv[1])[-MAX_NETWORKS:])


def login_risks(db: DB, u: m.User, token: str | None, ip: str, ua: str, wrong_passwords: int) -> list[str]:
    """Why this sign-in (right password given) must also give the 2FA code; empty when it need not."""
    if not appsettings.get(db, "remember_devices"):
        return ["policy"]
    reasons = []
    if u.last_login_at is None:
        reasons.append("never_signed_in")
    d = _device(db, u.id, token)
    if d is None:
        reasons.append("new_device")
    else:
        if now() - d.verified_at > timedelta(days=appsettings.get(db, "trusted_device_days")):
            reasons.append("trust_expired")
        if d.family != family(ua):
            reasons.append("browser_changed")
    if network(ip) not in _known_networks(u):
        reasons.append("new_network")
    if u.failed_logins > 0:
        reasons.append("wrong_codes")
    if wrong_passwords >= RECENT_WRONG_PASSWORDS:
        reasons.append("wrong_passwords")
    return reasons


def trusted_login(db: DB, u: m.User, token: str, ip: str, ua: str) -> None:
    """A sign-in that skipped the code (login_risks found nothing). Caller commits."""
    d = _device(db, u.id, token)
    d.last_login_at, d.ip, d.user_agent = now(), ip[:64], ua[:400]
    _see_network(u, ip)


def remember(db: DB, u: m.User, token: str | None, ip: str, ua: str) -> str:
    """The code was entered in this browser: trust it (again) for this account. Returns the browser's id, new if it
    had none, for the cookie. Caller commits."""
    token = token or new_token()
    d = _device(db, u.id, token)
    if d is None:
        d = m.TrustedDevice(user_id=u.id, device_hash=sha256(token), created_at=now())
        db.add(d)
    d.family, d.user_agent, d.ip = family(ua), ua[:400], ip[:64]
    d.verified_at = d.last_login_at = now()
    _see_network(u, ip)
    return token


def forget(db: DB, u: m.User, keep_token: str | None = None, keep_ip: str | None = None) -> int:
    """Forget the account's trusted devices and networks, but the browser with keep_token and the network of keep_ip
    (the one making the change): the code is asked at the next sign-in everywhere else. Caller commits."""
    q = db.query(m.TrustedDevice).filter(m.TrustedDevice.user_id == u.id)
    if keep_token:
        q = q.filter(m.TrustedDevice.device_hash != sha256(keep_token))
    u.login_networks = {}
    if keep_ip:
        _see_network(u, keep_ip)
    return q.delete(synchronize_session=False)
