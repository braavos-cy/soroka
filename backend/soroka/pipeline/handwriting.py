"""Handwriting reading: the lines of a page that Tesseract read badly are read again, at night, by a vision-language
model (Qwen3-VL-8B in the `reader` container, see reader/Dockerfile), handwriting first.

1. Scan (any time, cheap): each page's weak lines (as in the line re-reading of runner.py: at least 8 letters, fewer
   than 60% real words or confidence under 70) are cut out of its render and scored by a small line classifier
   (hwline.onnx: MobileNetV3-small trained on Russian and English handwritten lines against printed lines of this
   archive; ~30 ms a line). They are kept as hw_line rows, best score first.
2. Read (at night, in the hours set in the admin settings): one job at a time sends the lines to the reader, highest
   score first (handwriting before bad print), ~25 s a line.
3. Apply: what the reader read replaces the line in the page: its words (placed in the old words' boxes when they
   are as many, else spread over the line's box by length), its text in the PDF's text layer, the page's text and
   the search index of its documents. A line the reader's text cannot be trusted for (nothing, or far more text
   than the line can hold) is left as it was.

The scheduler (scheduler.py) calls tick() every minute; scan_pages() and read_lines() run as low-priority jobs.
A page processed again (an edit) gets a new reading: it is scanned again, and lines whose cut-out is the same image
as before get their reading back at once (crop_hash), without reading them again.

Measured (36 handwritten Russian lines of this archive, 21 English ones of a Greek form): Tesseract got 59% of the
letters wrong, the reader 14%; the classifier finds 55 of 60 handwritten lines among 74 printed ones of the same
pages (flagging 17) and flags 17% of weak lines on pages without handwriting (most of them bad print, which the
reader reads well too)."""
import base64
import hashlib
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import text as sa_text

from .. import appsettings
from .. import models as m
from ..config import settings
from ..db import SessionLocal, now
from ..storage import storage

log = logging.getLogger("soroka.handwriting")

CLASSIFIER = Path(__file__).with_name("hwline.onnx")
MODEL = "qwen3-vl-8b-q4km"
PROMPT = ("Transcribe all text in this image exactly as written. The text is Russian, English or Greek, partly "
          "handwritten. Output only the transcription, nothing else.")
MIN_LETTERS = 8  # as the line re-reading (runner.REREAD_MIN_LETTERS): shorter is a stamp's scribble or initials
# ...but what Tesseract makes of handwriting has few letters to count ("front left of my vehicle." -> "Хех а ΝΟ"):
# a line with fewer is taken when the classifier is sure it is handwritten (on 10 test pages the short handwritten
# lines scored 0.95-1.0; junk the reader made up text for, 0.56 and 0.67)
MIN_LETTERS_HANDWRITTEN, HANDWRITTEN = 3, 0.8
SIDE_PAD = 8  # page pixels around a line's box sideways; up and down a fifth of its height, short of the next lines
CLS_H, CLS_W = 64, 512  # the classifier's input: the line 64 px tall, windows of 512 px
MAX_CROP_SIDE = 1600  # a longer cut-out is scaled down before it is sent (image tokens, time)
READ_TIMEOUT = 600  # seconds for one line (the first one of a night also waits for the model to load)
JOB_SECONDS = 30 * 60  # a read job stops after this long; the scheduler starts the next
SCAN_BATCH = 100  # pages per scan job
LOCK_READ, LOCK_SCAN = "hw:read", "hw:scan"  # Redis keys: one read job and one scan job at a time
TIMEZONE = ZoneInfo("Europe/Nicosia")


# ---------------------------------------------------------------- when
def in_window(db, at: datetime | None = None) -> bool:
    """Whether now (Cyprus time) is in the reading hours of the admin settings ([from, to), may wrap midnight)."""
    if not appsettings.get(db, "handwriting_reading"):
        return False
    a, b = int(appsettings.get(db, "handwriting_from_hour")), int(appsettings.get(db, "handwriting_to_hour"))
    h = (at or datetime.now(TIMEZONE)).astimezone(TIMEZONE).hour
    return a <= h < b if a <= b else (h >= a or h < b)


def window_end(db, at: datetime | None = None) -> datetime:
    at = (at or datetime.now(TIMEZONE)).astimezone(TIMEZONE)
    end = at.replace(hour=int(appsettings.get(db, "handwriting_to_hour")) % 24, minute=0, second=0, microsecond=0)
    return end if end > at else end + timedelta(days=1)


# ---------------------------------------------------------------- lines
def weak_lines(words: list[dict], min_letters: int = MIN_LETTERS) -> list[tuple[tuple, list[dict]]]:
    """The page's lines (key, words) Tesseract read badly, with at least `min_letters` letters, in reading order.
    Lines already read by the reader (their words marked "hw") are not weak any more."""
    from . import ocr as O
    lines: dict = {}
    for wd in words:
        lines.setdefault((wd["block"], wd["par"], wd["line"]), []).append(wd)
    out = []
    for key, ws in lines.items():
        if any(x.get("hw") for x in ws):
            continue
        if sum(c.isalpha() for x in ws for c in x["text"]) < min_letters:
            continue
        sc = O.score_words(ws)
        if sc["valid_ratio"] < 0.6 or sc["mean_conf"] < 70:
            out.append((key, ws))
    return out


def line_box(ws: list[dict]) -> list[int]:
    """The box of a line's words, its height from the words of usual height (as runner._line_box)."""
    hs = sorted(x["box"][3] for x in ws)
    usual = [x for x in ws if x["box"][3] <= 1.8 * hs[len(hs) // 2]] or ws
    return [min(x["box"][0] for x in ws), min(x["box"][1] for x in usual),
            max(x["box"][0] + x["box"][2] for x in ws), max(x["box"][1] + x["box"][3] for x in usual)]


def crop_box(box: list[int], others: list[list[int]], w: int, h: int) -> list[int]:
    """The part of the page the reader sees for a line: its box, a fifth of its height above and below but short of
    the lines above and below it (a sliver of them was read as part of the line), a little more sideways."""
    lx0, ly0, lx1, ly1 = box
    dy = max(4, (ly1 - ly0) // 5)
    y0, y1 = max(0, ly0 - dy), min(h, ly1 + dy)
    third = (ly1 - ly0) // 3
    for ox0, oy0, ox1, oy1 in others:
        if ox1 < lx0 or ox0 > lx1 or [ox0, oy0, ox1, oy1] == box:
            continue
        if oy1 <= ly0 + third:
            y0 = max(y0, min(oy1 + 1, ly0))
        elif oy0 >= ly1 - third:
            y1 = min(y1, max(oy0 - 1, ly1))
    return [max(0, lx0 - SIDE_PAD), y0, min(w, lx1 + SIDE_PAD), y1]


_session = None


def _classifier():
    global _session
    if _session is None:
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        _session = ort.InferenceSession(str(CLASSIFIER), opts, providers=["CPUExecutionProvider"])
    return _session


def handwriting_score(gray) -> float:
    """The classifier's probability that a grey cut-out line holds handwriting: the line scaled to 64 px tall, the
    best of its 512 px windows (half overlapping)."""
    import cv2
    import numpy as np
    s = CLS_H / gray.shape[0]
    im = cv2.resize(gray, (max(8, round(gray.shape[1] * s)), CLS_H), interpolation=cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR)
    xs = [0] if im.shape[1] <= CLS_W else list(range(0, im.shape[1] - CLS_W, CLS_W // 2)) + [im.shape[1] - CLS_W]
    wins = np.full((len(xs), 1, CLS_H, CLS_W), 1.0, np.float32)
    for i, x in enumerate(xs):
        piece = im[:, x:x + CLS_W]
        wins[i, 0, :, :piece.shape[1]] = piece / 255.0
    return float(_classifier().run(None, {"image": wins})[0].max())


def _render_gray(page: m.Page):
    import cv2
    import numpy as np
    return cv2.imdecode(np.frombuffer(storage().get(page.render_key), np.uint8), cv2.IMREAD_GRAYSCALE)


def _crop_hash(piece) -> str:
    return hashlib.sha1(piece.shape[0].to_bytes(4, "little") + piece.tobytes()).hexdigest()


# ---------------------------------------------------------------- 1. scan
def needs_scan_query(db):
    """Image pages that are done and whose current reading has not been looked through."""
    return db.query(m.Page.id).outerjoin(m.HwPage, m.HwPage.page_id == m.Page.id).filter(
        m.Page.status == "ready", m.Page.kind == "image", m.Page.words_key.isnot(None), m.Page.render_key.isnot(None),
        (m.HwPage.page_id.is_(None)) | (m.HwPage.words_key.is_distinct_from(m.Page.words_key)))


def scan_page(db, page_id: int, dirty: set[int] | None = None) -> int:
    """Finds and scores the page's weak lines (replacing those of an older reading); lines cut out the same as one
    read before get that reading. Returns the number of lines found."""
    from . import ocr as O
    page = db.get(m.Page, page_id)
    if page is None or page.status != "ready" or not page.words_key or not page.render_key:
        return 0
    key = page.words_key
    structured = json.loads(storage().get(key))
    gray = _render_gray(page)
    h, w = gray.shape[:2]
    lines = weak_lines(structured["words"], MIN_LETTERS_HANDWRITTEN)
    every = {}
    for wd in structured["words"]:
        every.setdefault((wd["block"], wd["par"], wd["line"]), []).append(wd)
    boxes = [line_box(ws) for ws in every.values()]
    rows = []
    for lk, ws in lines:
        box = line_box(ws)
        cb = crop_box(box, boxes, w, h)
        piece = gray[cb[1]:cb[3], cb[0]:cb[2]]
        if piece.size == 0:
            continue
        score = handwriting_score(piece)
        if sum(c.isalpha() for x in ws for c in x["text"]) < MIN_LETTERS and score < HANDWRITTEN:
            continue
        rows.append(m.HwLine(page_id=page.id, line=list(lk), box=box, crop=cb, crop_hash=_crop_hash(piece),
                             score=round(score, 4), old_text=O.words_to_text(ws)))
    # readings of the same cut-outs (this page before it was processed again, or the same image in another page)
    known = {}
    if rows:
        for r in db.query(m.HwLine).filter(m.HwLine.crop_hash.in_([x.crop_hash for x in rows]),
                                           m.HwLine.status.in_(("done", "empty"))):
            known[r.crop_hash] = r
    for r in rows:
        if r.crop_hash in known:
            k = known[r.crop_hash]
            r.text, r.status, r.model, r.seconds, r.read_at = k.text, k.status, k.model, k.seconds, k.read_at
            if r.status == "done":
                r.status = "read"  # read, not yet put into this reading of the page
    # the page row locked while its lines are replaced: a page job finishing now waits, and a reading that changed
    # meanwhile is not recorded as scanned
    db.execute(sa_text("SELECT id FROM page WHERE id = :i FOR UPDATE"), {"i": page.id})
    db.refresh(page)
    if page.words_key != key:
        db.rollback()
        return 0
    db.query(m.HwLine).filter(m.HwLine.page_id == page.id).delete()
    db.add_all(rows)
    hp = db.get(m.HwPage, page.id) or m.HwPage(page_id=page.id)
    hp.words_key, hp.lines, hp.done, hp.scanned_at = key, len(rows), 0, now()
    db.add(hp)
    db.commit()
    if any(r.status == "read" for r in rows):
        apply_page(db, page.id, dirty)
    return len(rows)


def scan_pages(page_ids: list[int]) -> None:
    """Job: scan these pages (see tick)."""
    from ..jobs import redis
    try:
        with SessionLocal() as db:
            dirty: set[int] = set()
            try:
                for pid in page_ids:
                    try:
                        scan_page(db, pid, dirty)
                    except Exception:  # noqa: BLE001
                        db.rollback()
                        log.exception("handwriting: scanning page %s failed", pid)
            finally:
                refresh_documents(db, dirty)
    finally:
        redis().delete(LOCK_SCAN)


# ---------------------------------------------------------------- 2. read
def clean_reading(s: str) -> str:
    """The reader's answer as one line of text: no code fences or quotes around it, no stress marks (it adds them to
    Russian names now and then: Алексе́й), single spaces."""
    s = re.sub(r"^```\w*|```$", "", (s or "").strip()).strip().replace("\u0301", "").replace("\u0300", "")
    if len(s) >= 2 and s[0] + s[-1] in ('""', "''", "«»", "“”", "„“"):
        s = s[1:-1]
    return " ".join(s.split())


def trusted(text: str, box: list[int]) -> bool:
    """Whether a reading can stand for the line: something with letters or digits, and not far more than the line
    can hold (a model that loops, or reads a whole block, gives a page of text). A handwritten letter is about half
    as wide as the line is tall: the line holds about 2 letters per line height of width."""
    if not re.search(r"\w", text):
        return False
    words = re.findall(r"\w+", text.lower())
    if len(words) >= 4 and max(words.count(x) for x in words) > len(words) / 2:
        return False  # one word over and over ("всё, всё, всё, ...")
    if re.search(r"(?:0123|1234|2345|3456|4567|5678|6789)\d{4}", text):
        return False  # a counting run: made up, not read
    w, h = box[2] - box[0], max(1, box[3] - box[1])
    return len(text) <= 3 * 2.2 * w / h + 25


def read_crop(png: bytes, timeout: float = READ_TIMEOUT) -> str:
    import httpx
    body = {"messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode()}},
                {"type": "text", "text": PROMPT}]}],
            "temperature": 0, "max_tokens": 160, "cache_prompt": False,
            "chat_template_kwargs": {"enable_thinking": False}}
    r = httpx.post(settings().reader_url.rstrip("/") + "/v1/chat/completions", json=body, timeout=timeout)
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]


def _crop_png(gray, cb: list[int]) -> bytes:
    import cv2
    piece = gray[cb[1]:cb[3], cb[0]:cb[2]]
    s = MAX_CROP_SIDE / max(piece.shape[:2])
    if s < 1:
        piece = cv2.resize(piece, (round(piece.shape[1] * s), round(piece.shape[0] * s)), interpolation=cv2.INTER_AREA)
    piece = cv2.copyMakeBorder(piece, 8, 8, 8, 8, cv2.BORDER_CONSTANT, value=255)
    return cv2.imencode(".png", piece)[1].tobytes()


def next_page(db) -> int | None:
    """The page of the best-scoring line still to read, of pages whose lines belong to their current reading and
    that are in a document that is not trashed or rejected."""
    return db.execute(sa_text("""
        SELECT l.page_id FROM hw_line l
        JOIN hw_page hp ON hp.page_id = l.page_id
        JOIN page p ON p.id = l.page_id AND p.words_key = hp.words_key AND p.status = 'ready'
        WHERE l.status = 'pending' AND EXISTS (
            SELECT 1 FROM document d JOIN document_version v ON v.id = d.current_version_id
            WHERE v.page_ids @> jsonb_build_array(l.page_id) AND d.trashed_at IS NULL AND d.status <> 'rejected')
        ORDER BY l.score DESC, l.id LIMIT 1""")).scalar()


def read_page_lines(db, page_id: int, until: float, dirty: set[int] | None = None) -> int:
    """Reads the page's pending lines, best first, until the time `until` (time.time()); puts what was read into
    the page. Returns the number read; -1 when the reader could not be reached (the job stops)."""
    page = db.get(m.Page, page_id)
    rows = db.query(m.HwLine).filter_by(page_id=page_id, status="pending").order_by(m.HwLine.score.desc()).all()
    if page is None or not rows:
        return 0
    gray = _render_gray(page)
    n = 0
    for r in rows:
        if time.time() >= until:
            break
        t = time.time()
        try:
            got = clean_reading(read_crop(_crop_png(gray, r.crop)))
        except Exception as e:  # noqa: BLE001
            import httpx
            if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
                log.warning("handwriting: the reader is not reachable (%s)", e)
                return -1
            log.warning("handwriting: reading line %s of page %s failed: %s", r.id, page_id, e)
            r.status = "failed"
            db.commit()
            continue
        r.seconds, r.read_at, r.model = round(time.time() - t, 1), now(), MODEL
        r.text = got
        r.status = "read" if trusted(got, r.box) else "empty"
        db.commit()
        n += 1
    if n:
        apply_page(db, page_id, dirty)
    return n


def read_lines() -> None:
    """Job: read lines, page after page, best first, while the reading hours last (and for JOB_SECONDS at most)."""
    from ..jobs import redis
    try:
        with SessionLocal() as db:
            until = min(time.time() + JOB_SECONDS, window_end(db).timestamp())
            dirty: set[int] = set()  # documents made again when the job ends (within JOB_SECONDS)
            try:
                while time.time() < until and in_window(db):
                    redis().expire(LOCK_READ, JOB_SECONDS + 600)
                    pid = next_page(db)
                    if pid is None or read_page_lines(db, pid, until, dirty) <= 0:
                        break  # nothing to read, the reader not reachable, or the time is up
            finally:
                refresh_documents(db, dirty)
    finally:
        redis().delete(LOCK_READ)


# ---------------------------------------------------------------- 3. apply
def place_words(tokens: list[str], old: list[dict], box: list[int]) -> list[list[int]]:
    """Boxes (x, y, w, h) for the words read: the old words' boxes when there are as many, else the line's box shared
    out by length (a space counting as a letter)."""
    if len(tokens) == len(old):
        return [list(o["box"]) for o in sorted(old, key=lambda o: o["box"][0])]
    x0, y0, x1, y1 = box
    total = sum(len(t) for t in tokens) + len(tokens) - 1
    per = (x1 - x0) / max(1, total)
    out, x = [], float(x0)
    for t in tokens:
        out.append([round(x), y0, max(1, round(len(t) * per)), y1 - y0])
        x += (len(t) + 1) * per
    return out


def apply_page(db, page_id: int, dirty: set[int] | None = None) -> int:
    """Puts the lines read (status read) into the page's current reading: words, text-layer PDF, text, search.
    Returns the number of lines put in. dirty: the page's documents are added to it, for refresh_documents once the
    job is through with them (else they are refreshed here)."""
    from . import ocr as O
    from ..search import documents_with_page
    db.execute(sa_text("SELECT id FROM page WHERE id = :i FOR UPDATE"), {"i": page_id})
    page = db.get(m.Page, page_id)
    hp = db.get(m.HwPage, page_id)
    if page is None or hp is None:
        db.rollback()
        return 0
    db.refresh(page)
    if page.words_key != hp.words_key or page.status != "ready":  # processed again meanwhile: scanned again later
        db.rollback()
        return 0
    rows = db.query(m.HwLine).filter_by(page_id=page_id, status="read").all()
    if not rows:
        db.rollback()
        return 0
    structured = json.loads(storage().get(page.words_key))
    dpi = int(structured.get("dpi") or 300)
    by_line: dict = {}
    for wd in structured["words"]:
        by_line.setdefault((wd["block"], wd["par"], wd["line"]), []).append(wd)
    new: dict = {}
    for r in rows:
        lk = tuple(r.line)
        old = by_line.get(lk)
        tokens = (r.text or "").split()
        if not old or not tokens or any(x.get("hw") for x in old):
            r.status = "empty" if not tokens else "done"
            continue
        new[lk] = [{"text": t, "raw": t, "conf": 90.0, "box": b, "block": lk[0], "par": lk[1], "line": lk[2], "hw": True}
                   for t, b in zip(tokens, place_words(tokens, old, r.box))]
        r.status = "done"
    if not new:
        db.commit()
        return 0
    words, put = [], set()
    for wd in structured["words"]:
        lk = (wd["block"], wd["par"], wd["line"])
        if lk in new:
            if lk not in put:
                words += new[lk]
                put.add(lk)
            continue
        words.append(wd)
    structured["words"] = words
    old_keys = [page.words_key, page.text_pdf_key]
    v = secrets.token_hex(4)
    written = []
    try:
        if page.text_pdf_key and storage().exists(page.text_pdf_key):
            pdf = O.text_layer_from_words(storage().get(page.text_pdf_key), words, dpi)
            page.text_pdf_key = storage().put(f"pages/{page.id}/text-{v}.pdf", pdf)
            written.append(page.text_pdf_key)
        page.words_key = storage().put(f"pages/{page.id}/words-{v}.json",
                                       json.dumps(structured, ensure_ascii=False).encode())
        written.append(page.words_key)
        page.text = O.words_to_text(words)
        hp.words_key = page.words_key  # the lines still belong to this reading (the same image, the same lines)
        hp.done = db.query(m.HwLine).filter(m.HwLine.page_id == page_id, m.HwLine.status == "done").count()
        hp.applied_at = now()
        docs = {d.id for d in documents_with_page(db, page_id)}
        db.commit()
    except Exception:
        db.rollback()
        for k in written:
            storage().delete(k)
        raise
    for k in old_keys:
        if k and k not in (page.words_key, page.text_pdf_key):
            storage().delete(k)
    log.info("handwriting: page %s: %d line(s) put in", page_id, len(new))
    if dirty is None:
        refresh_documents(db, docs)
    else:
        dirty |= docs
    return len(new)


def refresh_documents(db, doc_ids: set[int]) -> None:
    """The text and search index of these documents made again from their pages' text, once each: done for every
    page read, a 196-page document was reindexed whole 196 times (0.56 s each). Commits each document."""
    from ..search import NO_TEXT, current_page_ids, index_documents
    for i in sorted(doc_ids):
        try:
            # the lock finalize_document takes: not interleaved with a page job finishing
            db.execute(sa_text("SELECT id FROM document WHERE id = :i FOR UPDATE"), {"i": i})
            d = db.get(m.Document, i, options=NO_TEXT, populate_existing=True)
            if d is None:
                db.rollback()
                continue
            ids = current_page_ids(db, d)
            texts = dict(db.query(m.Page.id, m.Page.text).filter(m.Page.id.in_(ids or [-1])))
            d.content = "\n\f\n".join(texts.get(p) or "" for p in ids)
            index_documents(db, [d])
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
            log.exception("handwriting: document %s: text and search index not refreshed", i)


# ---------------------------------------------------------------- scheduling
def tick(db) -> None:
    """Called by the scheduler every minute: queues a scan of pages not looked through yet (when the backlog is
    empty) and, in the reading hours, a read job (one at a time)."""
    from ..jobs import queue, redis
    low = queue("low")
    if len(low) == 0 and not redis().exists(LOCK_SCAN):
        ids = [r[0] for r in needs_scan_query(db).order_by(m.Page.id.desc()).limit(SCAN_BATCH)]
        if ids and redis().set(LOCK_SCAN, "1", nx=True, ex=3600):
            low.enqueue("soroka.pipeline.handwriting.scan_pages", ids, job_timeout=3600)
    if in_window(db) and not redis().exists(LOCK_READ):
        if db.query(m.HwLine.id).filter(m.HwLine.status == "pending").first() is None:
            return
        if redis().set(LOCK_READ, "1", nx=True, ex=JOB_SECONDS + 600):
            low.enqueue("soroka.pipeline.handwriting.read_lines", job_timeout=JOB_SECONDS + 900)


def progress(db) -> dict:
    """For the admin system page: lines found, read and waiting."""
    from sqlalchemy import func
    rows = dict(db.query(m.HwLine.status, func.count()).group_by(m.HwLine.status).all())
    return {"pages_scanned": db.query(m.HwPage).count(), "lines": sum(rows.values()),
            "pending": rows.get("pending", 0), "done": rows.get("done", 0),
            "empty": rows.get("empty", 0) + rows.get("failed", 0),
            "handwritten_pending": db.query(m.HwLine).filter(m.HwLine.status == "pending", m.HwLine.score >= 0.5).count()}
