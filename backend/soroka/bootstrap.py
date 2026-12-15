"""Idempotent first-start setup: the first admin account."""
import logging
import sys

from . import models as m
from .config import settings
from .db import SessionLocal
from .security import check_password_policy, hash_password

log = logging.getLogger("soroka.bootstrap")

# the value shipped in .env.example: known to everyone. Whoever logged in with it first (before the owner) could set
# up their own 2FA on the admin account and keep it.
_PUBLIC_PASSWORDS = {"change-me-admin"}


def password_problem(pw: str, email: str) -> str | None:
    """Why the bootstrap admin password cannot be used, or None."""
    if not pw:
        return "not_set"
    if pw in _PUBLIC_PASSWORDS:
        return "published_default"
    return check_password_policy(pw, email)


def main() -> None:
    db = SessionLocal()
    try:
        if not db.query(m.User).filter_by(role="admin").first():
            pw = settings().bootstrap_admin_password
            if err := password_problem(pw, settings().bootstrap_admin_email):
                print(f"BOOTSTRAP_ADMIN_PASSWORD refused ({err}): no admin created. Set a strong one in .env (12+ characters "
                      "with lower and upper case, a digit and a symbol) and restart.", file=sys.stderr)
            else:
                db.add(m.User(email=settings().bootstrap_admin_email.lower(), name="Admin", role="admin",
                              password_hash=hash_password(pw), must_change_password=True))
                print(f"created admin {settings().bootstrap_admin_email}")
        db.commit()
    finally:
        db.close()


if __name__ == "__main__":
    main()
