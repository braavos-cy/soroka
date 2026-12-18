"""Periodic housekeeping: trash/rejected retention, storage-pressure rule, stored originals nothing uses, watched
import dir, connector health alerts, expired sessions, pages left processing by a job that died. Runs as its own small container."""
import logging
import os
import shutil
import smtplib
import time
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path

from . import appsettings
from .audit import audit
from . import models as m
from .api.uploads import cleanup_stale as cleanup_stale_uploads
from .config import settings
from .formats import MAX_FILE_SIZE
from .db import SessionLocal, now
from .ingest import InFile, IngestMeta, IngestRejected, ensure_folder_path, ingest
from .pipeline import handwriting
from .pipeline.control import fail_orphaned_pages, requeue_lost_jobs
from .purge import purge, purge_empty_events, sweep_orphan_originals, sweep_orphan_page_files
from .search import prune_vocabulary
from .storage import storage

log = logging.getLogger("soroka.scheduler")
IMPORT_DIR = Path(settings().data_dir) / "import"
IMPORT_DONE_DAYS = 14  # imported files stay in import/_done this long, then they are deleted (the archive has them)
IMPORT_MAX_FAILURES = 3  # a file whose import fails this often (not refused: an error) goes to _failed
_import_failures: dict[str, int] = {}  # relative path -> failed attempts (this scheduler run)


def send_alert(subject: str, body: str) -> None:
    s = settings()
    if not (s.smtp_host and s.alert_email):
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, s.smtp_from or s.smtp_user, s.alert_email
    msg.set_content(body)
    try:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30) as smtp:
            smtp.starttls()
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)
    except Exception:  # noqa: BLE001
        log.exception("alert email failed")


def retention(db) -> None:
    trash_days = appsettings.get(db, "trash_days")
    old = db.query(m.Document).filter(m.Document.trashed_at < now() - timedelta(days=trash_days)).all()
    purge(db, *old)  # in one pass (processing stopped and shared pages looked up once for all)
    for d in old:
        audit(db, None, "trash_auto_purged", d.id)
    # only documents that are still rejected: a record left on one that was accepted since must not delete it
    expired = db.query(m.Document).join(m.RejectedItem, m.RejectedItem.document_id == m.Document.id) \
        .filter(m.RejectedItem.expires_at < now(), m.Document.status == "rejected").all()
    purge(db, *expired)
    for d in expired:
        audit(db, None, "rejected_expired", d.id)
    db.commit()
    # storage-pressure rule: oldest rejected first, but never younger than the minimum retention
    max_bytes = appsettings.get(db, "rejected_max_mb") * 1024 * 1024
    min_free = appsettings.get(db, "min_free_disk_mb") * 1024 * 1024
    min_age = now() - timedelta(days=appsettings.get(db, "rejected_min_days"))
    rows = db.query(m.RejectedItem).order_by(m.RejectedItem.rejected_at).all()
    total = sum(r.size for r in rows)
    for r in rows:
        if total <= max_bytes and storage().disk_free_bytes() >= min_free:
            break
        if r.rejected_at > min_age:
            break
        d = db.get(m.Document, r.document_id)
        total -= r.size
        if d is not None and d.status != "rejected":  # a stale record (accepted since): dropped, not the document
            db.delete(r)
        elif d:
            purge(db, d)
            audit(db, None, "rejected_storage_pressure", r.document_id)
        db.commit()


def cleanup_tmp(max_age: float = 24 * 3600) -> int:
    """PDF downloads are written to DATA_DIR/tmp and deleted once sent (zips are streamed, never written); this
    removes any left behind (an API restart, a download broken off)."""
    n, cutoff = 0, time.time() - max_age
    for f in (Path(settings().data_dir) / "tmp").glob("*"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                n += 1
        except FileNotFoundError:
            pass
    return n


def watch_import_dir(db) -> None:
    """Files dropped into DATA_DIR/import/<sub/folders> are imported with low priority, structure preserved."""
    IMPORT_DIR.mkdir(parents=True, exist_ok=True)
    done = IMPORT_DIR / "_done"
    skipped = IMPORT_DIR / "_skipped"  # refused files (type not supported, over the size limit): not retried
    failed = IMPORT_DIR / "_failed"  # files whose import kept failing: retried every 30 s forever before
    cutoff = time.time() - 60  # file must be unchanged for a minute (still copying otherwise)
    for path in _import_candidates({done, skipped, failed}):
        try:
            if path.stat().st_mtime > cutoff:
                continue
        except FileNotFoundError:  # moved or deleted since it was listed
            continue
        rel = path.relative_to(IMPORT_DIR)
        try:
            if path.stat().st_size > MAX_FILE_SIZE:  # refused without reading it into memory first
                raise IngestRejected("file_too_large")
            fid = ensure_folder_path(db, None, ["Import", *rel.parts[:-1]])
            db.commit()
            ingest(db, IngestMeta(platform="import", folder_id=fid, priority="low", forced=True,
                                  extra={"import_path": str(rel)}), [InFile(path.name, path=str(path))])
        except IngestRejected as e:
            db.rollback()
            log.info("import skipped (%s): %s", e, rel)
            target = skipped / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(path), str(target))
            continue
        except Exception:  # noqa: BLE001
            db.rollback()
            log.exception("import failed: %s", rel)
            n = _import_failures[str(rel)] = _import_failures.get(str(rel), 0) + 1
            if n >= IMPORT_MAX_FAILURES:
                log.error("import of %s failed %d times: moved to %s", rel, n, failed.name)
                _import_failures.pop(str(rel), None)
                target = failed / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), str(target))
            continue
        _import_failures.pop(str(rel), None)
        target = done / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(target))


def _import_candidates(skip: set[Path]) -> list[Path]:
    """Files waiting in the import directory. _done, _skipped and _failed are not walked into (_done holds every
    file ever imported: it was listed in full every 30 s)."""
    out = []
    for root, dirs, files in os.walk(IMPORT_DIR):
        dirs[:] = sorted(d for d in dirs if Path(root, d) not in skip and not d.startswith("."))
        out += [Path(root, f) for f in files if not f.startswith(".")]
    return sorted(out)


def prune_import_done(days: int = IMPORT_DONE_DAYS) -> int:
    """Imported files are kept in import/_done for a while (to check what came in), then deleted: they are stored
    in the archive, and a second copy of every import filled the disk."""
    n, cutoff = 0, time.time() - days * 86400
    done = IMPORT_DIR / "_done"
    for root, dirs, files in os.walk(done, topdown=False):
        for f in files:
            p = Path(root, f)
            try:
                # ctime: when it was moved here (the move is a rename); the file's own time may be years old
                if p.stat().st_ctime < cutoff:
                    p.unlink()
                    n += 1
            except FileNotFoundError:
                pass
        if Path(root) != done:
            try:
                os.rmdir(root)  # only when empty
            except OSError:
                pass
    return n


def connector_health(db) -> None:
    for acc in db.query(m.ConnectorAccount).all():
        stale = acc.offline()
        bad = stale or acc.status in ("logged_out", "disconnected", "qr", "unlinked")
        if bad and acc.alerted_at is None:
            status = "offline" if stale else acc.status
            send_alert(f"[Soroka] {acc.platform} connector: {status}",
                       f"The {acc.platform} connector is {status}.\n{acc.status_detail}\n"
                       "If the account was logged out or banned, re-link it in Admin -> Connectors.")
            audit(db, None, "connector_alert", acc.platform, status=status)
            acc.alerted_at = now()
        elif not bad:
            acc.alerted_at = None
    db.query(m.Session).filter(m.Session.expires_at < now()).delete()
    db.commit()


def _hourly() -> None:
    with SessionLocal() as db:
        retention(db)
    with SessionLocal() as db:
        if n := sweep_orphan_originals(db):
            log.info("removed %d stored originals no file row names (an ingest that failed)", n)
    with SessionLocal() as db:
        if n := sweep_orphan_page_files(db):
            log.info("removed %d page files of runs that stopped before saving their result", n)
    with SessionLocal() as db:
        if n := purge_empty_events(db):
            log.info("removed %d ingest events with no document and no file", n)
    if n := cleanup_stale_uploads():
        log.info("removed %d abandoned upload sessions", n)
    if n := cleanup_tmp():
        log.info("removed %d leftover temporary files", n)
    if n := prune_import_done():
        log.info("removed %d imported files older than %d days from import/_done", n, IMPORT_DONE_DAYS)


def _orphaned_pages() -> None:
    with SessionLocal() as db:
        if n := fail_orphaned_pages(db):
            log.warning("%d page(s) left processing by a job that died marked failed", n)


def _lost_work() -> None:
    with SessionLocal() as db:
        if n := requeue_lost_jobs(db):
            log.warning("%d page(s) / document(s) waiting for a job that did not exist queued again", n)


def _vocabulary() -> None:
    with SessionLocal() as db:
        log.info("search vocabulary: %d words no document has any more removed", prune_vocabulary(db))


def _with_db(fn):
    def run() -> None:
        with SessionLocal() as db:
            fn(db)
    return run


# (task, every how many seconds). Each runs on its own, with its own database session: one that fails no longer
# skips the others for that round (a file vanishing from the import directory stopped the connector check and
# retention), and one that fails is not tried again before its interval (a failing retention ran every 30 s).
# Pages whose job died are looked for every minute (cheap: only pages processing for 2 minutes are looked up); jobs
# lost from the queues every 2 (that reads every waiting job when pages have been queued a while).
TASKS = [(_with_db(watch_import_dir), 0), (_with_db(connector_health), 0), (_orphaned_pages, 60), (_lost_work, 120),
         (_hourly, 3600), (_vocabulary, 24 * 3600), (_with_db(handwriting.tick), 60)]


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    last = {fn: 0.0 for fn, _ in TASKS}
    while True:
        for fn, every in TASKS:
            if time.time() - last[fn] < every:
                continue
            last[fn] = time.time()
            try:
                fn()
            except Exception:  # noqa: BLE001
                log.exception("scheduler task %s failed", getattr(fn, "__name__", fn))
        time.sleep(30)


if __name__ == "__main__":
    main()
