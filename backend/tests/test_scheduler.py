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


def _page_file(key: str, age_hours: float) -> str:
    from soroka.storage import storage
    p = storage().path(key)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x")
    t = time.time() - age_hours * 3600
    os.utime(p, (t, t))
    return key


def test_page_files_of_runs_that_never_committed_are_swept_when_old(monkeypatch):
    """A run killed before its commit left render / thumb / text / words files the page does not name: deleted once a
    day old. The page's own files, young ones, other names and pages without a row stay."""
    from soroka import purge
    from soroka.storage import storage
    base = 990000
    named = {_page_file(f"pages/{base}/render-aaaaaaaa.jpg", 30), _page_file(f"pages/{base}/words-aaaaaaaa.json", 30),
             _page_file(f"pages/{base}/original.png", 30)}
    lost = [_page_file(f"pages/{base}/render-bbbbbbbb.jpg", 30), _page_file(f"pages/{base}/thumb-bbbbbbbb.jpg", 30),
            _page_file(f"pages/{base}/text-bbbbbbbb.pdf", 30), _page_file(f"pages/{base}/words-bbbbbbbb.json", 30)]
    kept = [_page_file(f"pages/{base}/render-cccccccc.jpg", 2),  # a run may still be working on it
            _page_file(f"pages/{base}/original-thumb.jpg", 30),
            _page_file(f"pages/{base + 1}/render-dddddddd.jpg", 30)]  # no page row
    rows = {base: named}
    monkeypatch.setattr(purge, "_page_files", lambda db, ids: {i: rows[i] for i in ids if i in rows})
    assert purge.sweep_orphan_page_files(_DB()) == 4
    assert not any(storage().exists(k) for k in lost)
    assert all(storage().exists(k) for k in [*named, *kept])
    # most old files unnamed (the wrong database): nothing deleted
    lost = [_page_file(f"pages/{base}/render-{i:08x}.jpg", 30) for i in range(purge.ORPHAN_MAX + 1)]
    assert purge.sweep_orphan_page_files(_DB()) == 0
    assert all(storage().exists(k) for k in lost)

