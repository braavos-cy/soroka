import hashlib
import os
import time

from soroka import scheduler


def test_a_failing_task_does_not_stop_the_others(monkeypatch):
    ran = []

    def boom():
        ran.append("boom")
        raise RuntimeError("x")

    def ok():
        ran.append("ok")

    monkeypatch.setattr(scheduler, "TASKS", [(boom, 0), (ok, 0)])

    def stop(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", stop)
    try:
        scheduler.main()
    except KeyboardInterrupt:
        pass
    assert ran == ["boom", "ok"]


def _blob(content: bytes, age_hours: float) -> str:
    from soroka.storage import storage
    sha = hashlib.sha256(content).hexdigest()
    p = storage().path(f"originals/{sha[:2]}/{sha}")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    t = time.time() - age_hours * 3600
    os.utime(p, (t, t))
    return sha


class _DB:
    def commit(self):
        pass


def test_orphan_originals_are_swept_only_when_old_and_unused_under_the_lock(monkeypatch):
    """A file written by an ingest that then failed has no file row: deleted once a day old. One an upload of the
    same content names meanwhile (seen once the lock is taken) stays, like every file a row names."""
    from soroka import purge
    from soroka.storage import storage
    orphan, used, fresh, claimed = (_blob(b"orphan", 30), _blob(b"used", 30), _blob(b"fresh", 2),
                                    _blob(b"claimed", 30))
    odd = storage().path("originals/zz/not-a-hash")
    odd.parent.mkdir(parents=True, exist_ok=True)
    odd.write_bytes(b"x")
    os.utime(odd, (time.time() - 30 * 3600,) * 2)
    calls = []

    def referenced(db, blobs):
        calls.append(("check", set(blobs)))
        return {used} | ({claimed} if any(c[0] == "lock" for c in calls) else set())
    monkeypatch.setattr(purge, "_referenced", referenced)
    monkeypatch.setattr(purge, "lock_originals", lambda db, shas: calls.append(("lock", set(shas))))
    assert purge.sweep_orphan_originals(_DB()) == 1
    assert not storage().exists(f"originals/{orphan[:2]}/{orphan}")
    for sha in (used, fresh, claimed):
        assert storage().exists(f"originals/{sha[:2]}/{sha}")
    assert odd.exists()
    assert fresh not in calls[0][1]  # too young to be looked at
    assert calls[1] == ("lock", {orphan, claimed}) and calls[2] == ("check", {orphan, claimed})


def test_orphan_sweep_deletes_nothing_when_files_and_database_do_not_match(monkeypatch):
    """Most files without a row (a restore half done, the wrong database): nothing is deleted."""
    from soroka import purge
    from soroka.storage import storage
    shas = [_blob(f"lost {i}".encode(), 30) for i in range(purge.ORPHAN_MAX + 1)]
    monkeypatch.setattr(purge, "_referenced", lambda db, blobs: set())
    monkeypatch.setattr(purge, "lock_originals", lambda db, shas: None)
    assert purge.sweep_orphan_originals(_DB()) == 0
    assert all(storage().exists(f"originals/{s[:2]}/{s}") for s in shas)
