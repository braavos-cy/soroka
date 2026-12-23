"""Features that broke each other (found in a review, December 2026), checked end to end: real API, real pipeline."""
import json
import os
from datetime import timedelta
from pathlib import Path

import pytest

from sqlalchemy import text

from soroka import models as m
from soroka.db import SessionLocal, engine, now

from .conftest import PHOTO_SIZE, alembic, document_photo, noise_photo, run_jobs

FULL_FRAME = [[0, 0], [PHOTO_SIZE[0] - 1, 0], [PHOTO_SIZE[0] - 1, PHOTO_SIZE[1] - 1], [0, PHOTO_SIZE[1] - 1]]


def test_new_database_is_set_up_by_migrations():
    """`alembic upgrade head` on an empty database (a new install) failed at 0016: it renamed a column the schema
    created by 0001 never had. The session fixture did exactly that; here the result is checked."""
    with engine.connect() as c:
        version = c.execute(text("SELECT version_num FROM alembic_version")).scalar()
        cols = {r[0] for r in c.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'document'"))}
    assert version == alembic("heads").stdout.split()[0]
    assert "accepted_at" in cols
    assert alembic("upgrade", "head").returncode == 0  # and again: nothing to do
    # an existing install: the latest migrations from the schema before them (the folder flag still there)
    r = alembic("downgrade", "0019")
    assert r.returncode == 0, r.stderr[-2000:]
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr[-2000:]


# ---------------------------------------------------------------- reprocess vs. classifier vs. retention
def test_reprocess_never_rejects_an_accepted_document(api):
    [d] = api.upload([("contract.jpg", document_photo(1))])
    run_jobs()
    assert api.doc(d)["status"] == "ready"
    with SessionLocal() as db:
        assert db.get(m.Document, d).accepted_at is not None
    api.strict()  # a stricter threshold (or a new model): the classifier now says "not a document"
    assert api.post(f"/api/documents/{d}/reprocess").status_code == 200
    run_jobs()
    doc = api.doc(d)
    assert doc["status"] == "ready" and doc["rejected"] is None and doc["has_pdf"]
    with SessionLocal() as db:
        assert db.query(m.RejectedItem).filter_by(document_id=d).count() == 0
        from soroka.scheduler import retention
        retention(db)  # nothing for retention to delete
        assert db.get(m.Document, d) is not None


def test_new_uploads_are_still_rejected(api):
    api.strict()
    [d] = api.upload([("IMG_wall.jpg", noise_photo(2))])
    run_jobs()
    doc = api.doc(d)
    assert doc["status"] == "rejected" and doc["rejected"]["reason"] == "classified_non_document"
    with SessionLocal() as db:
        assert db.get(m.Document, d).accepted_at is None


def test_marking_every_page_of_an_accepted_document_rejects_it(api):
    [d] = api.upload([("p1.jpg", document_photo(3)), ("p2.jpg", document_photo(4))], combine=True)
    run_jobs()
    assert api.doc(d)["status"] == "ready"
    for p in api.doc(d)["pages"]:
        r = api.post(f"/api/pages/{p['id']}/edit", json={"stage": "acceptance", "value": {"value": "non_document"}})
        assert r.status_code == 200, r.text
    run_jobs()
    doc = api.doc(d)
    assert doc["status"] == "rejected" and doc["rejected"]["reason"] == "marked_non_document"


def test_rescued_document_stays_after_reprocess(api):
    api.strict()
    [d] = api.upload([("IMG_letter.jpg", document_photo(5))])
    run_jobs()
    assert api.doc(d)["status"] == "rejected"
    assert api.post(f"/api/documents/{d}/rescue").status_code == 200
    run_jobs()
    assert api.doc(d)["status"] == "ready"
    api.post(f"/api/documents/{d}/reprocess")
    run_jobs()
    assert api.doc(d)["status"] == "ready"


# ---------------------------------------------------------------- undo vs. unfinished pages
def test_undo_on_an_unfinished_page_processes_it_in_full(api):
    [d] = api.upload([("p1.jpg", document_photo(6)), ("p2.jpg", document_photo(7))], combine=True)
    run_jobs(max_jobs=1)  # only the split into pages: the page jobs still wait
    p1, p2 = (p["id"] for p in api.doc(d)["pages"])
    r = api.post(f"/api/pages/{p2}/edit", json={"stage": "acceptance", "value": {"value": "non_document"}})
    assert r.status_code == 200
    run_jobs()
    assert api.page(p2)["status"] == "excluded"
    assert api.post(f"/api/pages/{p2}/recipe/goto", json={"version": 1}).status_code == 200
    run_jobs()
    page = api.page(p2)
    assert page["status"] == "ready"
    assert {"acceptance", "crop", "orientation"} <= set(page["stages_detail"])
    assert page["recipe"]["crop"]["quad"] != FULL_FRAME  # cropped to the page, like page 1
    assert api.page(p1)["recipe"]["crop"]["quad"] != FULL_FRAME


def test_undo_on_a_finished_page_renders_the_chosen_version(api):
    [d] = api.upload([("p.jpg", document_photo(8))])
    run_jobs()
    pid = api.doc(d)["pages"][0]["id"]
    api.post(f"/api/pages/{pid}/edit", json={"stage": "orientation", "value": {"angle": 180}})
    run_jobs()
    hist = api.page(pid)["history"]
    edit_at = next(i for i, h in enumerate(hist) if h["note"] == "edit:orientation")
    before_edit = hist[edit_at - 1]["version"]  # the automatic result the edit started from
    assert api.post(f"/api/pages/{pid}/recipe/goto", json={"version": before_edit}).status_code == 200
    run_jobs()
    page = api.page(pid)
    assert page["recipe_version"] == before_edit  # rendered as it is: no new automatic version (redo stays)
    assert page["recipe"]["orientation"]["manual"] is False
    # the edit itself (before its automatic re-run): rendering it changes the mesh's turn, which was stored as a new
    # version at the end of the history, after the edit, and the next undo landed on the edit again
    n = len(hist)
    assert api.post(f"/api/pages/{pid}/recipe/goto", json={"version": hist[edit_at]["version"]}).status_code == 200
    run_jobs()
    page = api.page(pid)
    assert len(page["history"]) == n and page["recipe_version"] == hist[edit_at]["version"]
    assert page["recipe"]["orientation"]["angle"] == 180


# ---------------------------------------------------------------- folder delete vs. Rejected
def test_deleting_a_folder_leaves_its_rejected_documents_in_rejected(api):
    folder = api.post("/api/folders", json={"name": "Chat"}).json()["id"]
    api.strict()
    [rej] = api.upload([("IMG_noise.jpg", noise_photo(9))], folder_id=folder)
    run_jobs()
    assert api.doc(rej)["status"] == "rejected"
    shown = next(f["count"] for f in api.get("/api/folders").json() if f["id"] == folder)
    assert shown == 0
    r = api.delete(f"/api/folders/{folder}")  # empty as far as the folder list shows: no confirmation needed
    assert r.status_code == 200, r.text
    assert r.json()["trashed"] == 0
    doc = api.doc(rej)
    assert doc["status"] == "rejected" and doc["trashed_at"] is None and doc["folder_id"] is None
    assert rej in api.listed("rejected") and rej not in api.listed("trash")


def test_deleting_a_folder_still_trashes_its_documents(api):
    folder = api.post("/api/folders", json={"name": "Old"}).json()["id"]
    [d] = api.upload([("scan.jpg", document_photo(10))], folder_id=folder)
    run_jobs()
    assert api.delete(f"/api/folders/{folder}").status_code == 409  # not empty: asks first
    assert api.delete(f"/api/folders/{folder}?confirm=true").json()["trashed"] == 1
    assert d in api.listed("trash")


# ---------------------------------------------------------------- rescue only out of Rejected
def test_rescue_refuses_documents_that_are_not_rejected(api):
    [d] = api.upload([("letter.jpg", document_photo(11))])
    run_jobs()
    pid = api.doc(d)["pages"][0]["id"]
    versions = len(api.page(pid)["history"])
    r = api.post(f"/api/documents/{d}/rescue")
    assert r.status_code == 409 and r.json()["detail"] == "not_rejected"
    assert api.doc(d)["status"] == "ready" and len(api.page(pid)["history"]) == versions
    api.post("/api/documents/bulk", json={"ids": [d], "action": "trash"})
    assert api.post(f"/api/documents/{d}/rescue").status_code == 409
    assert api.post("/api/documents/bulk", json={"ids": [d], "action": "rescue"}).json()["count"] == 0
    assert api.doc(d)["trashed_at"] is not None


# ---------------------------------------------------------------- migration 0019 on existing data
def test_migration_marks_accepted_documents_and_untrashes_rejected_ones(api):
    [ok] = api.upload([("ok.jpg", document_photo(12))])
    run_jobs()
    assert api.doc(ok)["status"] == "ready"
    api.strict()
    [rej] = api.upload([("IMG_x.jpg", noise_photo(13))])
    run_jobs()
    assert alembic("downgrade", "0018").returncode == 0
    assert alembic("current").stdout.split()[0] == "0018"  # really applied (not rolled back unseen)
    with engine.begin() as c:  # a rejected document trashed by a folder deletion before the fix
        c.execute(text("UPDATE document SET trashed_at = :t WHERE id = :i"), {"t": now() - timedelta(days=1), "i": rej})
    r = alembic("upgrade", "head")
    assert r.returncode == 0, r.stderr[-3000:]
    with SessionLocal() as db:
        assert db.get(m.Document, ok).accepted_at is not None
        d = db.get(m.Document, rej)
        assert d.accepted_at is None and d.trashed_at is None and d.status == "rejected"


# ---------------------------------------------------------------- work whose job was lost
def _age(table: str, ids: list[int], **set_) -> None:
    """Make rows look as if they last changed 10 minutes ago (with these columns set)."""
    cols = "".join(f", {k} = :{k}" for k in set_)
    with engine.begin() as c:
        c.execute(text(f"UPDATE {table} SET updated_at = now() - interval '10 minutes'{cols} WHERE id = ANY(:ids)"),
                  {"ids": ids, **set_})


def test_lost_jobs_are_queued_again(api):
    from soroka.jobs import redis
    from soroka.pipeline.control import requeue_lost_jobs

    [d] = api.upload([("lost.jpg", document_photo(11))])
    redis().flushdb()  # the document's job is lost (Redis restarted before writing it to disk)
    with SessionLocal() as db:
        assert requeue_lost_jobs(db) == 0  # too recent: its job may still be on its way
    _age("document", [d])
    with SessionLocal() as db:
        assert requeue_lost_jobs(db) == 1
        assert requeue_lost_jobs(db) == 0  # queued now: not twice
    run_jobs()
    assert api.doc(d)["status"] == "ready"

    # a page queued again (an edit) whose job was lost
    pid = api.doc(d)["pages"][0]["id"]
    _age("page", [pid], status="queued")
    _age("document", [d], status="processing")
    with SessionLocal() as db:
        assert requeue_lost_jobs(db) == 1
    run_jobs()
    assert api.doc(d)["status"] == "ready" and api.page(pid)["status"] == "ready"


def test_a_split_that_keeps_dying_is_marked_failed(api):
    from soroka.jobs import redis
    from soroka.pipeline.control import requeue_lost_jobs

    [d] = api.upload([("crash.jpg", document_photo(12))])
    for expected in ("processing", "error"):
        redis().delete(*redis().keys("rq:*") or ["none"])  # the split job died with its worker
        _age("document", [d], status="processing")
        with SessionLocal() as db:
            assert requeue_lost_jobs(db) == 1
            assert db.get(m.Document, d).status == expected


# ---------------------------------------------------------------- purge
def test_purge_deletes_files_only_once_committed(api):
    from soroka.purge import purge
    from soroka.storage import storage

    photo = document_photo(13)
    [d] = api.upload([("purge.jpg", photo)])
    [twin] = api.upload([("twin.jpg", photo)], combine=True)  # the same content in a second document
    run_jobs()
    with SessionLocal() as db:
        doc = db.get(m.Document, d)
        blob = db.get(m.FileOriginal, doc.source_file_ids[0]).blob_key
        pages = [db.get(m.Page, p) for p in db.get(m.DocumentVersion, doc.current_version_id).page_ids]
        renders = [p.render_key for p in pages]
        purge(db, doc)
        db.rollback()  # the deletion did not happen: every file is still there
    assert all(storage().exists(k) for k in renders) and storage().exists(blob)
    with SessionLocal() as db:
        purge(db, db.get(m.Document, d))
        db.commit()
        assert db.get(m.Document, d) is None
    assert not any(storage().exists(k) for k in renders)
    assert storage().exists(blob)  # the other document still has this content
    with SessionLocal() as db:
        purge(db, db.get(m.Document, twin))
        db.commit()
    assert not storage().exists(blob)


# ---------------------------------------------------------------- edits while the page is being processed
def test_an_edit_during_a_page_run_neither_waits_nor_fails(api, monkeypatch):
    """A page job wrote to the page row early in its run and so held it locked: an edit waited until the run was
    done, and an edit and the run's own new recipe version could take the same number (the edit failed)."""
    import threading
    import time

    from soroka.pipeline import runner

    [d] = api.upload([("edit.jpg", document_photo(14))])
    run_jobs()
    pid = api.doc(d)["pages"][0]["id"]
    slow = runner._consistency_stage
    inside = threading.Event()

    def consistency_slowly(db, *a):
        out = slow(db, *a)
        db.query(m.Setting).first()  # any read: it wrote the page's new outputs to its row first (autoflush)
        inside.set()
        time.sleep(3)
        return out

    monkeypatch.setattr(runner, "_consistency_stage", consistency_slowly)
    assert api.post(f"/api/documents/{d}/reprocess").status_code == 200
    worker = threading.Thread(target=runner.process_page_job, args=(pid, "quality"))  # the job queued above
    worker.start()
    assert inside.wait(120)  # the run is in its slow stage now
    t0 = time.monotonic()
    r = api.post(f"/api/pages/{pid}/edit", json={"stage": "orientation", "value": {"angle": 90}})
    waited = time.monotonic() - t0
    worker.join()
    assert r.status_code == 200, r.text
    assert waited < 1.0, f"the edit waited {waited:.1f}s for the page run"
    run_jobs()
    page = api.page(pid)
    assert page["status"] == "ready" and page["recipe"]["orientation"] == {"angle": 90, "manual": True}
    versions = [h["version"] for h in page["history"]]
    assert versions == sorted(set(versions))


def test_two_runs_of_a_page_at_once_leave_one_result_and_no_files(api, monkeypatch):
    """Two jobs of one page at the same time (two Reprocess clicks, several workers): the second to commit used to
    leave the first one's files on disk for good; and an older run that failed after a newer one committed marked a
    good page failed."""
    import threading

    from soroka.pipeline import runner
    from soroka.storage import storage

    [d] = api.upload([("twice.jpg", document_photo(15))])
    run_jobs()
    pid = api.doc(d)["pages"][0]["id"]
    slow, inside, go, first, fail = runner._consistency_stage, threading.Event(), threading.Event(), [], []

    def consistency(db, *a):
        out = slow(db, *a)
        if not first:  # the first run waits here until the second one has committed
            first.append(1)
            inside.set()
            assert go.wait(120)
            if fail:
                raise RuntimeError("tesseract timed out")
        return out

    monkeypatch.setattr(runner, "_consistency_stage", consistency)
    for failing in (False, True):
        first.clear(), inside.clear(), go.clear()
        fail[:] = [1] if failing else []
        older = threading.Thread(target=runner.process_page_job, args=(pid, "ocr"))
        older.start()
        assert inside.wait(120)
        runner.process_page_job(pid, "ocr")  # the newer run, of the same recipe: commits first
        go.set()
        older.join()
        page = api.page(pid)
        assert page["status"] == "ready", page.get("error")
        with SessionLocal() as db:
            pg = db.get(m.Page, pid)
            named = {pg.render_key, pg.thumb_key, pg.text_pdf_key, pg.words_key} - {None}
        on_disk = {f"pages/{pid}/{f.name}" for f in storage().path(f"pages/{pid}").iterdir()}
        assert on_disk == named, failing


def test_lookup_indexes_exist():
    with engine.connect() as c:
        names = {r[0] for r in c.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"))}
    assert {"ix_document_ingest_event_id", "ix_file_original_ingest_event_id", "ix_ingest_event_platform_chat_id",
            "ix_ingest_event_reaction_pending", "ix_search_word_prefix", "ix_document_current_version_id"} <= names


# ---------------------------------------------------------------- ingest without holding files in memory
def test_zip_and_upload_session_ingest(api):
    import io
    import zipfile

    from soroka.storage import storage

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Bills/2026/scan.jpg", document_photo(15))
        z.writestr("Bills/notes.txt", "квитанция об оплате")
        z.writestr("junk.html", "<html>")
    raw = bytearray(buf.getvalue())
    r = api.post("/api/ingest", files=[("files", ("archive.zip", bytes(raw), "application/zip"))],
                 data={"meta": "{}"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert len(out["document_ids"]) == 2 and out["skipped"] == [{"filename": "junk.html", "reason": "unsupported_type"}]
    with SessionLocal() as db:
        names = {f.name for f in db.query(m.Folder)}
        files = db.query(m.FileOriginal).all()
        assert {"Bills", "2026"} <= names
        assert all(storage().get(f.blob_key)[:2] in (b"\xff\xd8", "к".encode()[:2]) for f in files)

    # a resumable upload session, handed to ingest by id: read from its file on disk
    photo = document_photo(16)
    s = api.post("/api/uploads", json={"filename": "session.jpg", "size": len(photo)}).json()
    assert api.put(f"/api/uploads/{s['id']}?offset=0", content=photo).json()["received"] == len(photo)
    r = api.post("/api/ingest", data={"meta": "{}", "upload_ids": json.dumps([s["id"]])})
    assert r.status_code == 200, r.text
    [d] = r.json()["document_ids"]
    run_jobs()
    assert api.doc(d)["status"] == "ready"
    assert api.get(f"/api/uploads/{s['id']}").status_code == 404  # the session is gone


def test_folder_zip_keeps_subfolders(api):
    import io
    import zipfile

    top = api.post("/api/folders", json={"name": "Top"}).json()["id"]
    sub = api.post("/api/folders", json={"name": "Sub", "parent_id": top}).json()["id"]
    api.upload([("a.jpg", document_photo(17))], folder_id=top)
    api.upload([("b.jpg", document_photo(18))], folder_id=sub)
    r = api.post("/api/documents/download-zip", json={"ids": [], "kind": "text", "folder_ids": [top]})
    names = set(zipfile.ZipFile(io.BytesIO(r.content)).namelist())
    assert names == {"Top/Sub/b.txt", "Top/a.txt"}


def test_originals_zip_has_the_structure_selected(api):
    import io
    import zipfile

    top = api.post("/api/folders", json={"name": "Top"}).json()["id"]
    sub = api.post("/api/folders", json={"name": "Sub", "parent_id": top}).json()["id"]
    api.upload([("a.jpg", document_photo(17))], folder_id=top)
    api.upload([("b.jpg", document_photo(18))], folder_id=sub)
    [c] = api.upload([("c.jpg", document_photo(19))])
    [c2] = api.upload([("c.jpg", document_photo(20))])
    r = api.post("/api/documents/download-zip", json={"ids": [c, c2], "kind": "original", "folder_ids": [top]})
    names = sorted(zipfile.ZipFile(io.BytesIO(r.content)).namelist())
    assert names == ["Top/Sub/b.jpg", "Top/a.jpg", "c (2).jpg", "c.jpg"]
    run_jobs()  # the PDFs exist once the pages are processed
    r = api.post("/api/documents/download-zip", json={"ids": [c, c2], "kind": "pdf"})
    assert sorted(zipfile.ZipFile(io.BytesIO(r.content)).namelist()) == ["c (2).pdf", "c.pdf"]


def test_renaming_a_top_level_folder_to_a_taken_name_is_refused(api):
    api.post("/api/folders", json={"name": "Taxes"})
    other = api.post("/api/folders", json={"name": "Other"}).json()["id"]
    r = api.patch(f"/api/folders/{other}", json={"name": "Taxes"})
    assert r.status_code == 409 and r.json()["detail"] == "folder_exists"


def test_bulk_tagging_makes_documents_findable_by_the_tag(api):
    ids = [d for i in range(3) for d in api.upload([(f"t{i}.txt", f"заметка номер {i}".encode())])]
    run_jobs()
    tag = api.post("/api/tags", json={"name": "Квитанции", "color": "#888"}).json()["id"]
    assert api.post("/api/documents/bulk", json={"ids": ids, "action": "tag_add", "tag_ids": [tag]}).status_code == 200
    found = {d["id"] for d in api.get("/api/documents", params={"q": "квитанции"}).json()["items"]}
    assert found == set(ids)
    api.post("/api/documents/bulk", json={"ids": ids[:1], "action": "tag_remove", "tag_ids": [tag]})
    found = {d["id"] for d in api.get("/api/documents", params={"q": "квитанции"}).json()["items"]}
    assert found == set(ids[1:])


def test_editing_a_document_saves_title_folder_and_tags(api):
    """The edit locks the document row (two quick tag edits could lose one); the lock must not break the edit itself
    (FOR UPDATE on the document's eager outer joins was refused by Postgres: every edit failed)."""
    (doc,) = api.upload([("edit.txt", "заметка для правки".encode())])
    run_jobs()
    folder = api.post("/api/folders", json={"name": "Справки"}).json()["id"]
    tag = api.post("/api/tags", json={"name": "Важное", "color": "#888"}).json()["id"]
    r = api.patch(f"/api/documents/{doc}", json={"title": "Справка", "folder_id": folder, "tag_ids": [tag]})
    assert r.status_code == 200, r.text
    d = api.get(f"/api/documents/{doc}").json()
    assert (d["title"], d["folder_id"], d["tags"]) == ("Справка", folder, [tag])
    assert api.patch(f"/api/documents/{doc}", json={"clear_folder": True, "tag_ids": []}).status_code == 200
    d = api.get(f"/api/documents/{doc}").json()
    assert (d["folder_id"], d["tags"]) == (None, [])


def test_many_documents_are_indexed_again_by_a_job_when_their_tag_is_renamed(api, monkeypatch):
    from soroka import search
    ids = [d for i in range(3) for d in api.upload([(f"r{i}.txt", f"письмо номер {i}".encode())])]
    run_jobs()
    tag = api.post("/api/tags", json={"name": "Счета", "color": "#888"}).json()["id"]
    monkeypatch.setattr(search, "REINDEX_INLINE", 2)  # more than 2: a job
    assert api.post("/api/documents/bulk", json={"ids": ids, "action": "tag_add", "tag_ids": [tag]}).status_code == 200
    run_jobs()

    def found(q: str) -> set[int]:
        return {d["id"] for d in api.get("/api/documents", params={"q": q}).json()["items"]}
    assert found("счета") == set(ids)
    assert api.patch(f"/api/tags/{tag}", json={"name": "Квитанции ЖКХ"}).status_code == 200
    assert found("жкх") == set()  # the request did not wait for it
    run_jobs()
    assert found("жкх") == set(ids) and found("счета") == set()


def test_the_reindex_job_does_not_index_text_older_than_a_finishing_page_job(api):
    """A page job finishing (finalize_document: new text, indexed, under the document's row lock) while the tag
    reindex job works on the same document: the job read the old text before the lock was free and wrote its index
    over the new one. The document was then found by its old words, not by the new ones."""
    import threading
    import time

    from soroka.search import index_document, reindex_job
    (doc,) = api.upload([("race.txt", "старый текст письма".encode())])
    run_jobs()
    holder = SessionLocal()
    try:
        holder.execute(text("SELECT id FROM document WHERE id = :i FOR UPDATE"), {"i": doc})
        d = holder.get(m.Document, doc)
        d.content = "новый текст пересчитанный"
        index_document(holder, d)
        job = threading.Thread(target=reindex_job, args=([doc],))
        job.start()
        time.sleep(0.5)  # the job is waiting for the row now
        holder.commit()
    finally:
        holder.close()
    job.join(30)
    found = {d["id"] for d in api.get("/api/documents", params={"q": "пересчитанный"}).json()["items"]}
    assert doc in found
    with SessionLocal() as db:
        pages = db.execute(text("SELECT text FROM search_page WHERE document_id = :d"), {"d": doc}).scalars().all()
    assert pages == ["новый текст пересчитанный"], pages


def test_text_hits_come_from_their_pages(api):
    pages = ["счёт за газ", "акт сверки, договор поставки и договор аренды", "приложение: договор поставки"]
    [d] = api.upload([(f"p{i}.txt", t.encode()) for i, t in enumerate(pages)], combine=True)
    run_jobs()
    [item] = api.get("/api/documents", params={"q": "договор поставки"}).json()["items"]
    text_hits = [(h["page"], h["text"].replace("\x01", "").replace("\x02", "")) for h in item["hits"]
                 if h["where"] == "text"]
    # the pages holding the words (not the first one), the whole phrase first, each line from its own page
    assert {p for p, _ in text_hits} == {1, 2} and text_hits[0][0] == 1, text_hits
    assert all("договор" in t and t in pages[p] for p, t in text_hits), text_hits
    with SessionLocal() as db:
        assert db.execute(text("SELECT count(*) FROM search_page WHERE document_id = :d"), {"d": d}).scalar() == 3
    api.post(f"/api/documents/{d}/trash")
    with SessionLocal() as db:  # deleted for good: its pages go with it
        from soroka.purge import purge
        purge(db, db.get(m.Document, d))
        db.commit()
        assert db.execute(text("SELECT count(*) FROM search_page WHERE document_id = :d"), {"d": d}).scalar() == 0


def test_upload_page_accepts_what_the_server_accepts():
    """The upload page checks files before sending them, with its own copy of the list and the limit (the server
    and the page are built separately); a type added to one side only was refused, or offered and then refused."""
    import re
    from pathlib import Path

    from soroka.formats import ACCEPT_EXT, MAX_FILE_SIZE

    src = Path("/frontend/Upload.tsx").read_text()
    exts = set(re.findall(r"'(\.[a-z0-9]+)'", re.search(r"ACCEPT_EXT = \[(.*?)\]", src, re.S).group(1)))
    assert exts == ACCEPT_EXT
    assert int(re.search(r"MAX_FILE_MB = (\d+)", src).group(1)) * 1024 ** 2 == MAX_FILE_SIZE


def test_documents_can_be_dragged_out_as_files(api):
    """The list says which documents have a PDF, and their zip comes from a plain link (what a drag out of the browser
    gives the desktop or another app)."""
    import io
    import zipfile

    ids = [d for i in (19, 20) for d in api.upload([(f"s{i}.jpg", document_photo(i))])]
    run_jobs()
    listed = {d["id"]: d for d in api.get("/api/documents").json()["items"]}
    assert all(listed[i]["has_pdf"] for i in ids)
    one = api.get(f"/api/documents/{ids[0]}/download?kind=pdf")
    assert one.status_code == 200 and one.content.startswith(b"%PDF")
    r = api.get(f"/api/documents/download-zip?kind=pdf&ids={ids[0]},{ids[1]}")
    assert r.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert len(names) == 2 and all(n.endswith(".pdf") for n in names)
    assert api.get("/api/documents/download-zip?ids=1,x").status_code == 400


GREEK_WORDS = "συμβόλαιο μίσθωσης κατοικίας εκμισθωτής μισθωτής μίσθωμα ευρώ διάστημα ετών υπογραφή".split()


def test_greek_text_is_found_without_accents_and_in_other_word_forms(api):
    [doc] = api.upload([("gr.txt", "Συμβόλαιο μίσθωσης κατοικίας στην Αθήνα, οδός Πανεπιστημίου 45. Τιμολόγια.".encode())])
    run_jobs()
    for q in ("Αθήνα", "αθηνα", "ΑΘΗΝΑ", "συμβολαίου", "μισθωση", "\"μίσθωσης κατοικίας\"", "Πανεπ"):
        items = api.get("/api/documents", params={"q": q}).json()["items"]
        assert [d["id"] for d in items] == [doc], q
    hit = api.get("/api/documents", params={"q": "αθηνα"}).json()["items"][0]["hits"][0]
    assert "\x01Αθήνα\x02" in hit["text"]  # marked as typed in the document, accents and all
    assert hit["where"] == "text" and hit["page"] == 0  # the list loads no text, a search does: to find the page
    assert api.get(f"/api/documents/{doc}").json()["language"] == "el"
    # the plural stems shorter than the singular: found by the singular too, also when that is a known word (then
    # typo tolerance adds no look-alikes)
    [other] = api.upload([("gr2.txt", "Ένα τιμολόγιο ρεύματος.".encode())])
    run_jobs()
    assert {d["id"] for d in api.get("/api/documents", params={"q": "τιμολόγιο"}).json()["items"]} == {doc, other}


@pytest.mark.skipif(not Path(os.environ.get("TESSDATA_PREFIX", "/usr/share/tessdata-best"), "ell.traineddata").exists(),
                    reason="the image has no Greek OCR model yet (backend/Dockerfile adds it)")
def test_a_photo_of_a_greek_page_is_read_in_greek(api):
    """Pages are read in Russian and English unless set otherwise; one that reads badly and whose script Tesseract
    sees as Greek is read again in Greek."""
    [doc] = api.upload([("gr.jpg", document_photo(31, GREEK_WORDS))])
    run_jobs()
    assert api.get(f"/api/documents/{doc}").json()["language"] == "el"
    assert [d["id"] for d in api.get("/api/documents", params={"q": "μισθωτης"}).json()["items"]] == [doc]


@pytest.mark.skipif(not Path(os.environ.get("TESSDATA_PREFIX", "/usr/share/tessdata-best"), "ell.traineddata").exists(),
                    reason="the image has no Greek OCR model yet (backend/Dockerfile adds it)")
def test_a_page_in_russian_and_greek_is_read_in_both(api):
    """The page is read in Russian and English; its Greek paragraph, garbage that way, is read again on its own in
    every language, and the page's text, its search and its PDF's text layer all have it in Greek."""
    import io

    import pypdfium2 as pdfium
    from PIL import Image, ImageDraw, ImageFont

    from .conftest import _FONT

    font = ImageFont.truetype(_FONT, 34)
    page = Image.new("RGB", (1700, 2200), "white")
    d = ImageDraw.Draw(page)
    lines = ["Договор аренды квартиры заключён между сторонами", "в городе Москве двенадцатого марта.", "",
             "Συμβόλαιο μίσθωσης κατοικίας στην Αθήνα σήμερα", "οι παρακάτω συμβαλλόμενοι συμφώνησαν τα εξής."]
    for i, line in enumerate(lines):
        d.text((150, 200 + 60 * i), line, fill="black", font=font)
    buf = io.BytesIO()
    page.save(buf, "PNG", dpi=(200, 200))
    [doc] = api.upload([("mixed.png", buf.getvalue())])
    run_jobs()
    with SessionLocal() as db:
        p = db.query(m.Page).filter(m.Page.kind == "image").order_by(m.Page.id.desc()).first()
        assert "Συμβόλαιο μίσθωσης κατοικίας" in p.text and "Договор аренды квартиры" in p.text
        assert p.stages["ocr"]["info"]["lines_reread"]["replaced"] >= 1
    for q in ("συμβαλλόμενοι", "аренды"):
        assert [x["id"] for x in api.get("/api/documents", params={"q": q}).json()["items"]] == [doc], q
    r = api.get(f"/api/documents/{doc}/download?kind=pdf")
    layer = pdfium.PdfDocument(r.content)[0].get_textpage().get_text_bounded()
    assert "συμβαλλόμενοι" in layer and "Договор" in layer and layer.count("Συμβόλαιο") == 1


# ---------------------------------------------------------------- sign-in requests sent at the same time
def _user_with_2fa(email: str) -> tuple[str, list[str]]:
    import pyotp

    from soroka.security import hash_password, new_recovery_codes
    codes, hashes = new_recovery_codes()
    with SessionLocal() as db:
        db.add(m.User(email=email, password_hash=hash_password("Parallel-sign-in-1"), totp_enabled=True,
                      totp_secret=pyotp.random_base32(), recovery_codes=hashes))
        db.commit()
    return email, codes


def _code_step(email: str) -> str:
    """A new browser signs in with the right password: the session waiting for the code."""
    from fastapi.testclient import TestClient

    from soroka.main import app
    c = TestClient(app, headers={"X-Requested-With": "soroka"})
    r = c.post("/api/auth/login", json={"email": email, "password": "Parallel-sign-in-1"})
    assert r.json() == {"next": "totp"}, r.text
    return c.cookies.get("soroka_session")


def _at_once(bodies: list[tuple[str, dict]]) -> list[int]:
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient

    from soroka.main import app

    def send(cb):
        c = TestClient(app, headers={"X-Requested-With": "soroka"}, cookies={"soroka_session": cb[0]})
        return c.post("/api/auth/totp/verify", json=cb[1]).status_code
    with ThreadPoolExecutor(len(bodies)) as ex:
        return list(ex.map(send, bodies))


def test_wrong_codes_sent_at_once_still_lock_the_account():
    """29 wrong codes sent at the same time were all checked (each counted from the same old count): the account
    was never locked."""
    email, _ = _user_with_2fa("parallel-codes@example.com")
    cookie = _code_step(email)
    out = _at_once([(cookie, {"code": f"{i:06d}"}) for i in range(12)])
    assert sorted(out) == [401] * 5 + [423] * 7
    with SessionLocal() as db:
        assert db.query(m.User).filter_by(email=email).one().locked_until is not None


def test_a_recovery_code_works_once_even_sent_at_once():
    """One recovery code sent on several sign-ins at the same time opened every one of them."""
    email, codes = _user_with_2fa("parallel-recovery@example.com")
    cookies = [_code_step(email) for _ in range(4)]
    assert sorted(_at_once([(c, {"recovery_code": codes[0]}) for c in cookies])) == [200, 401, 401, 401]
    with SessionLocal() as db:
        assert len(db.query(m.User).filter_by(email=email).one().recovery_codes) == 9


# ---------------------------------------------------------------- files an ingest that failed left on disk
def test_stored_originals_no_file_row_names_are_swept(api):
    import time

    from soroka.purge import sweep_orphan_originals
    from soroka.storage import storage

    [d] = api.upload([("kept.txt", "этот файл остаётся".encode())])
    lost_key = storage().put_original("файл без строки".encode())[0]
    with SessionLocal() as db:
        kept_key = db.get(m.FileOriginal, db.get(m.Document, d).source_file_ids[0]).blob_key
        assert sweep_orphan_originals(db) == 0  # written just now: left alone for a day
        for k in (lost_key, kept_key):  # (the files of earlier tests stay young: not looked at)
            os.utime(storage().path(k), (time.time() - 2 * 86400,) * 2)
        assert sweep_orphan_originals(db) == 1
    assert not storage().exists(lost_key) and storage().exists(kept_key)


def test_an_upload_of_stored_files_leaves_no_event_and_empty_events_are_purged(api):
    from soroka.purge import purge_empty_events

    def events() -> int:
        with SessionLocal() as db:
            return db.query(m.IngestEvent).count()

    api.upload([("same.txt", "один и тот же файл".encode())])
    n = events()
    r = api.post("/api/ingest", files=[("files", ("again.txt", "один и тот же файл".encode(), "text/plain"))],
                 data={"meta": json.dumps({"caption": "лишнее"})})
    assert r.status_code == 200 and r.json()["duplicates"] and r.json()["ingest_event_id"] is None
    assert events() == n
    with SessionLocal() as db:  # a bot's: one with its reaction still to send, one done with, one just now
        old = now() - timedelta(days=2)
        db.add_all([m.IngestEvent(platform="whatsapp", chat_id="c", reaction="👍", ingested_at=old),
                    m.IngestEvent(platform="whatsapp", chat_id="c", reaction="👍", reaction_sent_at=old,
                                  ingested_at=old),
                    m.IngestEvent(platform="whatsapp", chat_id="c")])
        db.commit()
        assert purge_empty_events(db) == 1
    assert events() == n + 2


def test_page_outline_is_found_on_demand_on_a_scan(api):
    """Asked for by hand, MobileSAM's outline comes back for any page, also a scan, and can be applied."""
    import io

    from PIL import Image
    buf = io.BytesIO()
    Image.open(io.BytesIO(document_photo(31))).crop((380, 420, 380 + 1240, 420 + 1754)).save(buf, "JPEG", quality=92)
    [d] = api.upload([("scan.jpg", buf.getvalue())])
    run_jobs()
    pid = api.doc(d)["pages"][0]["id"]
    page = api.page(pid)
    assert page["recipe"]["crop"]["mode"] == "quad"  # a scan is never cropped along an outline by itself
    r = api.post(f"/api/pages/{pid}/outline")
    assert r.status_code == 200, r.text
    polygon = r.json()["polygon"]
    assert api.page(pid)["recipe_version"] == page["recipe_version"]  # only returned, nothing changed
    assert api.post(f"/api/pages/{pid}/edit", json={"stage": "crop", "value": {"polygon": polygon}}).status_code == 200
    run_jobs()
    page = api.page(pid)
    assert page["status"] == "ready" and page["recipe"]["crop"]["mode"] == "mask"
    assert api.post("/api/pages/999999/outline").status_code == 404


def test_crop_is_voted_and_a_doubtful_one_goes_to_review(api, monkeypatch):
    """The page models agree on a clear photo: cropped, nothing to check. When they do not, the page is in the review
    queue with the reason; run again with the models agreeing, it leaves it."""
    from soroka.pipeline import cropvote as V
    monkeypatch.setattr(V, "NEED", 9)  # more than there are answers: never sure
    [d] = api.upload([("photo.jpg", document_photo(41))])
    run_jobs()
    pid = api.doc(d)["pages"][0]["id"]
    crop = api.page(pid)["stages_detail"]["crop"]
    assert crop["tier"] == "low" and crop["info"]["reason"] == "few_agree"
    assert pid in [x["page_id"] for x in api.get("/api/review").json()]
    monkeypatch.undo()
    assert api.post(f"/api/documents/{d}/reprocess").status_code == 200
    run_jobs()
    page = api.page(pid)
    crop = page["stages_detail"]["crop"]
    assert crop["method"] == "model_vote" and crop["tier"] == "high" and crop["info"]["agree"] >= 5
    assert "reason" not in crop["info"]
    q = page["recipe"]["crop"]["quad"]
    assert len(q) == 4 and all(0 <= x <= page["width"] - 1 and 0 <= y <= page["height"] - 1 for x, y in q)


def test_reprocess_clears_manual_changes_and_reviewed_marks(api):
    """Run again, a page is processed as if new; its edits stay in the history, and a decision that it is a document
    stays in force."""
    [d] = api.upload([("photo.jpg", document_photo(42))])
    run_jobs()
    pid = api.doc(d)["pages"][0]["id"]
    auto = api.page(pid)["recipe"]
    quad = [[0, 0], [200, 0], [200, 200], [0, 200]]
    for stage, value in (("crop", {"quad": quad}), ("orientation", {"angle": 180}), ("ocr", {"langs": "eng"}),
                         ("acceptance", {"value": "document"})):
        assert api.post(f"/api/pages/{pid}/edit", json={"stage": stage, "value": value}).status_code == 200
    run_jobs()
    edited = api.page(pid)
    assert edited["reviewed"] and edited["recipe"]["crop"]["quad"] == quad
    assert api.post("/api/documents/bulk", json={"ids": [d], "action": "reprocess"}).status_code == 200
    run_jobs()
    page = api.page(pid)
    r = page["recipe"]
    assert page["status"] == "ready" and not page["reviewed"]
    assert not any(r[s]["manual"] for s in ("crop", "orientation", "dewarp", "deskew", "cleanup", "ocr"))
    assert r["crop"]["quad"] == auto["crop"]["quad"] and r["orientation"]["angle"] == auto["orientation"]["angle"]
    assert r["ocr"]["langs"] == auto["ocr"]["langs"]
    assert r["acceptance"]["manual"] and r["acceptance"]["value"] == "document"
    # undo: the settings from before are in the history
    assert api.post(f"/api/pages/{pid}/recipe/goto", json={"version": edited["recipe_version"]}).status_code == 200
    run_jobs()
    assert api.page(pid)["recipe"]["crop"]["quad"] == quad
