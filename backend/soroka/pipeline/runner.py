"""Pipeline orchestration (§5.4). Jobs run in RQ workers.

process_document: split sources into pages (stage 0), run every page, finalize.
process_page:     run stages from `from_stage` on, keeping manual recipe values; render outputs.
finalize_document: aggregate text/tier, acceptance outcome, search index. (Searchable PDFs are put together when
                   downloaded: pdfout.py.)"""
import copy
import json
import logging
import os
import secrets
import socket
import struct
import tempfile
import time
import traceback
from datetime import timedelta

import cv2
import numpy as np
from sqlalchemy import text as sa_text

from .. import appsettings
from .. import models as m
from .. import reactions
from ..config import settings
from ..db import SessionLocal, now
from ..formats import sniff
from ..jobs import enqueue_document, enqueue_page
from ..search import current_page_ids, index_document
from ..storage import storage
from . import cv as C
from . import docclass as D
from . import docorient as R
from . import ocr as O
from . import pagemodel as PM
from .recipe import STAGES, add_version, normalize, stage_index
from .sources import (decode_image, decode_text, encode_image, image_frame_count, office_to_pdf, pdf_page_images,
                      pdf_page_kinds, pdf_page_words, render_pdf_page, render_pdf_scan)

log = logging.getLogger("soroka.pipeline")
TIER_RANK = {"high": 0, "medium": 1, "low": 2}
PHOTO_MIMES = {"image/jpeg", "image/heic", "image/webp", "image/avif"}


def worst(tiers) -> str:
    ts = [t for t in tiers if t in TIER_RANK]
    return max(ts, key=TIER_RANK.get) if ts else "high"


# ---------------------------------------------------------------- malware scan (clamd INSTREAM)
class ScanTooLarge(Exception):
    """clamd refused the file as larger than its StreamMaxLength (25 MB by default; uploads go up to 100 MB)."""


def clamav_scan(data: bytes) -> str | None:
    """The scanner's finding ("... FOUND"), or None when clean or no scanner is set up. ScanTooLarge when clamd will
    not take a file this big (it answers and closes the connection while the file is still being sent)."""
    host = settings().clamav_host
    if not host:
        return None
    with socket.create_connection((host, settings().clamav_port), timeout=120) as s:
        try:
            s.sendall(b"zINSTREAM\0")
            for i in range(0, len(data), 1 << 16):
                chunk = data[i:i + (1 << 16)]
                s.sendall(struct.pack("!L", len(chunk)) + chunk)
            s.sendall(struct.pack("!L", 0))
        except (BrokenPipeError, ConnectionResetError):
            pass  # clamd stopped reading (size limit): its answer says why
        resp = b""
        try:
            while not resp.endswith(b"\0"):
                part = s.recv(4096)
                if not part:
                    break
                resp += part
        except ConnectionResetError:
            pass
    r = resp.decode(errors="replace").strip("\0").strip()
    if r.endswith("FOUND"):
        return r
    if "size limit exceeded" in r.lower():
        raise ScanTooLarge(r)
    if not r.endswith("OK"):
        raise RuntimeError("clamav: " + (r or "no answer"))
    return None


# ---------------------------------------------------------------- stage 0: split into pages
def _new_page(db, fo: m.FileOriginal, index: int, kind: str, img: np.ndarray | None, photo: bool,
              written: list[str], store_original: bool = True) -> m.Page:
    p = m.Page(file_original_id=fo.id, source_index=index, kind=kind, pipeline_version=settings().pipeline_version)
    db.add(p)
    db.flush()
    if img is not None:
        if store_original:
            data, ext = encode_image(img, photo)
            p.original_key = storage().put(f"pages/{p.id}/original.{ext}", data)
            written.append(p.original_key)
        p.height, p.width = img.shape[:2]
    r = m.Recipe(page_id=p.id, version=1, data=normalize({}), note="initial")
    db.add(r)
    db.flush()
    p.current_recipe_id = r.id
    return p


def split_document(db, doc: m.Document) -> list[int]:
    """The document's pages, with their originals stored. Files are written before the commit: if it fails, they
    are removed again (the page rows are rolled back, and their ids are never used again: the files were orphans)."""
    written: list[str] = []
    try:
        return _split(db, doc, written)
    except BaseException:
        for k in written:
            storage().delete(k)
        raise


def _split(db, doc: m.Document, written: list[str]) -> list[int]:
    page_ids = []
    kinds = set()
    for fid in doc.source_file_ids:
        fo = db.get(m.FileOriginal, fid)
        data = storage().get(fo.blob_key)
        kind, _ = sniff(fo.filename, data)
        kinds.add(kind)
        if kind == "image":
            n = image_frame_count(data)
            # a single picture is decoded from the received file when needed (load_original): a stored copy was
            # the whole photo a second time. Frames of a multi-page TIFF are stored (finding a frame deep in a large
            # TIFF for each page would be slow). One frame at a time: never all of them in memory together.
            for i in range(n):
                img = decode_image(data, i)
                page_ids.append(_new_page(db, fo, i, "image", img, fo.mime in PHOTO_MIMES, written,
                                          store_original=n > 1).id)
                del img
        elif kind == "text":  # plain text: one page holding the whole text, nothing rendered
            page_ids.append(_new_page(db, fo, 0, "text", None, False, written).id)
        elif kind in ("pdf", "office"):
            pdf = data
            if kind == "office":
                pdf = office_to_pdf(data, fo.filename)
                fo.rendition_key = storage().put(f"renditions/{fo.id}.pdf", pdf)
                written.append(fo.rendition_key)
            # scanned pages are rendered later by their own page job (in parallel, one bitmap at a time)
            for pg in pdf_page_kinds(pdf, digital=kind == "office"):
                page_ids.append(_new_page(db, fo, pg["index"], pg["kind"], None, False, written).id)
    doc.file_type = kinds.pop() if len(kinds) == 1 else "mixed"
    v = m.DocumentVersion(document_id=doc.id, number=1, page_ids=page_ids, note="ingest")
    db.add(v)
    db.flush()
    doc.current_version_id = v.id
    doc.page_count = len(page_ids)
    db.commit()
    return page_ids


def source_pdf_bytes(fo: m.FileOriginal) -> bytes:
    return storage().get(fo.rendition_key or fo.blob_key)


# ---------------------------------------------------------------- page processing
class PageRun:
    def __init__(self, db, page: m.Page, from_stage: str):
        self.db, self.page = db, page
        self.from_idx = stage_index(from_stage)
        self.recipe_id = page.current_recipe_id  # the version this run works from (see process_page: superseded)
        rec = db.get(m.Recipe, page.current_recipe_id) if page.current_recipe_id else None
        self.recipe = normalize(rec.data if rec else {})
        self.old_recipe = json.dumps(self.recipe, sort_keys=True)
        self.stages = {k: v for k, v in (page.stages or {}).items() if stage_index(k) < self.from_idx}
        self.run_id = secrets.token_hex(6)
        # output files: written by this run (removed again if the run is not committed), and the page's previous
        # ones (removed only once the new ones are committed: a failed run keeps the page's last good result)
        self.written: list[str] = []
        self.garbage: list[str] = []
        self.pending_candidates: dict[str, list[m.StageCandidate]] = {}

    def replace_files(self, page: m.Page) -> None:
        """The page's current output files are about to be replaced: delete them once this run is committed (or
        now, when this very run wrote them, e.g. the first OCR pass before a consistency re-run)."""
        for k in (page.render_key, page.thumb_key, page.text_pdf_key, page.words_key):
            if not k:
                continue
            if k in self.written:
                storage().delete(k)
                self.written.remove(k)
            else:
                self.garbage.append(k)

    def put(self, key: str, data: bytes) -> str:
        self.written.append(key)
        return storage().put(key, data)

    def auto(self, stage: str) -> bool:
        if stage_index(stage) < self.from_idx:
            return False
        r = self.recipe.get(stage)
        return not (r and r.get("manual"))

    def record(self, stage: str, status: str, tier: str | None, method: str = "", **info):
        prev = self.stages.get(stage, {})
        self.stages[stage] = {"status": status, "tier": tier, "method": method, "info": info,
                              "auto": prev.get("auto")}

    def set_auto_value(self, stage: str, value):
        self.stages.setdefault(stage, {})["auto"] = value

    def candidates(self, stage: str, cands: list[C.Candidate], chosen: C.Candidate | None):
        """Kept with the run and written with its result (write_candidates): nothing is written to the database
        while the run works, so no row of the page is locked meanwhile (see process_page)."""
        self.pending_candidates[stage] = [
            m.StageCandidate(page_id=self.page.id, stage=stage, method=c.method, params=c.value, score=c.score,
                             signals=c.signals, chosen=c is chosen, chosen_by="auto", run_id=self.run_id,
                             pipeline_version=settings().pipeline_version) for c in cands]

    def write_candidates(self) -> None:
        for stage, rows in self.pending_candidates.items():
            self.db.query(m.StageCandidate).filter_by(page_id=self.page.id, stage=stage).delete()
            self.db.add_all(rows)


def load_original(page: m.Page) -> np.ndarray:
    """The page as it came in. Scanned PDF pages have no stored original: they are drawn from the PDF each time
    (the same pixels every time, in about half a second). Stored as a lossless PNG, one was ~4 MB, ten times the
    PDF page it came from. A single picture (a photo, a PNG) is decoded from the file as received, likewise. Only
    frames of multi-page TIFFs and pages from older versions have a stored copy (original_key)."""
    if page.original_key is None and (page.file.mime or "").startswith("image/"):
        # a single picture: decoded from the file as received, the same way it was split (EXIF turn, size limit)
        img = decode_image(storage().get(page.file.blob_key), page.source_index)
        page.height, page.width = img.shape[:2]
        return img
    if page.original_key is None:
        img = render_pdf_scan(source_pdf_bytes(page.file), page.source_index)
        page.height, page.width = img.shape[:2]
        return img
    buf = np.frombuffer(storage().get(page.original_key), np.uint8)
    return cv2.imdecode(buf, cv2.IMREAD_COLOR)


class _Superseded(Exception):
    """The page's recipe changed while this run worked (a newer edit, undo, reset): the job queued with that change
    renders it, this run's result is dropped."""


def process_page(db, page: m.Page, from_stage: str = "quality", forced: bool = False) -> None:
    page.status = "processing"
    db.commit()
    run = None
    try:
        # Nothing is written while the run works (no autoflush of the page's changed fields, candidates kept with
        # the run): a write locked the page row for the whole run (seconds to minutes), every edit of the page
        # waited that long, and an edit and the run each holding one lock the other wanted ended in a deadlock.
        with db.no_autoflush:
            run = PageRun(db, page, from_stage)
            if page.kind == "pdf_text":
                _process_text_page(db, page, run)
            elif page.kind == "text":
                _process_plain_text_page(page, run)
            else:
                _process_image_page(db, page, run, forced)
            # the page row locked from here to the commit, before anything is written (edits take the same lock
            # first, see add_version): an edit (or another job for this page) waits, and one that came in while this
            # run worked is seen. Two runs of one page (two quick edits) used to both commit, the older one last:
            # the newer edit was lost, or both added the same recipe version number and the page failed.
            current = db.execute(sa_text("SELECT current_recipe_id FROM page WHERE id = :i FOR UPDATE"),
                                 {"i": page.id}).scalar()
        if current != run.recipe_id:
            raise _Superseded()
        run.write_candidates()
        page.stages = run.stages
        if json.dumps(run.recipe, sort_keys=True) != run.old_recipe:
            add_version(db, page, run.recipe, note="auto")
        page.rendered_recipe_id = page.current_recipe_id
        page.tier = worst(s.get("tier") for s in run.stages.values() if s.get("status") != "skipped")
        page.status = "ready"
        page.error = ""
        page.pipeline_version = settings().pipeline_version
        db.commit()
        for k in run.garbage:  # the previous result, now replaced
            storage().delete(k)
    except _Superseded:
        db.rollback()
        log.info("page %s: recipe changed during processing, result of this run dropped", page.id)
        _drop_written(run)
    except Exception as e:  # noqa: BLE001
        db.rollback()
        log.exception("page %s failed", page.id)
        _drop_written(run)
        page = db.get(m.Page, page.id)
        if page is None:  # deleted meanwhile (its document was purged)
            return
        page.status, page.error, page.tier = "error", f"{e}\n{traceback.format_exc()[-1500:]}", "low"
        db.commit()


def _drop_written(run: "PageRun | None") -> None:
    """Output files of a run that was not committed (the page still points at its previous ones)."""
    for k in (run.written if run else []):
        storage().delete(k)


def _process_text_page(db, page: m.Page, run: PageRun) -> None:
    fo = page.file
    pdf = source_pdf_bytes(fo)
    img = render_pdf_page(pdf, page.source_index, 150)
    page.height, page.width = img.shape[:2]
    text, words = pdf_page_words(pdf, page.source_index, 150)
    for s in ("quality", "acceptance", "crop", "orientation", "dewarp", "deskew", "cleanup"):
        run.record(s, "skipped", None, reason="born_digital_page")
    # the text layer has no text of the pictures on the page (a pasted scan, a screenshot, a photo of a
    # document): only those pictures are OCRed, the page itself is not
    img_text, img_words, info = _ocr_page_images(pdf, page.source_index, 150, run.recipe["ocr"]["langs"])
    if img_text:
        text = (text.rstrip() + "\n\n" + img_text) if text.strip() else img_text
        words = words + img_words
        tier = "high" if info["mean_conf"] >= 80 else "medium"
        run.record("ocr", "done", tier, "pdf_text_layer+image_ocr", words=len(words), **info)
    elif info["images"]:  # the pictures were read, but none holds text: the text is the file's own
        run.record("ocr", "done", "high", "pdf_text_layer+image_ocr", words=len(words), **info)
    else:  # nothing was recognised: the text came from the file and there are no pictures
        run.record("ocr", "skipped", None, "pdf_text_layer", reason="text_from_file", words=len(words), images=0)
    run.record("layout", "skipped", None, reason="phase2")
    run.record("consistency", "skipped", None)
    lang, _ = O.detect_language(text)
    # no PDF of its own: its PDF page is copied from the source when a PDF is downloaded (keeps the vector text)
    _store_outputs(run, page, img, None, {"words": words, "blocks": [], "width": img.shape[1],
                                          "height": img.shape[0]}, text, lang, ".jpg")
    run.record("outputs", "done", "high")


def _ocr_page_images(pdf: bytes, index: int, dpi: int, langs: str) -> tuple[str, list[dict], dict]:
    """OCR of the pictures on a born-digital page: (their text, their words with boxes in page pixels at `dpi`,
    info). A picture whose OCR finds no real words (a photo, a chart, a logo) adds nothing."""
    s = dpi / 72
    texts, words, used, confs, turned = [], [], 0, [], 0
    images = pdf_page_images(pdf, index)
    for i, (img, (left, top, right, bottom)) in enumerate(images):
        h, w = img.shape[:2]
        up = min(2.0, 1600 / max(h, w))  # small pictures enlarged: Tesseract wants letters ~20 px high
        if up > 1.05:
            img = cv2.resize(img, (int(w * up), int(h * up)), interpolation=cv2.INTER_CUBIC)
            h, w = img.shape[:2]
        res, angle = _ocr_image(img, langs), 0
        if res["mean_conf"] < 70 or res["real_words"] < 3:
            # read badly: maybe the picture is sideways or upside down (a scan pasted as it came)
            o = O.osd(img)
            if o and o["rotate"] and o["orientation_conf"] >= 1.5:
                res2 = _ocr_image(C.rotate90(img, o["rotate"]), langs)
                if res2["real_words"] > res["real_words"]:
                    res, angle = res2, o["rotate"]
                    turned += 1
        if res["real_words"] < 2:  # nothing readable: a photo, a chart, a logo (a stamp has 2-3 words)
            continue
        used += 1
        fx, fy = (right - left) / w, (bottom - top) / h  # picture pixels -> points on the page
        for x in res["words"]:
            bx, by, bw, bh = _unrotate_box(x["box"], angle, w, h)
            words.append({**x, "block": 1000 * (i + 1) + x["block"],  # apart from the text layer's lines
                          "box": [int((left + bx * fx) * s), int((top + by * fy) * s),
                                  int(bw * fx * s), int(bh * fy * s)]})
            if x["conf"] >= 0:
                confs.append(x["conf"])
        texts.append(O.words_to_text(res["words"]))
    mean_conf = round(sum(confs) / len(confs), 1) if confs else 0.0
    return "\n\n".join(texts), words, {"images": len(images), "images_with_text": used, "images_turned": turned,
                                        "n_words": len(words), "mean_conf": mean_conf}


def _ocr_image(img: np.ndarray, langs: str) -> dict:
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "img.png")
        cv2.imwrite(path, img)
        return O.ocr(path, langs, 300, want_pdf=False)


def _unrotate_box(box: list, angle_cw: int, w: int, h: int) -> list:
    """A word box found on the picture turned by `angle_cw` (C.rotate90), back on the picture as it is (w x h)."""
    x, y, bw, bh = box
    if angle_cw == 90:
        return [y, h - x - bw, bh, bw]
    if angle_cw == 180:
        return [w - x - bw, h - y - bh, bw, bh]
    if angle_cw == 270:
        return [w - y - bh, x, bh, bw]
    return box


def _process_plain_text_page(page: m.Page, run: PageRun) -> None:
    """A .txt file: the text is decoded and kept as is. No image, thumbnail or PDF is made: the viewer shows the
    text itself, and the document has no processed PDF (the original file and the plain text can be downloaded)."""
    text, enc = decode_text(storage().get(page.file.blob_key))
    # nothing to do: no image to fix and no text to recognise (the encoding is kept for the viewer)
    for s in STAGES:
        run.record(s, "skipped", None, reason="plain_text_file", **({"encoding": enc} if s == "ocr" else {}))
    run.replace_files(page)
    page.render_key = page.thumb_key = page.text_pdf_key = page.words_key = None
    page.width = page.height = 0
    page.text = text
    page.language = O.detect_language(text[:20000])[0]


def _process_image_page(db, page: m.Page, run: PageRun, forced: bool, rescue: list | None = None) -> None:
    """Every stage of a photographed or scanned page, in order (stage numbers as in requirements §5.4). Automatic
    stages are estimated, manual ones taken from the recipe; `rescue`: crop candidates still to try when the chosen
    crop holds no text (see _rescue_candidates)."""
    rec = run.recipe
    orig = load_original(page)
    # 2. acceptance first, on the whole photo: one the classifier is sure is not a document is rejected here,
    # with nothing else done to it (no crop, no flattening, no OCR)
    gate = D.available()
    if gate and rescue is None:  # a rescue pass: same photo, the classifier's answer is already recorded
        _acceptance_stage(db, run, orig, None, 0.0, forced)
        if _gated_out(db, run, page, orig, forced):
            return
    # 1. quality (cheap, informational): measured below, once the page is cropped (glare is judged on the page)
    want_quality = run.auto("quality") or "quality" not in run.stages
    # 3. boundary; 4. the page image
    boundary_score = _crop_stage(run, orig, rescue)
    # 5. which way is up, on the cropped page: before flattening, whose model expects an upright page
    upright = _orientation_stage(run, _page_base(orig, rec["crop"]))
    # 6. flattening, so everything after sees the flat page
    flat = _flatten_stage(run, upright)
    if want_quality:
        q = C.quality(orig, page=flat)
        run.record("quality", "done", q.pop("tier"), "classic", **q)
    _record_flatten(run, flat)
    if not gate:  # without the classifier: the text / colour heuristic, which needs the cropped page
        _acceptance_stage(db, run, orig, flat, boundary_score, forced)
    img = _deskew_stage(run, flat)  # 7.
    clean = _cleanup_stage(run, img)  # 8.
    result = _ocr_and_outputs(db, page, run, clean)  # 9-12: OCR, layout, outputs
    img, result = _consistency_stage(db, page, run, flat, img, result)  # 11.

    # 2b. acceptance, final decision with OCR evidence (§4): the pre-OCR heuristic only sees blobs and colours;
    # a page on which OCR finds no real words is not a document, whatever its shape or colour.
    if run.auto("acceptance"):
        # no text inside the crop: maybe the wrong boundary, try the next one. Not when the classifier is sure the
        # photo is a document: an empty passport or form page has no text, and its crop is not the problem.
        # Force-saved pages too (accepted documents reprocessed): only the rejection below is skipped for them.
        acc = run.stages.get("acceptance", {}).get("info", {})
        sure_doc = acc.get("model_prob", 0.0) >= appsettings.get(db, "accept_doc_threshold")
        if result.get("real_words", 0) <= 2 and run.auto("crop") and not sure_doc:
            if rescue is None:
                alts = _rescue_candidates(run, rec["crop"]["quad"])
                if alts:  # last: back to the first choice if no other crop finds text either
                    alts.append({"restore": copy.deepcopy(rec["crop"]), "stage": copy.deepcopy(run.stages["crop"])})
            else:
                alts = rescue[1:]
            if alts:
                return _process_image_page(db, page, run, forced, rescue=alts)
        if not forced:
            _acceptance_with_ocr(db, run, result, C.paper_white(img))


def _gated_out(db, run: PageRun, page: m.Page, orig: np.ndarray, forced: bool) -> bool:
    """The classifier is sure the photo is not a document (acceptance: non_document, decided automatically, not a
    forced save): every other stage is skipped and the page keeps only a thumbnail of the photo (what a rejected
    document's card shows). Rescue processes such a page in full. True when the page was stopped here."""
    if forced or not run.auto("acceptance") or run.recipe["acceptance"]["value"] != "non_document":
        return False
    for s in STAGES:
        if s != "acceptance":
            run.record(s, "skipped", None, reason="not_a_document")
    run.replace_files(page)  # a re-run: the earlier outputs go
    th, _ = C.downscale(orig, 400)
    _, tb = cv2.imencode(".jpg", th, [cv2.IMWRITE_JPEG_QUALITY, 80])
    page.thumb_key = run.put(f"pages/{page.id}/thumb-{secrets.token_hex(4)}.jpg", tb.tobytes())
    page.render_key = page.text_pdf_key = page.words_key = None
    page.text, page.language = "", ""
    return True


def _manual(run: PageRun, stage: str, **info) -> None:
    """A stage set by hand: recorded as such when this run covers it."""
    if stage_index(stage) >= run.from_idx:
        run.record(stage, "done", "high", "manual", **info)


def _crop_stage(run: PageRun, orig: np.ndarray, rescue: list | None) -> float:
    """3. page boundary: sets the recipe's crop; returns the boundary score (an acceptance signal)."""
    rec = run.recipe
    if rescue:  # another pass: no text inside the chosen page -> maybe the wrong boundary, try the next candidate
        alt = rescue[0]
        if "restore" in alt:  # none of them found text either: the first choice it is
            rec["crop"] = alt["restore"]
            run.stages["crop"] = alt["stage"]
            return alt["stage"]["info"].get("score", 0.5)
        quad, _ = C.refine_quad(orig, alt["quad"])
        rec["crop"].update({"quad": quad, "method": alt["method"], "mode": "quad", "polygon": None})
        run.set_auto_value("crop", quad)
        prev = run.stages.get("crop", {}).get("info", {})
        run.record("crop", "done", "low", alt["method"], score=alt["score"], reason="no_text_in_first_choice",
                   candidates=prev.get("candidates", []))
        return alt["score"]
    if run.auto("crop"):
        cands, chosen, tier, sig = C.detect_boundary(orig)
        run.candidates("crop", cands, chosen)
        # trim background bands still inside the chosen quad (desk strips along an edge)
        quad, refine = C.refine_quad(orig, chosen.value["quad"])
        rec["crop"].update({"quad": quad, "method": chosen.method, "mode": "quad", "polygon": None})
        method, page_mask = _outline_crop(rec["crop"], orig, chosen, sig)
        run.set_auto_value("crop", rec["crop"]["polygon"] if rec["crop"]["mode"] == "mask" else quad)
        run.record("crop", "done", tier, method, score=chosen.score, **sig, refine=refine, page_mask=page_mask,
                   candidates=[{"method": c.method, "score": c.score, "quad": c.value["quad"]} for c in cands])
        return chosen.score
    if rec["crop"]["quad"] is None:
        h, w = orig.shape[:2]
        rec["crop"]["quad"] = [[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]]
        return 0.5
    _manual(run, "crop")
    return (run.stages.get("crop", {}).get("info", {}) or {}).get("score", 0.5)


def _outline_crop(crop: dict, orig: np.ndarray, chosen: C.Candidate, sig: dict) -> tuple[str, dict]:
    """Photos: the page outline from MobileSAM (follows curved and partly covered pages; editable). Curved pages
    (bound books, curls) are cropped along it and flattened; flat pages and scans keep the exact 4-corner crop
    (their outline is straight or the whole image), the outline is kept for the editor. Not on scans (the page is
    the whole frame): there MobileSAM outlines the text area instead of the page. Updates `crop`; returns the crop
    method and what the outline step found."""
    method = chosen.method
    is_scan = chosen.method in ("full_frame", "blank_border") and sig.get("flat_scan", 0.0) > 0.7
    polygon, page_mask = (None, {"reason": "scan"}) if is_scan else PM.page_outline(orig)
    if polygon:
        bend = PM.outline_bend(polygon)
        page_mask["bend"] = round(bend, 4)
        crop["polygon"] = polygon
        if bend >= PM.BEND_CURVED:
            corners = PM.mask_corners(np.array(polygon, np.float32))
            crop.update({"mode": "mask", "quad": corners.round(1).tolist()})
            method = "page_mask"
    return method, page_mask


def _flatten_stage(run: PageRun, base: np.ndarray) -> np.ndarray:
    """6. flattening + shading correction (SyntheticDoc; model, shading and mesh editable). Curved pages (outline
    crop): high-res model with shading. Returns the flat page; the model's map becomes the editable mesh."""
    d = run.recipe["dewarp"]
    if run.auto("dewarp"):
        curved = run.recipe["crop"].get("mode") == "mask" and PM.available()
        d.update({"model": "high" if curved else None, "shading": curved, "mesh": None, "mesh_edited": False})
        run.set_auto_value("dewarp", {"model": d["model"], "shading": d["shading"]})
    # the mesh is in coordinates of the page it is drawn on: the page turned by the orientation angle. A mesh edited
    # by hand for another turn (the page turned differently since; or drawn before flattening came after
    # orientation, on the unturned page: frame_angle missing = 0) no longer fits: the model's map is used again
    angle = run.recipe["orientation"]["angle"] % 360
    if d["mesh_edited"] and d.get("frame_angle", 0) != angle:
        d.update({"mesh": None, "mesh_edited": False})
    img, proposed = _flattened(base, d)
    if not d["mesh_edited"]:
        d["mesh"] = proposed
    d["frame_angle"] = angle
    return img


def _record_flatten(run: PageRun, flat: np.ndarray) -> None:
    if stage_index("dewarp") < run.from_idx:
        return
    d = run.recipe["dewarp"]
    curv = C.text_line_curvature(flat)
    tier = "high" if curv < 0.15 else ("medium" if curv < 0.3 else "low")
    on = bool(d["model"] or d["shading"] or d["mesh_edited"])
    run.record("dewarp", "done" if on else "skipped", tier,
               ("manual" if d["manual"] else "syntheticdoc") if on else "none", curvature=curv,
               model=d["model"], shading=d["shading"], mesh_edited=d["mesh_edited"])


def _acceptance_stage(db, run: PageRun, orig: np.ndarray, img: np.ndarray, boundary_score: float,
                      forced: bool) -> None:
    """2. acceptance (§4): the document classifier on the whole photo (docclass: an empty passport page is a
    document, a meme or a website screenshot is not, whatever their text); without its model, the earlier text /
    colour heuristic on the cropped page. OCR evidence is added at the end (_acceptance_with_ocr)."""
    rec = run.recipe
    if not run.auto("acceptance"):
        # decided by hand; the classifier's view is still noted (the OCR step uses it: DOC_SURE)
        extra = {"model_prob": round(D.probability(orig), 4)} if D.available() else {}
        _manual(run, "acceptance", value=rec["acceptance"]["value"], **extra)
        return
    if D.available():
        p = D.probability(orig)
        method, sig = "docclass_v1", {"score": round(p, 4), "model_prob": round(p, 4), "model": D.version()}
    else:
        method, sig = "heuristic_v1", C.acceptance_signals(img, boundary_score)
    if forced or sig["score"] >= appsettings.get(db, "accept_doc_threshold"):
        val, tier = "document", "high"
    elif sig["score"] >= appsettings.get(db, "accept_reject_threshold"):
        val, tier = "uncertain", "low"
    else:
        val, tier = "non_document", "high"
    rec["acceptance"]["value"] = val
    run.set_auto_value("acceptance", val)
    run.record("acceptance", "done", tier, method, value=val, forced=forced, **sig)
    run.candidates("acceptance", [C.Candidate(method, {"value": val}, sig["score"], sig)], None)


def _orientation_stage(run: PageRun, img: np.ndarray) -> np.ndarray:
    """5. orientation (+ script): the page turned upright."""
    o = run.recipe["orientation"]
    if run.auto("orientation"):
        angle, tier, info = _estimate_orientation(img)
        o["angle"] = angle
        run.set_auto_value("orientation", angle)
        run.record("orientation", "done", tier, info.pop("method"), **info)
    else:
        _manual(run, "orientation", angle=o["angle"])
    return C.rotate90(img, o["angle"])


def _deskew_stage(run: PageRun, img: np.ndarray) -> np.ndarray:
    """7. fine deskew: the page straightened."""
    d = run.recipe["deskew"]
    if run.auto("deskew"):
        ang, tier, info = C.estimate_deskew(img)
        d["angle"] = ang
        run.set_auto_value("deskew", ang)
        run.record("deskew", "done", tier, "projection_profile", angle=ang, **info)
    else:
        _manual(run, "deskew", angle=d["angle"])
    return C.rotate_small(img, d["angle"])


def _cleanup_stage(run: PageRun, img: np.ndarray) -> np.ndarray:
    """8. cleanup: the page in its colour mode with the background evened out."""
    cl = run.recipe["cleanup"]
    if run.auto("cleanup"):
        mode, info = C.choose_cleanup_mode(C.whiten(C.downscale(img, 1200)[0]))
        cl.update({"mode": mode, "strength": 1.0})
        run.set_auto_value("cleanup", mode)
        run.record("cleanup", "done", "high", "background_division", mode=mode, **info)
    else:
        _manual(run, "cleanup", mode=cl["mode"])
    return _cleaned(img, cl)


def _cleaned(img: np.ndarray, cl: dict) -> np.ndarray:
    return C.cleanup(img, cl["mode"] or "gray", float(cl["strength"]))


def _consistency_stage(db, page: m.Page, run: PageRun, flat: np.ndarray, img: np.ndarray,
                       result: dict) -> tuple[np.ndarray, dict]:
    """11. consistency check: a low valid-word ratio despite a confident orientation reopens the orientation once
    (the page OCRed again when another turn reads clearly better). Returns the page image and OCR result in use."""
    rec = run.recipe
    ori = run.stages.get("orientation", {})
    if not (result["valid_ratio"] < 0.35 and result["n_words"] >= 15 and not rec["orientation"]["manual"]
            and ori.get("method") != "ocr_4_rotations" and stage_index("orientation") >= run.from_idx):
        tier = "high" if result["valid_ratio"] >= 0.5 or result["n_words"] < 15 else "medium"
        run.record("consistency", "done", tier, "valid_word_ratio", valid_ratio=result["valid_ratio"],
                   n_words=result["n_words"])
        return img, result
    # `flat` is already turned by the orientation stage: the reading test gives the turn still missing on top of it
    turn, tier, info = _orientation_fallback(_normalized(flat), "rus+eng")
    if turn % 360 == 0 or info["best_score"] <= result["valid_ratio"] + 0.1:
        run.record("consistency", "done", "medium", "valid_word_ratio", valid_ratio=result["valid_ratio"])
        return img, result
    angle = (rec["orientation"]["angle"] + turn) % 360
    rec["orientation"]["angle"] = angle
    run.record("orientation", "done", "low", "ocr_4_rotations", angle=angle, reopened=True, **info)
    img = _deskew_stage(run, C.rotate90(flat, turn))  # the turned page straightened again (and recorded)
    result = _ocr_and_outputs(db, page, run, _cleaned(img, rec["cleanup"]))
    run.record("consistency", "done", "low", "valid_word_ratio", reopened_orientation=True,
               valid_ratio=result["valid_ratio"])
    return img, result


def _page_base(orig: np.ndarray, crop: dict) -> np.ndarray:
    if crop.get("mode") == "none" or not crop.get("quad") and not crop.get("polygon"):
        return orig
    if crop.get("mode") == "mask" and crop.get("polygon"):
        return PM.masked_crop(orig, crop["polygon"])
    return C.warp(orig, crop["quad"])


def _flattened(base: np.ndarray, d: dict) -> tuple[np.ndarray, list | None]:
    return PM.flatten_page(base, d.get("model"), bool(d.get("shading")), d.get("mesh") if d.get("mesh_edited") else None)


def page_base_image(page: m.Page, recipe: dict) -> np.ndarray:
    """The cropped page turned upright, before flattening (the image the flattening mesh is drawn on in the
    editor)."""
    r = normalize(recipe)
    return C.rotate90(_page_base(load_original(page), r["crop"]), r["orientation"]["angle"])


def _rescue_candidates(run: PageRun, chosen_quad: list, limit: int = 2) -> list[dict]:
    """Before rejecting a page for having no text, the next-best boundary candidates that differ from the chosen
    one get a chance (a wrong crop, e.g. following a shadow, also yields no text)."""
    cands = sorted((run.stages.get("crop", {}).get("info", {}) or {}).get("candidates", []),
                   key=lambda c: -c["score"])
    out, seen = [], [np.array(chosen_quad, np.float32)]
    for c in cands:
        q = np.array(c["quad"], np.float32)
        if c["score"] < 0.45 or any(C.quad_iou(q, x) > 0.8 for x in seen):
            continue
        seen.append(q)
        out.append(c)
        if len(out) >= limit:
            break
    return out


DOC_SURE = 0.8  # classifier probability above which low OCR confidence does not make the page "needs review"
WHITE_PAGE = 0.85  # share of white paper on the page
WHITE_PAGE_COLOUR = 0.03  # at most this share of strongly coloured pixels


def _acceptance_with_ocr(db, run: PageRun, result: dict, white: float = 0.0) -> None:
    st = run.stages.get("acceptance") or {}
    info = dict(st.get("info") or {})
    prior = float(info.get("score", 0.0))
    doc_t = appsettings.get(db, "accept_doc_threshold")
    n = result.get("real_words", O.real_words(result.get("words", [])))
    if "model_prob" in info:
        # the classifier decides: an empty passport or form page has no words, a meme or a website screenshot
        # plenty. Only where it is unsure does readable text tip the balance (a sheet of text is a document).
        val = run.recipe["acceptance"]["value"]
        tier = st.get("tier") or "low"
        if val == "uncertain" and n >= 10:
            val, tier = "document", "medium"
        info.update({"value": val, "real_words": n, "paper_white": round(white, 3)})
        run.recipe["acceptance"]["value"] = val
        run.set_auto_value("acceptance", val)
        run.record("acceptance", "done", tier, "docclass_v1_ocr", **info)
        return
    # a white, colourless sheet with real words on it is a document even with very little text (an almost blank
    # page with just "Page 2"); a colourful picture with a word or two (a brand name on a cup) is not
    white_page = white >= WHITE_PAGE and info.get("colorfulness", 1.0) <= WHITE_PAGE_COLOUR
    if n >= 10:
        val, tier = "document", "high"
    elif n >= 1 and white_page:
        val, tier = "document", "medium"
    elif n <= 2:
        # text-like structure but nothing readable (very blurry / tiny text): let a human decide
        # (OCR must have seen many tokens it could not read: brick walls and stripes give none)
        if prior >= doc_t and info.get("text_lines", 0) >= 10 and result.get("n_words", 0) >= 20:
            val, tier = "uncertain", "low"
        else:
            val, tier = "non_document", "high"
    elif prior >= doc_t:
        val, tier = "document", "medium"
    else:
        val, tier = "uncertain", "low"
    info.update({"value": val, "real_words": n, "prior_score": prior, "paper_white": round(white, 3),
                 "white_page": white_page})
    run.recipe["acceptance"]["value"] = val
    run.set_auto_value("acceptance", val)
    run.record("acceptance", "done", tier, "heuristic_v2_ocr", **info)


def _normalized(img: np.ndarray, max_side: int = 2200) -> np.ndarray:
    """Background-normalized grey page (shadows, low light and colour casts removed) for OSD / quick OCR."""
    small, _ = C.downscale(img, max_side)
    return C.gray(C.whiten(small))


def _estimate_orientation(img: np.ndarray) -> tuple[int, str, dict]:
    """The clockwise turn that makes the page upright. From the picture (docorient: PP-LCNet + the sideways
    classifier, which also handle pages with little or no text, such as empty passport spreads); without those
    models, from the text (Tesseract OSD, text lines, OCR in each turn)."""
    if R.available():
        return R.estimate(img)
    img = _normalized(img)
    o = O.osd(img)
    ld = C.line_direction(img)
    langs = _osd_langs(o)
    if o and o["orientation_conf"] >= 1.5:
        horiz_expected = o["rotate"] in (0, 180)
        agree = horiz_expected == ld["horizontal"]
        tier = "high" if o["orientation_conf"] >= 4 and agree else "medium"
        info = {"method": "tesseract_osd", **o, "line_direction": ld, "agree": agree}
        if agree and o["orientation_conf"] < 4:
            # OSD is unsure (short texts give it little to go on) but the lines agree on the axis: reading the page
            # the chosen way and upside down settles it (on a page with short text: 0.99 against 0.20)
            angle, tier, confirm = _confirm_upright(img, o["rotate"], langs)
            return angle, tier, {**info, "confirm": confirm}
        if o["orientation_conf"] >= 4 or agree:
            return o["rotate"], tier, info
    angle, tier, info = _orientation_fallback(img, langs, ld)
    return angle, tier, {"method": "ocr_4_rotations", "osd": o, "line_direction": ld, **info}


CONFIRM_SCORE = 0.5  # reads well enough to count as text the right way up
CONFIRM_MARGIN = 0.3  # and this much better than the page upside down


def _osd_langs(o: dict | None) -> str:
    """OCR languages for orientation checks, from the script OSD saw."""
    if o and o.get("script") == "Latin" and o.get("script_conf", 0) > 1:
        return "eng"
    if o and o.get("script") == "Cyrillic" and o.get("script_conf", 0) > 1:
        return "rus"
    return "rus+eng"


def _confirm_upright(img: np.ndarray, angle: int, langs: str) -> tuple[int, str, dict]:
    """The page read turned by `angle` and by `angle` + 180: the clearly better reading decides (high), otherwise
    OSD's choice stays, flagged for a look (medium)."""
    flip = (angle + 180) % 360
    s, f = (O.quick_ocr_score(C.rotate90(img, a), langs)["score"] for a in (angle, flip))
    info = {"angle": angle, "score": s, "upside_down_score": f}
    if s >= CONFIRM_SCORE and s - f >= CONFIRM_MARGIN:
        return angle, "high", info
    if f >= CONFIRM_SCORE and f - s >= CONFIRM_MARGIN:  # OSD had it upside down
        return flip, "high", {**info, "flipped": True}
    return angle, "medium", info


def _orientation_fallback(img: np.ndarray, langs: str, ld: dict | None = None) -> tuple[int, str, dict]:
    """OCR the page in each candidate rotation and keep the one that reads best.

    Tesseract's layout analysis reads sideways text almost as well as upright text (0 and 270 can score the
    same), so it can only tell 0 from 180 (or 90 from 270) reliably. The text-line direction decides the axis
    when it is clear; ties go to the rotation that makes lines horizontal."""
    ld = ld or C.line_direction(img)
    r = ld["ratio"]
    if r >= 1.6:
        angles = (0, 180)
    elif r <= 1 / 1.6:
        angles = (90, 270)
    else:
        angles = (0, 90, 180, 270)
    scores = {a: O.quick_ocr_score(C.rotate90(img, a), langs) for a in angles}
    horiz_first = (0, 180) if r >= 1 else (90, 270)
    ranked = sorted(scores, key=lambda a: (scores[a]["score"], a in horiz_first), reverse=True)
    best, second = ranked[0], ranked[1]
    b, s = scores[best]["score"], scores[second]["score"]
    # a clear winner is as sure as a confirmed OSD answer (_confirm_upright); a close call is flagged for a look
    tier = "high" if b >= CONFIRM_SCORE and b - s >= CONFIRM_MARGIN else ("medium" if b > 0.3 and b - s > 0.15 else "low")
    if b < 0.05:  # no text at all: keep upright
        best, tier = 0, "low"
    return best, tier, {"scores": {str(k): v for k, v in scores.items()}, "best_score": b, "langs": langs}


# Longest side of a processed page image: an A4 page at 300 dpi, the resolution Tesseract reads best at. Larger
# pages (photos and scans up to 600 dpi, 8,600 px) are scaled down first: on such pages OCR found the same words
# with the same or better confidence in half the time, and the stored image was a third of the size (up to 6.6 MB).
RENDER_MAX_SIDE = 3508


def _capped(clean: np.ndarray, bw: bool) -> np.ndarray:
    small, s = C.downscale(clean, RENDER_MAX_SIDE)
    if s < 1.0 and bw:  # scaling greys the edges: keep a black-and-white page black and white (and its PNG small)
        small = np.where(small >= 128, 255, 0).astype(np.uint8)
    return small


def _ocr_and_outputs(db, page: m.Page, run: PageRun, clean: np.ndarray) -> dict:
    rec = run.recipe
    clean = _capped(clean, rec["cleanup"]["mode"] == "bw")
    h, w = clean.shape[:2]
    dpi = int(max(150, min(600, w / 8.27)))  # assume an A4-ish page width for the PDF page size
    ext = ".png" if rec["cleanup"]["mode"] == "bw" else ".jpg"
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "page" + ext)
        _write_page_image(path, clean, dpi)
        langs = rec["ocr"]["langs"]
        res = O.ocr(path, langs, dpi)
        text = O.words_to_text(res["words"])
        lang, conf = O.detect_language(text)
        passes = [{"langs": langs, "mean_conf": res["mean_conf"], "valid_ratio": res["valid_ratio"]}]
        # pass 2 (expensive on doubt): exact language model when language is confident and quality is doubtful
        if run.auto("ocr") and res["mean_conf"] < 80 and conf >= 0.9 and lang in ("ru", "en"):
            exact = {"ru": "rus", "en": "eng"}[lang]
            if exact != langs:
                res2 = O.ocr(path, exact, dpi)
                passes.append({"langs": exact, "mean_conf": res2["mean_conf"], "valid_ratio": res2["valid_ratio"]})
                if res2["valid_ratio"] + res2["mean_conf"] / 200 > res["valid_ratio"] + res["mean_conf"] / 200:
                    res = res2
                    text = O.words_to_text(res["words"])
        with open(path, "rb") as f:
            img_bytes = f.read()
    ocr_tier = "high" if res["mean_conf"] >= 80 else ("medium" if res["mean_conf"] >= 60 else "low")
    if res["n_words"] == 0:
        ocr_tier = "medium"
    # the classifier is sure this is a document (a passport, a certificate: little text, much of it on a printed
    # pattern, which OCR reads with low confidence): uncertain words alone do not send the page to review
    doc_sure = (run.stages.get("acceptance", {}).get("info", {}) or {}).get("model_prob", 0.0) >= DOC_SURE
    if ocr_tier == "low" and doc_sure:
        ocr_tier = "medium"
    run.record("ocr", "done", ocr_tier, "tesseract_lstm", mean_conf=res["mean_conf"], valid_ratio=res["valid_ratio"],
               n_words=res["n_words"], language=lang, passes=passes, doc_sure=doc_sure)
    # layout (basic: tesseract blocks; PP-Structure in phase 2)
    blocks = res["blocks"]
    by_block: dict = {}
    for x in res["words"]:  # one pass over the words, not one per block
        by_block.setdefault(x["block"], []).append(x)
    for b in blocks:
        b["text"] = O.words_to_text(by_block.get(b["id"], []))
        b["lang"] = O.detect_language(b["text"])[0]
    run.record("layout", "done", "high", "tesseract_blocks", blocks=len(blocks))
    structured = {"width": w, "height": h, "dpi": dpi, "language": lang, "blocks": blocks, "words": res["words"]}
    _store_outputs(run, page, clean, res["pdf"], structured, text, lang, ext, img_bytes=img_bytes)
    run.record("outputs", "done", "high", "searchable_pdf")
    return res


def _write_page_image(path: str, img: np.ndarray, dpi: int) -> None:
    """The page image with its resolution set, encoded once (it used to be written as JPEG by OpenCV and then
    opened and saved as JPEG again by PIL only to set the dpi: twice the work and a second generation of loss)."""
    from PIL import Image
    rgb = img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    im = Image.fromarray(rgb)
    if path.endswith(".jpg"):
        im.save(path, quality=85, dpi=(dpi, dpi))
    else:
        im.save(path, dpi=(dpi, dpi), compress_level=3)


def _store_outputs(run: PageRun, page: m.Page, img: np.ndarray, text_pdf: bytes | None, structured: dict, text: str,
                   lang: str, ext: str, img_bytes: bytes | None = None) -> None:
    """New output files under a new render id; the previous ones are deleted once the run is committed.
    text_pdf: the OCR text layer (no image; see pdfout.py), None for a born-digital page."""
    v = secrets.token_hex(4)  # unique render id (cache busting)
    run.replace_files(page)
    if img_bytes is None:
        _, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
        img_bytes = buf.tobytes()
        ext = ".jpg"
    page.render_key = run.put(f"pages/{page.id}/render-{v}{ext}", img_bytes)
    th, _ = C.downscale(img, 400)  # from the image in memory, not decoded again from the file
    _, tb = cv2.imencode(".jpg", th, [cv2.IMWRITE_JPEG_QUALITY, 80])
    page.thumb_key = run.put(f"pages/{page.id}/thumb-{v}.jpg", tb.tobytes())
    page.text_pdf_key = run.put(f"pages/{page.id}/text-{v}.pdf", text_pdf) if text_pdf else None
    page.words_key = run.put(f"pages/{page.id}/words-{v}.json", json.dumps(structured, ensure_ascii=False).encode())
    page.text = text
    page.language = lang


# ---------------------------------------------------------------- document level
def finalize_document(document_id: int) -> None:
    db = SessionLocal()
    try:
        # row lock: page jobs finishing at the same time finalize one after the other, not interleaved
        db.execute(sa_text("SELECT id FROM document WHERE id = :i FOR UPDATE"), {"i": document_id})
        doc = db.get(m.Document, document_id)
        if doc is None or doc.current_version_id is None or doc.trashed_at is not None or doc.status == "stopped":
            return
        v = db.get(m.DocumentVersion, doc.current_version_id)
        # one cheap question first: every page job of a document calls this, and all but the last find pages still
        # to do. Loading every page one query each before asking made a long document cost pages² queries (90 000
        # for 300 pages), all under this lock.
        if db.query(m.Page.id).filter(m.Page.id.in_(v.page_ids or [-1]),
                                      m.Page.status.in_(("queued", "processing"))).first() is not None:
            return  # another job will finalize
        by_id = {p.id: p for p in db.query(m.Page).filter(m.Page.id.in_(v.page_ids or [-1])).populate_existing()}
        pages = [by_id[pid] for pid in v.page_ids if pid in by_id]
        doc.page_count = len(pages)
        doc.content = "\n\f\n".join(p.text or "" for p in pages)
        doc.tier = worst(p.tier for p in pages)
        langs = [p.language for p in pages if p.language]
        doc.language = max(set(langs), key=langs.count) if langs else ""
        doc.needs_review = any(p.tier == "low" and not p.reviewed for p in pages)
        errors = [p for p in pages if p.status == "error"]

        forced = _forced(doc)
        manual = _manual_acceptances(db, pages)
        accept = [("non_document" if manual[p.id] == "non_document" else
                   ((p.stages or {}).get("acceptance", {}).get("info", {}) or {}).get("value")) for p in pages
                  if p.kind == "image"]
        manual_doc = "document" in manual.values()
        all_image = pages and all(p.kind == "image" for p in pages)
        # every page marked "not a document" by hand: rejected even when force-saved or accepted before (as a
        # single page marked so is, at once: edit_page)
        all_marked = all_image and all(manual[p.id] == "non_document" for p in pages)
        if all_marked or (all_image and not forced and not manual_doc and accept
                          and all(a == "non_document" for a in accept)):
            _reject(db, doc, "marked_non_document" if all_marked else "classified_non_document")
            reactions.on_finalized(db, doc)
            db.commit()
            return
        if doc.status != "rejected":
            doc.status = "error" if errors and len(errors) == len(pages) else "ready"
            doc.status_detail = f"{len(errors)} page(s) failed" if errors else ""
            if doc.status == "ready" and doc.accepted_at is None:
                doc.accepted_at = now()  # from now on never rejected by the classifier (see _forced)
            # no longer rejected (however it got here): its rejection record goes, or retention deleted the
            # document for good when the record expired
            db.query(m.RejectedItem).filter_by(document_id=doc.id).delete()
        index_document(db, doc)
        reactions.on_finalized(db, doc)
        db.commit()
    finally:
        db.close()


def _reject(db, doc: m.Document, reason: str) -> None:
    doc.status = "rejected"
    from sqlalchemy import func
    size = db.query(func.coalesce(func.sum(m.FileOriginal.size), 0)).filter(
        m.FileOriginal.id.in_(doc.source_file_ids or [-1])).scalar()
    days = appsettings.get(db, "rejected_days")
    ri = db.query(m.RejectedItem).filter_by(document_id=doc.id).one_or_none()
    if ri is None:
        ri = m.RejectedItem(document_id=doc.id)
        db.add(ri)
    ri.reason, ri.size, ri.rejected_at, ri.expires_at = reason, size, now(), now() + timedelta(days=days)
    ri.scores = {}
    index_document(db, doc)


# ---------------------------------------------------------------- stop / resume
def halted(doc: m.Document | None) -> bool:
    """Trashed, rejected or deleted documents are not processed; restore / rescue resumes them."""
    return doc is None or doc.trashed_at is not None or doc.status == "rejected"


def _docs_of_page(db, page_id: int) -> list[m.Document]:
    ids = [r[0] for r in db.execute(sa_text(
        "SELECT d.id FROM document d JOIN document_version v ON v.id = d.current_version_id "
        "WHERE v.page_ids @> jsonb_build_array(CAST(:p AS int))"), {"p": page_id}).all()]
    return [db.get(m.Document, i) for i in ids]


def _cancel_jobs(page_ids: set[int], doc_ids: set[int] = frozenset()) -> None:
    """Remove waiting jobs for these pages (and the documents' split jobs) from the queues and kill running ones.
    Killing ends the worker's DB transaction, which releases its lock on the page row.
    Reads every waiting job once: with thousands queued that is the slow part, so stop many documents in one call."""
    from rq.command import send_stop_job_command
    from rq.job import Job
    from rq.registry import StartedJobRegistry

    from ..jobs import queue, redis

    def ours(job) -> bool:
        fn = job.func_name or ""
        return bool(job.args) and ((fn.endswith("process_page_job") and job.args[0] in page_ids)
                                   or (fn.endswith("process_document") and job.args[0] in doc_ids))

    for name in ("high", "default", "low"):
        # waiting jobs are removed: left in the queue they would run after a restore, ahead of (and twice with)
        # the pages the restore queues, starting the document somewhere in the middle
        q = queue(name)
        ids = q.get_job_ids()
        for i in range(0, len(ids), 500):
            for job in Job.fetch_many(ids[i:i + 500], connection=redis()):
                if job is not None and ours(job):
                    q.remove(job.id)
                    job.delete()
        reg = StartedJobRegistry(queue=q)
        for job_id in reg.get_job_ids():
            try:
                job = q.fetch_job(job_id.split(":")[0])  # registry entries are 'job_id:execution_id' in RQ 2
                if job is not None and ours(job):
                    send_stop_job_command(redis(), job.id)
            except Exception:  # noqa: BLE001 - the job may have finished meanwhile
                log.warning("could not stop job %s", job_id, exc_info=True)


ORPHAN_AFTER = timedelta(minutes=5)


def fail_orphaned_pages(db) -> int:
    """Pages left 'processing' with no job running them are queued again once, then become 'error' (and their
    documents are finalized). A job whose process dies instead of raising (pdfium aborting on a broken image, the job
    timeout, a worker restarted mid-job) never reaches the page's error handling: the page showed as processing
    forever. Returns how many were marked failed."""
    from rq.job import Job
    from rq.registry import StartedJobRegistry

    from ..jobs import queue, redis

    pages = db.query(m.Page).filter(m.Page.status == "processing", m.Page.updated_at < now() - ORPHAN_AFTER).all()
    if not pages:
        return 0
    running = set()
    for name in ("high", "default", "low"):
        ids = [i.split(":")[0] for i in StartedJobRegistry(queue=queue(name)).get_job_ids()]
        for job in Job.fetch_many(ids, connection=redis()):
            if job is not None and (job.func_name or "").endswith("process_page_job") and job.args:
                running.add(job.args[0])
    orphans = [p for p in pages if p.id not in running]
    # the first time a page's job dies it is queued again: that is mostly a worker restarted by a deploy, not the
    # page's fault. Twice within a day (a page that crashes its worker every time) it is marked failed.
    retry = [p for p in orphans if redis().set(f"orphan-retry:{p.id}", 1, nx=True, ex=24 * 3600)]
    for p in retry:
        log.warning("page %s: processing stopped without a result (the job's process died), queued again", p.id)
        p.status = "queued"
    db.commit()
    for p in retry:
        enqueue_page(p.id, "quality", "default")
    failed = [p for p in orphans if p not in retry]
    doc_ids = set()
    for p in failed:
        log.error("page %s: processing stopped without a result (the job's process died)", p.id)
        p.status, p.tier = "error", "low"
        p.error = "Processing stopped unexpectedly (the worker process crashed or was stopped). Run it again."
        doc_ids |= {d.id for d in _docs_of_page(db, p.id)}
    db.commit()
    for d in doc_ids:
        finalize_document(d)
    return len(failed)


LOST_AFTER = timedelta(minutes=5)


def _jobs_known() -> tuple[set[int], set[int]]:
    """(page ids, document ids) that have a job waiting in a queue or running now."""
    from rq.job import Job
    from rq.registry import StartedJobRegistry

    from ..jobs import queue, redis

    pages, docs = set(), set()
    for name in ("high", "default", "low"):
        q = queue(name)
        # the queue before the registry: a job taken by a worker in between is then seen in the registry
        ids = q.get_job_ids() + [i.split(":")[0] for i in StartedJobRegistry(queue=q).get_job_ids()]
        for i in range(0, len(ids), 500):
            for job in Job.fetch_many(ids[i:i + 500], connection=redis()):
                if job is None or not job.args:
                    continue
                fn = job.func_name or ""
                if fn.endswith("process_page_job"):
                    pages.add(job.args[0])
                elif fn.endswith(("process_document", "finalize_document")):
                    docs.add(job.args[0])
    return pages, docs


def requeue_lost_jobs(db) -> int:
    """Work that is waiting for a job that does not exist is queued again. A page or document is marked queued and
    committed before its job is queued: when queuing failed (Redis down or restarting) or the job was lost (Redis
    keeps the last second of writes only in memory), it waited forever: fail_orphaned_pages only looks at pages a
    job had started. Covers queued pages and documents, documents whose split into pages died with its worker (no
    pages, never finished) and documents whose pages are all done but which were never finalized. Returns how many
    were queued again or finished."""
    cutoff = now() - LOST_AFTER
    pages = db.query(m.Page.id).filter(m.Page.status == "queued", m.Page.updated_at < cutoff).all()
    docs = db.query(m.Document).filter(m.Document.trashed_at.is_(None), m.Document.updated_at < cutoff,
                                       m.Document.status.in_(("queued", "processing"))).all()
    if not pages and not docs:
        return 0
    known_pages, known_docs = _jobs_known()
    lost_pages = {p for (p,) in pages} - known_pages
    lost_docs = [d for d in docs if d.id not in known_docs]
    split_lost, unfinished = [], []
    for d in lost_docs:
        if d.status == "queued":
            split_lost.append(d)
            continue
        busy = db.query(m.Page.id).filter(m.Page.id.in_(current_page_ids(db, d) or [-1]),
                                          m.Page.status.in_(("queued", "processing"))).first()
        if d.current_version_id is None:
            split_lost.append(d)  # 'processing' without pages: the split died
        elif busy is None:
            unfinished.append(d.id)  # every page done, the document never finalized
    if not (lost_pages or split_lost or unfinished):
        return 0
    # once more, now that the candidates are known: a job taken between the two reads above is not queued twice
    again_pages, again_docs = _jobs_known()
    lost_pages -= again_pages
    split_lost = [d for d in split_lost if d.id not in again_docs]
    unfinished = [i for i in unfinished if i not in again_docs]
    from ..jobs import redis
    n = 0
    for pid in sorted(lost_pages):
        log.warning("page %s: queued without a job, queued again", pid)
        enqueue_page(pid, "quality", "default")
        n += 1
    for d in split_lost:
        # a split that kills its worker every time (a file that crashes the decoder) is tried twice a day at most
        if d.status == "processing" and not redis().set(f"lost-split:{d.id}", 1, nx=True, ex=24 * 3600):
            log.error("document %s: splitting into pages stopped without a result twice, marked failed", d.id)
            d.status = "error"
            d.status_detail = "Processing stopped unexpectedly (the worker process crashed or was stopped). Run it again."
            db.commit()
        else:
            log.warning("document %s: %s without a job, queued again", d.id, d.status)
            enqueue_document(d.id, d.queue or "high")
        n += 1
    for i in unfinished:
        log.warning("document %s: all pages done but never finalized, finalizing", i)
        finalize_document(i)
        n += 1
    return n


def _pages_in_active_docs(db, page_ids: set[int], exclude_docs: list[int]) -> set[int]:
    """Those of `page_ids` that a live document other than `exclude_docs` holds (looked up through the page_ids
    index: every live document's pages used to be listed on each trashing)."""
    if not page_ids:
        return set()
    rows = db.execute(sa_text(
        "SELECT DISTINCT CAST(e AS int) FROM document d JOIN document_version v ON v.id = d.current_version_id "
        "CROSS JOIN LATERAL jsonb_array_elements_text(v.page_ids) e "
        "WHERE v.page_ids @> ANY(CAST(:probes AS jsonb[])) AND d.id <> ALL(:d) AND d.trashed_at IS NULL "
        "AND d.status <> 'rejected' AND CAST(e AS int) = ANY(:ids)"),
        {"probes": [f"[{p}]" for p in page_ids], "d": exclude_docs, "ids": list(page_ids)}).all()
    return {r[0] for r in rows}


def stop_processing_many(db, docs: list[m.Document]) -> int:
    """Stop documents' processing: unfinished pages become 'stopped' (no partial result is kept: a page that was
    being processed starts from its first stage when the document is resumed), waiting page jobs are removed and
    running ones killed. All documents in one pass (trashing a hundred while hundreds are processing). Commits."""
    docs = [d for d in docs if d is not None]
    if not docs:
        return 0
    doc_ids = sorted({d.id for d in docs})
    t0 = time.monotonic()
    page_ids = set()
    for v in db.query(m.DocumentVersion).filter(m.DocumentVersion.document_id.in_(doc_ids)).all():
        page_ids.update(v.page_ids or [])
    page_ids -= _pages_in_active_docs(db, page_ids, doc_ids)  # a page shared with a live document keeps going
    for d in docs:
        if d.status in ("queued", "processing"):
            d.status = "stopped"
    db.commit()  # the documents are halted from here on: page jobs starting now skip them
    # kill before touching page rows: a running page job holds its page row locked until it finishes (~15 s)
    t1 = time.monotonic()
    _cancel_jobs(page_ids, set(doc_ids))
    t2 = time.monotonic()
    if not page_ids:
        return 0
    # serializes with process_document's fan-out (and a concurrent restore) on the document rows; in id order so
    # two requests stopping overlapping sets cannot deadlock
    db.execute(sa_text("SELECT id FROM document WHERE id = ANY(:i) ORDER BY id FOR UPDATE"), {"i": doc_ids})
    n = db.execute(sa_text("UPDATE page SET status = 'stopped' WHERE id = ANY(:ids) AND status NOT IN "
                           "('ready', 'excluded')"), {"ids": list(page_ids)}).rowcount
    db.commit()
    t3 = time.monotonic()
    if t3 - t0 > 1:  # where a slow trash spent its time (the locks wait for documents being finalized right now)
        log.warning("stopping %d documents (%d pages) took %.1fs: lookups %.1fs, jobs %.1fs, locks + pages %.1fs",
                    len(doc_ids), len(page_ids), t3 - t0, t1 - t0, t2 - t1, t3 - t2)
    return n


def stop_page(db, page: m.Page) -> None:
    """A page marked 'not a document' is not processed (further); the result of a finished page is kept."""
    _cancel_jobs({page.id})
    db.refresh(page)
    if page.status != "ready":
        page.status = "excluded"
    db.commit()


def _manual_acceptances(db, pages: list[m.Page]) -> dict[int, str | None]:
    """page id -> _manual_acceptance, the recipes read in one query."""
    recs = {r.id: r.data for r in db.query(m.Recipe).filter(
        m.Recipe.id.in_([p.current_recipe_id for p in pages if p.current_recipe_id] or [-1]))}
    out = {}
    for p in pages:
        acc = normalize(recs.get(p.current_recipe_id) or {})["acceptance"]
        out[p.id] = acc.get("value") if acc.get("manual") else None
    return out


def _manual_acceptance(db, page: m.Page) -> str | None:
    """What the user set the page to (document / non_document / …), or None when it is automatic."""
    rec = db.get(m.Recipe, page.current_recipe_id) if page.current_recipe_id else None
    acc = normalize(rec.data if rec else {})["acceptance"]
    return acc.get("value") if acc.get("manual") else None


def _marked_non_document(db, page: m.Page) -> bool:
    return _manual_acceptance(db, page) == "non_document"


def resume_processing(db, doc: m.Document) -> bool:
    """Continue a document taken out of the trash: finished pages are kept, the others are processed from the start.
    Also one still marked queued / processing: no job runs for a trashed document (a folder deleted before
    deleting stopped processing left its documents like that)."""
    if doc.status in ("rejected", "infected"):  # restored to where it was: Rejected stays rejected
        return False
    if doc.status not in ("stopped", "queued", "processing") and not db.query(m.Page.id).filter(
            m.Page.id.in_(current_page_ids(db, doc) or [-1]), m.Page.status == "stopped").first():
        # finished, and no page left stopped (pages edited in the trash by older versions were left like that)
        return False
    doc.status = "processing"
    db.commit()
    enqueue_document(doc.id, doc.queue or "high")
    return True


def process_document(document_id: int) -> None:
    db = SessionLocal()
    try:
        doc = db.get(m.Document, document_id)
        if halted(doc) or doc.status == "infected":  # an infected file is never processed (nor scanned again)
            return
        doc.status = "processing"
        db.commit()
        try:
            for fid in doc.source_file_ids:
                fo = db.get(m.FileOriginal, fid)
                try:
                    hit = clamav_scan(storage().get(fo.blob_key))
                except ScanTooLarge as e:
                    # processed unscanned rather than failed: the file is no riskier than before scanning was set
                    # up. Raise StreamMaxLength in clamd.conf to scan files this big.
                    log.warning("document %s: %s not scanned, larger than the scanner accepts", doc.id, fo.filename)
                    db.add(m.AuditLog(action="malware_scan_skipped", target=str(doc.id),
                                      details={"file": fo.filename, "size": fo.size, "result": str(e)[:200]}))
                    db.commit()
                    hit = None
                if hit:
                    doc.status, doc.status_detail = "infected", hit
                    db.add(m.AuditLog(action="malware_detected", target=str(doc.id), details={"result": hit}))
                    db.commit()
                    return
            if doc.current_version_id is None:
                split_document(db, doc)
            v = db.get(m.DocumentVersion, doc.current_version_id)
            db.execute(sa_text("SELECT id FROM document WHERE id = :i FOR UPDATE"), {"i": doc.id})
            db.refresh(doc)
            if halted(doc):  # trashed / rejected while splitting
                db.commit()
                return
            by_id = {p.id: p for p in db.query(m.Page).filter(m.Page.id.in_(v.page_ids or [-1]))}
            todo = [by_id[pid] for pid in v.page_ids if pid in by_id
                    and (by_id[pid].status != "ready" or by_id[pid].pipeline_version != settings().pipeline_version)]
            # one job per page: every worker (one per core) takes pages, so a long document uses all CPUs;
            # the last page job to finish finalizes the document (finalize_document waits for queued pages)
            for p in todo:
                p.status = "queued"
            db.commit()
            for i, p in enumerate(todo):
                # a long document should not hold up live ingest: beyond the first pages it goes to the backlog
                prio = doc.queue if i < 4 else "low"
                enqueue_page(p.id, "quality", prio)
        except Exception as e:  # noqa: BLE001
            db.rollback()
            log.exception("document %s failed", document_id)
            doc = db.get(m.Document, document_id)
            doc.status, doc.status_detail = "error", str(e)[:2000]
            db.commit()
            return
        if todo:
            return
    finally:
        db.close()
    finalize_document(document_id)


def _forced(doc: m.Document) -> bool:
    """Saved whatever it looks like: a bot mention, a private chat, an import; or a document that already finished
    as one (accepted_at): reprocessing it, perhaps with a stricter threshold or a new model, must not send it to
    Rejected, from where it is deleted for good. (A rescue from Rejected sets its pages to "document" by hand.)"""
    return bool(doc.accepted_at is not None or (doc.ingest_event and doc.ingest_event.forced))


def process_page_job(page_id: int, from_stage: str, forced: bool = False) -> None:
    """`forced`: only from jobs queued by older versions; it is read from the page's documents now (re-runs and edits
    queued the page without it, so a force-saved page was judged, and re-cropped, like any other)."""
    db = SessionLocal()
    try:
        p = db.get(m.Page, page_id)
        if p is None:
            return
        docs = _docs_of_page(db, page_id)
        if docs and all(halted(d) for d in docs):  # trashed / rejected meanwhile: resume will pick it up
            if p.status != "ready":
                p.status = "stopped"
                db.commit()
            return
        if _marked_non_document(db, p):  # the user said: not a document -> do not process it
            if p.status != "ready":
                p.status = "excluded"
                db.commit()
        else:
            process_page(db, p, from_stage, forced or any(_forced(d) for d in docs))
        doc_ids = [d.id for d in docs]
    finally:
        db.close()
    for d in doc_ids:
        finalize_document(d)
