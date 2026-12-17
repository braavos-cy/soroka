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

    def attempt(self, email: str, ip: str) -> int:
        """Count this try before the password is checked; returns the seconds until this address may try this
        e-mail again (0: go on, then call failed() or succeeded()). Counted first: checked first and counted only
        after the slow password hash, a burst of requests sent at once all passed the check (24 guesses instead of
        5). A try this address is refused does not count towards the account's cap (one address would reach it,
        keeping the owner out everywhere) and does not make the pause longer."""
        pair, account = _keys(email, ip)
        for k, cap, window in ((pair, self.attempts, self.seconds), (account, ACCOUNT_CAP, ACCOUNT_WINDOW)):
            n = self.r.incr(k)
            if n == 1:
                self.r.expire(k, window)
            if n > cap:
                return max(1, self.r.ttl(k))
        return 0

    def failed(self, email: str, ip: str) -> None:
        pair, _ = _keys(email, ip)
        if int(self.r.get(pair) or 0) >= self.attempts:  # the pause runs from the last wrong password
            self.r.expire(pair, self.seconds)

    def recent_failures(self, email: str) -> int:
        """Wrong passwords for this e-mail from all addresses within the last ACCOUNT_WINDOW."""
        return int(self.r.get(_keys(email, "")[1]) or 0)

    def succeeded(self, email: str, ip: str) -> None:
        pair, account = _keys(email, ip)
        self.r.delete(pair)
        # the right password is not a wrong one (recent_failures); gone meanwhile (expired), it is not left at -1
        if self.r.decr(account) <= 0:
            self.r.delete(account)
