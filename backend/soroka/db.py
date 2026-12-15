from collections.abc import Iterator
from datetime import datetime, timezone

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings

engine = create_engine(settings().database_url, pool_pre_ping=True, pool_size=10, max_overflow=10)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def now() -> datetime:
    return datetime.now(timezone.utc)


def contains_pattern(s: str) -> str:
    """ILIKE pattern (use with escape="\\") for "contains the text": "ant" finds "Antoniy"; % and _ are literal."""
    return "%" + s.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


LOCK_BUCKETS = 256


def lock_originals(db: Session, shas) -> None:
    """Serialize ingest and purge on the stored files with these contents (until the transaction ends). The blob of a
    file is shared by every file row with the same content: without this, a purge that saw no other row could delete
    the blob just after an upload of the same file had found it in place, leaving the new document without its file.

    One lock per bucket of contents (LOCK_BUCKETS), not per file: advisory locks share PostgreSQL's lock table
    (about 6400 entries by default), and a zip of thousands of files ran it out ("out of shared memory"). Two
    different files in one bucket only wait for each other. Taken in sorted order, so two transactions locking
    several never wait on each other in a circle."""
    for b in sorted({int(sha[:8], 16) % LOCK_BUCKETS for sha in shas}):
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"original-bucket:{b}"})


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
