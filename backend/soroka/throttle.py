"""Wrong-password throttle for the login (Redis counters).

Counted per e-mail + IP address: someone guessing a password from their address is stopped there, while the owner
signing in from anywhere else is not affected (an account-wide lock let anyone who knew an e-mail keep its owner
out). Unknown e-mails are counted the same way, so the answer never tells which e-mails have an account. A high
cap per e-mail over all addresses stops slow guessing spread over many addresses.

Wrong 2FA codes are not counted here: they lock the account itself (api/auth.py), as reaching the 2FA step already
takes the right password."""
import hashlib

from fastapi import HTTPException

IP_ATTEMPTS = 30  # sign-ins, 2FA codes, re-authentications and password changes from one address ...
IP_WINDOW = 300  # ... within this many seconds (counted from the first)
ACCOUNT_CAP = 100  # wrong passwords for one e-mail from all addresses together ...
ACCOUNT_WINDOW = 3600  # ... within this many seconds


def ip_limit(r, ip: str) -> None:
    """Every sign-in request counts, right or wrong: a flood from one address is turned away early."""
    key = f"rl:login:{ip}"
    n = r.incr(key)
    if n == 1:
        r.expire(key, IP_WINDOW)
    if n > IP_ATTEMPTS:
        raise HTTPException(429, "too_many_attempts")


def _keys(email: str, ip: str) -> tuple[str, str]:
    h = hashlib.sha256(email.strip().lower().encode()).hexdigest()[:32]  # no e-mail addresses in Redis keys
    return f"rl:pw:{h}:{ip}", f"rl:pw:{h}"


class LoginThrottle:
    def __init__(self, r, attempts: int, minutes: int):
        self.r, self.attempts, self.seconds = r, max(1, int(attempts)), max(60, int(minutes) * 60)

    def wait(self, email: str, ip: str) -> int:
        """Seconds until this address may try this e-mail again; 0 when it may now."""
        pair, account = _keys(email, ip)
        waits = [max(0, self.r.ttl(k)) for k, cap in ((pair, self.attempts), (account, ACCOUNT_CAP))
                 if int(self.r.get(k) or 0) >= cap]
        return max(waits, default=0)

    def failed(self, email: str, ip: str) -> None:
        pair, account = _keys(email, ip)
        n = self.r.incr(pair)
        if n == 1 or n >= self.attempts:  # the pause runs from the last wrong password
            self.r.expire(pair, self.seconds)
        if self.r.incr(account) == 1:
            self.r.expire(account, ACCOUNT_WINDOW)

    def recent_failures(self, email: str) -> int:
        """Wrong passwords for this e-mail from all addresses within the last ACCOUNT_WINDOW."""
        return int(self.r.get(_keys(email, "")[1]) or 0)

    def succeeded(self, email: str, ip: str) -> None:
        self.r.delete(_keys(email, ip)[0])
